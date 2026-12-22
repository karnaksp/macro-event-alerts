from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
import yaml

from macro_event_alerts.config import llm_explainer, load_config
from macro_event_alerts.domain import canonical
from macro_event_alerts.live import deliver_outbox
from macro_event_alerts.llm import GeminiExplainer, append_market_impact, build_prompt
from macro_event_alerts.render import render
from macro_event_alerts.storage import Store
from macro_event_alerts.telegram import SendResult

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 22, 15, 2, 0, tzinfo=timezone.utc)


def _macro_event(
    event_type: str = "macro.release",
    *,
    event_id: str = "evt-1",
    series_id: str = "US.CB.CONSUMER_CONFIDENCE",
    period: str = "unknown",
    actual: str | None = "92.2",
    forecast: str | None = "111.8",
    previous: str | None = "102.4",
    before_actual: str | None = None,
    after_actual: str | None = None,
) -> dict:
    payload: dict = {"scheduled_at": "2026-12-22T15:00:00Z", "published_at": None}
    if event_type == "macro.release":
        payload.update(
            {
                "actual": actual,
                "forecast": forecast,
                "previous": previous,
                "forecast_origin": "unknown",
            }
        )
    elif event_type == "macro.revised":
        payload.update(
            {
                "before_actual": before_actual or "3.4",
                "after_actual": after_actual or "4.3",
                "forecast": None,
                "previous": None,
                "forecast_origin": "unknown",
            }
        )
    elif event_type == "macro.delayed":
        payload.update({"delay_seconds": 300})
    elif event_type == "macro.forecast_changed":
        payload.update({"before": "110.0", "after": "111.8", "forecast_origin": "unknown"})
    return {
        "event_id": event_id,
        "event_type": event_type,
        "observed_at": "2026-12-22T15:02:00Z",
        "subject_key": f"macro:{series_id}:{period}",
        "subject": {
            "kind": "macro",
            "country": "US",
            "currency": "USD",
            "series_id": series_id,
            "label": "CB Consumer Confidence",
            "reference_period": period,
            "frequency": "monthly",
            "adjustment": "sa",
            "unit": "index",
            "scale": "units",
        },
        "payload": payload,
        "source": {
            "provider_id": "mql5_web",
            "source_url": "https://www.mql5.com/en/economic-calendar/united-states/consumer-confidence-index",
            "declared_delay_seconds": None,
        },
    }


def _http_error(code: int) -> HTTPError:
    return HTTPError("https://example.invalid/secret", code, "err", {}, BytesIO(b"{}"))


class RecordingSender:
    def __init__(self, responses: list[SendResult] | None = None):
        self.destination = "telegram:123:"
        self.responses = list(responses or [])
        self.calls: list[tuple[str, str | None]] = []

    def send(self, text: str, *, parse_mode: str | None = None) -> SendResult:
        self.calls.append((text, parse_mode))
        if self.responses:
            return self.responses.pop(0)
        return SendResult("delivered", message_id=str(len(self.calls)))


class FakeExplainer:
    def __init__(self, result=(None, None, "llm_empty"), event_types=("macro.release", "macro.revised")):
        self.result = result
        self.event_types = set(event_types)
        self.calls = 0

    def should_explain(self, event: dict) -> bool:
        return event.get("subject", {}).get("kind") == "macro" and event.get("event_type") in self.event_types

    def explain(self, event: dict, context: dict):
        self.calls += 1
        return self.result


def test_build_prompt_release_and_revised():
    release_prompt = build_prompt(_macro_event("macro.release"), {})
    assert "Потребительское доверие CB США" in release_prompt
    assert "92,2 пунктов" in release_prompt
    assert "111,8 пунктов" in release_prompt
    assert "102,4 пунктов" in release_prompt
    assert "ниже на 19,6 пунктов" in release_prompt
    assert "не указан источником" in release_prompt

    no_fc_prompt = build_prompt(_macro_event("macro.release", forecast=None), {})
    assert "нет данных" in no_fc_prompt

    revised_prompt = build_prompt(
        _macro_event("macro.revised", series_id="US.GDP.QOQ.ANNUALIZED", period="2026-Q3", before_actual="3.4", after_actual="4.3"),
        {},
    )
    assert "Пересмотр факта" in revised_prompt
    assert "3,4 пунктов -> 4,3 пунктов" in revised_prompt
    assert "вверх на 0,9 пунктов" in revised_prompt


def test_gemini_explainer_header_auth_sanitization_and_fallback():
    seen = []

    def fake_request(url, payload, headers, timeout):
        seen.append((url, headers, timeout, payload))
        if "gemini-flash-lite-latest" in url:
            raise _http_error(503)
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": "**Резкое падение доверия <ниже> прогноза.**\n\n- USD: давление из-за ожиданий более мягкой ФРС.\n* Золото: умеренная поддержка."
                            }
                        ]
                    }
                }
            ]
        }

    explainer = GeminiExplainer(
        "super-secret-key",
        model="gemini-flash-lite-latest",
        fallback_models=("gemini-2.5-flash",),
        timeout_seconds=7.5,
        request=fake_request,
    )
    commentary, model, err = explainer.explain(_macro_event("macro.release"), {})
    assert err is None
    assert model == "gemini-2.5-flash"
    assert len(seen) == 2
    for url, headers, timeout, _ in seen:
        assert "super-secret-key" not in url
        assert headers == {"x-goog-api-key": "super-secret-key"}
        assert timeout == 7.5
    assert "**" not in commentary
    assert "• USD:" in commentary
    assert "• Золото:" in commentary


def test_gemini_explainer_total_failure_hides_credentials():
    def fail_request(url, payload, headers, timeout):
        raise URLError("boom super-secret-key")

    explainer = GeminiExplainer(
        "super-secret-key",
        model="gemini-flash-lite-latest",
        fallback_models=("gemini-2.5-flash",),
        request=fail_request,
    )
    commentary, model, err = explainer.explain(_macro_event("macro.release"), {})
    assert commentary is None
    assert model is None
    assert err == "llm_transport_error"
    assert "super-secret-key" not in err


def test_append_market_impact_position_escaping_and_limit():
    base = render(_macro_event("macro.release"), {}, dry_run=False)
    enriched = append_market_impact(base, "Снижение <сильное> & важное\n• USD: вниз")
    assert "<b>💡 Что это значит для рынков</b>" in enriched
    assert "&lt;сильное&gt; &amp; важное" in enriched
    assert enriched.index("💡 Что это значит для рынков") < enriched.index("\n\nПериод:")

    no_period = "<b>Заголовок</b>\nФакт: <b>1%</b>"
    appended = append_market_impact(no_period, "Короткий вывод.")
    assert appended.endswith("<b>💡 Что это значит для рынков</b>\nКороткий вывод.")

    huge_base = "A" * 4020 + "\n\nПериод: декабрь 2026"
    bounded = append_market_impact(huge_base, "Слово " * 100, max_utf16=4096)
    utf16_len = sum(2 if ord(ch) > 0xFFFF else 1 for ch in bounded)
    assert utf16_len <= 4096
    assert bounded.count("<b>") == bounded.count("</b>")


def _insert_outbox(store: Store, event: dict, message_text: str, outbox_id: str, created_at: str = "2026-12-22T15:02:00Z"):
    with store.transaction():
        store.conn.execute(
            "INSERT OR IGNORE INTO subscriptions VALUES(?,?,?,?,?)",
            ("sub-1", "rule-1", "v1", "telegram:123:", created_at),
        )
        store.conn.execute(
            "INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?)",
            (event["event_id"], event["event_type"], event["subject_key"], 1, event["observed_at"], canonical(event)),
        )
        store.conn.execute(
            "INSERT INTO outbox(outbox_id,event_id,subscription_id,destination,status,evaluation_json,message_text,created_at,delivery_mode) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                outbox_id,
                event["event_id"],
                "sub-1",
                "telegram:123:",
                "pending",
                canonical({"message_format": "HTML"}),
                message_text,
                created_at,
                "telegram",
            ),
        )


def test_deliver_outbox_enriches_once_and_persists_across_retry(tmp_path):
    release_event = _macro_event("macro.release", event_id="evt-rel")
    delayed_event = _macro_event("macro.delayed", event_id="evt-del")
    fc_event = _macro_event("macro.forecast_changed", event_id="evt-fc")
    sender = RecordingSender(
        [
            SendResult("retry", error_code="telegram_429", retry_after_seconds=0),
            SendResult("delivered", message_id="101"),
            SendResult("delivered", message_id="102"),
            SendResult("delivered", message_id="103"),
        ]
    )
    explainer = FakeExplainer(result=("Слабее прогноза.\n• USD: под давлением.", "gemini-flash-lite-latest", None))

    with Store(tmp_path / "state.db") as store:
        _insert_outbox(store, release_event, render(release_event, {}, dry_run=False), "ob-1", "2026-12-22T15:02:00Z")
        _insert_outbox(store, delayed_event, render(delayed_event, {}, dry_run=False), "ob-2", "2026-12-22T15:02:01Z")
        _insert_outbox(store, fc_event, render(fc_event, {}, dry_run=False), "ob-3", "2026-12-22T15:02:02Z")

        # First attempt enriches once, hits 429 retry.
        assert deliver_outbox(store, sender, now=NOW, limit=1, explainer=explainer) == 1
        assert explainer.calls == 1
        assert "💡 Что это значит для рынков" in sender.calls[0][0]

        # Retry reuses persisted enriched text without re-calling LLM.
        later = datetime(2026, 12, 22, 15, 3, 0, tzinfo=timezone.utc)
        assert deliver_outbox(store, sender, now=later, limit=1, explainer=explainer) == 1
        assert explainer.calls == 1
        assert sender.calls[1][0] == sender.calls[0][0]

        # Delayed and forecast_changed are skipped by explainer.
        assert deliver_outbox(store, sender, now=datetime(2026, 12, 22, 15, 4, 0, tzinfo=timezone.utc), limit=1, explainer=explainer) == 1
        assert deliver_outbox(store, sender, now=datetime(2026, 12, 22, 15, 5, 0, tzinfo=timezone.utc), limit=1, explainer=explainer) == 1
        assert explainer.calls == 1
        assert "💡 Что это значит для рынков" not in sender.calls[2][0]
        assert "💡 Что это значит для рынков" not in sender.calls[3][0]

        ev_json = json.loads(store.conn.execute("SELECT evaluation_json FROM outbox WHERE outbox_id='ob-1'").fetchone()[0])
        assert ev_json["llm_status"] == "enriched"
        assert ev_json["llm_model"] == "gemini-flash-lite-latest"


def test_deliver_outbox_fail_open_on_llm_error(tmp_path):
    event = _macro_event("macro.revised", event_id="evt-rev")
    base = render(event, {}, dry_run=False)
    sender = RecordingSender()
    explainer = FakeExplainer(result=(None, None, "llm_transport_error"))

    with Store(tmp_path / "state.db") as store:
        _insert_outbox(store, event, base, "ob-rev")
        assert deliver_outbox(store, sender, now=NOW, limit=1, explainer=explainer) == 1
        assert sender.calls == [(base, "HTML")]
        ev_json = json.loads(store.conn.execute("SELECT evaluation_json FROM outbox WHERE outbox_id='ob-rev'").fetchone()[0])
        assert ev_json["llm_status"] == "llm_transport_error"


def test_llm_explainer_disabled_in_dry_run_and_missing_key(monkeypatch):
    live_cfg = load_config(ROOT / "config.live.yaml")
    assert live_cfg["llm"]["enabled"] is True
    assert live_cfg["llm"]["provider"] == "gemini"
    assert live_cfg["llm"]["event_types"] == ["macro.release", "macro.revised"]

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert isinstance(llm_explainer(live_cfg), GeminiExplainer)

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert llm_explainer(live_cfg) is None

    replay_cfg = yaml.safe_load((ROOT / "config.replay.yaml").read_text())
    replay_cfg["llm"] = dict(live_cfg["llm"])
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert llm_explainer(replay_cfg) is None
