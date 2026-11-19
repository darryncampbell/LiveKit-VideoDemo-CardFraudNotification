"""SQLite storage, seed data and reset."""

import secrets
from datetime import timedelta

from sqlmodel import Session, SQLModel, create_engine, select

from . import config
from .merchants import DEMO_PURCHASES, MERCHANT_PRESETS
from .models import Card, Customer, Settings, Transaction, utcnow

engine = create_engine(
    f"sqlite:///{config.DATABASE_PATH}", connect_args={"check_same_thread": False}
)

CUSTOMER_ID = "cust_001"
CARD_ID = "card_001"


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(3)}"


def get_session():
    with Session(engine) as session:
        yield session


def get_settings(session: Session) -> Settings:
    settings = session.get(Settings, 1)
    if settings is None:
        settings = Settings(id=1)
        session.add(settings)
        session.commit()
        session.refresh(settings)
    return settings


def seed(session: Session, currency: str = "USD") -> None:
    session.add(
        Customer(
            id=CUSTOMER_ID,
            first_name="Darryn",
            phone=config.DEMO_CUSTOMER_PHONE,
            timezone=config.DEMO_CUSTOMER_TIMEZONE,
        )
    )
    session.add(Card(id=CARD_ID, customer_id=CUSTOMER_ID, last4="4471", status="active"))
    now = utcnow()
    for p in DEMO_PURCHASES:
        preset = MERCHANT_PRESETS[p["descriptor"]]
        session.add(
            Transaction(
                id=new_id("txn"),
                card_id=CARD_ID,
                descriptor=p["descriptor"],
                display_merchant=preset["display_merchant"],
                amount_minor=p["amount_minor"],
                currency=currency,
                occurred_at=now - timedelta(minutes=p["minutes_ago"]),
                channel=preset["channel"],
                city=preset["city"],
                status="posted",
            )
        )
    session.commit()


def add_missing_columns() -> None:
    """create_all() doesn't alter existing tables: add any new columns to an older demo.db."""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    with engine.begin() as conn:
        for table in SQLModel.metadata.sorted_tables:
            existing = {c["name"] for c in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                default = column.default.arg if column.default is not None and not callable(column.default.arg) else None
                if default is None:
                    literal = "NULL"
                elif isinstance(default, bool):
                    literal = int(default)
                elif isinstance(default, str):
                    literal = repr(default)
                else:
                    literal = default
                ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)} DEFAULT {literal}"
                conn.execute(text(ddl))


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    add_missing_columns()
    with Session(engine) as session:
        if session.get(Customer, CUSTOMER_ID) is None:
            seed(session)
        # Test mode (the backend answering the app itself) is only for simulations, which switch it on
        # for each run. Never leave it on between runs, or real approvals get answered automatically.
        settings = get_settings(session)
        settings.test_mode = False
        session.add(settings)
        session.commit()


def reset_db(currency: str = "USD") -> None:
    """Restore seed data and clear alerts, attempts and events. Settings are kept."""
    with Session(engine) as session:
        kept = get_settings(session).model_dump()
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        seed(session, currency)
        session.add(Settings(**kept))
        session.commit()


def first(session: Session, statement):
    return session.exec(statement).first()


__all__ = ["engine", "get_session", "get_settings", "init_db", "reset_db", "new_id", "select", "first"]
