"""Versioned local project settings. Credentials remain in the provider."""

from dataclasses import dataclass
from pathlib import Path
from datetime import time
import tomllib

from .models import DataError, stock_code
from .queries import _index_code

MODES = ("offline", "auto", "refresh")


@dataclass(frozen=True)
class WatchedSecurity:
    symbol: str
    sector: str | None = None
    benchmark: str | None = None


def _watchlist(raw):
    items = {}
    if not isinstance(raw, list) or len(raw) > 30:
        raise DataError("关注列表须为不超过 30 项的数组")
    for item in raw:
        if isinstance(item, str):
            item = {"symbol": item}
        if (not isinstance(item, dict) or set(item) - {"symbol", "sector", "benchmark"}
                or not isinstance(item.get("symbol"), str)):
            raise DataError("关注项须为证券代码或带 symbol 的配置项")
        symbol = stock_code(item["symbol"])
        sector, benchmark = item.get("sector"), item.get("benchmark")
        if bool(sector) != bool(benchmark) or any(
            value is not None and not isinstance(value, str) for value in (sector, benchmark)
        ):
            raise DataError("关注项的板块和基准须一并指定")
        value = WatchedSecurity(symbol, _index_code(sector) if sector else None,
                               _index_code(benchmark) if benchmark else None)
        if symbol in items and items[symbol] != value:
            raise DataError("同一证券的板块或基准配置冲突")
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

    @classmethod
    def load(cls, path=None):
        explicit = path is not None
        path = Path(path or "stock-analysis.toml")
        if not explicit and not path.exists():
            return cls()
        try:
            with path.open("rb") as stream:
                values = tomllib.load(stream)
        except (OSError, ValueError):
            raise DataError(f"无法读取项目配置：{path}") from None
        if values.keys() - {"version", "database", "mode", "watchlist", "schedule", "evaluation_windows",
                            "log_level", "log_file"}:
            raise DataError("项目配置包含未知字段")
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
