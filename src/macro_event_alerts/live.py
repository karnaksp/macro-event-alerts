"""Live provider polling and durable Telegram delivery; no trading APIs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import random
import re
import time

from .app import _ingest
from .config import llm_explainer, telegram_environment
from .domain import canonical, instant, utc
from .llm import append_market_impact
from . import providers
from .storage import Store
from .release_watch import check_release_delays
from .telegram import TelegramSender
from .validation import ContractError, get_contracts


def state_get(store: Store, key: str, default=None):
    row = store.conn.execute("SELECT value_json FROM runtime_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def state_set(store: Store, key: str, value):
    store.conn.execute("INSERT INTO runtime_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                       (key, canonical(value)))


def fetch_live(provider_id: str, settings: dict, *, now: datetime, checkpoint=None):
    if settings["adapter"] == "polymarket":
        from .polymarket import fetch
        return fetch(provider_id, settings, now=now, checkpoint=checkpoint)
    return providers.fetch(provider_id, settings, now=now, checkpoint=checkpoint)


def retire_legacy_xoomar_state(store: Store, config: dict):
    """Retire obsolete active pointers after canonical unit/meeting normalization.

    Historical observations, events, deliveries and quota counters are retained.
    Drop the old ETag so a 304 cannot leave only the obsolete representation.
    """
    with store.transaction():
        for provider_id, settings in config["providers"].items():
            if not settings["enabled"] or settings["adapter"] != "xoomar":
                continue
            retired = False
            rows = store.conn.execute("""SELECT s.subject_key,o.body_json FROM subject_state s
                JOIN observations o ON o.observation_id=s.observation_id WHERE o.provider_id=?""", (provider_id,)).fetchall()
            for key, body in rows:
                subject = json.loads(body)["subject"]
                legacy = (subject.get("series_id") == "US.NFP.CHANGE" and subject["scale"] == "thousands"
                          or subject.get("series_id") == "US.FED.TARGET.MIDPOINT"
                          and re.fullmatch(r"[A-Za-z]+ \d{1,2}(?:-\d{1,2})?, \d{4} meeting", subject["reference_period"]))
                if legacy:
                    store.conn.execute("DELETE FROM subject_state WHERE subject_key=?", (key,))
                    retired = True
            if retired:
                store.conn.execute("UPDATE provider_state SET checkpoint_json=NULL,next_poll_at=NULL WHERE provider_id=?", (provider_id,))


def next_provider_poll(store: Store, provider_id: str, settings: dict, now: datetime) -> datetime:
    seconds = settings["poll_interval_seconds"]
    if settings["adapter"] not in {"bls_eci", "bls_macro", "eurostat", "bea", "fed", "ecb", "boe"}:
        return now + timedelta(seconds=seconds)
    # Frequent checks are bounded to known release windows. In particular,
    # the unregistered BLS API permits only 25 queries/day across all series.
    schedule = list(settings["options"].get("schedule", []))
    published = set()
    for row in store.conn.execute("""SELECT o.body_json FROM subject_state s JOIN observations o
        ON o.observation_id=s.observation_id WHERE o.provider_id=? AND o.accepted=1""", (provider_id,)):
        observation = json.loads(row[0])
        subject = observation["subject"]
        due = observation["values"]["scheduled_at"]
        if due:
            schedule.append({"series_ids": [subject["series_id"]],
                             "reference_period": subject["reference_period"], "scheduled_at": due})
        if observation["values"]["actual"] is not None:
            published.add((subject["series_id"], subject["reference_period"]))
    active = any(0 <= (now - instant(item["scheduled_at"])).total_seconds() <= 5400
                 and any((series, item["reference_period"]) not in published
                         for series in item.get("series_ids", ["US.ECI.QOQ"])) for item in schedule)
    target = now + timedelta(seconds=300 if active else seconds)
    future = [instant(item["scheduled_at"]) for item in schedule if now < instant(item["scheduled_at"]) < target]
    return min([target, *future])


def recover_sending(store: Store, now: datetime):
    with store.transaction():
        store.conn.execute("""UPDATE outbox SET status=CASE WHEN attempts>=10 THEN 'dead_letter' ELSE 'ambiguous' END,
            last_error='restart_uncertain',next_attempt_at=CASE WHEN attempts>=10 THEN NULL ELSE ? END
            WHERE delivery_mode='telegram' AND status='sending'""", (utc(now),))


def deliver_outbox(store: Store, sender, *, now: datetime, limit: int = 1, destination: str | None = None,
                   explainer=None) -> int:
    """Claim before network I/O; acknowledge after it. All rows share bot pacing."""
    destination = destination or getattr(sender, "destination", None)
    sent = 0
    for _ in range(limit):
        next_at = state_get(store, "delivery_next_at")
        if next_at and instant(next_at) > now:
            break
        row = store.conn.execute("""SELECT * FROM outbox WHERE delivery_mode='telegram'
            AND status IN ('pending','retry','ambiguous') AND (next_attempt_at IS NULL OR next_attempt_at<=?)
            AND (? IS NULL OR destination=?)
            ORDER BY created_at,rowid LIMIT 1""", (utc(now), destination, destination)).fetchone()
        if row is None:
            break
        attempts = row["attempts"] + 1
        with store.transaction():
            store.conn.execute("UPDATE outbox SET status='sending',attempts=?,sending_started_at=? WHERE outbox_id=?",
                               (attempts, utc(now), row["outbox_id"]))
        # Old persisted jobs remain plain text; newly rendered jobs declare HTML.
        message_text = row["message_text"]
        evaluation = json.loads(row["evaluation_json"])
        message_format = evaluation.get("message_format")
        if explainer is not None and message_format == "HTML" and "llm_status" not in evaluation:
            ev_row = store.conn.execute("SELECT body_json FROM events WHERE event_id=?", (row["event_id"],)).fetchone()
            if ev_row:
                event = json.loads(ev_row[0])
                if explainer.should_explain(event):
                    commentary, used_model, llm_err = explainer.explain(event, evaluation)
                    if commentary:
                        message_text = append_market_impact(message_text, commentary)
                        evaluation["llm_status"] = "enriched"
                        evaluation["llm_model"] = used_model
                    else:
                        evaluation["llm_status"] = llm_err or "llm_empty"
                    with store.transaction():
                        store.conn.execute(
                            "UPDATE outbox SET message_text=?,evaluation_json=? WHERE outbox_id=?",
                            (message_text, canonical(evaluation), row["outbox_id"]),
                        )
        result = sender.send(message_text, parse_mode="HTML") if message_format == "HTML" else sender.send(message_text)
        status = result.status
        if attempts >= 10 and status in {"retry", "ambiguous"}:
            status = "dead_letter"
        delay = max(3, 2 ** min(attempts, 8) + random.uniform(0, 1), result.retry_after_seconds or 0)
        delay = min(300, delay) if result.retry_after_seconds is None else delay
        next_attempt = utc(now + timedelta(seconds=delay)) if status in {"retry", "ambiguous"} else None
        with store.transaction():
            store.conn.execute("""UPDATE outbox SET status=?,next_attempt_at=?,last_error=?,message_id=?,sending_started_at=NULL
                WHERE outbox_id=?""", (status, next_attempt, result.error_code, result.message_id, row["outbox_id"]))
            state_set(store, "delivery_next_at", utc(now + timedelta(seconds=max(3, result.retry_after_seconds or 0))))
            if result.error_code in {"telegram_401", "telegram_403"}:
                state_set(store, "telegram_status", {"ok": False, "error_code": result.error_code, "checked_at": utc(now)})
        sent += 1
        if status != "delivered":
            break
    return sent


class LiveWorker:
    def __init__(self, config: dict, store: Store, *, sender=None, clock=None, fetcher=None, explainer=None):
        self.config, self.store = config, store
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.fetcher = fetcher or fetch_live
        self.contracts = get_contracts()
        self.sender = sender or TelegramSender(*telegram_environment(config))
        self.explainer = explainer if explainer is not None else llm_explainer(config)
        _, chat, topic = telegram_environment(config)
        self.destination = "telegram:" + chat + ":" + (topic or "")
        retire_legacy_xoomar_state(store, config)
        recover_sending(store, self.clock())

    def tick(self, now: datetime | None = None) -> dict:
        explicit_clock = now is not None
        now = now or self.clock()
        report = {"providers": {}, "delivered_attempts": 0}
        with self.store.transaction():
            state_set(self.store, "heartbeat", {"at": utc(now), "mode": "live"})
        chat = state_get(self.store, "telegram_status", {})
        if not chat.get("ok") and (not chat.get("checked_at") or (now-instant(chat["checked_at"])).total_seconds() >= 60):
            chat = {**self.sender.check(), "checked_at": utc(now)}
            with self.store.transaction():
                state_set(self.store, "telegram_status", chat)
        for provider_id, settings in self.config["providers"].items():
            if not settings["enabled"]:
                continue
            with self.store.transaction():
                self.store.conn.execute("INSERT OR IGNORE INTO provider_state(provider_id) VALUES(?)", (provider_id,))
            row = self.store.conn.execute("SELECT * FROM provider_state WHERE provider_id=?", (provider_id,)).fetchone()
            if row["next_poll_at"] and instant(row["next_poll_at"]) > now:
                continue
            date = now.date().isoformat()
            used = row["requests_today"] if row["request_date"] == date else 0
            cost = providers.request_count(settings)
            if used + cost > settings["daily_request_budget"]:
                midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                with self.store.transaction():
                    self.store.conn.execute("UPDATE provider_state SET next_poll_at=?,error='request_budget_exhausted' WHERE provider_id=?", (utc(midnight), provider_id))
                report["providers"][provider_id] = {"error": "request_budget_exhausted"}
                continue
            with self.store.transaction():
                self.store.conn.execute("UPDATE provider_state SET request_date=?,requests_today=?,last_attempt_at=? WHERE provider_id=?",
                                        (date, used+cost, utc(now), provider_id))
            checkpoint = json.loads(row["checkpoint_json"]) if row["checkpoint_json"] else None
            try:
                batch = self.fetcher(provider_id, settings, now=now, checkpoint=checkpoint)
            except (OSError, ValueError, RuntimeError):
                with self.store.transaction():
                    self.store.conn.execute("UPDATE provider_state SET error='provider_fetch_failed',next_poll_at=? WHERE provider_id=?",
                        (utc(next_provider_poll(self.store, provider_id, settings, now)), provider_id))
                report["providers"][provider_id] = {"error": "provider_fetch_failed"}
                continue
            receipt = now if explicit_clock else self.clock()
            diagnostics, accepted, quarantined = [], 0, 0
            with self.store.transaction():
                for envelope in batch.envelopes:
                    self.store.conn.execute("SAVEPOINT live_observation")
                    try:
                        if instant(envelope["observation"]["observed_at"]) > receipt:
                            raise ContractError("future_live_observation")
                        info, reason = _ingest(self.store, self.config, self.contracts, envelope, now=receipt)
                        diagnostics.extend(info)
                        self.store.conn.execute("RELEASE live_observation")
                        accepted += 1
                    except (ContractError, KeyError, TypeError, ValueError) as exc:
                        self.store.conn.execute("ROLLBACK TO live_observation")
                        self.store.conn.execute("RELEASE live_observation")
                        reason = str(exc) if isinstance(exc, ContractError) else "invalid_observation_structure"
                        self.store.conn.execute("INSERT INTO quarantine(reason,body_json,observed_at) VALUES(?,?,?)",
                                                (reason, canonical(envelope), utc(receipt)))
                        quarantined += 1
                self.store.conn.execute("""UPDATE provider_state SET initialized=1,last_success_at=?,next_poll_at=?,
                    error=?,checkpoint_json=? WHERE provider_id=?""", (
                    utc(receipt), utc(next_provider_poll(self.store, provider_id, settings, receipt)),
                    "invalid_observations" if quarantined else None, canonical(batch.checkpoint), provider_id))
            report["providers"][provider_id] = {"observations": accepted, "quarantine": quarantined,
                                               "suppressed": len(diagnostics)}
        current = now if explicit_clock else self.clock()
        check_release_delays(self.store, self.config, self.contracts, now=current)
        if chat.get("ok"):
            report["delivered_attempts"] = deliver_outbox(
                self.store, self.sender, now=current, destination=self.destination, explainer=self.explainer
            )
        last_prune = state_get(self.store, "last_prune_at")
        if last_prune is None or (current - instant(last_prune)).total_seconds() >= 86400:
            self.store.prune_history(current, retention_days=7)
            with self.store.transaction():
                state_set(self.store, "last_prune_at", utc(current))
        with self.store.transaction():
            state_set(self.store, "heartbeat", {"at": utc(current), "mode": "live"})
        report["telegram_ready"] = bool(chat.get("ok"))
        return report
