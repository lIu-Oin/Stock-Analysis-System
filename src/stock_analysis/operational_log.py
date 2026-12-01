"""Optional rotating logs containing only bounded operation metadata."""

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER = logging.getLogger("stock_analysis.events")
LOGGER.propagate = False


def configure(level, path):
    for handler in list(LOGGER.handlers):
        LOGGER.removeHandler(handler)
        handler.close()
    LOGGER.setLevel(level)
    if not path:
        LOGGER.addHandler(logging.NullHandler())
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(target, maxBytes=1_048_576, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(handler)


def request_event(run_id, endpoint, symbol, status, diagnostics):
    LOGGER.info("run_id=%s endpoint=%s symbol=%s status=%s code=%s attempts=%s elapsed_ms=%s",
                run_id, endpoint, symbol, status, diagnostics.get("category"), diagnostics.get("attempts"),
                diagnostics.get("elapsed_ms"))
