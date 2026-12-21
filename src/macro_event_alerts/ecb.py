"""Official ECB monetary policy decisions discovered via the ECB press RSS feed."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
import re
from xml.etree import ElementTree

from .official_us import Page, envelope, number, request_text, scheduled_envelopes
from .providers import FetchBatch

RSS_URL = "https://www.ecb.europa.eu/rss/press.html"
REQUEST_COST = 2
SCHEDULE_URL = "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html"
DEFINITIONS = {
    "EA.ECB.DEPOSIT.RATE": ("ECB deposit facility rate", "meeting", "not_adjusted", "percent", "reported"),
    "EA.ECB.MAIN_REFINANCING.RATE": ("ECB main refinancing operations rate", "meeting", "not_adjusted", "percent", "reported"),
}
_LINK_RE = re.compile(r"https://www\.ecb\.europa\.eu/press/pr/date/(\d{4})/html/ecb\.mp(\d{2})(\d{2})(\d{2})~[a-z0-9]+\.en\.html")
_RATE_RE = re.compile(
    r"interest rates on the deposit facility, the main refinancing operations and the marginal lending facility "
    r"will (?:be (?:increased|lowered|reduced) to|remain (?:unchanged )?at) "
    r"(\d+(?:\.\d+)?)%, (\d+(?:\.\d+)?)% and (\d+(?:\.\d+)?)%"
)


def _normalize_link(link: str) -> str:
    return re.sub(r"^(https://www\.ecb\.europa\.eu)/+", r"\1/", link.strip())


def _parse_pubdate(value: str) -> datetime:
    text = value.strip()
    if text.endswith(" Z"):
        text = text[:-2] + " +0000"
    at = parsedate_to_datetime(text)
    if at.tzinfo is None:
        raise ValueError("naive_ecb_pubdate")
    return at.astimezone(timezone.utc)


def decision_item(document: str) -> tuple[str, datetime, str]:
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("invalid_ecb_rss")
    root = ElementTree.fromstring(document)
    candidates: list[tuple[datetime, str, str]] = []
    seen_urls: set[str] = set()
    for item in root.iter():
        if not item.tag.endswith("item"):
            continue
        title = next((child.text or "" for child in item if child.tag.endswith("title")), "").strip()
        if title != "Monetary policy decisions":
            continue
        raw_link = next((child.text or "" for child in item if child.tag.endswith("link")), "")
        link = _normalize_link(raw_link)
        match = _LINK_RE.fullmatch(link)
        if not match:
            raise ValueError("invalid_ecb_decision_link")
        pub = next((child.text or "" for child in item if child.tag.endswith("pubDate") or child.tag.endswith("date")), "")
        if not pub:
            raise ValueError("missing_ecb_pubdate")
        scheduled_at = _parse_pubdate(pub)
        meeting_date = date(2000 + int(match[2]), int(match[3]), int(match[4]))
        if abs((meeting_date - scheduled_at.date()).days) > 1 or int(match[1]) != meeting_date.year:
            raise ValueError("mismatched_ecb_decision_date")
        if link in seen_urls:
            raise ValueError("duplicate_ecb_decision")
        seen_urls.add(link)
        candidates.append((scheduled_at, link, meeting_date.isoformat()))
    if not candidates:
        raise ValueError("missing_ecb_decision")
    scheduled_at, link, period = max(candidates, key=lambda row: (row[0], row[2]))
    return link, scheduled_at, period


def parse(provider_id: str, document: str, url: str, scheduled_at: datetime, period: str, now: datetime) -> list[dict]:
    if scheduled_at > now:
        raise ValueError("future_ecb_decision")
    page = Page(document)
    if "Monetary policy decisions" not in page.headings:
        raise ValueError("wrong_ecb_decision")
    matches = []
    for paragraph in page.paragraphs:
        match = _RATE_RE.search(paragraph)
        if match:
            matches.append((paragraph, match))
    if len(matches) != 1:
        raise ValueError("missing_or_ambiguous_ecb_rates")
    paragraph, match = matches[0]
    deposit, mro, mlf = Decimal(match[1]), Decimal(match[2]), Decimal(match[3])
    if not (0 <= deposit <= mro <= mlf <= 100):
        raise ValueError("invalid_ecb_rate_order")
    raw = {
        "source_url": url,
        "discovery_url": RSS_URL,
        "meeting_date": period,
        "paragraph": paragraph,
        "deposit_percent": match[1],
        "main_refinancing_percent": match[2],
        "marginal_lending_percent": match[3],
    }
    return [
        envelope(provider_id, raw, now=now, series_id="EA.ECB.DEPOSIT.RATE",
                 label="ECB deposit facility rate", period=period, frequency="meeting",
                 actual=number(match[1]), scheduled=scheduled_at, adjustment="not_adjusted",
                 country="EA", currency="EUR"),
        envelope(provider_id, raw, now=now, series_id="EA.ECB.MAIN_REFINANCING.RATE",
                 label="ECB main refinancing operations rate", period=period, frequency="meeting",
                 actual=number(match[2]), scheduled=scheduled_at, adjustment="not_adjusted",
                 country="EA", currency="EUR"),
    ]


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    try:
        url, scheduled_at, period = decision_item(request_text(RSS_URL))
        document = request_text(url)
    except (RuntimeError, ValueError, ElementTree.ParseError):
        raise RuntimeError("ecb_fetch_failed") from None
    try:
        envelopes = parse(provider_id, document, url, scheduled_at, period, now)
        envelopes += scheduled_envelopes(provider_id, settings, now=now, definitions=DEFINITIONS,
                                         source_url=SCHEDULE_URL, existing=envelopes,
                                         country="EA", currency="EUR")
        return FetchBatch(envelopes)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise RuntimeError("ecb_data_invalid") from None


def request_count(settings: dict) -> int:
    return REQUEST_COST
