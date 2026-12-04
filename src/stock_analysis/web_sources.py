"""Allowlist for external website evidence used by stock reports."""

import re
from urllib.parse import urlsplit

from .rules import REPORT_RULES

_SOURCE_RULES = REPORT_RULES["sources"]
SOURCE_ENTRIES = tuple(_SOURCE_RULES["entries"])
MARKET_SOURCES = {key: (item["name"], tuple(item["hosts"]))
                  for key, item in _SOURCE_RULES["market"].items()}
OFFICIAL_SOURCES = {key: (item["name"], tuple(item["hosts"]))
                    for key, item in _SOURCE_RULES["official"].items()}
DISCLOSURE_FILES = {host: (item["publisher"], tuple(item["paths"]))
                    for host, item in _SOURCE_RULES["disclosure"].items()}
_HOSTS = {host: publisher for sources in (OFFICIAL_SOURCES, MARKET_SOURCES)
          for publisher, (_, hosts) in sources.items() for host in hosts}
WEB_URL = re.compile(r"https?://[^\s\[\]()<>{}|\"'，。；、]+", re.I)


def website_publisher(link):
    """Match an HTTPS hostname, or a listed publisher's disclosure file route."""
    if not isinstance(link, str):
        return None
    try:
        url = urlsplit(link)
        if url.scheme != "https" or url.username is not None or url.password is not None or url.port not in (None, 443):
            return None
    except ValueError:
        return None
    if url.hostname in _HOSTS:
        return _HOSTS[url.hostname]
    disclosure = DISCLOSURE_FILES.get(url.hostname)
    if disclosure and url.path.startswith(disclosure[1]):
        return disclosure[0]
    return None


def unlisted_urls(text):
    return sorted({link for link in WEB_URL.findall(text) if not website_publisher(link)})
