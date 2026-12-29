"""The Snowflake emulator (fakesnow server) with the schemas of scripts/snowflake/01_setup.sql.

The tests start it in-process; docker-compose.demo.yml runs this file.
"""

import threading
from contextlib import contextmanager

import fakesnow
import snowflake.connector

SCHEMAS = ("BRONZE", "SILVER", "DW")


@contextmanager
def snowflake_emulator(host="127.0.0.1", port=None):
    """Yield the environment that points the loader and dbt at a running emulator."""
    with fakesnow.server(host=host, port=port) as params:
        env = {
            "SNOWFLAKE_ACCOUNT": "fakesnow",
            "SNOWFLAKE_USER": "fake",
            "SNOWFLAKE_PASSWORD": "fake",
            "SNOWFLAKE_DATABASE": "STOCK_DWH",
            "SNOWFLAKE_HOST": "127.0.0.1",
            "SNOWFLAKE_PORT": str(params["port"]),
            "SNOWFLAKE_PROTOCOL": "http",
        }
        with snowflake.connector.connect(**{**params, "host": "127.0.0.1"}) as conn:
            reset(conn)
        yield env


def reset(conn):
    """Start over with an empty warehouse. The emulator has no warehouses, roles or grants."""
    conn.cursor().execute("CREATE DATABASE IF NOT EXISTS STOCK_DWH")
    for schema in SCHEMAS:
        conn.cursor().execute(f"DROP SCHEMA IF EXISTS STOCK_DWH.{schema} CASCADE")
        conn.cursor().execute(f"CREATE SCHEMA STOCK_DWH.{schema}")


if __name__ == "__main__":
    with snowflake_emulator(host="0.0.0.0", port=8000):
        print("Snowflake emulator is ready on port 8000", flush=True)
        threading.Event().wait()
