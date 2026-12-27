"""Git-страж исполнителя (FAC-005): хук `reference-transaction`.

Deny-правила CLI префиксные: `git -C . commit` и `sh -c "git commit"` мимо
них проходят. Хук отклоняет любую смену ссылок в репозитории стенда, каким
бы путём её ни запросили (`--no-verify` его не пропускает), а чужие
репозитории, созданные тестами, не трогает. Подключается только окружением
процесса исполнителя: коммиты оркестратора и гейт его не видят.

ПРЕДЕЛЫ.
- Защищена только история. `git reset --hard` отклонён, но правка в рабочем
  дереве после него пропала — поэтому deny-списки движков остаются.
- Агент может снять переменные: это защита от случайности, не песочница.
- Переключение HEAD на существующую ветку хук не видит; в другом дереве того
  же репозитория (у него свой gitdir) коммит проходит.
- `core.hooksPath` из окружения старше конфига: собственные хуки репозиториев
  в процессе исполнителя не запускаются.
- Нужен git 2.28+: старый хук этого имени не зовёт.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
from collections.abc import Mapping  # noqa: TC003 — плоские модули без TYPE_CHECKING
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import modlock  # noqa: E402

log = modlock.load_module("obs").get_logger("gitguard")

HOOK = """#!/bin/sh
[ "$1" = prepared ] || exit 0
d=$(git rev-parse --absolute-git-dir 2>/dev/null)
[ "$d" = "$SWARM_GUARD_GITDIR" ] || exit 0
echo "swarm: git history is read-only for the agent" >&2
exit 1
"""

# Каталоги состояния, о которых уже сказано в журнале в этом процессе.
_announced: set[pathlib.Path] = set()


def install(state_dir: str | pathlib.Path) -> pathlib.Path:
    """Каталог хуков в состоянии петли. Пишется заново на каждый вызов:
    файл лежит там, где агент может его испортить. Замена атомарна — два
    плеча дуэли не увидят половину скрипта."""
    hooks = pathlib.Path(state_dir).resolve() / "guard" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=hooks, delete=False) as f:
        f.write(HOOK)
    tmp = pathlib.Path(f.name)
    tmp.chmod(0o755)
    tmp.replace(hooks / "reference-transaction")
    return hooks


def env(work_root: str | pathlib.Path, hooks_dir: str | pathlib.Path,
        inherited: Mapping[str, str | None] | None = None) -> dict[str, str]:
    """`inherited` — окружение процесса, если оно не равно нашему."""
    gitdir = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"], cwd=work_root,
        capture_output=True, text=True, check=True, timeout=30).stdout.strip()
    # Дописываем после настроек оператора, а не затираем их.
    base = os.environ if inherited is None else inherited
    n = int(base.get("GIT_CONFIG_COUNT") or 0)
    return {
        "GIT_CONFIG_COUNT": str(n + 1),
        f"GIT_CONFIG_KEY_{n}": "core.hooksPath",
        f"GIT_CONFIG_VALUE_{n}": str(hooks_dir),
        "SWARM_GUARD_GITDIR": gitdir,
    }


def for_call(state: Any, config: dict[str, Any],
             work_root: str | pathlib.Path,
             inherited: Mapping[str, str | None] | None = None,
             ) -> dict[str, str]:
    """Добавка к окружению одного вызова исполнителя; пусто — без стража."""
    if config.get("git_guard", True) is False:
        return {}
    try:
        hooks = install(state.dir)
        out = env(work_root, hooks, inherited)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log.warning("git-страж не установлен, работаем без него", exc_info=True)
        state.log("guard_failed", reason=str(e)[:300])
        return {}
    if state.dir not in _announced:
        _announced.add(state.dir)
        state.log("guard_installed", hooks=str(hooks))
    return out
