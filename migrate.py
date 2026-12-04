import json
import os
import socket
import sys
from datetime import datetime, timezone
import psycopg2

DATABASE_URL = os.environ["DATABASE_URL"]
INSTANCE_ID = socket.gethostname()
MIGRATION_ID = "001_initial_schema"


def log_json(level: str, event: str, **fields):
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "service": "migrator",
        "instance": INSTANCE_ID,
        "event": event,
        **fields,
    }
    print(json.dumps(payload), flush=True)


def run_migration():
    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    # Prevent two concurrent migration jobs from racing on DDL
    cur.execute("SELECT pg_advisory_lock(987654)")
    try:
        cur.execute("SELECT version()")
        pg_version = cur.fetchone()[0]
        log_json("INFO", "migration_started", migration=MIGRATION_ID, db_version=pg_version)

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                id TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        cur.execute("SELECT 1 FROM schema_migrations WHERE id = %s", (MIGRATION_ID,))
        if cur.fetchone():
            log_json("INFO", "migration_skipped_already_applied", migration=MIGRATION_ID)
            conn.commit()
            return

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                price REAL NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id SERIAL PRIMARY KEY,
                username TEXT NOT NULL,
                total REAL NOT NULL,
                email_sent BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TEXT NOT NULL
            )
            """
        )
        cur.executemany(
            "INSERT INTO products (name, price) VALUES (%s, %s)",
            [
                ("Mechanical Keyboard", 79.99),
                ("USB-C Hub", 34.50),
                ("Laptop Stand", 29.00),
            ],
        )
        cur.execute(
            "INSERT INTO schema_migrations (id, applied_at) VALUES (%s, %s)",
            (MIGRATION_ID, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        log_json("INFO", "migration_completed", migration=MIGRATION_ID, seeded_products=3)
    except Exception as exc:
        conn.rollback()
        log_json("ERROR", "migration_failed", migration=MIGRATION_ID, error=str(exc))
        sys.exit(1)
    finally:
        cur.execute("SELECT pg_advisory_unlock(987654)")
        cur.close()
        conn.close()


if __name__ == "__main__":
    run_migration()