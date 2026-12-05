"""Verify approved web observations of end-of-day money flow."""

import json
import re
from datetime import datetime
from decimal import Decimal

from .analysis_metrics import fact, module
from .evidence import encode_evidence
from .models import DataError, MARKET_TZ, iso_date, stock_code
from .quality import release_cutoff
from .rules import REPORT_RULES
from .web_sources import MARKET_SOURCES, unlisted_urls, website_publisher

BANDS = tuple(REPORT_RULES["fields"]["moneyflow_bands"])
FLOW_WINDOWS = tuple(REPORT_RULES["fields"]["moneyflow_windows"])
UNITS = {"元": 1, "万元": 10000, "亿元": 100000000}
METRIC = "moneyflow.web_verified"


def _allowed_observation(row):
    publisher = row.get("publisher")
    return (isinstance(publisher, str) and publisher in MARKET_SOURCES
            and website_publisher(row.get("url")) == publisher)


def _observation(row, symbol, day, now):
    try:
        publisher = row["publisher"]
        if (not _allowed_observation(row)
                or stock_code(row["symbol"]) != symbol or iso_date(row["trade_date"]) != day
                or row["session"] != "closed"):
            return None
        observed = datetime.fromisoformat(row["observed_at"])
        if observed.utcoffset() is None or not release_cutoff(day) <= observed <= now:
            return None
        basis = row["methodology"].strip()
        upstream = row["upstream"].strip().lower()
        methodology_evidence = row["methodology_evidence"].strip()
        session_evidence = row.get("session_evidence", "").strip()
        data_at = datetime.fromisoformat(row["data_at"]) if row.get("data_at") else None
        if not basis or not upstream or not methodology_evidence or not (data_at or session_evidence):
            return None
        if unlisted_urls(methodology_evidence) or unlisted_urls(session_evidence):
            return None
        if data_at is not None and (data_at.utcoffset() is None or data_at.astimezone(MARKET_TZ).date() != day
                                    or not release_cutoff(day) <= data_at <= observed):
            return None
        multiplier = UNITS[row["unit"]]
        original = row["net"]
        if not isinstance(original, dict) or not original or original.keys() - set(BANDS):
            return None
        amounts = {}
        for band, raw in original.items():
            value = str(raw)
            if not re.fullmatch(r"[+-]?[0-9]{1,16}(?:\.[0-9]{1,8})?", value):
                return None
            amounts[band] = format((Decimal(value) * multiplier).normalize(), "f")
        return {"publisher": publisher, "url": row["url"], "observed_at": observed.isoformat(),
                "methodology": basis, "methodology_evidence": methodology_evidence, "upstream": upstream,
                "data_at": data_at.isoformat() if data_at else None, "session_evidence": session_evidence,
                "original_unit": row["unit"], "original_net": original, "net_yuan": amounts}
    except (KeyError, TypeError, ValueError, AttributeError, DataError):
        return None


def _band_values(observations):
    values, conflicts = {}, []
    for band in BANDS:
        amounts = {Decimal(row["net_yuan"][band]) for row in observations if band in row["net_yuan"]}
        if len(amounts) == 1:
            values[band] = format(next(iter(amounts)), "f")
        elif amounts:
            conflicts.append(band)
    return values, conflicts


def verify_moneyflow(storage, payload, *, now, commit=False):
    """Accept page evidence transcribed by the research agent, then verify and optionally store it."""
    try:
        symbol = stock_code(payload["symbol"])
        day = iso_date(payload["trade_date"])
        observations = payload["observations"]
        checked = payload.get("checked_publishers")
        if not isinstance(observations, list) or (checked is not None and not isinstance(checked, list)):
            raise TypeError
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DataError("资金流证据须包含证券、交易日和观测列表") from exc
    pending = {"status": "UNVERIFIED", "written": False, "symbol": symbol, "trade_date": day}
    if checked is not None and any(not isinstance(source, str) or source not in MARKET_SOURCES for source in checked):
        return {**pending, "reason": "已查询发布方含当前白名单之外的来源"}
    accepted, rejected = [], []
    for index, observation in enumerate(observations, 1):
        row = _observation(observation, symbol, day, now)
        if row and (checked is None or row["publisher"] in checked):
            row["source_evidence"] = {"capture_kind": "MANUAL_TRANSCRIPTION",
                                      "observation_sha256": encode_evidence(observation)[0]}
            accepted.append(row)
        else:
            rejected.append(index)
    if not accepted:
        return {**pending, "reason": "没有符合白名单、盘后时点、口径和数值要求的观测", "rejected": rejected}
    if len({row["methodology"] for row in accepted}) != 1:
        return {**pending, "reason": "资金流口径不同，须分开提交", "rejected": rejected}
    accepted.sort(key=lambda row: (row["publisher"], row["observed_at"], row["url"]))
    values, conflicts = _band_values(accepted)
    if not values:
        return {**pending, "reason": "同口径资金流原值冲突", "conflicts": conflicts, "rejected": rejected}
    result = {"net_yuan": values, "methodology": accepted[0]["methodology"],
              "observations": accepted, "conflicts": conflicts}
    if commit:
        digest, serialized = encode_evidence(result)
        with storage.connect() as con, storage.transaction(con):
            con.execute("""
                INSERT INTO quant_results
                    (symbol, source, trade_date, period, metric, parameters, price_basis,
                     input_hash, calculation_version, sample_start, sample_end, source_refs,
                     calculation_basis, result)
                VALUES (?, 'web', ?, 'daily', ?, '{}', 'none', ?, '1', ?, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
            """, (symbol, day, METRIC, digest, day, day,
                  encode_evidence([row["url"] for row in accepted])[1],
                  encode_evidence({"methodology": result["methodology"]})[1], serialized))
            stored = con.execute("""
                SELECT result FROM quant_results
                WHERE symbol = ? AND trade_date = ? AND metric = ? AND source = 'web'
                  AND period = 'daily' AND input_hash = ?
            """, (symbol, day, METRIC, digest)).fetchone()
            result = json.loads(stored[0])
    status = "PARTIAL" if conflicts or rejected else "VERIFIED"
    return {"status": status, "written": commit, "symbol": symbol, "trade_date": day,
            **result, "rejected": rejected}


def stored_moneyflow(storage, symbol, end, expected_dates, cutoff):
    dates = sorted(set(expected_dates) | {end})[-20:]
    with storage.connect_read_only() as con:
        if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'quant_results'").fetchone()[0]:
            return module({}, reason="当前数据库版本缺少量化存储")
        rows = con.execute("""
            SELECT trade_date, result FROM quant_results
            WHERE symbol = ? AND source = 'web' AND metric = ? AND period = 'daily'
              AND trade_date BETWEEN ? AND ? AND calculated_at <= ?
            ORDER BY trade_date, calculated_at DESC, input_hash
        """, (symbol, METRIC, dates[0], end, cutoff)).fetchall()
    by_day = {}
    for day, result in rows:
        item = json.loads(result)
        observations = [row for row in item["observations"] if _allowed_observation(row)]
        if not observations:
            continue
        basis, active = by_day.setdefault(day, (item["methodology"], {}))
        if basis != item["methodology"]:
            continue
        for row in observations:
            for band, amount in row["net_yuan"].items():
                key = row["publisher"], row["upstream"], band
                previous = active.get(key)
                if previous is None or datetime.fromisoformat(row["observed_at"]) > datetime.fromisoformat(previous["observed_at"]):
                    active[key] = {**row, "net_yuan": {band: amount}}
    daily, conflicts = {}, {}
    for day, (basis, active) in by_day.items():
        observations = list(active.values())
        values, bad_bands = _band_values(observations)
        if bad_bands:
            conflicts[day.isoformat()] = bad_bands
        if values:
            daily[day] = {"methodology": basis, "net_yuan": values, "observations": observations}
    facts = {}
    target = daily.get(end)
    for count in FLOW_WINDOWS:
        window = dates[-count:]
        values = [daily[day] for day in window if day in daily]
        if len(values) != count or not target or any(
            item["methodology"] != target["methodology"] for item in values
        ):
            continue
        for band in BANDS:
            if any(band not in item["net_yuan"] for item in values):
                continue
            sources = set.intersection(*[
                {(row["publisher"], row["upstream"]) for row in item["observations"] if band in row["net_yuan"]}
                for item in values
            ])
            if not sources:
                continue
            total = sum(Decimal(item["net_yuan"][band]) for item in values)
            facts[f"net_{count}d_{band}"] = fact(
                format(total, "f"), "元", target["methodology"],
                inputs=[[row for row in item["observations"]
                         if (row["publisher"], row["upstream"]) in sources and band in row["net_yuan"]]
                        for item in values],
                start=window[0], end=end, window=count, publishers=sorted({name for name, _ in sources}),
            )
    missing_days = [day.isoformat() for day in dates if day not in daily]
    coverage = {"session_verified": target is not None, "verified_dates": [day.isoformat() for day in sorted(daily)],
                "missing_dates": missing_days, "expected_sessions": len(dates),
                "conflicting_bands": conflicts, "target_verified_bands": list(target["net_yuan"]) if target else []}
    reason = ("基准日缺可核验的资金流原值或已有原值冲突" if not target else
              "已有可用原值，部分档位缺失、冲突或历史窗口缺统一来源与口径")
    return module(facts, complete=len(facts) == 20, reason=reason, coverage=coverage,
                  conflicts=[f"{day}:{band}" for day, bands in conflicts.items() for band in bands])
