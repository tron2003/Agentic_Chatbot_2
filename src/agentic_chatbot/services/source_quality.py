"""
How much to trust a web source, from its address alone (no model call, no network).

Deep research keeps at most ``research.max_report_sources`` sources for the writer, so the order matters:
filings, official sites and wire services first, user-posted pages (LinkedIn posts, Medium, forums, trading
apps' "insights" pages) last. A real report on Nvidia's November 2026 fall cited a LinkedIn post and a crypto
exchange's news page while Reuters and Nvidia's own 8-K were in the results; this ranking is the fix.

Tiers (lower is better):

* 0 primary: regulators and governments (``sec.gov``, ``*.gov``, ``*.gov.in``...), central banks, exchanges,
  a company's own investor-relations or newsroom subdomain (``investor.``, ``ir.``, ``newsroom.``, ``news.``).
* 1 established news and reference: wire services, major papers and financial press, encyclopaedias.
* 2 everything else.
* 3 user-generated or aggregator pages: social posts, blogs on shared platforms, forums, trading apps.
"""

from __future__ import annotations

from urllib.parse import urlsplit

PRIMARY_DOMAINS = {
    "sec.gov", "federalreserve.gov", "treasury.gov", "bls.gov", "bea.gov", "census.gov", "europa.eu",
    "ecb.europa.eu", "bankofengland.co.uk", "rbi.org.in", "sebi.gov.in", "nseindia.com", "bseindia.com",
    "nasdaq.com", "nyse.com", "imf.org", "worldbank.org", "oecd.org", "who.int", "un.org",
}
PRIMARY_SUFFIXES = (".gov", ".gov.in", ".gov.uk", ".gov.au", ".gc.ca", ".gouv.fr", ".europa.eu", ".mil", ".int")
# Not "news.": news.google.com and news.ycombinator.com are an aggregator and a forum.
PRIMARY_SUBDOMAINS = ("investor.", "investors.", "ir.", "newsroom.", "press.")

NEWS_DOMAINS = {
    "reuters.com", "apnews.com", "bloomberg.com", "wsj.com", "ft.com", "nytimes.com", "washingtonpost.com",
    "cnbc.com", "marketwatch.com", "barrons.com", "economist.com", "bbc.com", "bbc.co.uk", "theguardian.com",
    "axios.com", "theverge.com", "arstechnica.com", "techcrunch.com", "wired.com", "fortune.com", "forbes.com",
    "businessinsider.com", "finance.yahoo.com", "investopedia.com", "fool.com", "247wallst.com", "trefis.com",
    "morningstar.com", "seekingalpha.com", "zacks.com", "kiplinger.com", "npr.org", "pbs.org", "time.com",
    "nature.com", "science.org", "thehindu.com", "livemint.com", "economictimes.indiatimes.com",
    "business-standard.com", "moneycontrol.com", "ndtv.com", "hindustantimes.com", "indianexpress.com",
    "wikipedia.org", "britannica.com", "nikkei.com", "asia.nikkei.com", "scmp.com", "aljazeera.com",
}

LOW_DOMAINS = {
    "linkedin.com", "medium.com", "substack.com", "quora.com", "reddit.com", "facebook.com", "x.com",
    "twitter.com", "instagram.com", "tiktok.com", "youtube.com", "pinterest.com", "threads.net",
    "blogspot.com", "wordpress.com", "tumblr.com", "stocktwits.com", "gate.com", "gate.io", "binance.com",
    "mitrade.com", "investing.com", "tradingview.com", "coinmarketcap.com", "scribd.com", "slideshare.net",
}
# Paths that make a page user-posted even on a reputable host: Forbes contributor posts, comment sections.
LOW_PATHS = ("/sites/", "/community/", "/forum", "/user/")

TIER_NAMES = {0: "primary", 1: "news", 2: "other", 3: "user-posted"}


def _host(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.lower().removeprefix("www.").removeprefix("m.").removeprefix("amp.")


def _matches(host: str, domains: set[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def source_tier(url: str) -> int:
    """0 primary, 1 established news or reference, 2 other, 3 user-posted. Unknown or bad URLs are 2."""
    host = _host(url)
    if not host:
        return 2
    path = urlsplit(url).path.lower()
    if _matches(host, LOW_DOMAINS):
        return 3
    if host in PRIMARY_DOMAINS or _matches(host, PRIMARY_DOMAINS) or host.endswith(PRIMARY_SUFFIXES):
        return 0
    if _matches(host, NEWS_DOMAINS):
        return 3 if any(p in path for p in LOW_PATHS) else 1
    if host.startswith(PRIMARY_SUBDOMAINS) and host.count(".") >= 2:
        return 0
    return 2


def rank_results(results: list[dict]) -> list[dict]:
    """Results sorted best tier first; the search engine's order is kept within a tier."""
    return sorted(results, key=lambda r: source_tier(r.get("url") or ""))
