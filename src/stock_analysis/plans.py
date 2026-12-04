"""Verify later price touches for previously stored plan thresholds."""

from datetime import date

from .models import DataError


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
