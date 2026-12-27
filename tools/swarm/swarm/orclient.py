"""Клиент OpenRouter и цикл инструментов поверх Chat Completions (FAC-002).

Только stdlib (urllib, как helpers.py). Модель — недоверенный вход: цикл
ограничен числом ходов, деньгами и временем стены. Ключ не попадает ни в
текст ошибки, ни в цепочку исключений, ни в результат. Вычищается уже
РАЗОБРАННОЕ (в сыром JSON ключ бывает записан экранированно), и только
то, что покидает модуль: история запросов уходит модели как есть.
"""
import contextlib
import http.client
import json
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
# Цена по счётчикам: (вход без кэша, выход, чтение кэша) -> доллары.
Estimate = Callable[[int, int, int], float]


def redact(text: str, key: str) -> str:
    """Свой ключ — дословной заменой, чужие секреты — общим фильтром."""
    if key:
        text = text.replace(key, "[REDACTED]")
    return helpers.scrub(text)


def strip_key(value: Any, key: str, depth: int = 0) -> Any:
    """Копия разобранного JSON без ключа — и в ключах объектов, и в значениях."""
    if depth > 100:
        return "[REDACTED]"
    if isinstance(value, str):
        return value.replace(key, "[REDACTED]") if key else value
    if isinstance(value, dict):
        return {strip_key(k, key, depth + 1): strip_key(v, key, depth + 1)
                for k, v in value.items()}
    if isinstance(value, list):
        return [strip_key(v, key, depth + 1) for v in value]
    return value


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


def _read(resp: Any, deadline: float, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    """Тело с общим потолком: таймаут сокета не ловит ответ по капле.

    Читает не больше limit + 1 байта: лишний байт — признак обрезки.
    """
    chunks: list[bytes] = []
    size = 0
    while size <= limit and (chunk := resp.read1(min(65536, limit + 1 - size))):
        chunks.append(chunk)
        size += len(chunk)
        if time.monotonic() > deadline:
            raise OrError(0, "таймаут чтения ответа")
    return b"".join(chunks)


def _error_text(detail: bytes, reason: str, key: str) -> str:
    """Тело отказа: разобрать, вычистить и только потом обрезать.

    Неразобранное тело (обрезанное, HTML) не цитируется: в нём
    экранированный ключ текстовой заменой не найти.
    """
    try:
        parsed = strip_key(json.loads(detail), key)
    except (ValueError, RecursionError):
        return redact(reason, key)[:300]
    # 600: «No endpoints found …» называет убравший хост фильтр в конце.
    return redact(json.dumps(parsed, ensure_ascii=False), key)[:600]


def _retry_after(value: str | None) -> float | None:
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _request(url: str, key: str, body: dict[str, Any] | None,
             timeout: float) -> dict[str, Any]:
    """POST с телом, GET без него. Любой отказ — OrError."""
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        req = urllib.request.Request(  # noqa: S310 — схему проверяет orconfig
            url, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"})
        with opener.open(req, timeout=timeout) as resp:
            data = _read(resp, deadline)
            if len(data) > MAX_RESPONSE_BYTES:
                raise OrError(0, "ответ больше допустимого")
            parsed = json.loads(data)
    except urllib.error.HTTPError as e:
        detail = b""
        with contextlib.suppress(OrError, OSError, http.client.HTTPException):
            detail = _read(e, deadline, 4000)[:4000]
        raise OrError(e.code, _error_text(detail, str(e.reason), key),
                      _retry_after(e.headers.get("Retry-After"))) from None
    except (OSError, http.client.HTTPException) as e:
        raise OrError(0, redact(f"{type(e).__name__}: {e}", key)[:300]) from None
    except (ValueError, RecursionError) as e:
        # Текст ValueError может цитировать заголовок с ключом.
        raise OrError(0, f"ответ или запрос не разобран: "
                         f"{type(e).__name__}") from None
    if not isinstance(parsed, dict):
        raise OrError(0, "ответ не объект")
    # Отказ хоста OpenRouter отдаёт и телом с кодом 200.
    error = parsed.get("error")
    if error:
        info = strip_key(error if isinstance(error, dict)
                         else {"message": error}, key)
        code = info.get("code")
        raise OrError(code if isinstance(code, int) else 0,
                      redact(str(info.get("message")), key)[:600])
    return parsed


def chat(base_url: str, key: str, body: dict[str, Any],
         timeout: float) -> dict[str, Any]:
    """POST {base_url}/chat/completions. Любой отказ — OrError."""
    return _request(f"{base_url.rstrip('/')}/chat/completions", key, body,
                    timeout)


def key_info(base_url: str, key: str, timeout: float = 30.0) -> dict[str, Any]:
    """GET {base_url}/key (бесплатный): usage, limit, limit_remaining.

    Только эти три поля: в ответе есть ещё метка с частью ключа.
    """
    parsed = _request(f"{base_url.rstrip('/')}/key", key, None, timeout)
    data = parsed.get("data", parsed)
    out: dict[str, Any] = {}
    for name in ("usage", "limit", "limit_remaining"):
        value = data.get(name) if isinstance(data, dict) else None
        # NaN не проходит сравнение; остаток бывает отрицательным.
        ok = (isinstance(value, int | float) and not isinstance(value, bool)
              and -1e12 < value < 1e12)
        out[name] = value if ok else None
    if out["usage"] is None:
        raise OrError(0, "в ответе /key нет usage")
    return out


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


def _number(value: Any, kinds: type | tuple[type, ...]) -> bool:
    """Конечное неотрицательное число от провайдера. NaN не проходит ни одно
    сравнение, bool — тоже int, а 10**400 роняет арифметику."""
    if isinstance(value, bool) or not isinstance(value, kinds):
        return False
    number: Any = value
    return bool(0 <= number <= 1e9)


def _counts(usage: dict[str, Any]) -> tuple[int, int, int] | None:
    """(вход без кэша, выход, чтение кэша) или None, если счётчики негодны."""
    prompt: Any = usage.get("prompt_tokens")
    completion: Any = usage.get("completion_tokens")
    details = usage.get("prompt_tokens_details")
    cached: Any = details.get("cached_tokens") if isinstance(details, dict) else None
    cached = 0 if cached is None else cached
    if not (_number(prompt, int) and _number(completion, int)
            and _number(cached, int) and prompt > 0 and cached <= prompt):
        return None
    return prompt - cached, completion, cached


def _account(run: ToolRun, usage: Any, chars: int, max_tokens: int,
             estimate: Estimate) -> None:
    """Учесть ход. Без годной usage.cost пишется оценка: ноль отключал бы
    потолок."""
    usage = usage if isinstance(usage, dict) else {}
    counts = _counts(usage)
    if counts is not None:
        run.usage["input_tokens"] += counts[0]
        run.usage["output_tokens"] += counts[1]
        run.usage["cache_read_input_tokens"] += counts[2]
    cost = usage.get("cost")
    if _number(cost, (int, float)):
        run.cost_usd += cost
        return
    run.cost_unknown = True
    # Без счётчиков: 3 символа на токен на входе, потолок на выходе.
    run.cost_usd += estimate(*(counts or (chars // 3, max_tokens, 0)))


def _arguments(call: dict[str, Any], key: str) -> Any:
    function = call.get("function")
    raw = function.get("arguments") if isinstance(function, dict) else None
    if not isinstance(raw, str):
        return None
    try:
        return strip_key(json.loads(raw), key)
    except (ValueError, RecursionError):
        return None


def run_tools(*, base_url: str, key: str, model: str,
              provider: dict[str, Any], reasoning: dict[str, Any] | None,
              max_tokens: int, system: str, user: str,
              tools: list[dict[str, Any]], handlers: dict[str, Handler],
              submit_tool: str, max_turns: int, max_cost: float | None,
              timeout: float, estimate: Estimate,
              on_event: Callable[[dict[str, Any]], None]) -> ToolRun:
    """Цикл: запрос -> вызовы инструментов -> ... -> submit_tool."""
    run = ToolRun()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user}]
    deadline = time.monotonic() + timeout
    forced = False
    for turn in range(1, max_turns + 1):
        if max_cost is not None and run.cost_usd >= max_cost:
            run.stop = "max_cost"
            break
        left = deadline - time.monotonic()
        if left <= 0:
            run.stop = "error"
            break
        body: dict[str, Any] = {
            "model": model, "messages": messages, "tools": tools,
            "provider": provider, "max_tokens": max_tokens,
            "usage": {"include": True}}
        if reasoning:
            body["reasoning"] = reasoning
        if forced or turn == max_turns:
            body["tool_choice"] = {"type": "function",
                                   "function": {"name": submit_tool}}
        chars = len(json.dumps(body, ensure_ascii=False))
        try:
            reply = chat(base_url, key, body, min(left, REQUEST_TIMEOUT))
        except OrError as e:
            # Без ответа запрос всё равно мог быть оплачен.
            run.cost_unknown |= e.status == 0 or e.status >= 500
            run.stop, run.error = "error", e
            break
        _account(run, reply.get("usage"), chars, max_tokens, estimate)
        run.turns = turn
        choices = reply.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            run.stop, run.error = "error", OrError(0, "в ответе нет сообщения")
            break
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
            break
        if forced:
            run.stop = "no_submit"
            break
        if not calls:
            forced = True
            messages.append({"role": "user",
                             "content": f"Call the `{submit_tool}` tool now."})
    run.transcript = strip_key(messages, key)
    return run
