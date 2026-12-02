from dataclasses import asdict
import json
from datetime import date, timedelta
from uuid import uuid4

import duckdb

from .indicators import calculate, calculate_technical
from .models import (
    MARKET_TZ, Adjustment, DailyPrice, DataError, MarketError, stock_code,
    validate_adjustment, validate_window,
)
from .providers import MarketDataProvider
from .storage import MarketStorage
from .repository import (
    calendar_quality, daily_quality, daily_series, local_calendar, local_quote,
    observations, record_versions,
)
from .migrations import schema_version
from .quality import market_phase, release_cutoff, snapshot_quality, utc_now


def _request_windows(days, needed):
    first = last = None
    for day in days:
        if day in needed:
            first = first or day
            last = day
        elif first is not None:
            yield first, last
            first = None
    if first is not None:
        yield first, last


def _trade_dates(provider, start, end):
    days = provider.get_trade_calendar(start, end)
    if any(type(day) is not date or not start <= day <= end or day.weekday() >= 5
           for day in days):
        raise DataError("数据源交易日历含有无效日期")
    return sorted(set(days))


class MarketService:
    def __init__(self, storage: MarketStorage, provider: MarketDataProvider | None = None,
                 source: str = "hithink", mode: str = "auto", clock=utc_now):
        self.storage = storage
        self.provider = provider
        self.mode = mode
        self.clock = clock
        self.source = provider.source if provider is not None else source

    def _remote(self) -> MarketDataProvider:
        if self.mode == "offline":
            raise DataError("离线模式禁止网络请求，本地数据不足")
        if self.provider is None:
            raise MarketError("当前服务没有配置远程数据源")
        return self.provider

    def search(self, query: str, limit: int = 10, *, use_local=True):
        if not query.strip() or not 1 <= limit <= 50:
            raise DataError("搜索词不能为空，结果上限为 1 至 50")
        if use_local and self.mode != "refresh":
            with self.storage.connect_read_only() as con:
                local = self.storage.rows(con, """
                    SELECT * FROM stock_info WHERE source = ?
                      AND (symbol = upper(?) OR contains(name, ?))
                    ORDER BY (symbol = upper(?)) DESC, symbol LIMIT ?
                """, (self.source, query.strip(), query.strip(), query.strip(), limit))
            if local or self.mode == "offline":
                return local
        stocks = self._remote().search_symbol(query, limit)
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_stocks(con, stocks)
        return [asdict(stock) for stock in stocks]

    def quote(self, symbol: str):
        symbol = stock_code(symbol)
        if self.mode != "refresh":
            with self.storage.connect_read_only() as con:
                cached = local_quote(self.storage, con, symbol, self.source)
            if cached is not None:
                quality = snapshot_quality(cached["trade_time"], self.clock(), lifetime=300)
                if self.mode == "offline" or quality["freshness_status"] == "FRESH":
                    return {**cached, **quality}
            elif self.mode == "offline":
                raise DataError("本地没有行情快照")
        quote = self._remote().get_quote(symbol)
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_quote(con, quote)
        return {**asdict(quote), **snapshot_quality(quote.trade_time, self.clock(), lifetime=300)}

    def query(self, name: str, params: dict):
        return asdict(self._remote().query(name, params))

    def sync(self, symbol: str, start: date, end: date, adjust: Adjustment = "none",
             refresh: bool = False):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        started = self.clock()
        today = started.astimezone(MARKET_TZ).date()
        if end > today:
            raise DataError("同步结束日期不能晚于北京时间今天")
        refresh = refresh or self.mode == "refresh"
        run_id = uuid4()
        base = (run_id, symbol, self.source, adjust, start, end, started)
        effective_end = min(end, today - timedelta(days=1))
        if end == today and started >= release_cutoff(today) and self.source == "hithink":
            with self.storage.connect_read_only() as con:
                if schema_version(con) >= 3:
                    effective_end = end
        ordered, windows, no_bars = [], [], set()

        with self.storage._lock("sync"):
            try:
                if start <= effective_end:
                    with self.storage.connect_read_only() as con:
                        cached_days = local_calendar(self.storage, con, self.source, start, effective_end)
                        cached_bars = daily_series(
                            self.storage, con, symbol, self.source, adjust, start, effective_end,
                        )
                        collected = any(row.get("data_version") for row in cached_bars)
                        normalized_refresh = (
                            (self.mode == "refresh" or effective_end == today) and self.source == "hithink"
                            and schema_version(con) >= 2
                        )
                        if (not refresh and cached_days and
                                [row["trade_date"] for row in cached_bars] == cached_days):
                            return {
                                "run_id": None, "symbol": symbol, "source": self.source, "adjust": adjust,
                                "start_date": start, "end_date": end, "effective_end_date": effective_end,
                                "requested_windows": [], "written_rows": 0, "no_bar_dates": [],
                                "cache_hit": True,
                            }
                        refresh_start, refresh_end = start, effective_end
                        if adjust == "forward" and self.mode != "refresh":
                            earliest, latest = self.storage.bounds(con, symbol, self.source, adjust)
                            if earliest is not None:
                                refresh_start = min(start, earliest)
                                refresh_end = max(effective_end, latest)
                        available, _ = self.storage.coverage(
                            con, symbol, self.source, adjust, refresh_start, refresh_end,
                            started - timedelta(days=7),
                        )

                    if collected or normalized_refresh:
                        if self.mode == "offline":
                            raise DataError("离线模式下，采集版本未覆盖指定窗口")
                        from .collection import collect_stock

                        result = collect_stock(self.storage, symbol, start, effective_end, ["daily"],
                                               adjustments=(adjust,), clock=self.clock, refresh=refresh)
                        pages = result["pages"]
                        if result["status"] != "COMPLETE_REQUESTS":
                            raise DataError(f"行情采集未完成，任务 ID {result['run_id']}")
                        return {
                            "run_id": result["run_id"], "symbol": symbol, "source": self.source,
                            "adjust": adjust, "start_date": start, "end_date": end,
                            "effective_end_date": effective_end,
                            "requested_windows": [(start, effective_end)],
                            "written_rows": sum(page["row_count"] or 0 for page in pages),
                            "no_bar_dates": [], "quality_status": "UNVERIFIED",
                        }

                    if (refresh_end - refresh_start).days > 3650:
                        raise DataError("单次同步的日历窗口最多 3650 天")
                    days = self.closed_trade_dates(refresh_start, refresh_end)
                    if available.difference(days):
                        raise DataError("交易日历遗漏了已有日K，已保留原数据")
                    refresh_all = refresh or adjust == "forward"
                    needed = set(days) if refresh_all else set(days) - available
                    windows = list(_request_windows(days, needed))
                    bars = {}
                    for first, last in windows:
                        for bar in self._remote().get_daily(symbol, first, last, adjust):
                            day = bar.trade_date
                            if (bar.symbol, bar.source, bar.adjust) != (symbol, self.source, adjust):
                                raise DataError("日K的股票代码、来源或复权口径不符")
                            if not first <= day <= last or day not in needed:
                                raise DataError("日K日期不在目标交易日范围内")
                            if bar.volume == 0 and bar.turnover == 0:
                                continue
                            if day in bars and bars[day] != bar:
                                raise DataError("同一交易日存在互相冲突的日K")
                            bars[day] = bar
                    no_bars = needed - bars.keys()
                    if refresh_all and no_bars.intersection(available):
                        raise DataError("刷新结果遗漏已有日K，已保留原数据")
                    ordered = [bars[day] for day in sorted(bars)]
                if self.mode != "offline":
                    with self.storage.connect() as con, self.storage.transaction(con):
                        self.storage.save_daily(con, ordered)
                        self.storage.save_sync(con, (
                            *base, self.clock(), "ok", len(ordered), sorted(no_bars), None,
                        ))
            except Exception as exc:
                if self.mode != "offline":
                    message = str(exc) if isinstance(exc, MarketError) else type(exc).__name__
                    with self.storage.connect() as con, self.storage.transaction(con):
                        self.storage.save_sync(con, (
                            *base, self.clock(), "failed", 0, [], message,
                        ))
                raise
        return {
            "run_id": run_id, "symbol": symbol, "source": self.source, "adjust": adjust,
            "start_date": start, "end_date": end, "effective_end_date": effective_end,
            "requested_windows": windows, "written_rows": len(ordered),
            "no_bar_dates": sorted(no_bars),
        }

    def daily(self, symbol: str, start: date, end: date, adjust: Adjustment = "none"):
        return self._daily(symbol, start, end, adjust)

    def closed_trade_dates(self, start: date, end: date):
        validate_window(start, end)
        today = self.clock().astimezone(MARKET_TZ).date()
        if end > today:
            raise DataError("校验截止日期不能晚于北京时间今天")
        dates = None
        if self.mode != "refresh":
            with self.storage.connect_read_only() as con:
                evidence = calendar_quality(self.storage, con, self.source, start, end, as_of=self.clock())
                if evidence["consistency"] == "CONFLICT":
                    raise DataError("交易日历来源冲突")
                dates = evidence["days"] if evidence["status"] == "COMPLETE" else local_calendar(
                    self.storage, con, self.source, start, end,
                )
        if dates is None:
            dates = _trade_dates(self._remote(), start, end)
        return dates

    def verified_daily(self, symbol: str, start: date, end: date, adjust: Adjustment = "none"):
        as_of = self.clock()
        with self.storage.connect_read_only() as con, self.storage.transaction(con):
            quality, bars = daily_quality(self.storage, con, stock_code(symbol), self.source,
                                         adjust, start, end, as_of, api_confirmation=True)
        if not quality["formal_ready"]:
            raise DataError("本地日K覆盖、发布或复权版本未通过核验")
        expected = set(quality["expected_dates"])
        return [row for row in bars if row["trade_date"] in expected]

    def plan_price_comparability(self, symbol, base_date, end, *, as_of=None):
        as_of = as_of or self.clock()
        with self.storage.connect_read_only() as con, self.storage.transaction(con):
            pages = observations(self.storage, con, "corporate-actions", symbol, self.source, as_of=as_of)
            for page in pages:
                params = json.loads(page["request_json"])["params"]
                if params["from"] <= base_date.isoformat() and params["to"] >= end.isoformat():
                    # Empty API results alone do not establish corporate-action completeness.
                    break
            else:
                return {"status": "UNKNOWN", "reason": "缺少覆盖预案至验证期的公司行动观察"}
            events = record_versions(self.storage, con, "corporate-actions", symbol, self.source,
                                     as_of=as_of, mode="as_of")
            evidence = self.storage.rows(con, """
                SELECT source, data_version, evidence_ref, observed_at FROM corporate_action_coverage
                WHERE symbol = ? AND coverage_start <= ? AND coverage_end >= ? AND observed_at <= ?
                ORDER BY observed_at DESC LIMIT 1
            """, (symbol, base_date, end, as_of)) if schema_version(con) >= 3 else []
        affected = [row["data_date"] for row in events if base_date < row["data_date"] <= end]
        if affected:
            return {"status": "INCOMPARABLE", "dates": sorted(set(affected)),
                    "reason": "区间存在公司行动，未取得可验证的价位换算证据"}
        if not evidence:
            return {"status": "UNKNOWN", "reason": "接口空记录尚无独立完整性证明"}
        return {"status": "COMPARABLE", "evidence": evidence[0]}

    def indicators(self, symbol: str, start: date, end: date, adjust: Adjustment = "none",
                   *, verify_calendar=False):
        rows = self._daily(symbol, start, end, adjust, lookback=59)
        if verify_calendar:
            dates = self.closed_trade_dates(min(start, rows[0]["trade_date"]) if rows else start, end)
            if not dates or [row["trade_date"] for row in rows] != dates:
                raise DataError("日K或预热窗口与预期交易日不一致，无法计算指标")
        return [
            row for row in calculate(rows)
            if row["trade_date"] >= start
        ]

    def technical_indicators(self, symbol: str, start: date, end: date, *,
                             expected_dates=None, verify_calendar=False, formal=False):
        """读取一次本地前复权行情，返回研判使用的日线和周线指标。"""
        symbol = stock_code(symbol)
        validate_window(start, end)
        if formal:
            with self.storage.connect_read_only() as con, self.storage.transaction(con):
                quality, bars = self._indicator_window(con, symbol, start, end, self.clock(),
                                                       api_confirmation=True)
            expected = set(quality["expected_dates"])
            rows = [row for row in bars if row["trade_date"] in expected] if quality["formal_ready"] else []
            reason = None if quality["formal_ready"] else "缺少正式的覆盖、发布或前复权一致性证据"
            result = calculate_technical(rows, symbol=symbol, source=self.source, start=quality["start"], end=end,
                                         expected_dates=expected, load_error=reason, display_start=start,
                                         calendar_evidence=quality["week_calendar_evidence"])
            result["formal_ready"] = quality["formal_ready"]
            result["quality_evidence"] = quality
            result["data_version"] = quality["series"]["series_version"]
            return result

        load_error = None
        try:
            rows = self.daily(symbol, start, end, "forward")
        except (MarketError, duckdb.Error, OSError) as exc:
            rows = []
            load_error = f"读取前复权日K失败（{type(exc).__name__}）"
        if verify_calendar and load_error is None:
            try:
                expected_dates = self.closed_trade_dates(start, end)
            except MarketError as exc:
                load_error = f"无法完成交易日校验：{exc}"
        result = calculate_technical(rows, symbol=symbol, source=self.source, start=start, end=end,
                                     expected_dates=expected_dates, load_error=load_error)
        result["data_version"] = rows[0].get("data_version") if rows else None
        result["quality_status"] = "UNVERIFIED" if result["data_version"] else "LEGACY"
        result["formal_ready"] = False
        if verify_calendar and rows and rows[0].get("data_version"):
            with self.storage.connect_read_only() as con:
                quality, _ = daily_quality(self.storage, con, symbol, self.source, "forward", start, end,
                                           self.clock(), version=result["data_version"])
            result["formal_ready"] = quality["formal_ready"]
            result["quality_evidence"] = quality
        return result

    def _daily(self, symbol, start, end, adjust, lookback=0):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        with self.storage.connect_read_only() as con:
            return daily_series(self.storage, con, symbol, self.source, adjust, start, end, lookback)

    def research_windows(self, symbol, start, end, as_of, *, api_confirmation=False,
                         allow_shorter_history=False):
        with self.storage.connect_read_only() as con, self.storage.transaction(con):
            calendar = calendar_quality(self.storage, con, self.source, end, end, as_of=as_of)
            target, bars = daily_quality(self.storage, con, symbol, self.source, "none", end, end, as_of,
                                         api_confirmation=api_confirmation)
            history, forward = self._indicator_window(con, symbol, start, end, as_of,
                                                      api_confirmation=api_confirmation,
                                                      allow_shorter_history=allow_shorter_history)
            recent = calendar_quality(self.storage, con, self.source, end - timedelta(days=14), end, as_of=as_of)
            previous_day = max((day for day in recent["days"] if day < end), default=None)
            previous = None
            previous_reason = "缺少可确认的上一交易日"
            if recent["status"] == "COMPLETE" and previous_day:
                coverage, previous_bars = daily_quality(
                    self.storage, con, symbol, self.source, "none", previous_day, previous_day, as_of,
                    api_confirmation=api_confirmation,
                )
                previous = previous_bars[0] if coverage["formal_ready"] and len(previous_bars) == 1 else None
                previous_reason = None if previous else "上一交易日缺少该股可用的不复权收盘日 K"
        today = as_of.astimezone(MARKET_TZ).date()
        if end == today:
            is_open = end in calendar["days"] if calendar["status"] == "COMPLETE" else None
            phase = market_phase(as_of, is_trade_day=is_open, released=target["formal_ready"])
        else:
            phase = ("CLOSED_CONFIRMED" if target["formal_ready"] else "NON_TRADING"
                     if calendar["status"] == "COMPLETE" and end not in calendar["days"] else "UNKNOWN")
        return {"target": target, "target_bars": bars, "history": history,
                "history_bars": forward, "market_phase": phase, "previous_daily": previous,
                "previous_daily_reason": previous_reason}

    def _indicator_window(self, con, symbol, start, end, as_of, *, api_confirmation=False,
                          allow_shorter_history=False):
        history, bars = daily_quality(self.storage, con, symbol, self.source, "forward", start, end, as_of,
                                      api_confirmation=api_confirmation)
        series = history["series"]
        windows = series["request_windows"]
        original_bars = bars
        if allow_shorter_history and history["coverage_status"] == "SOURCE_LIMITED":
            starts = sorted({item["coverage_start"] for item in history["calendar_evidence"]
                             if start < item["coverage_start"] <= end})
            for candidate in starts:
                calendar = calendar_quality(self.storage, con, self.source, candidate, end, as_of=as_of)
                if calendar["status"] == "COMPLETE":
                    history, bars = daily_quality(
                        self.storage, con, symbol, self.source, "forward", candidate, end, as_of,
                        api_confirmation=api_confirmation,
                    )
                    history.update(requested_start=start, calendar_window_shortened=True)
                    if (history["formal_ready"] and original_bars
                            and series.get("consistency") == "SINGLE_RESPONSE"
                            and series["observation_raw_ids"] == history["series"]["observation_raw_ids"]):
                        prefix = [row for row in original_bars if row["trade_date"] < candidate]
                        if prefix and all(row["trade_date"].weekday() < 5 and row["volume"] > 0
                                          and row["turnover"] > 0 for row in prefix):
                            history["technical_sample"] = {
                                "start": prefix[0]["trade_date"], "calendar_verified_from": candidate,
                                "calendar_unverified_count": len(prefix),
                                "basis": "同一前复权响应的实际日K，较早区间缺逐日日历完整性证明",
                            }
                            bars = prefix + bars
                    break
        if history["formal_ready"] and windows and windows[0]["start"] < start:
            extended, extended_bars = daily_quality(
                self.storage, con, symbol, self.source, "forward", windows[0]["start"], end, as_of,
                version=series["run_id"], api_confirmation=api_confirmation,
            )
            if extended["formal_ready"]:
                history, bars = extended, extended_bars
        friday = end + timedelta(days=(4 - end.weekday()) % 7) if end.weekday() < 4 else end
        calendar = calendar_quality(self.storage, con, self.source, history["start"], friday, as_of=as_of)
        history["week_calendar_evidence"] = calendar["evidence"]
        return history, bars

    def latest_confirmed_date(self, symbol, start, as_of, *, api_confirmation=False):
        end = as_of.astimezone(MARKET_TZ).date()
        with self.storage.connect_read_only() as con, self.storage.transaction(con):
            if schema_version(con) < 3:
                raise DataError("缺少正式日K发布证据")
            available = self.storage.rows(con, """
                SELECT DISTINCT trade_date FROM daily_release_evidence
                WHERE symbol = ? AND source = ? AND adjustment = 'none'
                  AND trade_date BETWEEN ? AND ? AND verified_at <= ? ORDER BY trade_date DESC
            """, (symbol, self.source, start, end, as_of))
            days = {candidate["trade_date"] for candidate in available}
            if api_confirmation:
                recent, _ = daily_quality(self.storage, con, symbol, self.source, "none", start, end, as_of,
                                          api_confirmation=True)
                days.update(row["trade_date"] for row in recent["release_evidence"])
            for day in sorted(days, reverse=True):
                quality, _ = daily_quality(self.storage, con, symbol, self.source, "none", day, day, as_of,
                                           api_confirmation=api_confirmation)
                if quality["formal_ready"]:
                    return day
        raise DataError("指定范围没有已确认的有效交易日")

    def security_as_of(self, symbol, as_of):
        with self.storage.connect_read_only() as con:
            rows = self.storage.rows(con, """
                SELECT * FROM stock_info WHERE symbol = ? AND source = ? AND updated_at <= ?
            """, (symbol, self.source, as_of))
        return rows[0] if rows else None

    def status(self):
        with self.storage.connect_read_only() as con:
            return self.storage.status(con)
