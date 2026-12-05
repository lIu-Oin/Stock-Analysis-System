"""Read the versioned rules shared by packet preparation and report validation."""

import tomllib
from importlib.resources import files

from .evidence import encode_evidence

with files("stock_analysis").joinpath("report_rules.toml").open("rb") as stream:
    REPORT_RULES = tomllib.load(stream)

if type(REPORT_RULES.get("version")) is not int or REPORT_RULES["version"] != 1:
    raise ValueError("Unsupported report rules version")


def validate_quality_rules(config):
    def names(items):
        return (isinstance(items, list) and all(isinstance(item, str) and item for item in items)
                and len(set(items)) == len(items))

    formal, plans, modules, rating = (config.get(key) for key in
                                    ("formal_grades", "trade_plan_grades", "required_modules", "rating"))
    if (not all(names(items) for items in (formal, plans, modules)) or not modules
            or not set(plans) <= set(formal) <= {"SSS", "A", "B"}
            or not all(isinstance(config.get(key), str) and config[key] for key in
                       ("complete_status", "policy_version"))
            or not isinstance(rating, list) or len(rating) != 4):
        raise ValueError("报告规则的 quality 评级配置无效")
    grades = []
    for index, row in enumerate(rating):
        if (not isinstance(row, dict) or row.get("grade") not in ("SSS", "A", "B", "D")
                or not names(row.get("missing_any")) or not set(row["missing_any"]) <= set(modules) | {"*"}
                or bool(row["missing_any"]) != (index < len(rating) - 1)
                or type(row.get("blocking", False)) is not bool or row.get("blocking", False) != (row["grade"] == "D")):
            raise ValueError("报告规则的 quality.rating 条件无效")
        grades.append(row["grade"])
    if len(set(grades)) != len(grades):
        raise ValueError("报告规则的 quality.rating 等级重复")


validate_quality_rules(REPORT_RULES["quality"])


def validate_field_rules(config):
    market = config["market"]
    labels = config["market_labels"]
    core = config["core_market"]
    units = {"open": "CNY", "high": "CNY", "low": "CNY", "close": "CNY", "volume": "股", "turnover": "CNY"}
    if len(labels) != len(market) or set(labels.values()) != set(market):
        raise ValueError("报告规则的盘后字段引用无效或重复")
    if len(core) != len(units) or not all(isinstance(item, list) and len(item) == 2 and
                                           units.get(item[0]) == item[1] for item in core.values()):
        raise ValueError("报告规则的核心行情字段或单位无效")
    if {item[0] for item in core.values()} != set(units):
        raise ValueError("报告规则的核心行情字段重复")


validate_field_rules(REPORT_RULES["fields"])
RULES_FINGERPRINT = encode_evidence(REPORT_RULES)[0]
