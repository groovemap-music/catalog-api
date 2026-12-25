"""Apply the pinned database-schema DDL to the local dev PostgreSQL started by scripts/dev-stack.sh.

Reads POSTGRES_HOST, POSTGRES_DATABASE, POSTGRES_USERNAME and POSTGRES_PASSWORD from the environment and
prints nothing but a one-line result: never a connection string or a credential. It applies the same DDL
the integration lane applies (``groovemap_schema.postgres.create_postgres_schema``, pinned in pyproject.toml).
"""

from __future__ import annotations

import asyncio
import os
import sys

from common import AsyncPostgreSQLPool, parse_postgres_host_port
from groovemap_schema.postgres import create_postgres_schema


async def apply_schema() -> int:
    host, port = parse_postgres_host_port(os.environ["POSTGRES_HOST"])
    pool = AsyncPostgreSQLPool(
        connection_params={
            "host": host,
            "port": port,
            "dbname": os.environ["POSTGRES_DATABASE"],
            "user": os.environ["POSTGRES_USERNAME"],
            "password": os.environ["POSTGRES_PASSWORD"],
        },
        min_connections=1,
        max_connections=2,
        max_retries=1,
        health_check_interval=3600,
    )
    await pool.initialize()
    try:
        return await create_postgres_schema(pool)
    finally:
        await pool.close()


def main() -> int:
    failures = asyncio.run(apply_schema())
    if failures:
        print(f"{failures} schema statements failed", file=sys.stderr)
        return 1
    print("database schema applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
