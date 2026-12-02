from sqlalchemy import inspect, text

from app import models  # noqa: F401
from app.database import Base, engine


def init_database(target_engine=None) -> None:
    db_engine = target_engine or engine
    Base.metadata.create_all(bind=db_engine)

    # Backward-compatible schema upgrade for existing databases created before import_id existed
    inspector = inspect(db_engine)
    if inspector.has_table("transactions"):
        columns = {col["name"] for col in inspector.get_columns("transactions")}
        if "import_id" not in columns:
            with db_engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE transactions "
                        "ADD COLUMN import_id INTEGER REFERENCES statement_imports(id)"
                    )
                )
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_transactions_import_id "
                        "ON transactions (import_id)"
                    )
                )


if __name__ == "__main__":
    init_database()
