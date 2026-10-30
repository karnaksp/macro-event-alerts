"""BLS polling budgets and overdue notifications through the live worker, offline."""
from datetime import timedelta

import pytest

from macro_event_alerts.bls import _envelope
from macro_event_alerts.domain import utc
from macro_event_alerts.live import LiveWorker, next_provider_poll
from macro_event_alerts.storage import Store
from macro_event_alerts.validation import ContractError, get_contracts
from test_live import FakeSender, config, synthetic_credentials, T0

DUE = T0 + timedelta(minutes=30)


def settings():
    value = config()
    value["providers"] = {"bls": {
        "adapter": "bls_eci", "enabled": True, "experimental": False,
        "poll_interval_seconds": 21600, "daily_request_budget": 24,
        "options": {"schedule": [{"reference_period": "2026-Q3", "scheduled_at": utc(DUE)}]},
    }}
    value["rules"][0].update(provider_ids=["bls"], series_ids=["US.ECI.QOQ"],
        event_types=["macro.release", "macro.delayed"], deduplicate_releases=True, delay_alert_seconds=300)
    return value


def test_polling_wakes_at_release_and_preserves_daily_budget(tmp_path):
    value = settings()
    provider = value["providers"]["bls"]
    with Store(tmp_path / "state.db") as store:
        assert next_provider_poll(store, "bls", provider, T0) == DUE
        assert next_provider_poll(store, "bls", provider, DUE) == DUE + timedelta(minutes=5)
        assert next_provider_poll(store, "bls", provider, DUE + timedelta(hours=2)) == DUE + timedelta(hours=8)
        assert next_provider_poll(store, "bls", provider, DUE + timedelta(days=1)) == DUE + timedelta(days=1, hours=6)


def test_timer_survives_live_provider_failure_and_does_not_spam(tmp_path):
    value = settings()
    calls = []
    def source(provider_id, settings, *, now, checkpoint=None):
        calls.append(now)
        if len(calls) > 1:
            raise RuntimeError("synthetic BLS failure")
        from macro_event_alerts.providers import FetchBatch
        return FetchBatch([_envelope("bls", {"source_url": "https://www.bls.gov/"},
            now=now, period="2026-Q3", scheduled=DUE, actual=None)])
    with Store(tmp_path / "state.db") as store:
        sender = FakeSender()
        worker = LiveWorker(value, store, sender=sender, clock=lambda: T0, fetcher=source)
        worker.tick(T0)
        worker.tick(DUE)
        worker.tick(DUE + timedelta(minutes=5))
        assert len(sender.messages) == 1
        assert "Данные ещё не получены" in sender.messages[0]
        assert "Факт:" not in sender.messages[0]
        worker.tick(DUE + timedelta(minutes=6))
        assert len(sender.messages) == 1
        assert store.conn.execute("SELECT error FROM provider_state WHERE provider_id='bls'").fetchone()[0] == "provider_fetch_failed"


def test_bls_request_budget_is_reserved_even_when_source_fails(tmp_path):
    value = settings()
    calls = []
    def source(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("synthetic failure")
    with Store(tmp_path / "state.db") as store:
        store.conn.execute("INSERT INTO provider_state(provider_id,request_date,requests_today) VALUES(?,?,?)", ("bls", T0.date().isoformat(), 23))
        worker = LiveWorker(value, store, sender=FakeSender(), clock=lambda: T0, fetcher=source)
        worker.tick(T0)
        worker.tick(DUE)
        assert len(calls) == 1
        row = store.conn.execute("SELECT requests_today,error FROM provider_state WHERE provider_id='bls'").fetchone()
        assert tuple(row) == (24, "request_budget_exhausted")


@pytest.mark.parametrize("change", [
    lambda c: c["providers"]["bls"].update(daily_request_budget=26),
    lambda c: c["providers"]["bls"]["options"].update(schedule=[]),
    lambda c: c["providers"]["bls"]["options"]["schedule"][0].update(scheduled_at="2026-10-30T12:30:00"),
    lambda c: c["providers"]["bls"]["options"]["schedule"][0].update(scheduled_at="2026-08-30T12:30:00Z"),
    lambda c: c["rules"][0].pop("delay_alert_seconds"),
    lambda c: c["rules"][0].update(deduplicate_releases=False),
])
def test_invalid_watch_or_api_budget_config_fails_at_startup(change):
    value = settings()
    change(value)
    with pytest.raises(ContractError):
        get_contracts().validate(value, "config.schema.json")
