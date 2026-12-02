from calendar import monthrange
from datetime import date, datetime, timedelta
from itertools import groupby
from math import isfinite

import pandas as pd

from .evidence import encode_evidence
from .models import DailyPrice, DataError
from .quality import assess_calendar


TECHNICAL_VERSION = "1.0.0"
TECHNICAL_VERSION_DATE = "2026-11-29"
EXPMA_PERIODS = (5, 12, 20, 50, 120)
RSI_PERIODS = (6, 12, 24)
VOLUME_PERIODS = (5, 10, 20)


def calculate(rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    close = pd.Series([row["close"] for row in rows], dtype="float64")
    volume = pd.Series([row["volume"] for row in rows], dtype="float64")
    previous_close = close.shift()
    prior_volume = volume.shift().rolling(21).mean()
    values = {f"ma{window}": close.rolling(window).mean() for window in (5, 10, 20, 60)}
    values.update(
        avg_volume_21=volume.rolling(21).mean(),
        volume_ratio_21=volume / prior_volume.where(prior_volume != 0),
        daily_change_pct=(close / previous_close.where(previous_close != 0) - 1) * 100,
    )
    metrics = pd.DataFrame(values)
    metrics = metrics.replace([float("inf"), float("-inf")], float("nan"))
    metrics = metrics.astype(object).where(metrics.notna(), None).to_dict("records")
    return [{**row, **metric} for row, metric in zip(rows, metrics)]


def _weekly(rows, start, end, calendar_verified, calendar_evidence=None, observed_before=None):
    weeks = []
    excluded = []
    for (year, week), group in groupby(rows, lambda row: row["trade_date"].isocalendar()[:2]):
        bars = list(group)
        first, last = bars[0], bars[-1]
        monday = date.fromisocalendar(year, week, 1)
        reasons = []
        verified_first_week = calendar_verified and start <= monday
        friday = monday + timedelta(days=4)
        if observed_before is not None and friday < observed_before:
            if first is rows[0] and first["trade_date"] != monday:
                reasons.append("较早历史的首周可能是边界残周")
        elif calendar_evidence is not None:
            calendar = assess_calendar(monday, friday, calendar_evidence)
            if start > monday or calendar["status"] != "COMPLETE" or any(day > end for day in calendar["days"]):
                reasons.append("交易周边界、休市或剩余开放日未完成核验")
        else:
            if first is rows[0] and first["trade_date"] != monday and not verified_first_week:
                reasons.append("首周样本未从周一开始，无法确认覆盖完整")
            if end < friday:
                reasons.append("请求截止日早于本周周五")
            elif last is rows[-1] and last["trade_date"].weekday() != 4 and not calendar_verified:
                reasons.append("末周样本未到周五，无法确认覆盖完整")
        if reasons:
            excluded.append({"week_start": monday, "reason": "；".join(reasons)})
            continue
        weeks.append({
            "trade_date": last["trade_date"],
            "trade_time": last["trade_time"],
            "updated_at": max(bar["updated_at"] for bar in bars),
            "week_start": monday,
            "first_trade_date": first["trade_date"],
            "daily_sample_count": len(bars),
            "open": first["open"],
            "high": max(bar["high"] for bar in bars),
            "low": min(bar["low"] for bar in bars),
            "close": last["close"],
            "volume": sum(bar["volume"] for bar in bars),
            "turnover": sum(bar["turnover"] for bar in bars),
        })
    return weeks, excluded


def _ema(values, period):
    return values.ewm(span=period, adjust=False).mean()


def _wilder(values, period):
    if len(values) < period:
        return pd.Series(index=values.index, dtype="float64")
    seed = pd.Series([values.iloc[:period].mean()], index=values.index[period - 1:period])
    return pd.concat([seed, values.iloc[period:]]).ewm(alpha=1 / period, adjust=False).mean()


def _kdj(high, low, close):
    highest = high.rolling(9).max()
    lowest = low.rolling(9).min()
    width = highest - lowest
    rsv = (100 * ((close - lowest) / width)).mask(width == 0, 50).iloc[8:]
    seed = pd.Series([50.0], index=[-1])
    k = pd.concat([seed, rsv]).ewm(alpha=1 / 3, adjust=False).mean().iloc[1:]
    d = pd.concat([seed, k]).ewm(alpha=1 / 3, adjust=False).mean().iloc[1:]
    return k, d, 3 * k - 2 * d


def _technical_series(rows):
    bars = pd.DataFrame(rows)
    high, low, close, volume = (bars[field].astype("float64") for field in (
        "high", "low", "close", "volume",
    ))
    metrics = {}

    for period in EXPMA_PERIODS:
        average = _ema(close, period)
        metrics[f"expma{period}"] = (average, period)
        metrics[f"expma{period}_deviation_pct"] = ((close / average - 1) * 100, period)

    dif = _ema(close, 12) - _ema(close, 26)
    dea = _ema(dif, 9)
    metrics.update(macd_dif=(dif, 26), macd_dea=(dea, 34), macd_histogram=(2 * (dif - dea), 34))

    k, d, j = _kdj(high, low, close)
    metrics.update(kdj_k=(k, 9), kdj_d=(d, 9), kdj_j=(j, 9))

    change = close.diff().iloc[1:]
    for period in RSI_PERIODS:
        gain = _wilder(change.clip(lower=0), period)
        loss = _wilder((-change).clip(lower=0), period)
        total = gain + loss
        metrics[f"rsi{period}"] = ((100 * (gain / total)).mask(total == 0, 50), period + 1)

    middle = close.rolling(20).mean()
    distance = 2 * close.rolling(20).std(ddof=0)
    metrics.update(boll_middle=(middle, 20), boll_upper=(middle + distance, 20),
                   boll_lower=(middle - distance, 20))

    previous = close.shift()
    true_range = pd.concat([high - low, (high - previous).abs(), (low - previous).abs()],
                           axis=1).max(axis=1)
    metrics["atr14"] = (_wilder(true_range, 14), 14)
    for period in VOLUME_PERIODS:
        metrics[f"volume_ma{period}"] = (volume.rolling(period).mean(), period)

    aligned = {name: values.reindex(bars.index).tolist() for name, (values, _) in metrics.items()}
    results = []
    for index, row in enumerate(rows):
        sample_count = index + 1
        values = {}
        reasons = {}
        for name, (_, minimum) in metrics.items():
            value = aligned[name][index]
            if sample_count < minimum:
                reasons[name] = f"历史样本不足（{sample_count}/{minimum} 根）"
            elif not isfinite(value):
                reasons[name] = "EXPMA 为零，无法计算偏离率" if (
                    name.endswith("_deviation_pct") and values[name.split("_")[0]] == 0
                ) else "计算结果不是有限数值"
            values[name] = None if name in reasons else value
        results.append({**row, "sample_count": sample_count, "values": values, "na_reasons": reasons})
    return results


def _period(rows, reason, *, calculate_series=None):
    first_date = rows[0].get("first_trade_date", rows[0].get("trade_date")) if rows else None
    last_date = rows[-1].get("trade_date") if rows else None
    result = {
        "sample_count": len(rows),
        "start_date": first_date if type(first_date) is date else None,
        "end_date": last_date if type(last_date) is date else None,
        "reason": reason,
        "rows": [],
    }
    if reason is None:
        try:
            result["rows"] = (calculate_series or _technical_series)(rows)
        except (ArithmeticError, ValueError) as exc:
            result["reason"] = f"指标计算失败（{type(exc).__name__}）"
    return result


def _monthly_coverage(expected, observed, start, end):
    months = []
    for (year, month), group in groupby(sorted(expected), lambda day: (day.year, day.month)):
        dates = list(group)
        missing = [day for day in dates if day not in observed]
        full_window = start <= date(year, month, 1) and end >= date(year, month, monthrange(year, month)[1])
        months.append({"month": f"{year:04d}-{month:02d}",
                       "status": "COMPLETE" if full_window and not missing else "UNKNOWN",
                       "full_calendar_month": full_window, "missing_dates": missing})
    return months


def calculate_technical(rows, *, symbol, source, start, end, expected_dates=None, load_error=None,
                        display_start=None, calendar_evidence=None, series_cache=None,
                        observed_before=None):
    """以同一窗口的前复权日K生成独立日线、周线指标。

    expected_dates 仅接收已经剔除停牌等无日K日期的预期证券日K日期。
    每根K的 values 中，None 对应报告 N/A，原因见该行 na_reasons；
    整个周期无法计算时，原因见该周期 reason。
    """
    result = {
        "symbol": symbol, "source": source, "adjust": "forward",
        "calculation_version": TECHNICAL_VERSION, "calculation_version_date": TECHNICAL_VERSION_DATE,
        "requested_start": display_start or start, "requested_end": end, "input_daily_count": len(rows),
        "input_start": start, "input_hash": None,
        "parameters": {"expma": EXPMA_PERIODS, "macd": (12, 26, 9), "kdj": (9, 3, 3),
                       "rsi": RSI_PERIODS, "boll": (20, 2), "atr": 14, "volume_ma": VOLUME_PERIODS,
                       "initialization": "首个收盘价初始化指数均线，按冻结输入起点递推",
                       "precision": "float64，业务数值未按展示精度舍入"},
        "calendar_verified": False,
        "coverage": {"status": "UNKNOWN", "missing_dates": [], "unexpected_dates": [],
                     "last_expected_date": None, "monthly": []},
        "excluded_weeks": [],
    }
    error = load_error
    if error is None and not rows:
        error = "所请求区间无前复权日K"
    if error is None:
        previous = None
        currency = rows[0].get("currency")
        for row in rows:
            day = row.get("trade_date")
            try:
                if type(day) is not date or not start <= day <= end:
                    raise DataError("交易日超出请求范围或日期无效")
                if previous is not None and day <= previous:
                    raise DataError("交易日重复或未按升序排列")
                provenance = {"data_version", "observation_raw_id", "quality_status"}
                bar = DailyPrice(**{key: value for key, value in row.items() if key not in provenance})
                if (bar.symbol, bar.source, bar.adjust) != (symbol, source, "forward"):
                    raise DataError("证券、来源或前复权口径不一致")
                if not currency or bar.currency != currency:
                    raise DataError("币种缺失或不一致")
                if not isinstance(bar.updated_at, datetime) or bar.updated_at.utcoffset() is None:
                    raise DataError("日K入库时间无时区或无效")
            except (DataError, TypeError, AttributeError) as exc:
                detail = str(exc) if isinstance(exc, DataError) else "日K字段缺失或类型无效"
                error = f"日K异常（{day}）：{detail}"
                break
            previous = day
    if load_error is None and expected_dates is not None:
        expected = {day for day in expected_dates if start <= day <= end}
        result["coverage"]["last_expected_date"] = max(expected, default=None)
        observed = {row.get("trade_date") for row in rows if type(row.get("trade_date")) is date}
        missing, unexpected = sorted(expected - observed), sorted(observed - expected)
        result["coverage"]["missing_dates"] = missing
        result["coverage"]["unexpected_dates"] = unexpected
        if error is None and not unexpected:
            result["coverage"]["monthly"] = _monthly_coverage(expected, observed, start, end)
        if error is None and not missing and not unexpected:
            result["calendar_verified"] = observed_before is None
            result["coverage"]["status"] = "COMPLETE" if observed_before is None else "OBSERVED_PREFIX"
        elif missing or unexpected:
            differences = [f"{label} {len(days)} 根（首日 {days[0]}）"
                           for label, days in (("缺少", missing), ("额外", unexpected)) if days]
            coverage_error = "日K与预期证券交易日不符：" + "，".join(differences)
            error = f"{error}。{coverage_error}" if error else coverage_error
    result["coverage"]["reason"] = error

    weekly = []
    if error is None:
        result["input_hash"] = encode_evidence(rows)[0]
        weekly, result["excluded_weeks"] = _weekly(
            rows, start, end, result["calendar_verified"], calendar_evidence, observed_before,
        )
    def period_result(period, bars, reason):
        if series_cache is None:
            return _period(bars, reason)
        return _period(bars, reason, calculate_series=lambda sample: series_cache(
            period, sample, result["parameters"], TECHNICAL_VERSION, _technical_series,
        ))

    result["daily"] = period_result("daily", rows, error)
    weekly_error = error or (None if weekly else "无可用于计算的完整窗口周线")
    if any(not isfinite(bar["volume"]) or not isfinite(bar["turnover"]) for bar in weekly):
        weekly_error = "周线聚合失败：成交量或成交额超出数值范围"
    result["weekly"] = period_result("weekly", weekly, weekly_error)
    if display_start is not None:
        for period in ("daily", "weekly"):
            values = result[period]
            values["rows"] = [row for row in values["rows"] if row["trade_date"] >= display_start]
            values["displayed_count"] = len(values["rows"])
    return result
