"""Allowlist for external website evidence used by stock reports."""

import re
from urllib.parse import urlsplit

# Separate entries belonging to one publisher share the same identity.
MARKET_SOURCES = {
    "eastmoney": ("东方财富", ("eastmoney.com", "www.eastmoney.com", "data.eastmoney.com")),
    "10jqka": ("同花顺", ("10jqka.com.cn", "www.10jqka.com.cn", "data.10jqka.com.cn",
                      "iwencai.com", "www.iwencai.com")),
    "sina": ("新浪财经", ("finance.sina.com.cn",)),
    "xueqiu": ("雪球", ("xueqiu.com",)),
    "tencent": ("腾讯自选股", ("gu.qq.com",)),
    "stockstar": ("证券之星", ("stockstar.com", "www.stockstar.com", "quote.stockstar.com")),
    "jrj": ("金融界", ("stock.jrj.com.cn",)),
    "csindex": ("中证指数", ("csindex.com.cn", "www.csindex.com.cn")),
    "dpyi": ("点易财经", ("dpyi.com", "www.dpyi.com")),
    "yyqyx": ("大波浪数据", ("yyqyx.com", "www.yyqyx.com")),
}
OFFICIAL_SOURCES = {
    "cninfo": ("巨潮资讯", ("cninfo.com.cn", "www.cninfo.com.cn")),
    "sse": ("上海证券交易所", ("sse.com.cn", "www.sse.com.cn")),
    "szse": ("深圳证券交易所", ("szse.cn", "www.szse.cn")),
}
# These exact upload locations serve official disclosures for listed sites.
DISCLOSURE_FILES = {
    "static.cninfo.com.cn": ("cninfo", ("/finalpage/",)),
    "disc.static.szse.cn": ("szse", ("/disc/", "/download/disc/")),
}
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
