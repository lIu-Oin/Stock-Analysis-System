"""Validate dated source observations without deriving report indicators."""

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal

from .analysis_metrics import fact, module
from .evidence import encode_evidence
from .models import DataError, MARKET_TZ, iso_date, stock_code
from .quality import release_cutoff
from .repository import daily_quality
from .rules import REPORT_RULES
from .web_sources import MARKET_SOURCES, OFFICIAL_SOURCES, website_publisher

KIND = "report_raw_observation"
SOURCE = "web"
MARKET_FIELDS = REPORT_RULES["fields"]["market"]
VALUATION_FIELDS = {"pe_ttm", "pe_mrq", "pb_mrq", "ps_ttm", "pcf_ttm"}
FINANCIAL_FIELDS = {"revenue", "net_profit", "deducted_net_profit", "operating_cash_flow"}
MARKET_ANCHORS = {"high": "high", "low": "low", "volume_shares": "volume"}
ANNUAL_OR_QUARTER_END = {(3, 31), (6, 30), (9, 30), (12, 31)}


def _number(value):
    if not re.fullmatch(r"[+-]?[0-9]{1,20}(?:\.[0-9]{1,10})?", str(value)):
        raise ValueError("数值须为无分隔符的原始十进制数")
    return Decimal(str(value))


def _time(text, now):
    instant = datetime.fromisoformat(text)
    if instant.utcoffset() is None or instant > now:
        raise ValueError("时间须含时区且不能晚于本次核验")
    return instant


def _text(row, key, limit=300):
    value = row[key]
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(
        ord(char) < 32 for char in value
    ):
        raise ValueError(f"{key} 无有效来源原文")
    return value.strip()


def _publisher_for(category, url):
    publisher = website_publisher(url)
    if category in ("announcement", "financial") and publisher not in OFFICIAL_SOURCES:
        return None
    return publisher


def _observation(row, symbol, now, source):
    category = row["category"]
    day = iso_date(row["data_date"])
    observed = _time(row["observed_at"], now)
    if stock_code(row["symbol"]) != symbol or observed.astimezone(MARKET_TZ).date() < day:
        raise ValueError("证券或数据日期不匹配")
    link = _text(row, "url", 2000)
    publisher = _publisher_for(category, link)
    if not publisher:
        raise ValueError("来源链接不在项目白名单或不符合类别要求")
    source_tier = "official" if publisher in OFFICIAL_SOURCES else "market_publisher"
    source_name = (OFFICIAL_SOURCES if source_tier == "official" else MARKET_SOURCES)[publisher][0]
    field = _text(row, "field", 60)
    value = row["value"]
    record = {"category": category, "field": field, "data_date": day.isoformat(),
              "observed_at": observed.isoformat(), "url": link, "publisher": _text(row, "publisher"),
              "source_label": _text(row, "source_label"), "value": value, "unit": _text(row, "unit", 20),
              "source_tier": source_tier, "registered_publisher": source_name}
    if category == "market":
        quote_time = _time(row["quote_at"], now)
        if (field not in MARKET_FIELDS or row["session"] != "closed"
                or quote_time.astimezone(MARKET_TZ).date() != day
                or not release_cutoff(day) <= quote_time <= observed):
            raise ValueError("网页行情时间须属于该交易日的盘后时段")
        anchors = {key: str(_number(row[key])) for key in MARKET_ANCHORS if key in row}
        if source_tier == "market_publisher" and not anchors:
            raise ValueError("行情平台原值需附带当天最高价、最低价或成交股数中的至少一项")
        multiplier = {"CNY": 1, "元": 1, "万元": 10_000, "亿元": 100_000_000} if field != "turnover_rate" else {"%": 1}
        amount = _number(value) * multiplier[record["unit"]]
        if amount < 0 or (field != "turnover_rate" and amount == 0):
            raise ValueError("盘后字段数值超出有效范围")
        record.update(normalized_value=format(amount, "f"), normalized_unit=MARKET_FIELDS[field],
                      close=str(_number(row["close"])), market_source=source,
                      quote_at=quote_time.isoformat(), market_anchors=anchors)
    elif category == "valuation":
        field_time = _time(row["field_updated_at"], now)
        if (field not in VALUATION_FIELDS or record["unit"] != "倍"
                or field_time > observed or field_time.astimezone(MARKET_TZ).date() != day):
            raise ValueError("需要可核实到字段的估值时间")
        record.update(normalized_value=format(_number(value), "f"), normalized_unit="倍",
                      field_updated_at=field_time.isoformat())
    elif category == "financial":
        published = _time(row["published_at"], now)
        if (field not in FINANCIAL_FIELDS or row["scope"] != "consolidated"
                or row["basis"] not in ("single_quarter", "cumulative", "annual")
                or (day.month, day.day) not in ANNUAL_OR_QUARTER_END
                or (row["basis"] == "annual" and (day.month, day.day) != (12, 31))
                or not day <= published.astimezone(MARKET_TZ).date() or published > observed):
            raise ValueError("财务原值缺少已核实的报告期、披露时间、合并范围或口径")
        amount = _number(value) * {"CNY": 1, "元": 1, "万元": 10_000, "亿元": 100_000_000}[record["unit"]]
        record.update(normalized_value=format(amount, "f"), normalized_unit="CNY",
                      scope=row["scope"], basis=row["basis"], published_at=published.isoformat(),
                      report_number=_text(row, "report_number", 100))
    elif category == "announcement":
        publication = _text(row, "published_at", 100)
        date_only = re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", publication) is not None
        if date_only:
            published_day = iso_date(publication)
        else:
            published = _time(publication, now)
            if published > observed:
                raise ValueError("公告披露时间不能晚于来源观测时间")
            published_day = published.astimezone(MARKET_TZ).date()
            publication = published.isoformat()
        if (field not in ("buyback", "reduction", "unlock", "inquiry", "other")
                or record["unit"] != "条目" or published_day != day):
            raise ValueError("公告必须对应可核实的正式披露日")
        record.update(value=_text(row, "value", 1000), published_at=publication,
                      publication_precision="date" if date_only else "timestamp",
                      report_number=_text(row, "report_number", 100))
    elif category == "sector":
        if (field not in ("industry", "concept") or record["unit"] != "条目"
                or not re.fullmatch(r"[0-9A-Za-z._-]{1,40}", row["sector_code"])):
            raise ValueError("板块归属需要来源原值和板块代码")
        record.update(value=_text(row, "value"), sector_code=row["sector_code"])
    else:
        raise ValueError("不支持的原始证据类别")
    return record


def _matches_market(row, bar):
    if not bar:
        return False
    try:
        return (_number(row["close"]) == _number(bar["close"])
                and all(_number(value) == _number(bar[MARKET_ANCHORS[key]])
                        for key, value in row.get("market_anchors", {}).items()))
    except (KeyError, ValueError):
        return False


def verify_report_raw(storage, payload, *, now, source, commit=False):
    try:
        symbol = stock_code(payload["symbol"])
        observations = payload["observations"]
        if not isinstance(observations, list) or not 1 <= len(observations) <= 100:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise DataError("须提供证券及 1 至 100 条原始数据观测") from exc

    accepted, rejected = [], []
    with storage.connect_read_only() as con:
        for index, entry in enumerate(observations, 1):
            try:
                row = _observation(entry, symbol, now, source)
                if row["category"] == "market":
                    day = iso_date(row["data_date"])
                    quality, matches = daily_quality(
                        storage, con, symbol, source, "none", day, day, now, api_confirmation=True,
                    )
                    if not quality["formal_ready"] or len(matches) != 1:
                        raise ValueError("缺少通过发布核验的不复权日 K")
                    if not _matches_market(row, matches[0]):
                        raise ValueError("网页收盘价或其他核对字段与已入库的不复权日 K 不一致")
                row["source_evidence"] = {"capture_kind": "MANUAL_TRANSCRIPTION",
                                          "observation_sha256": encode_evidence(entry)[0]}
                accepted.append(row)
            except (KeyError, TypeError, AttributeError, ValueError, DataError) as exc:
                rejected.append({"index": index, "reason": str(exc)})
    if commit:
        for day in sorted({row["data_date"] for row in accepted}):
            storage.freeze_evidence(KIND, symbol, SOURCE, iso_date(day), "VERIFIED", {
                "observations": [row for row in accepted if row["data_date"] == day],
            })
    return {"status": "VERIFIED" if accepted and not rejected else "PARTIAL" if accepted else "UNVERIFIED",
            "symbol": symbol, "written": bool(accepted and commit), "accepted": accepted, "rejected": rejected}


def _group_key(row):
    category, field, day = row["category"], row["field"], row["data_date"]
    identity = {"financial": row.get("basis"), "announcement": row.get("report_number"),
                "sector": row.get("sector_code")}.get(category)
    return category, field, day, identity


def stored_report_raw(storage, symbol, end, previous, cutoff, *, source, current=None):
    previous_day = previous.get("trade_date") if previous else None
    # Read only observations visible at this run's cutoff, including older financial periods.
    with storage.connect_read_only() as con:
        records = con.execute("""
            SELECT payload FROM research_evidence
            WHERE kind = ? AND symbol = ? AND source = ? AND data_date <= ? AND fetched_at <= ?
              AND data_date >= ?
            ORDER BY fetched_at, data_version
        """, (KIND, symbol, SOURCE, end, cutoff, end - timedelta(days=730))).fetchall()

    groups, excluded = {}, set()
    for (payload,) in records:
        for row in json.loads(payload)["observations"]:
            if datetime.fromisoformat(row["observed_at"]) > cutoff:
                continue
            if row["category"] == "market" and row.get("market_source") != source:
                continue
            key = _group_key(row)
            if not _publisher_for(row["category"], row.get("url")):
                excluded.add(key)
                continue
            groups.setdefault(key, []).append(row)
    facts, conflicts = {}, []
    for (category, field, day, identity), rows in sorted(groups.items(), key=lambda item: str(item[0])):
        key = ".".join(str(part) for part in (category, day, field, identity) if part is not None)
        if category == "market":
            label = "current" if day == str(end) else "previous" if day == str(previous_day) else None
            if not label:
                continue
            key = f"{label}.{field}"
            bar = current if label == "current" else previous
            rows = [row for row in rows if _matches_market(row, bar)]
            if not rows:
                conflicts.append(key)
                continue
        if category == "valuation":
            latest = max(datetime.fromisoformat(row["field_updated_at"]) for row in rows)
            rows = [row for row in rows if datetime.fromisoformat(row["field_updated_at"]) == latest]
        values = {Decimal(row["normalized_value"]) if "normalized_value" in row else row["value"] for row in rows}
        if len(values) != 1:
            conflicts.append(key)
            continue
        row = rows[-1]
        facts[key] = fact(str(next(iter(values))), row.get("normalized_unit", row["unit"]),
                          row["source_label"], inputs=rows, data_date=day, as_of=cutoff)

    for label, bar in (("current", current), ("previous", previous)):
        for field, unit in MARKET_FIELDS.items():
            key = f"{label}.{field}"
            if key not in facts:
                facts[key] = fact(None, unit, "网页正式收盘原值", reason=(
                    "来源原值或项目收盘价冲突" if key in conflicts else
                    "缺对应交易日的不复权日 K" if not bar else
                    "已有网页原值的来源不在当前白名单" if
                    ("market", field, str(end if label == "current" else previous_day), None) in excluded else
                    "缺已核验的盘后原值"
                ))
    market_count = sum(facts[f"{label}.{field}"]["value"] is not None
                       for label in ("current", "previous") for field in MARKET_FIELDS)
    return module(facts, complete=market_count == 6, conflicts=conflicts,
                  coverage={"market_fields_verified": market_count},
                  reason=None if market_count == 6 else "盘后原值未填齐，按字段查看缺失原因")
