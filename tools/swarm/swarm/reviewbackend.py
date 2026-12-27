"""Один вызов ревьюера на выбранном движке (FAC-002).

Шов между reviewer.review (промпт, разбор вердикта, повтор, метрика) и
тем, КЕМ вердикт выносится. Наружу оба движка отдают ReviewCall.
"""
import json
import pathlib
import sys
import time
from dataclasses import dataclass
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import engines  # noqa: E402 — каталог добавлен строкой выше
import modlock  # noqa: E402
import orclient  # noqa: E402
import orconfig  # noqa: E402
import reviewtools  # noqa: E402
from agents_types import AgentsLike  # noqa: E402

log = modlock.load_module("obs").get_logger("reviewbackend")

# Потолок ходов одного вызова: деньги и время ограничены отдельно.
MAX_TURNS = 30


@dataclass
class ReviewCall:
    verdict: Any
    cost_usd: float | None
    cost_unknown: bool
    usage: dict[str, Any]
    terminal_reason: str | None
    run_reason: str
    wall_s: float
    envelope: dict[str, Any] | None
    raw_stream: str
    # Только openrouter: отказ, который не лечится повтором того же
    # запроса: quota | network | credits | auth.
    failure: str | None = None
    message: str = ""


def run(agents: AgentsLike, engine: str, model: Any, effort: Any,
        prompt_parts: tuple[str, str, str], schema_text: str, batch: bool,
        cap: float | None) -> ReviewCall:
    if engine == "openrouter":
        return _openrouter(agents, model, effort, prompt_parts, schema_text,
                           batch, cap)
    return _claude(agents, model, effort, prompt_parts, schema_text, batch, cap)


def _claude(agents: AgentsLike, model: Any, effort: Any,
            prompt_parts: tuple[str, str, str], schema_text: str, batch: bool,
            cap: float | None) -> ReviewCall:
    cmd_tail = [
        "--output-format", "stream-json", "--verbose",
        "--include-partial-messages",
        "--json-schema", schema_text,
        # Пакету — ещё `git show`/`git log`: дифф пакета склеен из
        # нескольких коммитов, и разобрать вклад задачи ревьюер может
        # только по её коммиту. Обычному ревью они не нужны, и его
        # набор инструментов не меняется.
        "--allowedTools", "Read,Grep,Glob,Bash(git diff:*)" + (
            ",Bash(git show:*),Bash(git log:*)" if batch else ""),
        # Потолок вызова — политика денег, а не деталь argv ревьюера.
        # Умолчание $1 жило здесь и срабатывало: «ревьюер обрублен по
        # бюджету» — штатный диагноз петли. В режиме money_bin флага
        # нет вовсе, явно заданный — действует (см. spending.py).
        *(["--max-budget-usd", str(cap)] if cap is not None else []),
        *(["--model", str(model)] if model else []),
        *(["--effort", str(effort)] if effort else [])]
    drv = agents.driver.AgentDriver(
        cwd=str(agents.state.root),
        silence_timeout=agents.config.get("silence_timeout", 600),
        wall_clock_cap=agents.config.get("wall_clock_cap", 1800))
    # Промпт ревьюера (правила + задача + дифф) — самый длинный в петле:
    # в argv он не едет (ARG_MAX, NXT-006), у claude канал — stdin.
    with engines.prompt_delivery("claude", "".join(prompt_parts)) as dlv:
        cmd = ["claude", "-p", *dlv.tokens, *cmd_tail]
        started = drv.start(cmd, parser=agents.driver.parse_claude,
                            stdin_text=dlv.stdin)
        result = started.collect(agents.driver.extract_result_envelope)
    env: dict[str, Any] | None = result.report
    facts = env or {}
    return ReviewCall(
        verdict=facts.get("structured_output"),
        cost_usd=facts.get("total_cost_usd"), cost_unknown=False,
        usage=facts.get("usage") or {},
        terminal_reason=facts.get("terminal_reason"),
        run_reason=result.reason, wall_s=result.wall_s, envelope=env,
        raw_stream=started.raw_stream())


def _failure(status: int) -> str | None:
    if status == 429:
        return "quota"
    if status == 0 or status >= 500:
        return "network"
    if status == 402:
        return "credits"
    # 404 — снятый slug или ни один хост не прошёл политику данных,
    # require_parameters или принудительный tool_choice: это настройка.
    return "auth" if status in (401, 403, 404) else None


def _openrouter(agents: AgentsLike, model: Any, effort: Any,
                prompt_parts: tuple[str, str, str], schema_text: str,
                batch: bool, cap: float | None) -> ReviewCall:
    config = agents.config
    # Все отказы настройки — ДО первого запроса.
    problems = orconfig.validate(config)
    if problems:
        raise engines.EngineError("; ".join(problems))
    if not orconfig.allowed(config):
        msg = ('openrouter.code = "deny": код стенда не отпущен в OpenRouter '
               '— поставьте "allow" или верните review_engine = "claude"')
        raise engines.EngineError(msg)
    slug = str(model or "")
    spec = orconfig.model(config, slug)
    key = orconfig.api_key(config)
    box = reviewtools.Toolbox(pathlib.Path(agents.state.root), key)
    rules_part, task_part, tail_part = prompt_parts
    started = time.monotonic()
    done = orclient.run_tools(
        base_url=orconfig.base_url(config), key=key, model=slug,
        provider=orconfig.provider_object(config, slug),
        reasoning=spec.reasoning or ({"effort": effort} if effort else None),
        max_tokens=spec.max_tokens, system=rules_part,
        # §7.3: дифф и задача чистятся перед отправкой во внешний API.
        user=orclient.redact(task_part + tail_part, key),
        tools=reviewtools.definitions(schema_text, batch),
        handlers=box.handlers(batch), submit_tool=reviewtools.SUBMIT,
        max_turns=MAX_TURNS, max_cost=cap,
        timeout=config.get("wall_clock_cap", 1800),
        estimate=lambda i, o, c: orconfig.cost(spec, i, o, c),
        on_event=lambda event: log.info("ход ревьюера: %s", event))
    error = done.error
    if error is not None:
        terminal, reason = "api_error", "crash"
    elif done.stop == "error":
        terminal, reason = "wall_clock", "wall_clock"
    else:
        terminal = ("budget_exhausted" if done.stop == "max_cost"
                    else done.stop)
        reason = "done"
    message = f"api error: {error}" if error is not None else done.stop
    # Конверт в форме claude: его читают provider_failure и доска.
    envelope = {
        "type": "result", "is_error": error is not None, "result": message,
        "terminal_reason": terminal, "structured_output": done.result,
        "total_cost_usd": done.cost_usd, "usage": done.usage,
    }
    # Ключ из стенограммы, вердикта и текста отказа уже вычищен в orclient.
    return ReviewCall(
        verdict=done.result, cost_usd=done.cost_usd,
        cost_unknown=done.cost_unknown, usage=done.usage,
        terminal_reason=terminal, run_reason=reason,
        wall_s=time.monotonic() - started, envelope=envelope,
        raw_stream="\n".join(json.dumps(m, ensure_ascii=False)
                             for m in done.transcript),
        failure=_failure(error.status) if error is not None else None,
        message=message)
