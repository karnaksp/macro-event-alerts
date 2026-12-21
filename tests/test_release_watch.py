"""Release latency and source failover regressions; SQLite and synthetic data only."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from macro_event_alerts.app import _ingest
from macro_event_alerts.domain import sha256, utc
from macro_event_alerts.engine import release_event
from macro_event_alerts.release_watch import check_release_delays, duplicate_release
from macro_event_alerts.storage import Store
from macro_event_alerts.validation import get_contracts

ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
DUE = START + timedelta(minutes=30)


def settings():
    config = yaml.safe_load((ROOT / "config.replay.yaml").read_text())
    config["providers"] = {
        name: {"adapter": "fixture", "enabled": True, "experimental": False,
               "poll_interval_seconds": 60, "daily_request_budget": 100, "options": {}}
        for name in ("bls", "mql5")
    }
    rule = copy.deepcopy(config["rules"][0])
    rule.update(id="eci-release", provider_ids=["bls", "mql5"],
                series_ids=["US.ECI.QOQ"],
                event_types=["macro.release", "macro.revised", "macro.delayed"],
                cooldown_seconds=0, deduplicate_releases=True, delay_alert_seconds=300)
    config["rules"] = [rule]
    return config


def envelope(provider, at, *, actual=None, due=DUE, **subject_changes):
    observation = json.loads((ROOT / "examples/observations/macro.json").read_text())
    observation.update(observation_id=str(uuid4()), observed_at=utc(at), is_backfill=False)
    observation["source"].update(provider_id=provider, source_record_id=provider + ":eci:q3",
                                 source_updated_at=None, source_revision=None,
                                 source_url="https://example.com/" + provider + "/eci")
    observation["subject"].update(
        country="US", currency="USD", series_id="US.ECI.QOQ", label="Synthetic ECI q/q",
        release_key=provider + ":eci:q3", reference_period="2026-Q3" if provider == "bls" else "unknown",
        frequency="quarterly", adjustment="seasonally_adjusted" if provider == "bls" else "unknown",
        unit="percent", scale="units", transformation="reported",
    )
    observation["subject"].update(subject_changes)
    observation["values"].update(
        publication_status="scheduled" if actual is None else "published", actual=actual,
        forecast=None if provider == "bls" else "0.8", previous="0.9",
        previous_reference_period=None, forecast_origin="unknown", scheduled_at=utc(due),
        published_at=None,
    )
    raw = {"synthetic": True, "provider": provider, "values": observation["values"],
           "subject": observation["subject"]}
    observation["raw_sha256"] = sha256(raw)
    return {"raw": raw, "observation": observation}


def ingest(store, config, item):
    with store.transaction():
        return _ingest(store, config, get_contracts(), item,
                       now=datetime.fromisoformat(item["observation"]["observed_at"].replace("Z", "+00:00")))


def arm(store, config):
    ingest(store, config, envelope("bls", START))
    ingest(store, config, envelope("mql5", START + timedelta(seconds=1)))


def check(store, config, at):
    return check_release_delays(store, config, get_contracts(), now=at)


def warning_ids(store):
    return [tuple(row) for row in store.conn.execute(
        "SELECT e.event_id,o.outbox_id FROM events e JOIN outbox o ON o.event_id=e.event_id "
        "WHERE e.event_type='macro.delayed' ORDER BY o.rowid")]


def release_jobs(store):
    return store.conn.execute(
        "SELECT o.*,e.body_json FROM outbox o JOIN events e ON e.event_id=o.event_id "
        "WHERE e.event_type='macro.release' ORDER BY o.rowid").fetchall()


def test_delay_threshold_is_inclusive_and_warning_is_once_per_release(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        assert check(store, config, DUE + timedelta(seconds=299)) == 0
        assert warning_ids(store) == []
        assert check(store, config, DUE + timedelta(seconds=300)) == 1
        saved = warning_ids(store)
        assert len(saved) == 1
        assert check(store, config, DUE + timedelta(seconds=301)) == 0
        assert check(store, config, DUE + timedelta(hours=1)) == 0
        assert warning_ids(store) == saved
        event = json.loads(store.conn.execute(
            "SELECT body_json FROM events WHERE event_type='macro.delayed'").fetchone()[0])
        assert event["payload"]["scheduled_at"] == utc(DUE)
        assert event["payload"]["delay_seconds"] >= 300
        assert "actual" not in event["payload"]


def test_restart_keeps_existing_warning_identity(tmp_path):
    config, state = settings(), tmp_path / "state.db"
    with Store(state) as store:
        arm(store, config)
        check(store, config, DUE + timedelta(minutes=5))
        saved = warning_ids(store)
    with Store(state) as store:
        assert check(store, config, DUE + timedelta(minutes=6)) == 0
        assert warning_ids(store) == saved
        assert len(saved) == 1


def test_delay_monitor_still_runs_when_both_fetchers_failed(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        for provider in config["providers"]:
            store.conn.execute("INSERT INTO provider_state(provider_id,error) VALUES(?,?)",
                               (provider, "provider_fetch_failed"))
        assert check(store, config, DUE + timedelta(minutes=5)) == 1
        assert len(warning_ids(store)) == 1


def test_cold_start_after_due_does_not_warn_about_historical_schedule(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        ingest(store, config, envelope("bls", DUE + timedelta(hours=3)))
        ingest(store, config, envelope("mql5", DUE + timedelta(hours=3, seconds=1)))
        assert check(store, config, DUE + timedelta(hours=3, minutes=5)) == 0
        assert warning_ids(store) == []


def test_first_success_from_new_provider_completes_an_active_watch(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        ingest(store, config, envelope("mql5", START))
        # The watched release existed before due, despite BLS failing until now.
        ingest(store, config, envelope("bls", DUE + timedelta(minutes=1), actual="0.8"))
        assert len(release_jobs(store)) == 1
        assert json.loads(release_jobs(store)[0]["body_json"])["source"]["provider_id"] == "bls"
        assert check(store, config, DUE + timedelta(minutes=5)) == 0
        assert warning_ids(store) == []


def test_conflicting_official_result_is_visible_after_fallback(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        ingest(store, config, envelope("mql5", START))
        ingest(store, config, envelope("mql5", DUE + timedelta(minutes=1), actual="0.8"))
        ingest(store, config, envelope("bls", DUE + timedelta(minutes=2), actual="0.9"))
        jobs = release_jobs(store)
        assert len(jobs) == 2
        assert "Расхождение данных источников" in jobs[1]["message_text"]
        assert "0,9%" in jobs[1]["message_text"] and "0,8%" in jobs[1]["message_text"]
        ingest(store, config, envelope("bls", DUE + timedelta(minutes=3), actual="0.9"))
        assert len(release_jobs(store)) == 2


@pytest.mark.parametrize("fallback_value,expected_jobs", [("0.9", 2), ("0.8", 3)])
def test_fallback_compares_latest_notified_revision(tmp_path, fallback_value, expected_jobs):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        ingest(store, config, envelope("bls", DUE + timedelta(seconds=10), actual="0.8"))
        ingest(store, config, envelope("bls", DUE + timedelta(minutes=1), actual="0.9"))
        ingest(store, config, envelope("mql5", DUE + timedelta(minutes=2), actual=fallback_value))
        assert store.stats()["outbox"] == expected_jobs


@pytest.mark.parametrize("winner,late", [("bls", "mql5"), ("mql5", "bls")])
def test_either_source_can_win_without_late_duplicate(tmp_path, winner, late):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        ingest(store, config, envelope(winner, DUE + timedelta(seconds=10), actual="0.8"))
        assert len(release_jobs(store)) == 1
        ingest(store, config, envelope(late, DUE + timedelta(minutes=6), actual="0.8"))
        assert len(release_jobs(store)) == 1
        assert json.loads(release_jobs(store)[0]["body_json"])["source"]["provider_id"] == winner
        # Provider observations/events retain independent provenance despite one delivery.
        assert store.conn.execute("SELECT count(*) FROM events WHERE event_type='macro.release'").fetchone()[0] == 2
        assert check(store, config, DUE + timedelta(minutes=7)) == 0
        assert warning_ids(store) == []


def test_queued_retry_from_first_source_blocks_second_source_job(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        ingest(store, config, envelope("bls", DUE + timedelta(seconds=10), actual="0.8"))
        first = release_jobs(store)[0]
        store.conn.execute("UPDATE outbox SET status='retry',attempts=1,last_error='telegram_429' WHERE outbox_id=?",
                           (first["outbox_id"],))
        ingest(store, config, envelope("mql5", DUE + timedelta(minutes=6), actual="0.8"))
        jobs = release_jobs(store)
        assert len(jobs) == 1
        assert jobs[0]["outbox_id"] == first["outbox_id"]
        assert jobs[0]["status"] == "retry"


@pytest.mark.parametrize("subject_change", [
    {"country": "CA"}, {"currency": "CAD"}, {"frequency": "monthly"},
    {"unit": "index"}, {"scale": "thousands"}, {"transformation": "index_to_yoy"},
    {"reference_period": "2026-Q2"}, {"adjustment": "not_adjusted"},
])
def test_known_dimension_mismatch_does_not_deduplicate(tmp_path, subject_change):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        ingest(store, config, envelope("bls", DUE + timedelta(seconds=10), actual="0.8"))
        saved = release_jobs(store)[0]
        item = envelope("mql5", DUE + timedelta(minutes=6), actual="0.8", **subject_change)
        event = release_event(item["observation"], 2)
        assert not duplicate_release(store, config["rules"][0], event, saved["destination"])


def test_other_destination_or_schedule_is_not_deduplicated(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        ingest(store, config, envelope("bls", DUE + timedelta(seconds=10), actual="0.8"))
        saved = release_jobs(store)[0]
        item = envelope("mql5", DUE + timedelta(minutes=6), actual="0.8")
        event = release_event(item["observation"], 2)
        assert duplicate_release(store, config["rules"][0], event, saved["destination"])
        assert not duplicate_release(store, config["rules"][0], event, "dry-run:OTHER_CHAT:")
        event["payload"]["scheduled_at"] = utc(DUE + timedelta(days=1))
        assert not duplicate_release(store, config["rules"][0], event, saved["destination"])


def test_already_sent_today_and_new_bls_baseline_do_not_send_history(tmp_path):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        ingest(store, config, envelope("mql5", START))
        ingest(store, config, envelope("mql5", DUE + timedelta(hours=3), actual="0.8"))
        old = release_jobs(store)[0]
        store.conn.execute("UPDATE outbox SET status='delivered' WHERE outbox_id=?", (old["outbox_id"],))
        ingest(store, config, envelope("bls", DUE + timedelta(hours=4), actual="0.8"))
        assert len(release_jobs(store)) == 1
        assert release_jobs(store)[0]["outbox_id"] == old["outbox_id"]
        assert check(store, config, DUE + timedelta(hours=4, minutes=1)) == 0
        assert warning_ids(store) == []


def test_prune_history_removes_old_duplicates_while_preserving_witness_and_backfill(tmp_path):
    config = settings()
    now = DUE + timedelta(days=20)
    with Store(tmp_path / "state.db") as store:
        # Earliest pre-release scheduled observation (witness for delay alert)
        witness = envelope("bls", START)
        ingest(store, config, witness)
        # Several redundant old scheduled observations after due
        middle_1 = envelope("bls", DUE + timedelta(days=1))
        middle_2 = envelope("bls", DUE + timedelta(days=2))
        ingest(store, config, middle_1)
        ingest(store, config, middle_2)
        # Recent observation within retention window
        recent = envelope("bls", now - timedelta(days=1))
        ingest(store, config, recent)
        # Two old backfill observations (only latest should survive)
        bf_old = envelope("bls", START + timedelta(minutes=1))
        bf_old["observation"]["is_backfill"] = True
        bf_new = envelope("bls", START + timedelta(minutes=2))
        bf_new["observation"]["is_backfill"] = True
        ingest(store, config, bf_old)
        ingest(store, config, bf_new)
        # Fire delay warning so an event references `recent`
        assert check(store, config, now) == 1
        result = store.prune_history(now, retention_days=7)
        assert result["deleted_observations"] == 3  # middle_1, middle_2, bf_old
        assert result["deleted_raw_responses"] == 0 or result["deleted_raw_responses"] >= 1
        kept_ids = {r[0] for r in store.conn.execute("SELECT observation_id FROM observations")}
        assert witness["observation"]["observation_id"] in kept_ids
        assert recent["observation"]["observation_id"] in kept_ids
        assert bf_new["observation"]["observation_id"] in kept_ids
        assert middle_1["observation"]["observation_id"] not in kept_ids
        assert middle_2["observation"]["observation_id"] not in kept_ids
        assert bf_old["observation"]["observation_id"] not in kept_ids
        assert store.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_delay_check_skips_history_scan_once_already_delayed_or_published(tmp_path, monkeypatch):
    config = settings()
    with Store(tmp_path / "state.db") as store:
        arm(store, config)
        assert check(store, config, DUE + timedelta(minutes=5)) == 1
        def fail_scan(*args, **kwargs):
            raise AssertionError("should not scan history for already-delayed release")
        monkeypatch.setattr(store, "history", fail_scan)
        monkeypatch.setattr(store, "has_observation_before", fail_scan)
        assert check(store, config, DUE + timedelta(minutes=6)) == 0
        # Also verify after published
        ingest(store, config, envelope("bls", DUE + timedelta(minutes=7), actual="0.8"))
        assert check(store, config, DUE + timedelta(minutes=8)) == 0
