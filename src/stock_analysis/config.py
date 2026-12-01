"""Versioned local project settings. Credentials remain in the provider."""

from dataclasses import dataclass
from pathlib import Path
import tomllib

from .models import DataError

MODES = ("offline", "auto", "refresh")


@dataclass(frozen=True)
class Settings:
    version: int = 1
    database: str = "data/market.duckdb"
    mode: str = "auto"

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
        if values.keys() - {"version", "database", "mode"}:
            raise DataError("项目配置包含未知字段")
        settings = cls(**values)
        if type(settings.version) is not int or settings.version != 1:
            raise DataError("项目配置 version 必须为整数 1")
        if not isinstance(settings.database, str) or not settings.database.strip():
            raise DataError("项目配置 database 必须为非空字符串")
        if not isinstance(settings.mode, str) or settings.mode not in MODES:
            raise DataError("项目配置 mode 必须为 offline、auto 或 refresh")
        return settings
