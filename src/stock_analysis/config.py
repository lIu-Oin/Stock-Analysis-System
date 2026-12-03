"""Versioned local project settings. Credentials remain in the provider."""

from dataclasses import dataclass
from pathlib import Path
from datetime import time
import tomllib

from .models import DataError, stock_code
from .endpoint_registry import REGISTRY, RESEARCH_ENDPOINTS
from .queries import _index_code
from .price_levels import PARAMETERS, LevelParameters

MODES = ("offline", "auto", "refresh")
PRICE_LEVEL_RANGES = {
    "lookback": (int, 20, 250),
    "pivot_radius": (int, 1, 20),
    "cluster_atr": (float, 0.05, 2.0),
    "breakout_atr": (float, 0.0, 3.0),
    "recent_days": (int, 1, 120),
    "platform_days": (int, 3, 60),
    "platform_atr": (float, 0.25, 8.0),
    "volume_multiple": (float, 1.0, 5.0),
    "retest_days": (int, 1, 30),
    "reversal_atr": (float, 0.1, 5.0),
    "far_distance_atr": (float, 0.5, 10.0),
}


def _price_levels(raw):
    if not isinstance(raw, dict) or raw.keys() - PRICE_LEVEL_RANGES.keys():
        raise DataError("支撑压力配置 price_levels 含未知字段或不是配置表")
    for name, value in raw.items():
        kind, low, high = PRICE_LEVEL_RANGES[name]
        types = (int,) if kind is int else (int, float)
        if type(value) not in types or not low <= value <= high:
            raise DataError(f"price_levels.{name} 须为 {low} 至 {high} 的{'整数' if kind is int else '数字'}")
    result = LevelParameters(**{name: PRICE_LEVEL_RANGES[name][0](value) for name, value in raw.items()})
    if result.platform_days >= result.lookback or 2 * result.pivot_radius >= result.lookback:
        raise DataError("price_levels.lookback 须大于 platform_days 和 pivot_radius 的两倍")
    return result


@dataclass(frozen=True)
class WatchedSecurity:
    symbol: str
    sector: str | None = None
    benchmark: str | None = None
    concept: str | None = None


def _watchlist(raw):
    items = {}
    if not isinstance(raw, list) or len(raw) > 30:
        raise DataError("关注列表须为不超过 30 项的数组")
    for item in raw:
        if isinstance(item, str):
            item = {"symbol": item}
        if (not isinstance(item, dict) or set(item) - {"symbol", "sector", "benchmark", "concept"}
                or not isinstance(item.get("symbol"), str)):
            raise DataError("关注项须为证券代码或带 symbol 的配置项")
        symbol = stock_code(item["symbol"])
        sector, benchmark, concept = (item.get(key) for key in ("sector", "benchmark", "concept"))
        if bool(sector) != bool(benchmark) or any(
            value is not None and not isinstance(value, str) for value in (sector, benchmark, concept)
        ):
            raise DataError("关注项的板块和基准须一并指定")
        value = WatchedSecurity(symbol, _index_code(sector) if sector else None,
                               _index_code(benchmark) if benchmark else None,
                               _index_code(concept) if concept else None)
        if symbol in items and items[symbol] != value:
            raise DataError("同一证券的板块、概念或基准配置冲突")
        items[symbol] = value
    return tuple(items.values())


@dataclass(frozen=True)
class Settings:
    version: int = 1
    database: str = "data/market.duckdb"
    mode: str = "auto"
    watchlist: tuple[WatchedSecurity, ...] = ()
    schedule_enabled: bool = False
    schedule_after: time = time(16)
    evaluation_windows: tuple[int, ...] = (1, 5, 10, 20)
    log_level: str = "INFO"
    log_file: str | None = None
    collection_endpoints: tuple[str, ...] = RESEARCH_ENDPOINTS
    persist_endpoints: tuple[str, ...] = ()
    history_years: int = 5
    request_budget: int = 100
    batch_budget: int = 60
    reuse_news: bool = True
    private_archive_root: str = "data/private_reports/个股"
    price_levels: LevelParameters = PARAMETERS

    @classmethod
    def load(cls, path=None):
        if path is None:
            path = Path("config.toml")
            if not path.exists():
                path = Path("stock-analysis.toml")
                if not path.exists():
                    return cls()
        else:
            path = Path(path)
        try:
            with path.open("rb") as stream:
                values = tomllib.load(stream)
        except (OSError, ValueError):
            raise DataError(f"无法读取项目配置：{path}") from None
        if values.keys() - {"version", "database", "mode", "watchlist", "schedule", "evaluation_windows",
                            "log_level", "log_file", "collection", "archive", "price_levels"}:
            raise DataError("项目配置包含未知字段")
        collection = values.pop("collection", {})
        archive = values.pop("archive", {})
        values["price_levels"] = _price_levels(values.get("price_levels", {}))
        if not isinstance(collection, dict) or collection.keys() - {
            "endpoints", "persist_endpoints", "history_years", "request_budget", "batch_budget", "reuse_news"
        }:
            raise DataError("数据采集配置含未知字段")
        if not isinstance(archive, dict) or archive.keys() - {"private_root"}:
            raise DataError("归档配置含未知字段")
        for name, allowed in (("endpoints", RESEARCH_ENDPOINTS), ("persist_endpoints", REGISTRY)):
            if name in collection:
                items = collection.pop(name)
                if not isinstance(items, list) or any(not isinstance(item, str) or item not in allowed for item in items):
                    raise DataError(f"采集配置 {name} 含不支持的端点")
                values["collection_endpoints" if name == "endpoints" else name] = tuple(dict.fromkeys(items))
        for name, maximum in (("history_years", 5), ("request_budget", 500), ("batch_budget", 500)):
            if name in collection and (type(collection[name]) is not int or not 1 <= collection[name] <= maximum):
                raise DataError(f"采集配置 {name} 须为 1 至 {maximum} 的整数")
        if type(collection.get("reuse_news", True)) is not bool:
            raise DataError("采集配置 reuse_news 须为布尔值")
        values.update(collection)
        if "private_root" in archive:
            root = archive["private_root"]
            if (not isinstance(root, str) or Path(root).is_absolute() or Path(root).drive
                    or Path(root).parts[:1] != ("data",) or ".." in Path(root).parts):
                raise DataError("仓库内的私有归档路径须位于 data 下")
            values["private_archive_root"] = root
        schedule = values.pop("schedule", {})
        if (not isinstance(schedule, dict) or set(schedule) - {"enabled", "after"}
                or type(schedule.get("enabled", False)) is not bool):
            raise DataError("调度设置须包含布尔 enabled 和北京时间 after")
        try:
            after = time.fromisoformat(schedule.get("after", "16:00"))
        except (TypeError, ValueError):
            raise DataError("调度 after 须为北京时间 HH:MM") from None
        if after.tzinfo or after < time(15):
            raise DataError("调度 after 须为北京时间 15:00 或以后")
        values["schedule_enabled"] = schedule.get("enabled", False)
        values["schedule_after"] = after
        values["watchlist"] = _watchlist(values.get("watchlist", []))
        windows = values.get("evaluation_windows", [1, 5, 10, 20])
        if (not isinstance(windows, list) or not windows
                or any(type(window) is not int or not 1 <= window <= 250 for window in windows)):
            raise DataError("评价窗口须为 1 至 250 的有效交易日数量")
        values["evaluation_windows"] = tuple(sorted(set(windows)))
        if values.get("log_level", "INFO") not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise DataError("日志级别无效")
        if values.get("log_file") is not None and not isinstance(values["log_file"], str):
            raise DataError("日志路径须为字符串")
        settings = cls(**values)
        if type(settings.version) is not int or settings.version != 1:
            raise DataError("项目配置 version 必须为整数 1")
        if not isinstance(settings.database, str) or not settings.database.strip():
            raise DataError("项目配置 database 必须为非空字符串")
        if not isinstance(settings.mode, str) or settings.mode not in MODES:
            raise DataError("项目配置 mode 必须为 offline、auto 或 refresh")
        return settings
