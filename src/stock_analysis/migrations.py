"""Additive schema migrations for research evidence."""

SCHEMA_VERSION = 1


def migrate(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS market_schema_version (
            version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    version, = connection.execute("SELECT max(version) FROM market_schema_version").fetchone()
    if version is not None and version > SCHEMA_VERSION:
        raise RuntimeError("数据库版本高于当前程序支持的版本")
    if version is None:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS research_evidence (
                kind VARCHAR NOT NULL, symbol VARCHAR NOT NULL, source VARCHAR NOT NULL,
                data_date DATE NOT NULL, fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                schema_version INTEGER NOT NULL, data_version VARCHAR NOT NULL,
                quality_status VARCHAR NOT NULL, payload JSON NOT NULL,
                PRIMARY KEY (kind, symbol, source, data_date, data_version)
            )
        """)
        connection.execute("INSERT INTO market_schema_version(version) VALUES (1)")
