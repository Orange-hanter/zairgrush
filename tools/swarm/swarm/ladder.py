"""Ступени исполнителя: кем продолжить задачу вместо эскалации (RSF-004).

Только чистые функции: подмену конфига и событие делает loop.
"""
import pathlib
import sys
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import engines  # noqa: E402 — каталог добавлен строкой выше
from verdicts import ESCALATE_MAX, ESCALATE_NONCONV  # noqa: E402

DEFAULT_ROUNDS = 2
# Отказы самого исполнителя; квота, бюджет и настройка стенда сюда не входят.
EXECUTOR_REASONS = frozenset(
    {"no_report", "invalid", "crash", "loop", "silence", "wall_clock"})


def rungs(config: dict[str, Any]) -> list[str]:
    """`executor_ladder`: у каждой ступени префикс движка и модель."""
    value = config.get("executor_ladder", [])
    if not isinstance(value, list):
        msg = 'executor_ladder — список строк вида "claude:sonnet"'
        raise engines.EngineError(msg)
    for item in value:
        prefix, _, model = (item if isinstance(item, str) else "").partition(":")
        if prefix not in engines.ENGINES or not model:
            msg = (f"executor_ladder: ступень {item!r} — нужна строка "
                   f'"<движок>:<модель>"; движки: '
                   f"{', '.join(sorted(engines.ENGINES))}")
            raise engines.EngineError(msg)
    return list(value)


def rounds(config: dict[str, Any]) -> int:
    value = config.get("ladder_rounds", DEFAULT_ROUNDS)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        msg = f"ladder_rounds = {value!r} — нужно целое не меньше 1"
        raise engines.EngineError(msg)
    return value


def check(config: dict[str, Any]) -> None:
    """Все ключи RSF-004 разом: для предупреждения и отказа на старте."""
    rungs(config)
    rounds(config)
    spare = config.get("review_fallback_model", "")
    if not isinstance(spare, str):
        msg = f"review_fallback_model = {spare!r} — нужно имя модели строкой"
        raise engines.EngineError(msg)


def next_rung(config: dict[str, Any], used: int) -> str | None:
    """Следующая неиспользованная ступень; None — список кончился."""
    ladder = rungs(config)
    return ladder[used] if used < len(ladder) else None


def should_escalate(outcome: str | None,
                    exec_failures: list[dict[str, Any]],
                    futile: list[dict[str, Any]],
                    max_futile: int) -> str | None:
    """Причина перейти на ступень или None.

    `outcome` — эскалация по суждению о работе; вердикт blocked вызывающий
    сюда не передаёт: сменой исполнителя он не лечится.
    """
    if outcome == ESCALATE_NONCONV:
        return "nonconvergent"
    if outcome == ESCALATE_MAX:
        return "max_rounds"
    if (futile and len(futile) >= max_futile
            and futile[-1].get("cause") == "executor_failed"
            and futile[-1].get("detail") != "budget_exhausted"):
        return "futile_rounds"
    last = exec_failures[-2:]
    if (len(last) == 2
            and all(f.get("reason") in EXECUTOR_REASONS for f in last)
            and last[1]["round"] - last[0]["round"] == 1):
        return "executor_failed"
    return None
