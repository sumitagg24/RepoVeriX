#!/usr/bin/env python
"""Initialize the database.

PostgreSQL and other server databases are migrated with Alembic, which is the
deployment path. SQLite cannot ALTER constraints and the migration chain
contains PostgreSQL-only DDL (``op.create_foreign_key`` on an existing table),
so a fresh SQLite database is built from the ORM models instead — the exact
schema the application itself creates at startup (``app.db.database.init_db``).
"""

import asyncio
import sys
from pathlib import Path

# Add the backend directory to path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from alembic.config import Config

from alembic import command
from app.core.config import get_settings


def _is_sqlite(url: str) -> bool:
    """True when ``url`` targets SQLite (sync or async driver)."""
    return url.split("://", 1)[0].lower().startswith("sqlite")


async def _init_sqlite_schema() -> None:
    """Create the schema from the ORM models, then release the engine."""
    from app.db.database import engine, init_db

    try:
        await init_db()
    finally:
        await engine.dispose()


def run_migrations() -> None:
    """Bring the configured database up to date."""
    settings = get_settings()
    if _is_sqlite(settings.database_url):
        asyncio.run(_init_sqlite_schema())
        print(
            "SQLite schema initialised from the ORM models "
            f"({settings.database_url})."
        )
        return

    alembic_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(alembic_cfg, "head")
    print("Migrations applied successfully!")


if __name__ == "__main__":
    run_migrations()
