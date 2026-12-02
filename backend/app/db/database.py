"""Async engine, session factory and FastAPI dependency."""

from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.base import Base

settings = get_settings()


def _ensure_sqlite_parent_dir(url: str) -> None:
    """Create the parent directory for a file-backed SQLite database.

    ``sqlite3.connect`` fails with "unable to open database file" when the
    parent directory is missing (fresh checkout / fresh deploy), so make the
    directory up front. In-memory databases are untouched.
    """
    sa_url = make_url(url)
    if not sa_url.drivername.startswith("sqlite"):
        return
    database = sa_url.database
    if not database or database == ":memory:":
        return
    Path(database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


_ensure_sqlite_parent_dir(settings.database_url)

# Production hardening: managed providers (Neon, RDS, ...) close idle TCP
# connections, so pooled connections must be validated before reuse
# (``pool_pre_ping``) and recycled well before server-side idle timeouts.
# Without this, the first request after an idle period fails with
# "connection is closed".
_is_sqlite = settings.database_url.startswith("sqlite")

_engine_kwargs: dict = {
    "echo": settings.debug,
    "pool_pre_ping": True,
    "pool_recycle": 280,
}
# SQLite (aiosqlite) uses NullPool and rejects pool_size / max_overflow /
# pool_timeout. Only managed databases (Postgres, Neon, ...) need them.
if not _is_sqlite:
    _engine_kwargs.update(
        pool_size=5,
        max_overflow=10,
        pool_timeout=30,
    )

engine = create_async_engine(
    settings.database_url,
    **_engine_kwargs,
)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    """Yield a database session for the duration of a request."""
    async with SessionLocal() as session:
        yield session


async def init_db() -> None:
    """Create all tables. Used for local development and tests; Alembic is used for deployments."""
    from app.db import models  # noqa: F401  (ensure models are registered on the metadata)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _ensure_column(
            conn,
            "repositories",
            "oauth_account_id",
            "CHAR(32)" if "sqlite" in str(engine.url) else "UUID",
        )
        # Subscription/usage columns added for pre-billing databases.
        await _ensure_column(conn, "scans", "idempotency_key", "VARCHAR(128)")
        # Organizations / RBAC (003): repositories optionally belong to an org.
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS organizations ("
                "id VARCHAR(36) PRIMARY KEY, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, name VARCHAR(200) NOT NULL, "
                "slug VARCHAR(200) NOT NULL UNIQUE, created_by VARCHAR(36))"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS organization_members ("
                "id VARCHAR(36) PRIMARY KEY, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, organization_id VARCHAR(36) NOT NULL, "
                "user_id VARCHAR(36) NOT NULL, role VARCHAR(30) NOT NULL DEFAULT 'member', "
                "invited_by VARCHAR(36), UNIQUE (organization_id, user_id))"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS api_tokens ("
                "id VARCHAR(36) PRIMARY KEY, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP, user_id VARCHAR(36) NOT NULL, "
                "name VARCHAR(100) NOT NULL, token_hash VARCHAR(64) NOT NULL UNIQUE, "
                "token_prefix VARCHAR(12) NOT NULL, last_used_at DATETIME, revoked_at DATETIME, "
                "expires_at DATETIME)"
            )
        )
        await _ensure_column(
            conn, "repositories", "org_id", "CHAR(32)" if "sqlite" in str(engine.url) else "UUID"
        )
        await _ensure_column(conn, "repositories", "webhook_secret", "VARCHAR(64)")
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_repositories_org_id ON repositories (org_id)"))
        _user_columns = {
            # --- billing / usage ---
            "plan": "VARCHAR(20)",
            "subscription_status": "VARCHAR(20)",
            "current_period_end": "DATETIME",
            "dodo_customer_id": "VARCHAR(200)",
            "dodo_subscription_id": "VARCHAR(200)",
            "scans_used": "INTEGER",
            "fixes_used": "INTEGER",
            "verifications_used": "INTEGER",
            "website_audits_used": "INTEGER",
            # --- onboarding ---
            "onboarding_completed_at": "DATETIME",
            # --- account security (docs/AUTH.md) ---
            # Databases created before these columns existed would otherwise
            # fail every auth query with "no such column", because
            # ``create_all`` skips tables that already exist.
            "status": "VARCHAR(30)",
            "email_verified_at": "DATETIME",
            "failed_login_count": "INTEGER",
            "locked_until": "DATETIME",
            "token_version": "INTEGER",
            "verification_token_hash": "VARCHAR(64)",
            "verification_expires_at": "DATETIME",
            "password_reset_token_hash": "VARCHAR(64)",
            "password_reset_expires_at": "DATETIME",
        }
        for column, ddl in _user_columns.items():
            await _ensure_column(conn, "users", column, ddl)
        # Backfill defaults for rows created before the billing columns existed.
        await conn.execute(text("UPDATE users SET plan = 'free' WHERE plan IS NULL"))
        await conn.execute(text("UPDATE users SET scans_used = 0 WHERE scans_used IS NULL"))
        await conn.execute(text("UPDATE users SET fixes_used = 0 WHERE fixes_used IS NULL"))
        await conn.execute(text("UPDATE users SET verifications_used = 0 WHERE verifications_used IS NULL"))
        await conn.execute(text("UPDATE users SET website_audits_used = 0 WHERE website_audits_used IS NULL"))
        # Account-security defaults for rows created before those columns
        # existed. ``status`` must be a real value: authentication filters on it,
        # so a NULL would lock every pre-existing account out.
        await conn.execute(text("UPDATE users SET status = 'active' WHERE status IS NULL"))
        await conn.execute(text("UPDATE users SET failed_login_count = 0 WHERE failed_login_count IS NULL"))
        await conn.execute(text("UPDATE users SET token_version = 0 WHERE token_version IS NULL"))
        # Composite indexes defined on the ORM models only apply to tables
        # *created* after this change; existing deployments get them here so a
        # hot-path query never falls back to per-row index hops. Statements are
        # built from the constant list below only (no user input), and are
        # no-ops when the index already exists on both SQLite and PostgreSQL.
        for _index_name, _table, _columns in _COMPOSITE_INDEXES:
            await conn.execute(text(f"CREATE INDEX IF NOT EXISTS {_index_name} ON {_table} ({_columns})"))


# Hot-path composite indexes. Kept in sync with the ORM ``__table_args__``
# declarations in ``app/db/models.py`` — this list exists only so pre-existing
# databases (whose tables ``create_all`` skips) receive the same indexes.
_COMPOSITE_INDEXES: list[tuple[str, str, str]] = [
    ("ix_scans_idempotency_key", "scans", "idempotency_key"),
    ("ix_scans_repository_created", "scans", "repository_id, created_at"),
    ("ix_findings_scan_severity_status", "findings", "scan_id, severity, status"),
    ("ix_findings_scan_file", "findings", "scan_id, file_path"),
    ("ix_analysis_runs_scan_stage", "analysis_runs", "scan_id, stage"),
    ("ix_evidence_finding_order", "evidence", "finding_id, order_index"),
]


async def _ensure_column(conn, table: str, column: str, column_ddl: str) -> None:
    """Add a nullable column to a pre-existing table without a full migration.

    ``create_all`` only creates missing tables; databases created before the
    OAuth feature need ``oauth_account_id`` added in place. The statement is a
    no-op when the column already exists.

    Every ALTER runs inside a SAVEPOINT. On PostgreSQL a failed statement
    aborts the *whole* transaction (every later statement then fails with
    "current transaction is aborted, commands ignored until end of transaction
    block") — swallowing the Python exception alone is not enough. The
    savepoint confines the duplicate-column error to this statement, matching
    SQLite's statement-level rollback behaviour. Without it, a fresh
    PostgreSQL/Neon database cannot boot: ``create_all`` already creates these
    columns, so every ALTER fails and poisons the transaction before the
    remaining DDL runs.
    """
    try:
        async with conn.begin_nested():
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {column_ddl}"))
    except Exception:
        # duplicate-column (SQLite) / already-exists (PostgreSQL) — column present
        pass
