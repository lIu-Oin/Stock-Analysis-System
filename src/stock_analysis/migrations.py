"""Additive schema migrations for research evidence."""

from hashlib import sha256

SCHEMA_VERSION = 2

API_SCHEMA = """
CREATE TABLE api_sync_runs (
    run_id UUID PRIMARY KEY, source VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ,
    status VARCHAR NOT NULL
);
CREATE TABLE api_raw_responses (
    raw_id UUID PRIMARY KEY, run_id UUID NOT NULL,
    endpoint_id VARCHAR NOT NULL, request_json JSON NOT NULL,
    http_status INTEGER NOT NULL, business_status INTEGER NOT NULL,
    response_json JSON NOT NULL, content_hash VARCHAR NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE api_normalized_records (
    source VARCHAR NOT NULL, endpoint_id VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
    record_key VARCHAR NOT NULL, data_date DATE, data_time TIMESTAMPTZ,
    published_at TIMESTAMPTZ, adjustment VARCHAR, currency VARCHAR,
    content_hash VARCHAR NOT NULL, fields JSON NOT NULL,
    raw_id UUID NOT NULL REFERENCES api_raw_responses(raw_id),
    PRIMARY KEY (source, endpoint_id, symbol, record_key, content_hash)
);
CREATE TABLE api_sync_checkpoints (
    run_id UUID NOT NULL, page_key VARCHAR NOT NULL,
    endpoint_id VARCHAR NOT NULL, request_json JSON NOT NULL,
    status VARCHAR NOT NULL, row_count INTEGER, error VARCHAR,
    raw_id UUID REFERENCES api_raw_responses(raw_id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, page_key)
);
CREATE VIEW trading_calendar AS
    SELECT source, symbol AS market, data_date AS trade_date, raw_id
    FROM api_normalized_records WHERE endpoint_id = 'calendar';
CREATE VIEW valuation_snapshots AS
    SELECT source, symbol, data_time AS snapshot_time, fields, raw_id
    FROM api_normalized_records WHERE endpoint_id = 'valuation';
CREATE VIEW financial_statements AS
    SELECT source, symbol, endpoint_id AS statement_type, data_date AS period_end,
           published_at, currency, fields, raw_id
    FROM api_normalized_records WHERE endpoint_id IN ('income-statement','balance-sheet','cash-flow-statement');
"""


def migrate(connection, target=SCHEMA_VERSION):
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
        version = 1
    if version == 1 and target >= 2:
        connection.execute("ALTER TABLE market_schema_version ADD COLUMN IF NOT EXISTS migration_name VARCHAR")
        connection.execute("ALTER TABLE market_schema_version ADD COLUMN IF NOT EXISTS checksum VARCHAR")
        connection.execute("UPDATE market_schema_version SET migration_name = 'research_evidence' WHERE version = 1")
        connection.execute(API_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (2, 'api_collection', ?)
        """, (sha256(API_SCHEMA.encode("utf-8")).hexdigest(),))
