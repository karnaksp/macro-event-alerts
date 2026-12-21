"""Official-source integration regressions using synthetic observations and SQLite.

These checks cross ingestion, notification correlation, polling and request
budgets. They never call a source or Telegram, including on assertion failure.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import socket
from uuid import uuid4

import pytest
import yaml

import macro_event_alerts
from macro_event_alerts.app import _ingest
from macro_event_alerts.catalog import MQL5_REGIONS
from macro_event_alerts.config import load_config
from macro_event_alerts.domain import sha256, utc
from macro_event_alerts.engine import release_event
from macro_event_alerts.live import LiveWorker, next_provider_poll
from macro_event_alerts.release_watch import check_release_delays, duplicate_release, same_release
from macro_event_alerts.storage import Store
from macro_event_alerts.validation import get_contracts

ROOT = Path(macro_event_alerts.__file__).resolve().parents[2]
START = datetime(2026, 10, 30, 12, tzinfo=timezone.utc)
DUE = START + timedelta(minutes=30)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:offline_test_token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-1000000000123")
    monkeypatch.setenv("TELEGRAM_MESSAGE_THREAD_ID", "")
    def reject(*args, **kwargs):
        pytest.fail("official runtime regression attempted a real socket")
    monkeypatch.setattr(socket, "socket", reject)


def config(series, *, providers=None):
    value = yaml.safe_load((ROOT / "config.replay.yaml").read_text())
    value["providers"] = providers or {
        name: {"adapter": "fixture", "enabled": True, "experimental": False,
               "poll_interval_seconds": 60, "daily_request_budget": 100, "options": {}}
        for name in ("official", "fallback")
    }
    rule = copy.deepcopy(value["rules"][0])
    rule.update(id="official-results", provider_ids=list(value["providers"]), series_ids=series,
                event_types=["macro.release", "macro.revised", "macro.delayed"], cooldown_seconds=0,
                max_observation_age_seconds=7200, deduplicate_releases=True, delay_alert_seconds=300)
    value["rules"] = [rule]
    return value


def item(provider, at, *, series="US.ECI.QOQ", period="2026-Q3", frequency="quarterly",
         actual=None, due=None, transformation="reported", adjustment="seasonally_adjusted", unit="percent"):
    key = provider + ":" + series + ":" + period
    raw = {"synthetic": True, "provider": provider, "series": series, "period": period,
           "actual": actual, "due": utc(due) if due else None, "transformation": transformation}
    observation = {
        "schema_version": "1.0", "observation_id": str(uuid4()), "observed_at": utc(at),
        "source": {"provider_id": provider, "source_record_id": key, "source_revision": None,
                   "source_url": "https://example.com/synthetic/" + provider,
                   "source_updated_at": None, "declared_delay_seconds": None},
        "raw_sha256": sha256(raw), "is_backfill": False,
        "subject": {"kind": "macro", "country": "EA" if series.startswith("EA.") else "US",
                    "currency": "EUR" if series.startswith("EA.") else "USD", "series_id": series,
                    "label": "Synthetic " + series, "release_key": key, "reference_period": period,
                    "frequency": frequency, "adjustment": adjustment, "unit": unit, "scale": "units",
                    "transformation": transformation},
        "values": {"publication_status": "published" if actual is not None else "scheduled",
                   "scheduled_at": utc(due) if due else None, "published_at": None, "actual": actual,
                   "forecast": None, "previous": None, "previous_reference_period": None, "forecast_origin": "unknown"},
    }
    return {"raw": raw, "observation": observation}


def ingest(store, value, envelope):
    with store.transaction():
        return _ingest(store, value, get_contracts(), envelope,
                       now=datetime.fromisoformat(envelope["observation"]["observed_at"].replace("Z", "+00:00")))


def jobs(store, event_type="macro.release"):
    return store.conn.execute("SELECT o.*,e.body_json FROM outbox o JOIN events e ON e.event_id=o.event_id "
                              "WHERE e.event_type=? ORDER BY o.rowid", (event_type,)).fetchall()


@pytest.mark.parametrize("adapter,series,frequency,old_period,new_period", [
    ("eurostat", "EA.HICP.HEADLINE.YOY", "monthly", "2026-08", "2026-09"),
    ("bea", "US.GDP.QOQ.ANNUALIZED", "quarterly", "2026-Q2", "2026-Q3"),
    ("fed", "US.FED.TARGET.UPPER", "meeting", "2026-09-16", "2026-10-28"),
])
def test_new_official_period_releases_after_quiet_baseline_without_invented_clock(
        tmp_path, adapter, series, frequency, old_period, new_period):
    value = config([series], providers={"official": {"adapter": adapter, "enabled": True,
                   "experimental": False, "poll_interval_seconds": 900, "daily_request_budget": 100, "options": {}}})
    with Store(tmp_path / "state.db") as store:
        ingest(store, value, item("official", START, series=series, frequency=frequency,
                                  period=old_period, actual="0.4"))
        assert store.stats()["events"] == 0 and jobs(store) == []
        # A new period is a release even if the number itself did not change.
        ingest(store, value, item("official", START + timedelta(minutes=1), series=series,
                                  frequency=frequency, period=new_period, actual="0.4"))
        assert len(jobs(store)) == 1
        event = json.loads(jobs(store)[0]["body_json"])
        assert event["subject"]["reference_period"] == new_period
        assert event["payload"]["scheduled_at"] is None
        assert event["payload"]["published_at"] is None
        ingest(store, value, item("official", START + timedelta(minutes=2), series=series,
                                  frequency=frequency, period=new_period, actual="0.4"))
        assert len(jobs(store)) == 1


@pytest.mark.parametrize("series,frequency,period,derived,unit,actual", [
    ("US.CPI.HEADLINE.MOM", "monthly", "2026-09", "index_to_mom", "percent", "0.3"),
    ("US.NFP.CHANGE", "monthly", "2026-09", "level_to_change", "persons", "123000"),
    ("US.FED.TARGET.MIDPOINT", "meeting", "2026-10-30", "range_to_midpoint", "percent", "3.875"),
])
def test_equivalent_official_and_reported_facts_notify_once_and_suppress_stale_delay(
        tmp_path, series, frequency, period, derived, unit, actual):
    value = config([series])
    dimensions = dict(series=series, frequency=frequency, period=period, unit=unit, due=DUE)
    with Store(tmp_path / "state.db") as store:
        ingest(store, value, item("official", START, transformation=derived, **dimensions))
        ingest(store, value, item("fallback", START + timedelta(seconds=1), **dimensions))
        ingest(store, value, item("official", DUE + timedelta(seconds=1), actual=actual,
                                  transformation=derived, **dimensions))
        assert len(jobs(store)) == 1
        # The fallback still says scheduled, but an equivalent official actual
        # already arrived; the timer must not falsely report missing data.
        assert check_release_delays(store, value, get_contracts(), now=DUE + timedelta(minutes=5)) == 0
        ingest(store, value, item("fallback", DUE + timedelta(minutes=6), actual=actual, **dimensions))
        assert len(jobs(store)) == 1
        assert store.conn.execute("SELECT count(*) FROM events WHERE event_type='macro.release'").fetchone()[0] == 2
        assert jobs(store, "macro.delayed") == []


def test_eci_unrelated_transform_cannot_suppress_or_deduplicate_reported_result(tmp_path):
    value = config(["US.ECI.QOQ"])
    with Store(tmp_path / "state.db") as store:
        ingest(store, value, item("official", START, due=DUE))
        ingest(store, value, item("official", DUE + timedelta(seconds=1), actual="0.8", due=DUE))
        wrong = item("fallback", DUE + timedelta(minutes=6), actual="0.8", due=DUE,
                     transformation="index_to_yoy")["observation"]
        published = json.loads(jobs(store)[0]["body_json"])
        assert not same_release(published, wrong)
        assert not duplicate_release(store, value["rules"][0], release_event(wrong, 2), jobs(store)[0]["destination"])


def test_bls_fast_polling_waits_for_every_metric_in_same_period(tmp_path):
    series = ["US.CPI.HEADLINE.MOM", "US.CPI.CORE.MOM"]
    provider = {"adapter": "bls_macro", "enabled": True, "experimental": False,
                "poll_interval_seconds": 21600, "daily_request_budget": 24,
                "options": {"series": series, "schedule": [{"series_ids": series,
                            "reference_period": "2026-09", "scheduled_at": utc(DUE)}]}}
    value = config(series, providers={"official": provider})
    at = DUE + timedelta(seconds=1)
    with Store(tmp_path / "state.db") as store:
        ingest(store, value, item("official", at, series=series[0], frequency="monthly", period="2026-09",
                                  transformation="index_to_mom", due=DUE, actual="0.2"))
        assert next_provider_poll(store, "official", provider, at) == at + timedelta(seconds=300)
        ingest(store, value, item("official", at, series=series[1], frequency="monthly", period="2026-09",
                                  transformation="index_to_mom", due=DUE, actual="0.3"))
        assert next_provider_poll(store, "official", provider, at) == at + timedelta(seconds=21600)


class QuietSender:
    def check(self):
        return {"ok": True}

    def send(self, *args, **kwargs):
        pytest.fail("request-budget regression unexpectedly tried to send a message")


@pytest.mark.parametrize("adapter,cost", [("eurostat", 5), ("bea", 3), ("fed", 2)])
def test_entire_request_cost_is_durable_before_fetch_failure(tmp_path, adapter, cost):
    provider = {"adapter": adapter, "enabled": True, "experimental": False,
                "poll_interval_seconds": 900, "daily_request_budget": cost, "options": {}}
    value = config([], providers={"official": provider})
    value["rules"] = []
    state = tmp_path / "state.db"
    calls = []
    with Store(state) as store:
        def fail(provider_id, settings, **kwargs):
            # Read inside the injected fetcher: all worst-case requests were
            # reserved before even the first network operation could start.
            used = store.conn.execute("SELECT requests_today FROM provider_state WHERE provider_id=?", (provider_id,)).fetchone()[0]
            assert used == cost
            calls.append(provider_id)
            raise RuntimeError("synthetic upstream failure")
        worker = LiveWorker(value, store, sender=QuietSender(), clock=lambda: START, fetcher=fail)
        worker.tick(START)
        assert calls == ["official"]
    with Store(state) as store:
        assert tuple(store.conn.execute("SELECT requests_today,error FROM provider_state").fetchone()) == (cost, "provider_fetch_failed")
        worker = LiveWorker(value, store, sender=QuietSender(), clock=lambda: START, fetcher=fail)
        worker.tick(START + timedelta(minutes=16))
        assert calls == ["official"]
        assert store.conn.execute("SELECT error FROM provider_state").fetchone()[0] == "request_budget_exhausted"


def test_insufficient_batch_budget_prevents_first_request(tmp_path):
    provider = {"adapter": "eurostat", "enabled": True, "experimental": False,
                "poll_interval_seconds": 900, "daily_request_budget": 4, "options": {}}
    value = config([], providers={"official": provider})
    value["rules"] = []
    def reject(*args, **kwargs):
        pytest.fail("five-request batch started with only four requests available")
    with Store(tmp_path / "state.db") as store:
        LiveWorker(value, store, sender=QuietSender(), clock=lambda: START, fetcher=reject).tick(START)
        assert tuple(store.conn.execute("SELECT requests_today,error FROM provider_state").fetchone()) == (0, "request_budget_exhausted")


def result_rules():
    value = load_config(ROOT / "config.live.yaml")
    return value, [rule for rule in value["rules"] if rule["enabled"] and "macro.release" in rule["event_types"]]


def test_live_config_each_supported_macro_metric_has_one_result_rule():
    _, rules = result_rules()
    expected = {definition[0] for region in MQL5_REGIONS.values() for definition in region["series"].values()}
    expected |= {"US.FED.TARGET.MIDPOINT", "US.LFPR.RATE", "RU.CBR.KEY_RATE", "RU.CPI.HEADLINE.YOY"}
    occurrences = [series for rule in rules for series in rule["series_ids"]]
    assert set(occurrences) == expected
    assert all(occurrences.count(series) == 1 for series in expected)


def test_live_config_all_result_rules_have_durable_five_minute_watches():
    _, rules = result_rules()
    assert rules
    for rule in rules:
        assert rule.get("deduplicate_releases") is True, rule["id"]
        assert rule.get("delay_alert_seconds") == 300, rule["id"]
        assert "macro.delayed" in rule["event_types"], rule["id"]


def test_upgrade_retires_old_payroll_units_and_forces_fresh_calendar_without_history_alerts(tmp_path):
    from macro_event_alerts.providers import FetchBatch

    provider = {"adapter": "xoomar", "enabled": True, "experimental": False,
                "poll_interval_seconds": 300, "daily_request_budget": 100, "options": {}}
    value = config(["US.NFP.CHANGE", "US.FED.TARGET.MIDPOINT"], providers={"xoomar": provider})
    legacy = item("xoomar", START, series="US.NFP.CHANGE", period="2026-10",
                  frequency="monthly", due=DUE, unit="persons")
    legacy["observation"]["subject"]["scale"] = "thousands"
    # The subject is independent of the raw provider payload in this fixture.
    old_meeting = item("xoomar", START, series="US.FED.TARGET.MIDPOINT", frequency="meeting",
                       period="October 27-28, 2026 meeting", actual="3.875")
    calls = []

    def fetch(provider_id, settings, *, now, checkpoint=None):
        calls.append(checkpoint)
        return FetchBatch([
            item("xoomar", now, series="US.NFP.CHANGE", period="2026-10", frequency="monthly",
                 due=DUE, unit="persons", actual="29000" if now >= DUE else None),
            item("xoomar", now, series="US.FED.TARGET.MIDPOINT", frequency="meeting",
                 period="2026-10-28", actual="3.875"),
        ])

    with Store(tmp_path / "state.db") as store:
        ingest(store, value, legacy)
        ingest(store, value, old_meeting)
        store.conn.execute("INSERT INTO provider_state(provider_id,request_date,requests_today,next_poll_at,checkpoint_json) VALUES(?,?,?,?,?)",
                           ("xoomar", START.date().isoformat(), 17, utc(DUE), '{"etag":"old"}'))
        worker = LiveWorker(value, store, sender=QuietSender(), clock=lambda: START, fetcher=fetch)
        worker.tick(START + timedelta(seconds=1))
        assert calls == [None]  # No cached 304 and no waiting for the old next poll.
        assert store.conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 4
        assert store.stats()["events"] == 0 and jobs(store) == []
        assert store.conn.execute("SELECT requests_today FROM provider_state").fetchone()[0] == 18
        worker.tick(DUE + timedelta(seconds=1))
        assert len(jobs(store)) == 1
        assert check_release_delays(store, value, get_contracts(), now=DUE + timedelta(minutes=5)) == 0
        assert jobs(store, "macro.delayed") == []
        assert store.conn.execute("SELECT count(*) FROM subject_state").fetchone()[0] == 2
