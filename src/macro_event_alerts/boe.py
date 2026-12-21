"""Official Bank of England Bank Rate decisions discovered via the BoE news RSS feed."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
import re
from xml.etree import ElementTree

from .official_us import Page, envelope, number, request_text, scheduled_envelopes
from .providers import FetchBatch

RSS_URL = "https://www.bankofengland.co.uk/rss/news"
REQUEST_COST = 2
SCHEDULE_URL = "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates"
DEFINITIONS = {
    "GB.BOE.BANK_RATE": ("Bank of England Bank Rate", "meeting", "not_adjusted", "percent", "reported"),
}
_LINK_RE = re.compile(r"https://www\.bankofengland\.co\.uk/monetary-policy-summary-and-minutes/\d{4}/[a-z]+-\d{4}")
_RATE_TITLE_RE = re.compile(r"Bank Rate (?:maintained|held|reduced|cut|lowered|increased|raised) (?:at|to) (\d+(?:\.\d+)?)%")
_CURRENT_RATE_RE = re.compile(r"Current Bank Rate (\d+(?:\.\d+)?)%")


def _parse_pubdate(value: str) -> datetime:
    text = value.strip()
    if text.endswith(" Z"):
        text = text[:-2] + " +0000"
    at = parsedate_to_datetime(text)
    if at.tzinfo is None:
        raise ValueError("naive_boe_pubdate")
    return at.astimezone(timezone.utc)


def summary_item(document: str) -> tuple[str, datetime, str, str]:
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("invalid_boe_rss")
    root = ElementTree.fromstring(document)
    candidates: list[tuple[datetime, str, str, str]] = []
    seen_urls: set[str] = set()
    for item in root.findall("./channel/item"):
        link = (item.findtext("link") or "").strip()
        title = (item.findtext("title") or "").strip()
        if not _LINK_RE.fullmatch(link):
            continue
        match = _RATE_TITLE_RE.search(title)
        if not match:
            continue
        pub = (item.findtext("pubDate") or "").strip()
        if not pub:
            raise ValueError("missing_boe_pubdate")
        scheduled_at = _parse_pubdate(pub)
        if link in seen_urls:
            raise ValueError("duplicate_boe_decision")
        seen_urls.add(link)
        candidates.append((scheduled_at, link, scheduled_at.date().isoformat(), match[1]))
    if not candidates:
        raise ValueError("missing_boe_decision")
    scheduled_at, link, period, title_rate = max(candidates, key=lambda row: (row[0], row[1]))
    return link, scheduled_at, period, title_rate


def parse(provider_id: str, document: str, url: str, scheduled_at: datetime, period: str,
          expected_rate: str, now: datetime) -> list[dict]:
    if scheduled_at > now:
        raise ValueError("future_boe_decision")
    expected = Decimal(expected_rate)
    if not (0 <= expected <= 100):
        raise ValueError("invalid_boe_rate")
    page = Page(document)
    found_rates: list[str] = []
    for heading in page.headings:
        match = _RATE_TITLE_RE.search(heading) or _CURRENT_RATE_RE.search(heading)
        if match:
            found_rates.append(match[1])
    if not found_rates:
        raise ValueError("missing_boe_heading_rate")
    if any(Decimal(rate) != expected for rate in found_rates):
        raise ValueError("mismatched_boe_rate")
    raw = {
        "source_url": url,
        "discovery_url": RSS_URL,
        "meeting_date": period,
        "expected_rate_percent": expected_rate,
        "heading_rates": found_rates,
    }
    return [
        envelope(provider_id, raw, now=now, series_id="GB.BOE.BANK_RATE",
                 label="Bank of England Bank Rate", period=period, frequency="meeting",
                 actual=number(expected_rate), scheduled=scheduled_at, adjustment="not_adjusted",
                 country="GB", currency="GBP"),
    ]


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        url, scheduled_at, period, expected_rate = summary_item(request_text(RSS_URL))
        document = request_text(url)
    except (RuntimeError, ValueError, ElementTree.ParseError):
        raise RuntimeError("boe_fetch_failed") from None
    try:
        envelopes = parse(provider_id, document, url, scheduled_at, period, expected_rate, now)
        envelopes += scheduled_envelopes(provider_id, settings, now=now, definitions=DEFINITIONS,
                                         source_url=SCHEDULE_URL, existing=envelopes,
                                         country="GB", currency="GBP")
        return FetchBatch(envelopes)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise RuntimeError("boe_data_invalid") from None


def request_count(settings: dict) -> int:
    return REQUEST_COST
