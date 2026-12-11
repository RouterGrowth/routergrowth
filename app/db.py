from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import get_settings

settings = get_settings()


def _normalize_url(url: str) -> str:
    """Neon/Vercel/Heroku hand out postgres:// URLs; SQLAlchemy 2 needs an
    explicit driver. Rewrite both spellings to the psycopg3 dialect."""
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


_url = _normalize_url(settings.database_url)

engine = create_engine(
    _url,
    connect_args={"check_same_thread": False} if _url.startswith("sqlite") else {},
    pool_pre_ping=not _url.startswith("sqlite"),
    pool_recycle=300 if not _url.startswith("sqlite") else -1,
)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def ensure_columns() -> list[str]:
    """Add columns that exist on the models but not in the database.

    create_all never alters existing tables, so a new nullable column on a
    model would otherwise break every query in production. Additive and
    idempotent; Alembic replaces this once the store moves to Postgres."""
    from sqlalchemy import inspect, text

    from . import models

    from sqlalchemy.exc import OperationalError, ProgrammingError

    inspector = inspect(engine)
    added = []
    for table in Base.metadata.sorted_tables:
        if table.name not in inspector.get_table_names():
            continue
        existing = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {column.name} {column.type.compile(engine.dialect)}"
            try:
                with engine.begin() as conn:
                    conn.execute(text(ddl))
            except (OperationalError, ProgrammingError) as exc:
                if "exist" in str(exc).lower() or "duplicate" in str(exc).lower():
                    continue
                raise
            added.append(f"{table.name}.{column.name}")
    return added


def stamp_alembic_head_if_unversioned() -> bool:
    """Mark a schema bootstrapped by create_all as current for Alembic.

    create_all builds tables without recording a revision, so a later
    `alembic upgrade head` would try to re-create them. Stamping the head
    revision (only when no alembic_version row exists yet) keeps both paths
    interchangeable: fresh databases bootstrap at boot, future schema changes
    apply with `alembic upgrade head`."""
    from pathlib import Path

    from sqlalchemy import inspect

    if inspect(engine).has_table("alembic_version"):
        return False
    from alembic import command
    from alembic.config import Config

    ini = Path(__file__).resolve().parents[1] / "alembic.ini"
    if not ini.exists():
        return False
    command.stamp(Config(str(ini)), "head")
    return True


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
