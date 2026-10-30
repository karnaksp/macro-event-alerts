"""DOL's public national weekly claims XML form, without the blocked PDF.

One bounded POST per fetch. Week-ending dates are reference periods; the XML
does not identify publication instants, so neither release timestamp is guessed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlencode
from xml.etree import ElementTree

from .official_us import envelope, number, request_text
from .providers import FetchBatch

REPORT_URL = "https://oui.doleta.gov/unemploy/wkclaims/report.asp"
FORM_URL = "https://oui.doleta.gov/unemploy/claims.asp"
REQUEST_COST = 1


def parse(provider_id: str, document: str, now: datetime) -> list[dict]:
    if "<!DOCTYPE" in document.upper() or "<!ENTITY" in document.upper():
        raise ValueError("invalid_dol_xml")
    root = ElementTree.fromstring(document)
    if root.tag != "r539cyNational":
        raise ValueError("wrong_dol_report")
    run_date = datetime.strptime(root.attrib["rundate"], "%m/%d/%Y").date()
    if run_date > now.date():
        raise ValueError("future_dol_report")
    rows = {}
    for row in root.findall("week"):
        dates = row.findall("weekEnded")
        values = row.findall("./InitialClaims/SA")
        if len(dates) != 1 or len(values) != 1:
            raise ValueError("invalid_dol_row")
        period = datetime.strptime(dates[0].text or "", "%m/%d/%Y").date()
        text = (values[0].text or "").strip()
        if not text:  # The form includes future seasonal factors without claims.
            continue
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)", text):
            raise ValueError("invalid_dol_claims")
        if period > min(now.date(), run_date) or period in rows or period.weekday() != 5:
            raise ValueError("duplicate_or_future_dol_week")
        rows[period] = {"week_ended": dates[0].text, "initial_claims_sa": text}
    if not rows:
        raise ValueError("missing_dol_claims")
    latest = max(rows)
    previous_period = latest - timedelta(days=7)
    previous = rows.get(previous_period)
    raw = {"source_url": REPORT_URL, "form_source_url": FORM_URL, "report": root.tag,
           "rundate": root.attrib["rundate"], "row": rows[latest], "previous_row": previous}
    return [envelope(provider_id, raw, now=now, series_id="US.JOBLESS.INITIAL.CLAIMS",
        label="Initial unemployment insurance claims (seasonally adjusted)", period=latest.isoformat(),
        frequency="weekly", unit="persons", actual=number(rows[latest]["initial_claims_sa"].replace(",", "")),
        previous=number(previous["initial_claims_sa"].replace(",", "")) if previous else None,
        previous_period=previous_period.isoformat() if previous else None)]


def fetch(provider_id: str, settings: dict, *, now: datetime, checkpoint=None) -> FetchBatch:
    if now.tzinfo is None:
        raise ValueError("provider clock requires timezone")
    now = now.astimezone(timezone.utc)
    # Include the prior year so January has a genuine preceding week in one request.
    params = {"level": "us", "strtdate": str(now.year - 1), "enddate": str(now.year),
              "filetype": "xml", "submit": "Submit"}
    try:
        document = request_text(REPORT_URL, data=urlencode(params).encode("ascii"))
    except RuntimeError:
        raise RuntimeError("dol_fetch_failed") from None
    try:
        return FetchBatch(parse(provider_id, document, now))
    except (KeyError, TypeError, ValueError, ElementTree.ParseError):
        raise RuntimeError("dol_data_invalid") from None


def request_count(settings: dict) -> int:
    return REQUEST_COST
