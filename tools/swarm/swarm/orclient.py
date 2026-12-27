"""Клиент OpenRouter и цикл инструментов поверх Chat Completions (FAC-002).

Только stdlib (urllib, как helpers.py). Модель — недоверенный вход: цикл
ограничен числом ходов, деньгами и временем стены. Ключ не попадает ни в
текст ошибки, ни в цепочку исключений, ни в результат.
"""
import http.client
import json
import math
import pathlib
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import helpers  # noqa: E402 — каталог добавлен строкой выше

# Потолок одного запроса; всего цикла — параметр timeout у run_tools.
REQUEST_TIMEOUT = 600.0
MAX_RESPONSE_BYTES = 8_000_000
# Ход с тысячей вызовов — способ занять процесс и раздуть контекст.
MAX_CALLS_PER_TURN = 32

Handler = Callable[[dict[str, Any]], str]


def redact(text: str, key: str) -> str:
    """Свой ключ — дословной заменой, чужие секреты — общим фильтром."""
    if key:
        text = text.replace(key, "[REDACTED]")
    return helpers.scrub(text)


class OrError(Exception):
    """Отказ OpenRouter. status 0 — сеть или таймаут, ответа нет."""

    def __init__(self, status: int, message: str,
                 retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.retry_after = retry_after


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib переносит Authorization на адрес перенаправления."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _read(resp: Any, deadline: float) -> bytes:
    """Тело с общим потолком: таймаут сокета не ловит ответ по капле."""
    chunks: list[bytes] = []
    size = 0
    while chunk := resp.read1(65536):
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise OrError(0, "ответ больше допустимого")
        if time.monotonic() > deadline:
            raise OrError(0, "таймаут чтения ответа")
    return b"".join(chunks)


def _retry_after(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def chat(base_url: str, key: str, body: dict[str, Any],
         timeout: float) -> dict[str, Any]:
    """POST {base_url}/chat/completions. Любой отказ — OrError."""
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        req = urllib.request.Request(  # noqa: S310 — схему проверяет orconfig
            f"{base_url.rstrip('/')}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"})
        with opener.open(req, timeout=timeout) as resp:
            parsed = json.loads(_read(resp, deadline))
    except urllib.error.HTTPError as e:
        try:
            detail = e.read(4000).decode("utf-8", "replace")
        except (OSError, http.client.HTTPException):
            detail = str(e.reason)
        # Вычистить ДО обрезки: обрубок ключа фильтр уже не узнает.
        raise OrError(e.code, redact(detail, key)[:300],
                      _retry_after(e.headers.get("Retry-After"))) from None
    except (OSError, http.client.HTTPException) as e:
        raise OrError(0, redact(f"{type(e).__name__}: {e}", key)[:300]) from None
    except ValueError as e:
        # Текст ValueError может цитировать заголовок с ключом.
        raise OrError(0, f"ответ или запрос не разобран: "
                         f"{type(e).__name__}") from None
    if not isinstance(parsed, dict):
        raise OrError(0, "ответ не объект")
    # Отказ хоста OpenRouter отдаёт и телом с кодом 200.
    error = parsed.get("error")
    if error:
        info = error if isinstance(error, dict) else {"message": error}
        code = info.get("code")
        raise OrError(code if isinstance(code, int) else 0,
                      redact(str(info.get("message")), key)[:300])
    return parsed


@dataclass
class ToolRun:
    result: Any = None
    cost_usd: float = 0.0
    cost_unknown: bool = False
    usage: dict[str, int] = field(default_factory=lambda: {
        "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0})
    turns: int = 0
    stop: str = "max_turns"
    transcript: list[dict[str, Any]] = field(default_factory=list)
    # Отказ, оборвавший цикл. stop="error" без него — вышло время стены.
    # Поле, а не исключение: оплаченные ходы и стенограмма не теряются.
    error: OrError | None = None


def _count(value: Any) -> int:
    return value if isinstance(value, int) else 0


def _account(run: ToolRun, usage: Any) -> None:
    usage = usage if isinstance(usage, dict) else {}
    cost = usage.get("cost")
    if (isinstance(cost, int | float) and not isinstance(cost, bool)
            and math.isfinite(cost) and cost >= 0):
        run.cost_usd += cost
    else:
        run.cost_unknown = True
    details = usage.get("prompt_tokens_details")
    cached = _count(details.get("cached_tokens")
                    if isinstance(details, dict) else None)
    run.usage["input_tokens"] += max(_count(usage.get("prompt_tokens")) - cached, 0)
    run.usage["output_tokens"] += _count(usage.get("completion_tokens"))
    run.usage["cache_read_input_tokens"] += cached


def _arguments(call: dict[str, Any], key: str) -> Any:
    function = call.get("function")
    raw = function.get("arguments") if isinstance(function, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw.replace(key, "[REDACTED]") if key else raw)
    except (ValueError, RecursionError):
        return None


def run_tools(*, base_url: str, key: str, model: str,
              provider: dict[str, Any], reasoning: dict[str, Any] | None,
              max_tokens: int, system: str, user: str,
              tools: list[dict[str, Any]], handlers: dict[str, Handler],
              submit_tool: str, max_turns: int, max_cost: float | None,
              timeout: float,
              on_event: Callable[[dict[str, Any]], None]) -> ToolRun:
    """Цикл: запрос -> вызовы инструментов -> ... -> submit_tool."""
    run = ToolRun()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user}]
    run.transcript = messages
    deadline = time.monotonic() + timeout
    forced = False
    for turn in range(1, max_turns + 1):
        if max_cost is not None and run.cost_usd >= max_cost:
            run.stop = "max_cost"
            return run
        left = deadline - time.monotonic()
        if left <= 0:
            run.stop = "error"
            return run
        body: dict[str, Any] = {
            "model": model, "messages": messages, "tools": tools,
            "provider": provider, "max_tokens": max_tokens,
            "usage": {"include": True}}
        if reasoning:
            body["reasoning"] = reasoning
        if forced or turn == max_turns:
            body["tool_choice"] = {"type": "function",
                                   "function": {"name": submit_tool}}
        try:
            reply = chat(base_url, key, body, min(left, REQUEST_TIMEOUT))
        except OrError as e:
            # Без ответа запрос всё равно мог быть оплачен.
            run.cost_unknown |= e.status == 0 or e.status >= 500
            run.stop, run.error = "error", e
            return run
        _account(run, reply.get("usage"))
        run.turns = turn
        choices = reply.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            run.stop, run.error = "error", OrError(0, "в ответе нет сообщения")
            return run
        # Целиком и без изменений: без reasoning_details DeepSeek отвечает 400.
        messages.append(message)
        raw_calls = message.get("tool_calls")
        calls = [c for c in raw_calls if isinstance(c, dict)] \
            if isinstance(raw_calls, list) else []
        on_event({"turn": turn, "tool_calls": len(calls),
                  "cost_usd": run.cost_usd})
        submitted = False
        for index, call in enumerate(calls):
            function = call.get("function")
            name = str(function.get("name")) if isinstance(function, dict) else ""
            args = _arguments(call, key)
            if name == submit_tool:
                if not submitted:
                    run.result, submitted = args, True
                out = "принято"
            elif index >= MAX_CALLS_PER_TURN or time.monotonic() > deadline:
                out = "отказ: лимит вызовов хода или времени"
            elif name not in handlers:
                out = "отказ: такого инструмента нет"
            elif not isinstance(args, dict):
                out = "отказ: аргументы — не JSON-объект"
            else:
                out = handlers[name](args)
            messages.append({"role": "tool", "tool_call_id": call.get("id"),
                             "content": out})
        if submitted:
            run.stop = "submitted"
            return run
        if forced:
            run.stop = "no_submit"
            return run
        if not calls:
            forced = True
            messages.append({"role": "user",
                             "content": f"Call the `{submit_tool}` tool now."})
    return run
