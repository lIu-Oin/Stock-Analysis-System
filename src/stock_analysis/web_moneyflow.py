"""Verify independently observed end-of-day money flow before database storage."""

import json
import re
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlsplit

from .analysis_metrics import fact, module
from .evidence import encode_evidence
from .models import DataError, MARKET_TZ, iso_date, stock_code
from .quality import release_cutoff

BANDS = ("super_large", "large", "medium", "small")
PRIMARY = ("eastmoney", "10jqka")
HOSTS = {
    "eastmoney": ("eastmoney.com",),
    "10jqka": ("10jqka.com.cn",),
    "sina": ("finance.sina.com.cn",),
    "tencent": ("finance.qq.com", "gu.qq.com"),
    "tushare": ("tushare.pro",),
}
UNITS = {"元": 1, "万元": 10000, "亿元": 100000000}
METRIC = "moneyflow.web_verified"


def _observation(row, symbol, day, now):
    try:
        publisher = row["publisher"]
        url = urlsplit(row["url"])
        host = url.hostname or ""
        if (url.scheme != "https" or url.username or url.password
                or not any(host == domain or host.endswith("." + domain) for domain in HOSTS[publisher])
                or stock_code(row["symbol"]) != symbol or iso_date(row["trade_date"]) != day
                or row["session"] != "closed"):
            return None
        observed = datetime.fromisoformat(row["observed_at"])
        if observed.utcoffset() is None or not release_cutoff(day) <= observed <= now:
            return None
        basis = row["methodology"].strip()
        upstream = row["upstream"].strip().lower()
        if not basis or not upstream or not row["methodology_evidence"].strip():
            return None
        multiplier = UNITS[row["unit"]]
        amounts = {}
        for band in BANDS:
            value = str(row["net"][band])
            if not re.fullmatch(r"[+-]?[0-9]{1,16}(?:\.[0-9]{1,8})?", value):
                return None
            amounts[band] = format((Decimal(value) * multiplier).normalize(), "f")
        return {"publisher": publisher, "url": row["url"], "observed_at": observed.isoformat(),
                "methodology": basis, "methodology_evidence": row["methodology_evidence"], "upstream": upstream,
                "original_unit": row["unit"], "original_net": row["net"], "net_yuan": amounts}
    except (KeyError, TypeError, ValueError, AttributeError, DataError):
        return None


def verify_moneyflow(storage, payload, *, now, commit=False):
    """Accept page evidence transcribed by the research agent, then verify and optionally store it."""
    try:
        symbol = stock_code(payload["symbol"])
        day = iso_date(payload["trade_date"])
        observations = payload["observations"]
        checked = payload["checked_publishers"]
        if not isinstance(observations, list) or not isinstance(checked, list):
            raise TypeError
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DataError("资金流证据须包含证券、交易日、已查询来源及观测列表") from exc
    rows = [_observation(row, symbol, day, now) for row in observations]
    rows = [row for row in rows if row is not None and row["publisher"] in checked]
    pending = {"status": "UNVERIFIED", "written": False, "symbol": symbol, "trade_date": day}
    if not all(source in checked for source in PRIMARY):
        return {**pending, "reason": "须先查询同花顺和东方财富官网"}
    primary = [row for row in rows if row["publisher"] in PRIMARY]
    if len({row["publisher"] for row in primary}) == 2 and len({row["upstream"] for row in primary}) >= 2 and len({
        (row["methodology"], tuple(row["net_yuan"].values())) for row in primary
    }) == 1:
        accepted = primary
    else:
        groups = {}
        for row in rows:
            groups.setdefault(row["methodology"], []).append(row)
        comparable = [group for group in groups.values()
                      if len({row["publisher"] for row in group}) >= 2
                      and len({row["upstream"] for row in group}) >= 2
                      and len({tuple(row["net_yuan"].values()) for row in group}) == 1]
        if len(comparable) != 1:
            return {**pending, "reason": "没有唯一、金额一致的双源同口径记录"}
        accepted = comparable[0]

    accepted.sort(key=lambda row: (row["publisher"], row["observed_at"], row["url"]))
    result = {"net_yuan": accepted[0]["net_yuan"], "methodology": accepted[0]["methodology"],
              "observations": accepted}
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
    return {"status": "VERIFIED", "written": commit, "symbol": symbol, "trade_date": day, **result}


def stored_moneyflow(storage, symbol, end, expected_dates, cutoff):
    dates = sorted(set(expected_dates) | {end})[-20:]
    with storage.connect_read_only() as con:
        if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'quant_results'").fetchone()[0]:
            return module({}, reason="当前数据库版本缺少量化存储")
        rows = con.execute("""
            SELECT trade_date, result FROM quant_results
            WHERE symbol = ? AND source = 'web' AND metric = ? AND period = 'daily'
              AND trade_date BETWEEN ? AND ? AND calculated_at <= ?
            QUALIFY row_number() OVER (PARTITION BY trade_date ORDER BY calculated_at DESC, input_hash) = 1
        """, (symbol, METRIC, dates[0], end, cutoff)).fetchall()
    daily = {day: json.loads(result) for day, result in rows}
    facts = {}
    target = daily.get(end)
    for count in (1, 3, 5, 10, 20):
        window = dates[-count:]
        values = [daily[day] for day in window if day in daily]
        if len(values) != count or not target or any(
            item["methodology"] != target["methodology"] for item in values
        ):
            continue
        publishers = set.intersection(*[
            {(row["publisher"], row["upstream"]) for row in item["observations"]} for item in values
        ])
        if not publishers:
            continue
        for band in BANDS:
            total = sum(Decimal(item["net_yuan"][band]) for item in values)
            facts[f"net_{count}d_{band}"] = fact(
                format(total, "f"), "元", target["methodology"],
                inputs=[item["observations"] for item in values],
                start=window[0], end=end, window=count, publishers=sorted({name for name, _ in publishers}),
            )
    return module(facts, complete=len(facts) == 20, reason="未取得完整的双源同口径资金流窗口")
