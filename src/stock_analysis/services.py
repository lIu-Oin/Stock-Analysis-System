from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import duckdb

from .indicators import calculate, calculate_technical
from .models import (
    MARKET_TZ, Adjustment, DailyPrice, DataError, MarketError, stock_code,
    validate_adjustment, validate_window,
)
from .providers import MarketDataProvider
from .storage import MarketStorage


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
                 source: str = "hithink"):
        self.storage = storage
        self.provider = provider
        self.source = provider.source if provider is not None else source

    def _remote(self) -> MarketDataProvider:
        if self.provider is None:
            raise MarketError("当前服务没有配置远程数据源")
        return self.provider

    def search(self, query: str, limit: int = 10):
        stocks = self._remote().search_symbol(query, limit)
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_stocks(con, stocks)
        return [asdict(stock) for stock in stocks]

    def quote(self, symbol: str):
        quote = self._remote().get_quote(stock_code(symbol))
        with self.storage.connect() as con, self.storage.transaction(con):
            self.storage.save_quote(con, quote)
        return asdict(quote)

    def query(self, name: str, params: dict):
        return asdict(self._remote().query(name, params))

    def sync(self, symbol: str, start: date, end: date, adjust: Adjustment = "none",
             refresh: bool = False):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        today = datetime.now(MARKET_TZ).date()
        if end > today:
            raise DataError("同步结束日期不能晚于北京时间今天")
        provider = self._remote()
        started = datetime.now(timezone.utc)
        run_id = uuid4()
        base = (run_id, symbol, self.source, adjust, start, end, started)
        effective_end = min(end, today - timedelta(days=1))

        with self.storage.connect() as con:
            try:
                # 在同一事务中读取覆盖范围、写入和记账，DuckDB 冲突时回滚。
                with self.storage.transaction(con):
                    bars: dict[date, DailyPrice] = {}
                    no_bars: set[date] = set()
                    windows = []
                    if start <= effective_end:
                        refresh_start, refresh_end = start, effective_end
                        if adjust == "forward":
                            earliest, latest = self.storage.bounds(con, symbol, self.source, adjust)
                            if earliest is not None:
                                refresh_start = min(start, earliest)
                                refresh_end = max(effective_end, latest)
                        if (refresh_end - refresh_start).days > 3650:
                            raise DataError("单次同步的日历窗口最多 3650 天")
                        days = _trade_dates(provider, refresh_start, refresh_end)
                        available, _ = self.storage.coverage(
                            con, symbol, self.source, adjust, refresh_start, refresh_end,
                            started - timedelta(days=7),
                        )
                        if available.difference(days):
                            raise DataError("交易日历遗漏了已有日K，已保留原数据")
                        refresh_all = refresh or adjust == "forward"
                        needed = set(days) if refresh_all else set(days) - available
                        windows = list(_request_windows(days, needed))
                        for first, last in windows:
                            for bar in provider.get_daily(symbol, first, last, adjust):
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
                    self.storage.save_daily(con, ordered)
                    self.storage.save_sync(con, (
                        *base, datetime.now(timezone.utc), "ok", len(ordered), sorted(no_bars), None,
                    ))
            except Exception as exc:
                message = str(exc) if isinstance(exc, MarketError) else type(exc).__name__
                with self.storage.transaction(con):
                    self.storage.save_sync(con, (
                        *base, datetime.now(timezone.utc), "failed", 0, [], message,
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
        today = datetime.now(MARKET_TZ).date()
        if end > today:
            raise DataError("校验截止日期不能晚于北京时间今天")
        dates = _trade_dates(self._remote(), start, end)
        if end == today and end in dates:
            raise DataError("当前交易日的正式日K发布状态尚未确认")
        return dates

    def verified_daily(self, symbol: str, start: date, end: date, adjust: Adjustment = "none"):
        dates = self.closed_trade_dates(start, end)
        bars = self.daily(symbol, start, end, adjust)
        if not dates or [bar["trade_date"] for bar in bars] != dates:
            raise DataError("本地日K与预期交易日不一致，无法验证")
        return bars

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
                             expected_dates=None, verify_calendar=False):
        """读取一次本地前复权行情，返回研判使用的日线和周线指标。"""
        symbol = stock_code(symbol)
        validate_window(start, end)
        load_error = None
        try:
            rows = self.daily(symbol, start, end, "forward")
        except (duckdb.Error, OSError) as exc:
            rows = []
            load_error = f"读取前复权日K失败（{type(exc).__name__}）"
        if verify_calendar and load_error is None:
            try:
                expected_dates = self.closed_trade_dates(start, end)
            except MarketError as exc:
                load_error = f"无法完成交易日校验：{exc}"
        return calculate_technical(rows, symbol=symbol, source=self.source, start=start, end=end,
                                   expected_dates=expected_dates, load_error=load_error)

    def _daily(self, symbol, start, end, adjust, lookback=0):
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        with self.storage.connect() as con, self.storage.transaction(con):
            return self.storage.daily(con, symbol, self.source, adjust, start, end, lookback)

    def status(self):
        with self.storage.connect() as con, self.storage.transaction(con):
            return self.storage.status(con)
