from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.categorizer import categorize_transaction
from app.models import Merchant, MerchantRule, StatementImport, Transaction


@dataclass(frozen=True)
class ImportResult:
    imported_count: int
    duplicate: bool
    already_imported_count: int
    import_id: int | None


def compute_file_hash(file_bytes: bytes) -> str:
    return hashlib.sha256(file_bytes).hexdigest()


def derive_idempotency_key(
    file_bytes: bytes,
    explicit_key: str | None = None,
) -> tuple[str, str]:
    file_hash = compute_file_hash(file_bytes)
    cleaned = (explicit_key or "").strip()
    if cleaned:
        key_hash = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        return f"header:{key_hash}", file_hash
    return f"sha256:{file_hash}", file_hash


def get_or_create_merchant(
    session: Session,
    *,
    description: str,
    normalized_name: str,
) -> Merchant:
    merchant = session.scalar(
        select(Merchant).where(Merchant.normalized_name == normalized_name)
    )
    if merchant is not None:
        return merchant

    try:
        with session.begin_nested():
            merchant = Merchant(name=description, normalized_name=normalized_name)
            session.add(merchant)
            session.flush()
            return merchant
    except IntegrityError:
        existing = session.scalar(
            select(Merchant).where(Merchant.normalized_name == normalized_name)
        )
        if existing is not None:
            return existing
        raise


def persist_statement_import(
    session: Session,
    *,
    account_id: int,
    user_id: int,
    validated_rows: list[dict[str, Any]],
    file_bytes: bytes,
    filename: str | None = None,
    explicit_idempotency_key: str | None = None,
    on_row_inserted: Callable[[int, Transaction], None] | None = None,
) -> ImportResult:
    """
    Atomically persist a statement import and all of its transactions.

    Guarantees:
    - Idempotency: Enforced at the database layer via UNIQUE(account_id, idempotency_key)
      on `statement_imports`. Concurrent uploads of the same file for the same account
      serialize on the unique index; one commits and the other receives `duplicate=True`.
    - No naive row deduplication: Legitimate identical transactions within a single
      statement (same date, merchant, and amount) are all preserved.
    - Atomicity: StatementImport and all Transaction rows commit or roll back together.
      A mid-import failure leaves zero partial rows and allows a clean retry.
    - Concurrency-safe merchant creation: Uses a SAVEPOINT (`begin_nested`) so parallel
      imports encountering the same new merchant never abort the outer transaction.
    """
    if not validated_rows:
        return ImportResult(
            imported_count=0,
            duplicate=False,
            already_imported_count=0,
            import_id=None,
        )

    idempotency_key, file_hash = derive_idempotency_key(
        file_bytes=file_bytes,
        explicit_key=explicit_idempotency_key,
    )

    statement_import = StatementImport(
        account_id=account_id,
        idempotency_key=idempotency_key,
        file_hash=file_hash,
        filename=(filename or "")[:255] or None,
        row_count=len(validated_rows),
    )

    try:
        session.add(statement_import)
        # Flush immediately so PostgreSQL enforces UNIQUE(account_id, idempotency_key)
        # before any Transaction rows are inserted.
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = session.scalar(
            select(StatementImport).where(
                StatementImport.account_id == account_id,
                StatementImport.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            return ImportResult(
                imported_count=0,
                duplicate=True,
                already_imported_count=existing.row_count,
                import_id=existing.id,
            )
        raise

    try:
        user_rules_map: dict[int, str] = {
            rule.merchant_id: rule.category
            for rule in session.scalars(
                select(MerchantRule).where(MerchantRule.user_id == user_id)
            ).all()
        }

        merchant_cache: dict[str, Merchant] = {}
        for index, row in enumerate(validated_rows, start=1):
            normalized_name = row["merchant_name"]
            merchant = merchant_cache.get(normalized_name)

            if merchant is None:
                merchant = get_or_create_merchant(
                    session,
                    description=row["description"],
                    normalized_name=normalized_name,
                )
                merchant_cache[normalized_name] = merchant

            if merchant.id in user_rules_map:
                category = user_rules_map[merchant.id]
            else:
                category = categorize_transaction(
                    description=row["description"],
                    transaction_type=row["transaction_type"],
                    amount=row["amount"],
                )

            tx = Transaction(
                account_id=account_id,
                import_id=statement_import.id,
                merchant=merchant,
                amount=row["amount"],
                currency=row["currency"],
                transaction_date=row["transaction_date"],
                description=row["description"],
                category=category,
                transaction_type=row["transaction_type"],
            )
            session.add(tx)
            if on_row_inserted is not None:
                session.flush()
                on_row_inserted(index, tx)

        session.commit()
        return ImportResult(
            imported_count=len(validated_rows),
            duplicate=False,
            already_imported_count=0,
            import_id=statement_import.id,
        )
    except Exception:
        session.rollback()
        raise
