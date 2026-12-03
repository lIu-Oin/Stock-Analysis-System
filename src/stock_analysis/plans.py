"""Freeze explicit plan thresholds and verify later price touches."""

from datetime import date

from .models import DataError, number
from .evaluation import RULES
from .quality import TRADE_PLAN_GRADES, effective_report_grade


def freeze_plan(storage, research, plan):
    source = storage.read_evidence("stock_research", research["symbol"], research["source"],
                                   research["data_date"], research["data_version"])
    if source is None or effective_report_grade(
        source["quality_status"], source["payload"].get("data_quality", {}).get("grade_scheme"),
    ) not in TRADE_PLAN_GRADES:
        raise DataError("冻结预案需要已保存且核心数据完整的 SSS 或 A 级研判输入（旧制 A 或 B 级）")
    rules = plan.get("evaluation_rules")
    if rules is not None and (not isinstance(rules, dict) or any(RULES.get(key) != value
                                                                 for key, value in rules.items())):
        raise DataError("事前客观评价规则无效")
    predictions = plan.get("evaluation_predictions")
    labels = {"trend": ("up", "down", "flat"), "scenario": ("strong", "neutral", "weak")}
    if predictions is not None and (not isinstance(predictions, dict) or
            any(key not in (rules or {}) or
                (type(value) is not bool if key == "risk" else value not in labels.get(key, ()))
                for key, value in predictions.items())):
        raise DataError("事前预测须有对应的客观规则及可比较值")
    for field in ("trend", "strong", "neutral", "weak", "invalidation", "risk_reward"):
        if not isinstance(plan.get(field), str) or not plan[field].strip():
            raise DataError(f"预案缺少必填字段 {field}")
    for label in ("support", "resistance"):
        level = plan.get(label)
        if not isinstance(level, dict) or not isinstance(level.get("basis"), str) or not level["basis"].strip():
            raise DataError(f"预案须记录 {label} 的价格和计算依据")
        if number(level.get("price")) <= 0:
            raise DataError("预案价位须为正数")
    close = source["payload"]["target_daily"]["close"]
    if not plan["support"]["price"] < close < plan["resistance"]["price"]:
        raise DataError("支撑、目标日收盘价和压力须按价格升序排列")
    payload = {"input_version": source["data_version"],
               "policy_version": source["payload"]["data_quality"]["policy_version"],
               "calculation_version": source["payload"]["indicators"]["calculation_version"],
               "adjustment": "none", "plan": plan}
    return storage.freeze_evidence("stock_plan", source["symbol"], source["source"],
                                   source["data_date"], source["quality_status"], payload)


def verify_plan_touches(service, frozen, start, end):
    record = service.storage.read_evidence("stock_plan", frozen["symbol"], frozen["source"],
                                           frozen["data_date"], frozen["data_version"])
    if record is None or record["source"] != service.source:
        raise DataError("未找到同一行情来源的冻结预案")
    if type(start) is not date or start <= record["data_date"]:
        raise DataError("验证须使用预案日期之后的行情")
    comparable = service.plan_price_comparability(record["symbol"], record["data_date"], end)
    if comparable["status"] != "COMPARABLE":
        raise DataError(comparable["reason"])
    bars = service.verified_daily(record["symbol"], start, end)
    plan = record["payload"]["plan"]
    matches = {label: [bar["trade_date"] for bar in bars
                       if bar["low"] <= plan[label]["price"] <= bar["high"]]
               for label in ("support", "resistance")}
    payload = {"plan_version": record["data_version"], "start": start, "end": end,
               "matches": matches, "bars": bars, "price_comparability": comparable}
    return service.storage.freeze_evidence("stock_plan_verification", record["symbol"],
                                           record["source"], end, "COMPLETE", payload)
