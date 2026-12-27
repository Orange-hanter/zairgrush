"""Реестр находок задачи (RSF-011): `.swarm/findings/<task>.jsonl`.

Без него неисправленные находки одобренной задачи остаются только в сырых
вердиктах. Сопоставление — по fid, без модели: переформулированная находка
закроет старую запись и откроет новую, число открытых при этом верно.
"""
import hashlib
import json
import logging
import pathlib
import sys
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import pathsafe  # noqa: E402 — каталог добавлен строкой выше
import state as state_mod  # noqa: E402

log = logging.getLogger(__name__)

OPEN = ("open", "carried")
SERIOUS = ("blocker", "major")


def fid(finding: dict[str, Any]) -> str:
    key = "\0".join(
        " ".join(str(finding.get(k) or "").lower().split())
        for k in ("file", "category", "issue"))
    return hashlib.sha1(key.encode("utf-8"), usedforsecurity=False
                        ).hexdigest()[:10]


def _rank(severity: Any) -> int:
    return {"blocker": 3, "major": 2, None: 0}.get(severity, 1)


def _diffs(row: dict[str, Any]) -> dict[str, Any]:
    """Отпечатки диффов, на которых находку назвали, с худшей тяжестью."""
    value = row.get("diffs")
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, str)}


def _rel(task_id: Any) -> str:
    name = pathsafe.safe_filename(task_id)
    if name != str(task_id):
        # 'a/b' и 'a_b' не должны делить один реестр.
        name += "-" + pathsafe.short_digest(task_id)
    return f"findings/{name}.jsonl"


def _read(path: pathlib.Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and isinstance(row.get("fid"), str):
            rows.append(row)
    return rows


def task_rows(state: Any, task_id: Any) -> list[dict[str, Any]]:
    """Записи задачи с диска. Петля читает их один раз, до исполнителя:
    файл ему доступен на запись, и дальше источник — память петли."""
    return _read(state.dir / _rel(task_id))


def load(state: Any) -> list[dict[str, Any]]:
    """Записи всех задач."""
    return [row for path in sorted((state.dir / "findings").glob("*.jsonl"))
            for row in _read(path)]


def _write(state: Any, task_id: Any, rows: list[dict[str, Any]]) -> None:
    rel = _rel(task_id)
    if pathsafe.escapes_root(state.dir, rel):
        log.warning("реестр находок не записан: путь выходит за пределы "
                    "каталога", extra={"swarm_task": str(task_id)})
        return
    path = state.dir / rel
    path.parent.mkdir(exist_ok=True)
    state_mod._atomic_write(path, "".join(  # noqa: SLF001 — та же запись, что у очереди
        json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def update(state: Any, task: dict[str, Any], known: list[dict[str, Any]],
           verdict: dict[str, Any],
           suppressed: list[dict[str, Any]], round_no: int, diff_sha: str,
           confirming: bool, model: str | None) -> list[dict[str, Any]]:
    """Свести вердикт раунда с записями задачи `known`; вернуть все."""
    rows = {r["fid"]: dict(r) for r in known}
    seen: set[str] = set()
    raw = verdict.get("findings")
    for group, found in (("waived", suppressed),
                         ("open", raw if isinstance(raw, list) else [])):
        for f in found:
            if not isinstance(f, dict):
                continue
            key = fid(f)
            seen.add(key)
            row = rows.setdefault(key, {"fid": key, "task": task["id"],
                                        "round": round_no})
            # Код тот же — смягчение тяжести есть мнение, а не исправление.
            diffs = _diffs(row)
            severity = max(diffs.get(diff_sha), f.get("severity"), key=_rank)
            row.update(
                {k: f.get(k) for k in ("category", "file", "line", "issue",
                                       "suggestion", "confidence")},
                # blocker политикой не снимается (verdicts.apply_policies).
                status="open" if severity == "blocker" else group,
                severity=severity, model=model, closed_round=None,
                diffs={**diffs, diff_sha: severity})
            if isinstance(f.get("intent"), bool):
                row["intent"] = f["intent"]
    for key, row in rows.items():
        if key in seen:
            continue
        diffs = _diffs(row)
        if diff_sha in diffs:
            # Находка стоит на этом коде: молчание ревьюера её не закрывает,
            # а откат к нему возвращает закрытую и прежнюю тяжесть.
            if row.get("status") != "waived" or diffs[diff_sha] == "blocker":
                row.update(status="open", closed_round=None,
                           severity=diffs[diff_sha])
        elif (row.get("status") in OPEN and not confirming
                and verdict.get("verdict") != "blocked"):
            row.update(status="fixed", closed_round=round_no)
    if rows:
        _write(state, task["id"], list(rows.values()))
    return list(rows.values())


def carry(state: Any, task: dict[str, Any],
          rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Открытые находки закрываемой задачи уходят в carried."""
    left = [r for r in rows if r.get("status") in OPEN]
    if left:
        for r in left:
            r["status"] = "carried"
        _write(state, task["id"], rows)
    return left
