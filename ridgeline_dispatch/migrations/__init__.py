"""Versioned schema migrations.

Each migration is a function taking a SQLAlchemy Connection. Migrations run in order,
inside a transaction, and are recorded in schema_version. Add new migrations to the end
of MIGRATIONS; never edit one that has shipped.
"""
import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

from ..models import Base, SchemaVersion

log = logging.getLogger(__name__)

V1_TABLES = ["users", "settings", "secrets", "checkpoints", "records", "events", "outbox", "audit_log"]


def m0001_initial(conn: Connection) -> None:
    tables = [Base.metadata.tables[name] for name in V1_TABLES]
    Base.metadata.create_all(conn, tables=tables)


def m0002_imported_flag(conn: Connection) -> None:
    columns = {c["name"] for c in inspect(conn).get_columns("records")}
    if "imported" not in columns:
        conn.execute(text("ALTER TABLE records ADD COLUMN imported BOOLEAN NOT NULL DEFAULT FALSE"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_records_received ON records (received_at)"))


def m0003_bookkeeping(conn: Connection) -> None:
    names = ["call_ledger", "payments", "driver_payouts", "driver_payout_items"]
    Base.metadata.create_all(conn, tables=[Base.metadata.tables[n] for n in names])


def m0004_scrub_card_data(conn: Connection) -> None:
    import json

    from ..sensitive import scrub
    rows = conn.execute(text("SELECT id, raw_json FROM records WHERE raw_json IS NOT NULL")).fetchall()
    changed = 0
    for rid, raw in rows:
        try:
            clean = json.dumps(scrub(json.loads(raw)), default=str)
        except ValueError:
            clean = None
        if clean != raw:
            conn.execute(text("UPDATE records SET raw_json = :r WHERE id = :i"), {"r": clean, "i": rid})
            changed += 1
    if changed:
        log.info("Removed card data from %d stored Towbook records", changed)


def m0005_status_override(conn: Connection) -> None:
    columns = {c["name"] for c in inspect(conn).get_columns("call_ledger")}
    if "status_override" not in columns:
        conn.execute(text("ALTER TABLE call_ledger ADD COLUMN status_override VARCHAR(32)"))


MIGRATIONS = [
    (1, "initial schema", m0001_initial),
    (2, "history import flag", m0002_imported_flag),
    (3, "call bookkeeping, payments and driver payouts", m0003_bookkeeping),
    (4, "remove card data from stored Towbook data", m0004_scrub_card_data),
    (5, "admin status override on calls", m0005_status_override),
]


def current_version(conn: Connection) -> int:
    if not inspect(conn).has_table("schema_version"):
        return 0
    row = conn.execute(text("SELECT MAX(version) FROM schema_version")).scalar()
    return int(row or 0)


def migrate(engine: Engine) -> int:
    with engine.begin() as conn:
        SchemaVersion.__table__.create(conn, checkfirst=True)
        version = current_version(conn)
        for number, name, func in MIGRATIONS:
            if number <= version:
                continue
            log.info("Applying migration %04d: %s", number, name)
            func(conn)
            conn.execute(SchemaVersion.__table__.insert().values(version=number))
            version = number
    return version


def latest_version() -> int:
    return MIGRATIONS[-1][0]
