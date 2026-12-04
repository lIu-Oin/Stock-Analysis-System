"""Read the versioned rules shared by packet preparation and report validation."""

import tomllib
from importlib.resources import files

from .evidence import encode_evidence

with files("stock_analysis").joinpath("report_rules.toml").open("rb") as stream:
    REPORT_RULES = tomllib.load(stream)

if type(REPORT_RULES.get("version")) is not int or REPORT_RULES["version"] != 1:
    raise ValueError("Unsupported report rules version")

RULES_FINGERPRINT = encode_evidence(REPORT_RULES)[0]
