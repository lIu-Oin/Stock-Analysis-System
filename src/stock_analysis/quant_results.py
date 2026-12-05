"""Persist and query individual research calculations without a workflow task."""

import json
from dataclasses import asdict

from .evidence import encode_evidence
from .models import DataError, stock_code
from .pivot_points import METRIC as PIVOT_METRIC, VERSION as PIVOT_VERSION, pivot_reference
from .price_levels import PARAMETERS, VERSION as LEVEL_VERSION, calculate_levels

HISTORY_VERIFICATION_METRIC = "history.plan_verification"
HISTORY_VERIFICATION_VERSION = "1.0.0"

def price_level_basis(payload, *, parameters=PARAMETERS):
    indicators = payload["indicators"]
    bar = payload["target_daily"]
    return {
        "value": None, "basis": "前复权历史结构换算为同日不复权交易价格",
        "inputs": [indicators["input_hash"], indicators["calculation_version"],
                   payload["history_coverage"].get("series"),
                   indicators["weekly"]["end_date"], indicators["excluded_weeks"],
                   {key: bar.get(key) for key in
                    ("trade_date", "open", "high", "low", "close", "observation_raw_id")}],
        "window": asdict(parameters), "version": LEVEL_VERSION, "price_adjustment": "none",
        "start": indicators["input_start"], "end": payload["end"],
    }


def research_price_levels(storage, payload, rows, indicators, *, parameters=PARAMETERS):
    fact = price_level_basis(payload, parameters=parameters)
    key = _result_key(payload, "daily", "price_levels.structure", fact)
    with storage.connect_read_only() as con:
        stored = _read_result(con, key)
    if stored:
        return json.loads(stored[0])
    return calculate_levels(rows, payload["target_daily"], indicators,
                            parameters=parameters,
                            price_facts=payload.get("analysis_modules", {}).get("price_behavior", {}).get("facts"))


def _basis(fact):
    return {key: value for key, value in fact.items()
            if key not in {"value", "inputs", "as_of", "reason"}}


def research_pivot_reference(storage, payload, *, parameters=PARAMETERS):
    bar = payload["target_daily"]
    day = payload["end"]
    structure = payload["price_levels"]
    basis = price_level_basis(payload, parameters=parameters)
    fact = {"value": None, "basis": "同日不复权传统枢轴点与既有价格带匹配",
            "inputs": [*basis["inputs"], bar.get("adjust"), structure["version"]],
            "window": basis["window"], "version": PIVOT_VERSION, "price_adjustment": "none",
            "start": basis["start"], "end": day}
    key = _result_key(payload, "daily", PIVOT_METRIC, fact)
    with storage.connect_read_only() as con:
        stored = _read_result(con, key)
    if stored:
        result = json.loads(stored[0]) if stored[0] is not None else None
        # Retain the recorded failure reason from the same inputs.
        reason = None if result is not None else pivot_reference(bar, day, structure)[1]
    else:
        result, reason = pivot_reference(bar, day, structure)
    return {**fact, "value": result, "reason": reason}


def _result_key(payload, period, metric, fact):
    identity = {"inputs": fact.get("inputs", []), "basis": _basis(fact)}
    if metric not in ("price_levels.structure", PIVOT_METRIC):
        identity.update(value=fact["value"], reason=fact.get("reason"))
    return (payload["security"]["symbol"], payload["source"], payload["end"], period, metric,
            encode_evidence(fact.get("window"))[1], fact.get("price_adjustment") or "none",
            encode_evidence(identity)[0], fact.get("version") or payload["analysis_version"])


def _read_result(con, key):
    return con.execute("""
        SELECT result FROM quant_results
        WHERE (symbol, source, trade_date, period, metric, parameters, price_basis,
               input_hash, calculation_version) = (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, key).fetchone()


def technical_series_cache(storage, symbol, source, period, bars, parameters, version, calculate, *, weekly_count=12):
    count = 2 if period == "daily" else weekly_count
    if period == "weekly" and count != 12:
        parameters = {**parameters, "retained_rows": count}
    inputs = [{key: row.get(key) for key in ("trade_date", "first_trade_date", "open", "high", "low",
               "close", "volume", "turnover", "data_version")} for row in bars]
    fingerprint = encode_evidence(inputs)[0]
    key = (symbol, source, bars[-1]["trade_date"], period, "technical_series.tail",
           encode_evidence(parameters)[1], "forward", fingerprint, version)
    with storage.connect_read_only() as con:
        cached = _read_result(con, key)
    if not cached:
        tail = [{field: row[field] for field in ("values", "na_reasons", "sample_count")}
                for row in calculate(bars)[-count:]]
        references = sorted({str(row["observation_raw_id"]) for row in bars if row.get("observation_raw_id")})
        with storage.connect() as con, storage.transaction(con):
            con.execute("""
                INSERT INTO quant_results
                    (symbol, source, trade_date, period, metric, parameters, price_basis,
                     input_hash, calculation_version, sample_start, sample_end, source_refs,
                     calculation_basis, result)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
            """, (*key, bars[0].get("first_trade_date", bars[0]["trade_date"]), bars[-1]["trade_date"],
                  encode_evidence(references)[1], encode_evidence({"samples": len(bars)})[1],
                  encode_evidence(tail)[1]))
            cached = _read_result(con, key)
    return [{**bar, **computed} for bar, computed in zip(bars[-count:], json.loads(cached[0]), strict=True)]


def persist_results(storage, payload):
    """Write selected calculation outputs and read the exact values back in one transaction."""
    security = payload.get("security")
    if not security or payload["data_quality"]["grade"] == "D":
        return
    rows = []
    for module, section in payload["analysis_modules"].items():
        if module == "report_raw":
            continue  # Raw observations already live in research_evidence.
        for name, fact in section.get("facts", {}).items():
            period = name.split(".", 1)[0] if module == "technical_facts" else "as_of"
            if module == "technical_facts":
                indicators = payload["indicators"]
                fact.update(window=indicators["parameters"], version=indicators["calculation_version"],
                            start=indicators[period]["start_date"], end=indicators[period]["end_date"])
            if module == "pivot_reference":
                rows.append(("daily", PIVOT_METRIC, fact))
            else:
                rows.append((period, f"{module}.{name}", fact))
    levels = payload.get("price_levels")
    if levels:
        rows.append(("daily", "price_levels.structure", {
            **price_level_basis(payload), "window": levels["parameters"], "value": levels,
        }))
    verification = payload.get("historical_verification")
    if verification:
        rows.append(("daily", HISTORY_VERIFICATION_METRIC, {
            "value": verification if verification["status"] == "COMPLETE" else None,
            "reason": verification.get("reason"), "basis": "原始报告价位及后续不复权日 K",
            "inputs": [verification.get("report", {}).get("sha256"), *verification.get("source_refs", [])],
            "start": verification.get("start"), "end": verification.get("end"),
        }))
    if not rows:
        return

    with storage.connect() as con, storage.transaction(con):
        for period, metric, fact in rows:
            references = fact.get("inputs", [])
            value = fact["value"]
            key = _result_key(payload, period, metric, fact)
            con.execute("""
                INSERT INTO quant_results
                    (symbol, source, trade_date, period, metric, parameters, price_basis,
                     input_hash, calculation_version, sample_start, sample_end, source_refs,
                     calculation_basis, result, missing_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
            """, (*key, fact.get("start"), fact.get("end"), encode_evidence(references)[1],
                  encode_evidence(_basis(fact))[1], encode_evidence(value)[1] if value is not None else None,
                  None if value is not None else fact.get("reason") or "缺少有效输入"))
            stored, = _read_result(con, key)
            if metric == "price_levels.structure":
                payload["price_levels"] = json.loads(stored)
            elif stored is not None:
                fact["value"] = json.loads(stored)


def persist_linked_verification(storage, symbol, source, verification, *, as_of):
    report = verification["report"]
    archive_id, day = report["archive_id"], verification["end"]
    key = (symbol, source, day, "daily", HISTORY_VERIFICATION_METRIC,
           encode_evidence({"archive_id": archive_id})[1], "none",
           encode_evidence([archive_id, day])[0], HISTORY_VERIFICATION_VERSION)
    with storage.connect() as con, storage.transaction(con):
        archive = con.execute("""
            SELECT markdown_hash, data_version FROM formal_report_archives
            WHERE archive_id = ? AND symbol = ? AND source = ? AND data_date = ? AND archived_at <= ?
        """, (archive_id, symbol, source, report["date"], as_of)).fetchone()
        if archive != (report["sha256"], report["data_version"]):
            raise DataError("历史验证缺少匹配的正式报告归档记录")
        verification = {**verification, "verified_at": as_of,
                        "calculation_version": HISTORY_VERIFICATION_VERSION}
        con.execute("""
            INSERT INTO quant_results
                (symbol, source, trade_date, period, metric, parameters, price_basis, input_hash, calculation_version,
                 calculated_at, sample_start, sample_end, source_refs, calculation_basis, result)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
        """, (*key, as_of, verification["start"], day,
              encode_evidence([archive_id, report["sha256"], *verification["source_refs"]])[1],
              encode_evidence({"basis": "原始报告价位及后续不复权日 K"})[1], encode_evidence(verification)[1]))
        stored, = _read_result(con, key)
    return json.loads(stored)


def query_results(storage, symbol, trade_date, *, metric=None):
    with storage.connect_read_only() as con:
        rows = storage.rows(con, """
            SELECT * FROM quant_results WHERE symbol = ? AND trade_date = ?
              AND (? IS NULL OR metric = ?)
            ORDER BY period, metric, calculated_at DESC, input_hash
        """, (stock_code(symbol), trade_date, metric, metric))
    for row in rows:
        for key in ("parameters", "source_refs", "calculation_basis", "result"):
            if row[key] is not None:
                row[key] = json.loads(row[key])
    return rows
