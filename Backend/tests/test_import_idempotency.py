from __future__ import annotations

import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.importer import persist_statement_import
from app.init_db import init_database
from app.models import Account, Merchant, MerchantRule, StatementImport, Transaction, User


def _build_test_engine():
    database_url = os.getenv("DATABASE_URL", "")
    if database_url.startswith("postgresql"):
        return create_engine(database_url, pool_pre_ping=True), True
    return (
        create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        ),
        False,
    )


TEST_ENGINE, IS_POSTGRES = _build_test_engine()
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


def _sample_rows(prefix: str = "DEMO") -> list[dict]:
    return [
        {
            "amount": Decimal("-250.00"),
            "currency": "INR",
            "description": f"{prefix} SWIGGY ORDER 1",
            "merchant_name": f"{prefix} SWIGGY ORDER 1",
            "transaction_date": datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc),
            "transaction_type": "debit",
        },
        {
            "amount": Decimal("-1200.50"),
            "currency": "INR",
            "description": f"{prefix} AMAZON PAY",
            "merchant_name": f"{prefix} AMAZON PAY",
            "transaction_date": datetime(2026, 8, 2, 12, 30, tzinfo=timezone.utc),
            "transaction_type": "debit",
        },
        {
            "amount": Decimal("50000.00"),
            "currency": "INR",
            "description": f"{prefix} ACME SALARY",
            "merchant_name": f"{prefix} ACME SALARY",
            "transaction_date": datetime(2026, 8, 3, 9, 0, tzinfo=timezone.utc),
            "transaction_type": "credit",
        },
    ]


class TestImportIdempotencyAndTransactions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_database(TEST_ENGINE)

    def _cleanup_all(self):
        with TestSessionLocal() as session:
            session.query(Transaction).delete()
            session.query(StatementImport).delete()
            session.query(MerchantRule).delete()
            session.query(Merchant).delete()
            session.query(Account).delete()
            session.query(User).delete()
            session.commit()

    def setUp(self):
        self._cleanup_all()
        with TestSessionLocal() as session:
            user_a = User(email="alice@finsight.local", password_hash="hash_a")
            user_b = User(email="bob@finsight.local", password_hash="hash_b")
            session.add_all([user_a, user_b])
            session.flush()

            account_a = Account(
                user_id=user_a.id,
                name="Alice Checking",
                account_type="checking",
                institution="HDFC Bank",
                currency="INR",
            )
            account_b = Account(
                user_id=user_b.id,
                name="Bob Checking",
                account_type="checking",
                institution="HDFC Bank",
                currency="INR",
            )
            session.add_all([account_a, account_b])
            session.commit()

            self.user_a_id = user_a.id
            self.user_b_id = user_b.id
            self.account_a_id = account_a.id
            self.account_b_id = account_b.id

    def tearDown(self):
        self._cleanup_all()

    def test_sequential_duplicate_upload_is_idempotent(self):
        file_bytes = b"date,description,amount,currency\n2026-08-01,SWIGGY,-250.00,INR\n"
        rows = _sample_rows("SEQ")

        with TestSessionLocal() as session:
            first = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=file_bytes,
                filename="august.csv",
            )
            self.assertFalse(first.duplicate)
            self.assertEqual(first.imported_count, 3)
            self.assertIsNotNone(first.import_id)

        with TestSessionLocal() as session:
            second = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=file_bytes,
                filename="august.csv",
            )
            self.assertTrue(second.duplicate)
            self.assertEqual(second.imported_count, 0)
            self.assertEqual(second.already_imported_count, 3)
            self.assertEqual(second.import_id, first.import_id)

        with TestSessionLocal() as session:
            tx_count = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            import_count = session.scalar(
                select(func.count(StatementImport.id)).where(
                    StatementImport.account_id == self.account_a_id
                )
            )
            self.assertEqual(tx_count, 3)
            self.assertEqual(import_count, 1)

    def test_legitimate_identical_transactions_within_statement_are_preserved(self):
        same_day = datetime(2026, 8, 5, 0, 0, tzinfo=timezone.utc)
        rows = [
            {
                "amount": Decimal("-250.00"),
                "currency": "INR",
                "description": "SWIGGY INSTAMART",
                "merchant_name": "SWIGGY INSTAMART",
                "transaction_date": same_day,
                "transaction_type": "debit",
            },
            {
                "amount": Decimal("-250.00"),
                "currency": "INR",
                "description": "SWIGGY INSTAMART",
                "merchant_name": "SWIGGY INSTAMART",
                "transaction_date": same_day,
                "transaction_type": "debit",
            },
        ]
        file_bytes = b"two-identical-swiggy-payments-same-day"

        with TestSessionLocal() as session:
            result = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=file_bytes,
                filename="same_day.csv",
            )
            self.assertFalse(result.duplicate)
            self.assertEqual(result.imported_count, 2)

        with TestSessionLocal() as session:
            total = session.scalar(
                select(func.sum(Transaction.amount)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            count = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            self.assertEqual(count, 2)
            self.assertEqual(total, Decimal("-500.00"))

    def test_partial_failure_rolls_back_atomically_and_allows_clean_retry(self):
        file_bytes = b"interrupted-statement-bytes"
        rows = _sample_rows("RETRY")

        def fail_on_second_row(row_index: int, _tx: Transaction) -> None:
            if row_index == 2:
                raise RuntimeError("Simulated mid-import database outage")

        with TestSessionLocal() as session:
            with self.assertRaises(RuntimeError):
                persist_statement_import(
                    session,
                    account_id=self.account_a_id,
                    user_id=self.user_a_id,
                    validated_rows=rows,
                    file_bytes=file_bytes,
                    filename="interrupted.csv",
                    on_row_inserted=fail_on_second_row,
                )

        # Verify complete rollback: zero partial transactions and zero StatementImport rows
        with TestSessionLocal() as session:
            tx_count = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            import_count = session.scalar(
                select(func.count(StatementImport.id)).where(
                    StatementImport.account_id == self.account_a_id
                )
            )
            self.assertEqual(tx_count, 0)
            self.assertEqual(import_count, 0)

        # Retry the exact same file: must succeed cleanly with exact row count and balance
        with TestSessionLocal() as session:
            retry_result = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=file_bytes,
                filename="interrupted.csv",
            )
            self.assertFalse(retry_result.duplicate)
            self.assertEqual(retry_result.imported_count, 3)

        with TestSessionLocal() as session:
            total = session.scalar(
                select(func.sum(Transaction.amount)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            count = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            self.assertEqual(count, 3)
            self.assertEqual(total, Decimal("48549.50"))

    def test_account_scoped_isolation_allows_identical_file_in_other_account(self):
        shared_bytes = b"identical-statement-uploaded-by-two-accounts"
        rows = _sample_rows("ISO")

        with TestSessionLocal() as session:
            res_a = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=shared_bytes,
                filename="statement.csv",
            )
            self.assertFalse(res_a.duplicate)
            self.assertEqual(res_a.imported_count, 3)

        with TestSessionLocal() as session:
            res_b = persist_statement_import(
                session,
                account_id=self.account_b_id,
                user_id=self.user_b_id,
                validated_rows=rows,
                file_bytes=shared_bytes,
                filename="statement.csv",
            )
            self.assertFalse(res_b.duplicate)
            self.assertEqual(res_b.imported_count, 3)
            self.assertNotEqual(res_a.import_id, res_b.import_id)

    def test_explicit_idempotency_key_header_behavior(self):
        rows = _sample_rows("HDR")

        with TestSessionLocal() as session:
            first = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=b"payload-v1",
                explicit_idempotency_key="client-upload-req-001",
            )
            self.assertFalse(first.duplicate)
            self.assertEqual(first.imported_count, 3)

        with TestSessionLocal() as session:
            dup = persist_statement_import(
                session,
                account_id=self.account_a_id,
                user_id=self.user_a_id,
                validated_rows=rows,
                file_bytes=b"payload-v2-same-key",
                explicit_idempotency_key="client-upload-req-001",
            )
            self.assertTrue(dup.duplicate)
            self.assertEqual(dup.imported_count, 0)
            self.assertEqual(dup.import_id, first.import_id)

    @unittest.skipUnless(IS_POSTGRES, "Concurrent unique-index test requires PostgreSQL")
    def test_concurrent_identical_uploads_same_account_postgres(self):
        file_bytes = b"simultaneous-double-click-upload"
        rows = _sample_rows("CONC_SAME")
        barrier = threading.Barrier(2)

        def worker():
            with TestSessionLocal() as session:
                barrier.wait(timeout=10)
                return persist_statement_import(
                    session,
                    account_id=self.account_a_id,
                    user_id=self.user_a_id,
                    validated_rows=rows,
                    file_bytes=file_bytes,
                    filename="concurrent.csv",
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker)
            f2 = pool.submit(worker)
            results = [f1.result(timeout=15), f2.result(timeout=15)]

        originals = [r for r in results if not r.duplicate]
        duplicates = [r for r in results if r.duplicate]

        self.assertEqual(len(originals), 1)
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(originals[0].imported_count, 3)
        self.assertEqual(duplicates[0].imported_count, 0)
        self.assertEqual(duplicates[0].already_imported_count, 3)
        self.assertEqual(originals[0].import_id, duplicates[0].import_id)

        with TestSessionLocal() as session:
            tx_count = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            self.assertEqual(tx_count, 3)

    @unittest.skipUnless(IS_POSTGRES, "Concurrent merchant upsert test requires PostgreSQL")
    def test_concurrent_uploads_different_accounts_shared_new_merchants_postgres(self):
        file_bytes = b"shared-new-merchants-across-accounts"
        rows = _sample_rows("CONC_MERCHANT")
        barrier = threading.Barrier(2)

        def worker(account_id: int, user_id: int):
            with TestSessionLocal() as session:
                barrier.wait(timeout=10)
                return persist_statement_import(
                    session,
                    account_id=account_id,
                    user_id=user_id,
                    validated_rows=rows,
                    file_bytes=file_bytes,
                    filename="parallel.csv",
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(worker, self.account_a_id, self.user_a_id)
            fb = pool.submit(worker, self.account_b_id, self.user_b_id)
            res_a = fa.result(timeout=15)
            res_b = fb.result(timeout=15)

        self.assertFalse(res_a.duplicate)
        self.assertFalse(res_b.duplicate)
        self.assertEqual(res_a.imported_count, 3)
        self.assertEqual(res_b.imported_count, 3)

        with TestSessionLocal() as session:
            count_a = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_a_id
                )
            )
            count_b = session.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.account_id == self.account_b_id
                )
            )
            self.assertEqual(count_a, 3)
            self.assertEqual(count_b, 3)


if __name__ == "__main__":
    unittest.main()
