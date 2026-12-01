"""固定版本的同花顺官方 SDK 适配器。"""

import json
import stat
import sys
from datetime import date, datetime, time, timezone
from functools import cache
from importlib.metadata import version
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from .._sdk_version import SDK_COMMIT
from ..models import (
    MARKET_TZ, Adjustment, DailyPrice, DataError, ProviderError, Quote, StockInfo,
    MarketQueryResult, number, stock_code, validate_adjustment, validate_window,
)
from ..quality import check_calendar_record, prior_year, utc_now
from ..queries import CLIENT_ONLY_QUERIES, QUERIES

SDK_ROOT = Path(__file__).resolve().parents[3] / ".sdk-source" / f"Financial-API-{SDK_COMMIT}"
BUSINESS_ERRORS = {
    1001: "缺少必填参数", 1002: "参数格式无效", 1003: "参数超出范围", 1004: "参数冲突",
    2001: "未认证", 2003: "无权限或 API Key 无效", 2004: "当前凭据未获接口授权",
    3001: "标的不存在", 3002: "数据尚未准备", 3004: "标的类型不支持该接口",
    4001: "请求限流", 5001: "服务端异常", 5002: "服务端或上游异常", 5003: "服务端或上游异常",
}


@cache
def _load_sdk():
    # 官方安装包只打包 marketdb，远程 client 从同一提交的源码载入。
    path = SDK_ROOT / "python/toolkit/fuyao/scripts/fuyao_client.py"
    name = "_stock_analysis_official_fuyao"
    try:
        paths = (path, *(entry for entry in path.parents if entry.is_relative_to(SDK_ROOT.parent)))
        for entry in paths:
            details = entry.lstat()
            if stat.S_ISLNK(details.st_mode) or getattr(details, "st_file_attributes", 0) & 0x400:
                raise OSError("SDK path redirected")
        sdk_version = version("marketdb")
        spec = spec_from_file_location(name, path)
        module = module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module, sdk_version
    except (ImportError, OSError):
        sys.modules.pop(name, None)
        raise ProviderError("无法载入固定版本的同花顺 SDK，请按 README 安装") from None


def _timestamp(value: object) -> datetime:
    if type(value) is not int or value <= 0:
        raise DataError("同花顺返回的毫秒时间戳无效")
    return datetime.fromtimestamp(value / 1000, tz=MARKET_TZ)


def _milliseconds(day: date, end_of_day: bool = False) -> int:
    clock = time(23, 59, 59, 999000) if end_of_day else time.min
    return int(datetime.combine(day, clock, MARKET_TZ).timestamp() * 1000)


def _rows(items: object) -> list[dict]:
    if not isinstance(items, list) or any(not isinstance(row, dict) for row in items):
        raise DataError("同花顺响应的 item 须为对象列表")
    return items


class HiThinkProvider:
    source = "hithink"

    def __init__(self, clock=utc_now):
        self.clock = clock

    def query(self, name: str, params: dict) -> MarketQueryResult:
        if name not in QUERIES:
            raise DataError("未知数据查询")
        label, endpoint, _ = QUERIES[name]
        if name in CLIENT_ONLY_QUERIES:
            raise ProviderError(f"同花顺{label}为 AI 客户端专用，普通 REST API 不可调用")
        request = params.copy()
        if name == "index-daily":
            request.setdefault("interval", "1d")
        if "start" in request:
            start, end = request["start"], request["end"]
            validate_window(start, end)
            if end > datetime.now(MARKET_TZ).date():
                raise DataError("结束日期不能晚于北京时间今天")
            request["start"] = _milliseconds(start)
            request["end"] = _milliseconds(end, end_of_day=True)
        for key, value in request.items():
            if type(value) is date:
                request[key] = _milliseconds(value) if key == "date_ms" else value.isoformat()
        if request.get("standard_start_time", "") > request.get("standard_end_time", "9999"):
            raise DataError("事件检索开始日期不能晚于结束日期")
        data = self._request(label, "_get", endpoint, request)
        if not isinstance(data, (dict, list)):
            raise DataError(f"同花顺{label}返回无效的数据结构")
        try:
            json.dumps(data, allow_nan=False)
        except (ValueError, TypeError):
            raise DataError(f"同花顺{label}返回非标准 JSON 数据") from None
        return MarketQueryResult(self.source, endpoint, params, datetime.now(timezone.utc), data)

    def sdk_status(self) -> dict:
        _, sdk_version = _load_sdk()
        return {"version": sdk_version, "commit": SDK_COMMIT}

    def _request(self, operation: str, function: str, *args, **kwargs):
        from .raw_hithink import fetch_raw

        if function == "_get":
            endpoint, params = args
        elif function == "tickers_search":
            endpoint = "/api/meta/tickers/search"
            params = {"q": args[0], "limit": kwargs["limit"], "asset_type": kwargs["asset_type"]}
        else:
            endpoint = "/api/a-share/prices/historical-batch"
            params = {"thscodes": ",".join(args[0]), "start": args[1], "end": args[2], **kwargs}
        sdk, _ = _load_sdk()
        http, envelope, text, _ = fetch_raw(endpoint, params, sdk=sdk)
        code = envelope["code"]
        if http != 200 or code != 0:
            reason = BUSINESS_ERRORS.get(code, "未识别的上游错误")
            raise ProviderError(f"同花顺{operation}失败（{reason}，HTTP {http}，业务码 {code}）")
        return json.loads(text)["data"]

    def search_symbol(self, query: str, limit: int = 10) -> list[StockInfo]:
        query = query.strip()
        if not query or not 1 <= limit <= 50:
            raise DataError("搜索词不能为空，结果上限为 1 至 50")
        data = self._request(
            "股票检索", "tickers_search", query, limit=limit,
            asset_type="a-share",
        )
        rows = _rows(data["item"])
        updated_at = datetime.now(timezone.utc)
        try:
            result = {}
            for row in rows:
                symbol = stock_code(row["thscode"])
                name = row["name"]
                if not isinstance(name, str) or not name.strip():
                    raise DataError("同花顺返回的股票名称无效")
                result[symbol] = StockInfo(symbol, name, self.source, updated_at)
            return list(result.values())
        except (KeyError, AttributeError, TypeError):
            raise DataError("同花顺股票检索字段无效") from None

    def get_quote(self, symbol: str) -> Quote:
        symbol = stock_code(symbol)
        # 公共包装器会丢弃 data.timestamp，使用 SDK 的鉴权传输层保留它。
        data = self._request(
            "行情快照", "_get", "/api/a-share/prices/snapshot", {"thscodes": symbol}
        )
        try:
            rows = _rows(data["item"])
            if len(rows) != 1 or rows[0]["thscode"] != symbol:
                raise DataError(f"同花顺没有返回 {symbol} 的有效行情快照")
            row = rows[0]
            return Quote(
                symbol, _timestamp(data["timestamp"]), "none",
                number(row["last_price"]), number(row["open_price"]),
                number(row["high_price"]), number(row["low_price"]),
                number(row["prev_price"]), number(row["price_change_ratio_pct"]),
                number(row["volume"]), number(row["turnover"]),
                "CNY", self.source, datetime.now(timezone.utc),
            )
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺行情快照字段无效") from None

    def get_daily(
        self, symbol: str, start: date, end: date, adjust: Adjustment
    ) -> list[DailyPrice]:
        symbol = stock_code(symbol)
        validate_window(start, end)
        validate_adjustment(adjust)
        # 单标的批量接口校验响应结构，并区分合法空组与缺少目标标的。
        data = self._request(
            "历史日K", "prices_historical_batch", [symbol],
            _milliseconds(start), _milliseconds(end, end_of_day=True),
            interval="1d", adjust=adjust,
        )
        updated_at = datetime.now(timezone.utc)
        try:
            groups = _rows(data["item"])
            if (data["interval"] != "1d" or data["adjust"] != adjust
                    or len(groups) != 1 or groups[0]["thscode"] != symbol):
                raise DataError("同花顺历史日K的标的、周期或复权口径不符")
            result = {}
            for row in _rows(groups[0]["item"]):
                trade_time = _timestamp(row["date_ms"])
                day = trade_time.date()
                if not start <= day <= end:
                    raise DataError("同花顺返回了请求区间外的日K")
                bar = DailyPrice(
                    symbol, day, trade_time, adjust, number(row["open_price"]),
                    number(row["high_price"]), number(row["low_price"]),
                    number(row["close_price"]), number(row["volume"]),
                    number(row["turnover"]), "CNY", self.source, updated_at,
                )
                if day in result and result[day] != bar:
                    raise DataError("同一交易日存在互相冲突的日K")
                result[day] = bar
            return [result[day] for day in sorted(result)]
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺历史日K字段无效") from None

    def calendar_observation(self):
        data = self._request("交易日历", "_get", "/api/a-share/calendar/trading-days", {})
        fetched_at = self.clock()
        today = fetched_at.astimezone(MARKET_TZ).date()
        start = prior_year(today)
        try:
            observed_at = _timestamp(data["timestamp"])
            if observed_at > fetched_at or observed_at.date() < start or not data["item"]:
                raise DataError("交易日历缺少有效的来源就绪时间或开放日")
            dates = []
            for row in _rows(data["item"]):
                day = _timestamp(row["date_ms"]).date()
                if row["date"] != day.strftime("%Y%m%d"):
                    raise DataError("同花顺交易日历日期与时间戳不一致")
                dates.append(day)
            check_calendar_record(start, observed_at.date(), dates)
            return {"coverage_start": start, "coverage_end": observed_at.date(),
                    "trade_dates": dates, "fetched_at": fetched_at, "source_updated_at": observed_at}
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            raise DataError("同花顺交易日历字段无效") from None

    def get_trade_calendar(self, start: date, end: date) -> list[date]:
        validate_window(start, end)
        observation = self.calendar_observation()
        if not observation["coverage_start"] <= start <= end <= observation["coverage_end"]:
            raise DataError("SOURCE_LIMITED：同花顺交易日历仅覆盖近一年实际已发布窗口")
        return [day for day in observation["trade_dates"] if start <= day <= end]
