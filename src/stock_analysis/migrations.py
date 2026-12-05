"""Additive schema migrations for research evidence."""

from hashlib import sha256

from .models import DataError

SCHEMA_VERSION = 7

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


QUALITY_SCHEMA = """
CREATE TABLE market_calendar_evidence (
    source VARCHAR NOT NULL, data_version VARCHAR NOT NULL,
    coverage_start DATE NOT NULL, coverage_end DATE NOT NULL,
    trade_dates DATE[] NOT NULL, fetched_at TIMESTAMPTZ NOT NULL,
    evidence_ref VARCHAR NOT NULL, storage_permission VARCHAR NOT NULL,
    CHECK (coverage_start <= coverage_end),
    PRIMARY KEY (source, data_version)
);
CREATE TABLE security_status_evidence (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, data_version VARCHAR NOT NULL,
    effective_start DATE NOT NULL, effective_end DATE NOT NULL,
    status VARCHAR NOT NULL CHECK (status IN ('TRADING', 'SUSPENDED', 'NOT_LISTED', 'DELISTED')),
    observed_at TIMESTAMPTZ NOT NULL, evidence_ref VARCHAR NOT NULL,
    CHECK (effective_start <= effective_end),
    PRIMARY KEY (symbol, source, data_version, effective_start, status)
);
CREATE TABLE daily_release_evidence (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, trade_date DATE NOT NULL,
    adjustment VARCHAR NOT NULL CHECK (adjustment IN ('none', 'forward')),
    raw_id UUID NOT NULL REFERENCES api_raw_responses(raw_id),
    verified_at TIMESTAMPTZ NOT NULL, evidence_ref VARCHAR NOT NULL,
    PRIMARY KEY (symbol, source, trade_date, adjustment, raw_id)
);
CREATE TABLE corporate_action_coverage (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, data_version VARCHAR NOT NULL,
    coverage_start DATE NOT NULL, coverage_end DATE NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL, evidence_ref VARCHAR NOT NULL,
    CHECK (coverage_start <= coverage_end),
    PRIMARY KEY (symbol, source, data_version)
);
CREATE TABLE api_record_observations (
    raw_id UUID NOT NULL REFERENCES api_raw_responses(raw_id),
    source VARCHAR NOT NULL, endpoint_id VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
    record_key VARCHAR NOT NULL, content_hash VARCHAR NOT NULL,
    PRIMARY KEY (raw_id, source, endpoint_id, symbol, record_key, content_hash),
    FOREIGN KEY (source, endpoint_id, symbol, record_key, content_hash)
        REFERENCES api_normalized_records(source, endpoint_id, symbol, record_key, content_hash)
);
"""


TASK_SCHEMA = """
CREATE TABLE collection_task_definitions (
    run_id UUID PRIMARY KEY, definition JSON NOT NULL, definition_hash VARCHAR NOT NULL,
    plan_hash VARCHAR NOT NULL, schema_version INTEGER NOT NULL, normalizer_version INTEGER NOT NULL,
    budget INTEGER NOT NULL, invocations INTEGER NOT NULL, resumed_at TIMESTAMPTZ, stop_reason VARCHAR
);
CREATE TABLE collection_attempts (
    attempt_id UUID PRIMARY KEY, run_id UUID NOT NULL, page_key VARCHAR NOT NULL,
    started_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ, status VARCHAR NOT NULL,
    diagnostics JSON, raw_id UUID REFERENCES api_raw_responses(raw_id)
);
"""


WORKFLOW_SCHEMA = """
CREATE TABLE research_workflow_tasks (
    task_id VARCHAR PRIMARY KEY, definition JSON NOT NULL, symbol VARCHAR NOT NULL,
    source VARCHAR NOT NULL, state VARCHAR NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    input_version VARCHAR, data_date DATE, report_version VARCHAR, last_error VARCHAR
);
CREATE TABLE research_workflow_events (
    event_id UUID PRIMARY KEY, task_id VARCHAR NOT NULL, state VARCHAR NOT NULL,
    details JSON, recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE report_archives (
    report_version VARCHAR PRIMARY KEY, task_id VARCHAR NOT NULL, symbol VARCHAR NOT NULL,
    source VARCHAR NOT NULL, data_date DATE NOT NULL, archive_root VARCHAR NOT NULL,
    report_path VARCHAR NOT NULL, tracking_path VARCHAR NOT NULL, markdown_hash VARCHAR NOT NULL,
    visibility VARCHAR NOT NULL, state VARCHAR NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (archive_root, report_path)
);
"""


QUANT_SCHEMA = """
CREATE TABLE quant_results (
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, trade_date DATE NOT NULL,
    period VARCHAR NOT NULL, metric VARCHAR NOT NULL, parameters VARCHAR NOT NULL,
    price_basis VARCHAR NOT NULL, input_hash VARCHAR NOT NULL,
    calculation_version VARCHAR NOT NULL, calculated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    sample_start DATE, sample_end DATE, source_refs JSON NOT NULL,
    calculation_basis JSON NOT NULL, result JSON, missing_reason VARCHAR,
    CHECK (sample_start <= sample_end),
    CHECK ((result IS NULL) <> (missing_reason IS NULL)),
    PRIMARY KEY (symbol, source, trade_date, period, metric, parameters,
                 price_basis, input_hash, calculation_version)
);
"""

REPORT_ARCHIVE_SCHEMA = """
CREATE TABLE formal_report_archives (
    archive_id VARCHAR PRIMARY KEY,
    symbol VARCHAR NOT NULL, source VARCHAR NOT NULL, data_date DATE NOT NULL,
    data_version VARCHAR NOT NULL, markdown_hash VARCHAR NOT NULL,
    rules_fingerprint VARCHAR NOT NULL, validation_status VARCHAR NOT NULL,
    archive_root VARCHAR NOT NULL, report_path VARCHAR NOT NULL, tracking_path VARCHAR NOT NULL,
    archived_at TIMESTAMPTZ,
    UNIQUE (archive_root, report_path),
    CHECK (validation_status = 'REPORT_VALIDATED')
);
"""


def schema_version(connection):
    tables = {name for name, in connection.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
    ).fetchall()}
    base = {"stock_info", "daily_prices", "quote_snapshot", "sync_records"}
    if not base <= tables:
        raise DataError("数据库缺少项目基础表")
    keys = {table: tuple(columns) for table, columns in connection.execute("""
        SELECT table_name, constraint_column_names FROM duckdb_constraints()
        WHERE schema_name = 'main' AND constraint_type = 'PRIMARY KEY'
    """).fetchall()}
    required_keys = {
        "stock_info": ("symbol", "source"),
        "daily_prices": ("symbol", "trade_date", "adjust", "source"),
        "quote_snapshot": ("symbol", "trade_time", "source"),
        "sync_records": ("run_id",),
    }
    if any(keys.get(name) != key for name, key in required_keys.items()):
        raise DataError("数据库基础表主键与项目 schema 不兼容")
    if "market_schema_version" not in tables:
        return 0

    records = connection.execute("SELECT * FROM market_schema_version ORDER BY version")
    columns = [column[0] for column in records.description]
    history = [dict(zip(columns, row)) for row in records.fetchall()]
    versions = [row["version"] for row in history]
    if not versions or versions[-1] > SCHEMA_VERSION:
        raise DataError("数据库 schema 版本未知或超出当前支持范围")
    if versions != list(range(1, versions[-1] + 1)):
        raise DataError("数据库迁移记录不连续")
    if "research_evidence" not in tables:
        raise DataError("数据库缺少 V1 研究证据表")
    if history[0].get("checksum") is not None:
        raise DataError("V1 历史迁移未记录校验值")
    if versions[-1] >= 2:
        required = {"api_sync_runs", "api_raw_responses", "api_normalized_records",
                    "api_sync_checkpoints", "trading_calendar", "valuation_snapshots", "financial_statements"}
        if not required <= tables or history[1].get("migration_name") != "api_collection":
            raise DataError("数据库 V2 迁移记录或表结构不完整")
        if history[1].get("checksum") != sha256(API_SCHEMA.encode("utf-8")).hexdigest():
            raise DataError("数据库 V2 迁移校验值不匹配")
        connection.execute("SELECT raw_id, run_id, fetched_at FROM api_raw_responses LIMIT 0")
        connection.execute("SELECT record_key, content_hash, fields, raw_id FROM api_normalized_records LIMIT 0")
        connection.execute("SELECT run_id, page_key, status, raw_id FROM api_sync_checkpoints LIMIT 0")
    connection.execute("SELECT kind, data_version, payload FROM research_evidence LIMIT 0")
    if versions[-1] >= 3:
        required = {"market_calendar_evidence", "security_status_evidence",
                    "daily_release_evidence", "api_record_observations", "corporate_action_coverage"}
        if not required <= tables or history[2].get("migration_name") != "quality_evidence":
            raise DataError("数据库 V3 迁移记录或表结构不完整")
        if history[2].get("checksum") != sha256(QUALITY_SCHEMA.encode("utf-8")).hexdigest():
            raise DataError("数据库 V3 迁移校验值不匹配")
    if versions[-1] >= 4:
        if not {"collection_task_definitions", "collection_attempts"} <= tables:
            raise DataError("数据库缺少 V4 采集任务表")
        if (history[3].get("migration_name") != "collection_tasks" or
                history[3].get("checksum") != sha256(TASK_SCHEMA.encode("utf-8")).hexdigest()):
            raise DataError("数据库 V4 迁移校验值不匹配")
    if versions[-1] >= 5:
        if not {"research_workflow_tasks", "research_workflow_events", "report_archives"} <= tables:
            raise DataError("数据库缺少 V5 研判和归档表")
        if (history[4].get("migration_name") != "research_workflow" or
                history[4].get("checksum") != sha256(WORKFLOW_SCHEMA.encode("utf-8")).hexdigest()):
            raise DataError("数据库 V5 迁移校验值不匹配")
    if versions[-1] >= 6:
        if (keys.get("quant_results") != (
                "symbol", "source", "trade_date", "period", "metric", "parameters",
                "price_basis", "input_hash", "calculation_version")
                or history[5].get("migration_name") != "quant_results"
                or history[5].get("checksum") != sha256(QUANT_SCHEMA.encode("utf-8")).hexdigest()):
            raise DataError("数据库 V6 量化结果表或迁移校验值不匹配")
        connection.execute("""
            SELECT calculated_at, sample_start, sample_end, source_refs,
                   calculation_basis, result, missing_reason FROM quant_results LIMIT 0
        """)
    if versions[-1] >= 7:
        if (keys.get("formal_report_archives") != ("archive_id",)
                or history[6].get("migration_name") != "formal_report_archives"
                or history[6].get("checksum") != sha256(REPORT_ARCHIVE_SCHEMA.encode("utf-8")).hexdigest()):
            raise DataError("数据库 V7 正式报告归档表或迁移校验值不匹配")
        connection.execute("""
            SELECT symbol, source, data_date, data_version, markdown_hash, rules_fingerprint,
                   validation_status, archive_root, report_path, tracking_path, archived_at
            FROM formal_report_archives LIMIT 0
        """)
    return versions[-1]


def migrate(connection, target=SCHEMA_VERSION):
    current = schema_version(connection)
    if not 1 <= target <= SCHEMA_VERSION:
        raise DataError("目标数据库 schema 版本不受支持")
    if current >= target:
        return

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
        version = 2
    if version == 2 and target >= 3:
        connection.execute(QUALITY_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (3, 'quality_evidence', ?)
        """, (sha256(QUALITY_SCHEMA.encode("utf-8")).hexdigest(),))
        version = 3
    if version == 3 and target >= 4:
        connection.execute(TASK_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (4, 'collection_tasks', ?)
        """, (sha256(TASK_SCHEMA.encode("utf-8")).hexdigest(),))
        version = 4
    if version == 4 and target >= 5:
        connection.execute(WORKFLOW_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (5, 'research_workflow', ?)
        """, (sha256(WORKFLOW_SCHEMA.encode("utf-8")).hexdigest(),))
        version = 5
    if version == 5 and target >= 6:
        connection.execute(QUANT_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (6, 'quant_results', ?)
        """, (sha256(QUANT_SCHEMA.encode("utf-8")).hexdigest(),))
        version = 6
    if version == 6 and target >= 7:
        connection.execute(REPORT_ARCHIVE_SCHEMA)
        connection.execute("""
            INSERT INTO market_schema_version(version, migration_name, checksum)
            VALUES (7, 'formal_report_archives', ?)
        """, (sha256(REPORT_ARCHIVE_SCHEMA.encode("utf-8")).hexdigest(),))
    schema_version(connection)
