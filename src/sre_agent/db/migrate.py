"""Idempotent SQL migration runner for agent-db (`python -m sre_agent.db.migrate`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import psycopg

from sre_agent.db.pool import resolve_agent_db_dsn

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "migrations"


async def run_migrations(
    dsn: str | None = None,
    migrations_dir: Path | None = None,
) -> list[str]:
    """Execute all sorted `.sql` files in `migrations_dir` idempotently."""
    target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    sql_files = sorted(target_dir.glob("*.sql"))
    applied: list[str] = []

    async with await psycopg.AsyncConnection.connect(
        resolve_agent_db_dsn(dsn), autocommit=True
    ) as conn:
        for sql_file in sql_files:
            sql_text = sql_file.read_text(encoding="utf-8")
            await conn.execute(sql_text)
            applied.append(sql_file.name)

    return applied


def main() -> None:
    # Ensure Windows Proactor/Selector compatibility for psycopg async
    if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    applied = asyncio.run(run_migrations())
    print(f"Applied migrations: {', '.join(applied)}")


if __name__ == "__main__":
    main()
