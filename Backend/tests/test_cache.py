from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.cache import (
    get_cache_health,
    get_cached_model,
    invalidate_account_cache,
    reset_redis_client_for_tests,
    set_cached_model,
)
from app.database import Base
from app.main import (
    get_account_analytics,
    get_account_risk,
    get_account_summary,
    update_transaction_category,
)
from app.models import Account, Transaction, User
from app.schemas.account import AccountSummaryResponse
from app.schemas.transaction import TransactionCategoryUpdate

HAS_REDIS = bool((os.getenv("REDIS_URL") or "").strip())

cache_test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
CacheTestSessionLocal = sessionmaker(
    autocommit=False, autoflush=False, bind=cache_test_engine
)


class TestRedisCacheLayer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=cache_test_engine)

    @classmethod
    def tearDownClass(cls):
        Base.metadata.drop_all(bind=cache_test_engine)

    def setUp(self):
        reset_redis_client_for_tests()
        self.session: Session = CacheTestSessionLocal()
        self.user = User(id=701, email="cache_user@finsight.local", password_hash="hash")
        self.account = Account(
            id=801,
            user_id=701,
            name="Cached Checking",
            account_type="checking",
            institution="HDFC Bank",
            currency="INR",
        )
        self.tx = Transaction(
            id=901,
            account_id=801,
            amount=Decimal("-1500.75"),
            currency="INR",
            transaction_date=datetime(2026, 8, 10, tzinfo=timezone.utc),
            description="SWIGGY",
            category="Food & Dining",
            transaction_type="debit",
        )
        self.session.add_all([self.user, self.account, self.tx])
        self.session.commit()
        invalidate_account_cache(self.account.id)

    def tearDown(self):
        invalidate_account_cache(self.account.id)
        self.session.query(Transaction).delete()
        self.session.query(Account).delete()
        self.session.query(User).delete()
        self.session.commit()
        self.session.close()
        reset_redis_client_for_tests()

    def test_graceful_fallback_when_redis_url_is_unset(self):
        with patch.dict(os.environ, {"REDIS_URL": ""}, clear=False):
            reset_redis_client_for_tests()
            self.assertEqual(get_cache_health(), "disabled")

            response = Response()
            summary = get_account_summary(
                account_id=self.account.id,
                response=response,
                current_user=self.user,
                session=self.session,
            )
            self.assertEqual(response.headers.get("X-Cache"), "BYPASS")
            self.assertEqual(summary.total_spending, Decimal("1500.75"))
            self.assertEqual(summary.transaction_count, 1)

    def test_graceful_fallback_when_redis_is_unreachable(self):
        with patch.dict(os.environ, {"REDIS_URL": "redis://127.0.0.1:6399/0"}, clear=False):
            reset_redis_client_for_tests()
            self.assertEqual(get_cache_health(), "degraded")

            response = Response()
            summary = get_account_summary(
                account_id=self.account.id,
                response=response,
                current_user=self.user,
                session=self.session,
            )
            self.assertEqual(response.headers.get("X-Cache"), "BYPASS")
            self.assertEqual(summary.total_spending, Decimal("1500.75"))

    @unittest.skipUnless(HAS_REDIS, "Redis integration tests require REDIS_URL")
    def test_redis_hit_miss_decimal_precision_and_invalidation(self):
        self.assertEqual(get_cache_health(), "connected")

        # 1. First summary call -> MISS, populates Redis
        resp1 = Response()
        summary1 = get_account_summary(
            account_id=self.account.id,
            response=resp1,
            current_user=self.user,
            session=self.session,
        )
        self.assertEqual(resp1.headers.get("X-Cache"), "MISS")
        self.assertEqual(summary1.total_spending, Decimal("1500.75"))

        # 2. Second summary call -> HIT, preserves exact Decimal precision
        resp2 = Response()
        summary2 = get_account_summary(
            account_id=self.account.id,
            response=resp2,
            current_user=self.user,
            session=self.session,
        )
        self.assertEqual(resp2.headers.get("X-Cache"), "HIT")
        self.assertEqual(summary2.total_spending, Decimal("1500.75"))

        # 3. Populate analytics & risk caches too
        resp_analytics = Response()
        get_account_analytics(
            account_id=self.account.id,
            response=resp_analytics,
            current_user=self.user,
            session=self.session,
        )
        self.assertEqual(resp_analytics.headers.get("X-Cache"), "MISS")

        resp_risk = Response()
        get_account_risk(
            account_id=self.account.id,
            response=resp_risk,
            current_user=self.user,
            session=self.session,
        )
        self.assertEqual(resp_risk.headers.get("X-Cache"), "MISS")

        # 4. Mutating transaction category must invalidate summary, analytics, and risk
        update_transaction_category(
            transaction_id=self.tx.id,
            payload=TransactionCategoryUpdate(category="Shopping"),
            current_user=self.user,
            session=self.session,
        )

        self.assertIsNone(
            get_cached_model(self.account.id, "summary", AccountSummaryResponse)
        )

        # 5. Next analytics call is a MISS and reflects the updated category
        resp_after = Response()
        analytics_after = get_account_analytics(
            account_id=self.account.id,
            response=resp_after,
            current_user=self.user,
            session=self.session,
        )
        self.assertEqual(resp_after.headers.get("X-Cache"), "MISS")
        categories = {c.category for c in analytics_after.spending_by_category}
        self.assertIn("Shopping", categories)

    @unittest.skipUnless(HAS_REDIS, "Redis integration tests require REDIS_URL")
    def test_direct_cache_roundtrip_helper(self):
        sample = AccountSummaryResponse(
            account_id=self.account.id,
            currency="INR",
            total_income=Decimal("100000.00"),
            total_spending=Decimal("42500.55"),
            net_cash_flow=Decimal("57499.45"),
            transaction_count=12,
        )
        self.assertTrue(set_cached_model(self.account.id, "summary", sample, ttl_seconds=60))
        loaded = get_cached_model(self.account.id, "summary", AccountSummaryResponse)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.net_cash_flow, Decimal("57499.45"))


if __name__ == "__main__":
    unittest.main()
