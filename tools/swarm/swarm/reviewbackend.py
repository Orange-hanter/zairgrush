"""Один вызов ревьюера на выбранном движке (FAC-002).

Шов между reviewer.review (промпт, разбор вердикта, повтор, метрика) и
тем, КЕМ вердикт выносится. Наружу оба движка отдают ReviewCall.
"""
import pathlib
import sys
from dataclasses import dataclass
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import engines  # noqa: E402 — каталог добавлен строкой выше
from agents_types import AgentsLike  # noqa: E402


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


def run(agents: AgentsLike, engine: str, model: Any, effort: Any,
        prompt_parts: tuple[str, str, str], schema_text: str, batch: bool,
        cap: float | None) -> ReviewCall:
    del engine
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
