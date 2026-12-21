"""Unit tests for ECB, BoE, expanded BLS series, MQL5 US/GB/JP, and render formatting."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from macro_event_alerts import bls, boe, ecb, providers
from macro_event_alerts.app import _ingest, _new_official_period
from macro_event_alerts.catalog import MQL5_REGIONS
from macro_event_alerts.domain import sha256, utc
from macro_event_alerts.release_watch import equivalent_transformation, same_release
from macro_event_alerts.render import source_link, value_text
from macro_event_alerts.storage import Store
from macro_event_alerts.validation import get_contracts

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)

ECB_URL = "https://www.ecb.europa.eu/press/pr/date/2026/html/ecb.mp261217~97b834c192.en.html"
ECB_RSS = f"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
<item><title>Monetary policy decisions</title>
<link>https://www.ecb.europa.eu//press/pr/date/2026/html/ecb.mp261217~97b834c192.en.html</link>
<pubDate>Thu, 17 Dec 2026 14:15:00 +0100</pubDate></item>
<item><title>Other release</title><link>https://example.com/bad</link></item></rdf:RDF>"""
ECB_HTML = """<h1>Monetary policy decisions</h1>
<p>The Governing Council decided to raise the three key ECB interest rates by 25 basis points.
Accordingly, the interest rates on the deposit facility, the main refinancing operations and the marginal lending facility
will be increased to 2.75%, 2.90% and 3.15% respectively, with effect from 23 December 2026.</p>"""

BOE_URL = "https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/2026/december-2026"
BOE_RSS = f"""<rss><channel>
<item><title>Bank Rate maintained at 4% - December 2026 Monetary Policy Summary and Minutes</title>
<link>{BOE_URL}</link><pubDate>Thu, 17 Dec 2026 12:00:00 Z</pubDate></item>
<item><title>Other news</title><link>https://www.bankofengland.co.uk/news/2026/other</link><pubDate>Thu, 17 Dec 2026 10:00:00 Z</pubDate></item>
</channel></rss>"""
BOE_HTML = """<h1>Bank Rate maintained at 4% - December 2026 Monetary Policy Summary and Minutes</h1>
<h2>Current Bank Rate 4%</h2><p>The MPC voted to maintain Bank Rate at 4%.</p>"""


def test_ecb_rss_normalizes_double_slash_and_parses_hike_cut_hold(monkeypatch):
    url, scheduled_at, period = ecb.decision_item(ECB_RSS)
    assert url == ECB_URL
    assert period == "2026-12-17"
    assert scheduled_at == datetime(2026, 12, 17, 13, 15, tzinfo=timezone.utc)
    calls = []
    monkeypatch.setattr(ecb, "request_text", lambda u: calls.append(u) or (ECB_RSS if u == ecb.RSS_URL else ECB_HTML))
    batch = ecb.fetch("ecb", {"adapter": "ecb", "options": {}}, now=NOW)
    assert len(calls) == providers.request_count({"adapter": "ecb"}) == 2
    contracts = get_contracts()
    for env in batch.envelopes:
        contracts.validate(env["observation"], "observation.schema.json")
    deposit, mro = [env["observation"] for env in batch.envelopes]
    assert deposit["subject"]["country"] == "EA" and deposit["subject"]["currency"] == "EUR"
    assert deposit["values"]["actual"] == "2.75"
    assert mro["values"]["actual"] == "2.9"

    hold_html = ECB_HTML.replace("will be increased to 2.75%, 2.90% and 3.15%", "will remain unchanged at 2.50%, 2.65% and 2.90%")
    hold = ecb.parse("ecb", hold_html, ECB_URL, scheduled_at, period, NOW)
    assert hold[0]["observation"]["values"]["actual"] == "2.5"
    assert hold[1]["observation"]["values"]["actual"] == "2.65"

    bad_order = ECB_HTML.replace("2.75%, 2.90% and 3.15%", "3.50%, 2.90% and 3.15%")
    with pytest.raises(ValueError, match="invalid_ecb_rate_order"):
        ecb.parse("ecb", bad_order, ECB_URL, scheduled_at, period, NOW)


def test_boe_rss_and_html_corroboration_and_mismatch_rejection(monkeypatch):
    url, scheduled_at, period, rate = boe.summary_item(BOE_RSS)
    assert url == BOE_URL and period == "2026-12-17" and rate == "4"
    calls = []
    monkeypatch.setattr(boe, "request_text", lambda u: calls.append(u) or (BOE_RSS if u == boe.RSS_URL else BOE_HTML))
    batch = boe.fetch("boe", {"adapter": "boe", "options": {}}, now=NOW)
    assert len(calls) == providers.request_count({"adapter": "boe"}) == 2
    obs = batch.envelopes[0]["observation"]
    get_contracts().validate(obs, "observation.schema.json")
    assert obs["subject"]["country"] == "GB" and obs["subject"]["currency"] == "GBP"
    assert obs["values"]["actual"] == "4"

    with pytest.raises(ValueError, match="mismatched_boe_rate"):
        boe.parse("boe", BOE_HTML, BOE_URL, scheduled_at, period, "4.25", NOW)


def test_bls_new_series_jolts_scaling_ahe_correlation(monkeypatch):
    assert bls._metric_value("US.JOLTS.JOB_OPENINGS", {"2026-10": {"year": "2026", "period": "M10", "value": "7739"}}, "2026-10")[0] == "7739000"
    ahe_rows = {
        "2026-11": {"year": "2026", "period": "M11", "value": "38.10"},
        "2026-10": {"year": "2026", "period": "M10", "value": "38.02"},
        "2025-11": {"year": "2025", "period": "M11", "value": "36.99"},
    }
    assert bls._metric_value("US.AHE.MOM", ahe_rows, "2026-11")[0] == "0.2"
    assert bls._metric_value("US.AHE.YOY", ahe_rows, "2026-11")[0] == "3"
    assert equivalent_transformation({"series_id": "US.AHE.MOM", "transformation": "reported"},
                                     {"series_id": "US.AHE.MOM", "transformation": "index_to_mom"})
    assert equivalent_transformation({"series_id": "US.AHE.YOY", "transformation": "reported"},
                                     {"series_id": "US.AHE.YOY", "transformation": "index_to_yoy"})

    base_obs = {"subject": {"kind": "macro", "country": "US", "currency": "USD", "series_id": "US.AHE.MOM",
                            "frequency": "monthly", "unit": "percent", "scale": "units",
                            "transformation": "index_to_mom", "reference_period": "2026-11",
                            "adjustment": "seasonally_adjusted"},
                "values": {"scheduled_at": "2026-12-04T13:30:00Z"}}
    peer_obs = {"subject": {**base_obs["subject"], "transformation": "reported",
                            "reference_period": "unknown", "adjustment": "unknown"},
                "values": {"scheduled_at": "2026-12-04T13:30:00Z"}}
    assert same_release(base_obs, peer_obs)


def test_mql5_gb_jp_and_eia_crude_oil_scaling(monkeypatch):
    scheduled = NOW - timedelta(hours=1)
    rows = [
        {"Id": 810001, "Country": 826, "CurrencyCode": "GBP", "Url": "/en/economic-calendar/united-kingdom/cpi-yy",
         "EventName": "CPI y/y", "TimeMode": 0, "FullDate": scheduled.isoformat(),
         "ReleaseDate": int(scheduled.timestamp() * 1000), "ActualValue": "3.6%", "ForecastValue": "2.7%",
         "PreviousValue": "3.5%", "Processed": 1},
        {"Id": 810002, "Country": 392, "CurrencyCode": "JPY", "Url": "/en/economic-calendar/japan/boj-interest-rate-decision",
         "EventName": "BoJ Interest Rate Decision", "TimeMode": 0, "FullDate": scheduled.isoformat(),
         "ReleaseDate": int(scheduled.timestamp() * 1000), "ActualValue": "1.5%", "ForecastValue": "",
         "PreviousValue": "1.25%", "Processed": 1},
        {"Id": 810003, "Country": 840, "CurrencyCode": "USD", "Url": "/en/economic-calendar/united-states/eia-crude-oil-stocks-change",
         "EventName": "EIA Crude Oil Stocks Change", "TimeMode": 0, "FullDate": scheduled.isoformat(),
         "ReleaseDate": int(scheduled.timestamp() * 1000), "ActualValue": "1.109\u00a0M", "ForecastValue": "-0.116\u00a0M",
         "PreviousValue": "3.380\u00a0M", "Processed": 1},
        # Wrong country/currency must be rejected even with matching slug.
        {"Id": 810004, "Country": 826, "CurrencyCode": "USD", "Url": "/en/economic-calendar/united-kingdom/cpi-yy",
         "EventName": "CPI y/y", "TimeMode": 0, "FullDate": scheduled.isoformat(),
         "ReleaseDate": int(scheduled.timestamp() * 1000), "ActualValue": "3.6%", "ForecastValue": "",
         "PreviousValue": "", "Processed": 1},
    ]
    monkeypatch.setattr(providers, "_request_json", lambda url, **kwargs: (rows, {}, 200))
    batch = providers.fetch("mql5_web", {"adapter": "mql5_web", "experimental": True,
                                         "options": {"look_back_days": 1, "look_ahead_days": 1,
                                                     "countries": ["US", "GB", "JP"]}}, now=NOW)
    assert len(batch.envelopes) == 3
    contracts = get_contracts()
    by_series = {e["observation"]["subject"]["series_id"]: e["observation"] for e in batch.envelopes}
    for obs in by_series.values():
        contracts.validate(obs, "observation.schema.json")
    assert by_series["GB.CPI.HEADLINE.YOY"]["subject"]["currency"] == "GBP"
    assert by_series["JP.BOJ.POLICY_RATE"]["subject"]["currency"] == "JPY"
    eia = by_series["US.EIA.CRUDE_OIL.STOCKS_CHANGE"]
    assert eia["subject"]["unit"] == "other" and eia["subject"]["scale"] == "millions"
    assert eia["values"]["actual"] == "1.109" and eia["values"]["forecast"] == "-0.116"
    assert value_text("1.109", eia["subject"]) == "1,109 млн барр."
    assert ">ECB<" in source_link({"provider_id": "ecb", "source_url": ECB_URL})
    assert ">Bank of England<" in source_link({"provider_id": "boe", "source_url": BOE_URL})
    assert ">Polymarket<" in source_link({"provider_id": "polymarket_fed_hold", "source_url": "https://polymarket.com/"})


def test_new_official_period_handles_ecb_and_boe_meetings(tmp_path):
    config = yaml.safe_load((ROOT / "config.replay.yaml").read_text())
    config["providers"] = {
        "ecb": {"adapter": "ecb", "enabled": True, "experimental": False,
                "poll_interval_seconds": 300, "daily_request_budget": 100, "options": {}},
        "boe": {"adapter": "boe", "enabled": True, "experimental": False,
                "poll_interval_seconds": 300, "daily_request_budget": 100, "options": {}},
    }
    config["rules"] = []
    contracts = get_contracts()
    with Store(tmp_path / "state.db") as store:
        dec_at = datetime(2026, 12, 17, 13, 15, tzinfo=timezone.utc)
        first = ecb.parse("ecb", ECB_HTML, ECB_URL, dec_at, "2026-12-17", dec_at)
        with store.transaction():
            for env in first:
                _ingest(store, config, contracts, env, now=dec_at)
        next_at = datetime(2027, 2, 4, 13, 15, tzinfo=timezone.utc)
        nxt = ecb.parse("ecb", ECB_HTML, ECB_URL, next_at, "2027-02-04", next_at)[0]
        assert _new_official_period(store, nxt["observation"], config["providers"]["ecb"])
        assert not _new_official_period(store, first[0]["observation"], config["providers"]["ecb"])
