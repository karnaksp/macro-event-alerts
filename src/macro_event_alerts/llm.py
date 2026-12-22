"""Optional Gemini API commentary for macro release and revision Telegram alerts."""
from __future__ import annotations

from decimal import Decimal
from html import escape
import json
import re
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .render import COUNTRY_LABELS, FORECAST_LABELS, SERIES_LABELS, period_text, value_text

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_RESPONSE_LIMIT = 256 * 1024
_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Callback takes (url, payload, headers, timeout) -> parsed JSON dict.
RequestJSON = Callable[[str, dict, dict[str, str], float], dict]


def _request_json(url: str, payload: dict, headers: dict[str, str], timeout: float) -> dict:
    merged_headers = {
        "Content-Type": "application/json",
        "User-Agent": "macro-event-alerts",
        **headers,
    }
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=merged_headers,
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:
        body = response.read(_RESPONSE_LIMIT + 1)
    if len(body) > _RESPONSE_LIMIT:
        raise ValueError("response_limit")
    return json.loads(body)


def _utf16_len(text: str) -> int:
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in text)


def _truncate_plain(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…" if limit == 1 else ""
    cut = text[: limit - 1]
    # Prefer cutting at a line break, sentence end, or space.
    for sep in ("\n", ". ", " "):
        idx = cut.rfind(sep)
        if idx >= limit // 2:
            cut = cut[: idx + (1 if sep == ". " else 0)]
            break
    return cut.rstrip(" ,;:•-—\n") + "…"


def _sanitize_commentary(raw: str, max_chars: int) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    lines: list[str] = []
    for line in cleaned.split("\n"):
        line = re.sub(r"^\s*#+\s*", "", line)
        line = re.sub(r"^\s*[-*]\s+", "• ", line)
        lines.append(line.strip())
    normalized = "\n".join(lines)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if not normalized:
        return None
    return _truncate_plain(normalized, max_chars)


def build_prompt(event: dict, context: dict) -> str:
    subject = event["subject"]
    payload = event["payload"]
    event_type = event["event_type"]
    series_id = subject["series_id"]
    label = SERIES_LABELS.get(series_id, subject["label"])
    country = COUNTRY_LABELS.get(subject.get("country", ""), subject.get("country", ""))
    period = subject.get("reference_period", "unknown")
    period_str = period_text(period) if period != "unknown" else "не указан источником"

    facts = [
        f"Событие: {event_type}",
        f"Страна/регион: {country} ({subject.get('country', '')})",
        f"Серия: {series_id}",
        f"Показатель: {label}",
        f"Отчётный период: {period_str}",
    ]
    if event_type == "macro.release":
        facts.append(f"Факт: {value_text(payload.get('actual'), subject)}")
        forecast_label = FORECAST_LABELS.get(payload.get("forecast_origin", "unknown"), "Прогноз источника")
        facts.append(f"{forecast_label}: {value_text(payload.get('forecast'), subject)}")
        facts.append(f"Предыдущее: {value_text(payload.get('previous'), subject)}")
        if payload.get("actual") is not None and payload.get("forecast") is not None:
            delta = Decimal(payload["actual"]) - Decimal(payload["forecast"])
            if delta == 0:
                facts.append("Отклонение от прогноза: совпало с прогнозом")
            else:
                direction = "выше" if delta > 0 else "ниже"
                facts.append(f"Отклонение от прогноза: {direction} на {value_text(abs(delta), subject, difference=True)}")
        if context.get("conflicting_source"):
            facts.append(f"Внимание: расхождение с более ранним значением {value_text(context.get('conflicting_actual'), subject)}")
    elif event_type == "macro.revised":
        before = payload.get("before_actual")
        after = payload.get("after_actual")
        facts.append(f"Пересмотр факта: {value_text(before, subject)} -> {value_text(after, subject)}")
        if before is not None and after is not None:
            delta = Decimal(after) - Decimal(before)
            direction = "вверх" if delta > 0 else "вниз"
            facts.append(f"Изменение: {direction} на {value_text(abs(delta), subject, difference=True)}")
    elif event_type == "macro.forecast_changed":
        facts.append(f"Прогноз изменился: {value_text(payload.get('before'), subject)} -> {value_text(payload.get('after'), subject)}")

    facts_block = "\n".join(facts)
    return (
        "Ты краткий макроэкономический аналитик для активного трейдера.\n"
        "Объясни на русском языке, что эта публикация означает для рынков.\n\n"
        "Данные:\n"
        f"{facts_block}\n\n"
        "Строгие правила:\n"
        "1. Опирайся строго на переданные цифры; не выдумывай отсутствующие прогнозы, периоды или конкретные уровни цен.\n"
        "2. Не давай прямых инвестиционных рекомендаций (не пиши «покупайте»/«продавайте»).\n"
        "3. Формат ответа: только простой текст БЕЗ Markdown (** / __ / # / `) и БЕЗ HTML-тегов.\n"
        "4. Структура: 1 короткая вводная строка (суть цифры/сюрприза к прогнозу или прошлому значению), "
        "затем 2–3 коротких пункта, каждый начинается с «• » — влияние на ключевые активы "
        "(валюта/ставки/доходности, акции/risk-on-off, золото/нефть, РФ/MOEX — только те, для которых связь экономически уместна).\n"
        "5. Общий объём: не более 550 символов."
    )


def append_market_impact(message_html: str, commentary: str, *, max_utf16: int = 4096) -> str:
    header = "<b>💡 Что это значит для рынков</b>\n"
    marker = "\n\nПериод:"

    def compose(body: str) -> str:
        block = header + escape(body)
        if marker in message_html:
            return message_html.replace(marker, f"\n\n{block}{marker}", 1)
        return f"{message_html}\n\n{block}"

    combined = compose(commentary)
    if _utf16_len(combined) <= max_utf16:
        return combined
    # Shrink raw commentary before escaping so HTML tags and entities stay intact.
    lo, hi = 0, len(commentary)
    best = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate_body = _truncate_plain(commentary, mid)
        if not candidate_body:
            lo = mid + 1
            continue
        candidate = compose(candidate_body)
        if _utf16_len(candidate) <= max_utf16:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best if best is not None else message_html


def _extract_gemini_text(body: dict) -> str | None:
    if not isinstance(body, dict):
        return None
    candidates = body.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return None
    texts = [part["text"] for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return "\n".join(texts) if texts else None


class GeminiExplainer:
    def __init__(
        self,
        api_key: str,
        *,
        model: str,
        fallback_models: tuple[str, ...] = (),
        event_types: set[str] | frozenset[str] = frozenset({"macro.release", "macro.revised"}),
        timeout_seconds: float = 12.0,
        max_chars: int = 650,
        request: RequestJSON | None = None,
    ):
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("Gemini API key is required")
        models = (model, *fallback_models)
        for name in models:
            if not isinstance(name, str) or not _MODEL_RE.fullmatch(name):
                raise ValueError(f"Invalid Gemini model name: {name!r}")
        self._api_key = api_key.strip()
        self._models = tuple(dict.fromkeys(models))
        self._event_types = frozenset(event_types)
        self._timeout = float(timeout_seconds)
        self._max_chars = int(max_chars)
        self._request = request or _request_json

    def should_explain(self, event: dict) -> bool:
        return (
            event.get("subject", {}).get("kind") == "macro"
            and event.get("event_type") in self._event_types
        )

    def explain(self, event: dict, context: dict) -> tuple[str | None, str | None, str | None]:
        """Return (commentary, used_model, error_code). Never raises or leaks credentials."""
        prompt = build_prompt(event, context)
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400},
        }
        headers = {"x-goog-api-key": self._api_key}
        last_error = "llm_empty"
        for model in self._models:
            url = f"{GEMINI_API_BASE}/{model}:generateContent"
            try:
                body = self._request(url, payload, headers, self._timeout)
            except HTTPError as exc:
                last_error = f"llm_http_{exc.code}"
                continue
            except (TimeoutError, URLError, OSError):
                last_error = "llm_transport_error"
                continue
            except (ValueError, KeyError, TypeError):
                last_error = "llm_invalid_response"
                continue
            except Exception:
                last_error = "llm_error"
                continue
            raw_text = _extract_gemini_text(body)
            commentary = _sanitize_commentary(raw_text, self._max_chars) if raw_text else None
            if commentary:
                return commentary, model, None
            last_error = "llm_empty"
        return None, None, last_error
