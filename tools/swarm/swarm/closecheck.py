"""Сверка приёмки по пунктам перед закрытием задачи (RSF-012, ключ
`acceptance_check`).

Пункты `task["acceptance"]` нумерует оркестратор: A1, A2, … Отметки
ревьюера и отчёт исполнителя сравниваются здесь: ревьюер отчёта не видит.
При выключенном ключе ни промпты, ни схемы не меняются. Реестр находок
(findings.py) от ключа не зависит.
"""
import json
import pathlib
import re
import sys
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import findings as ledger  # noqa: E402 — каталог добавлен строкой выше
import pathsafe  # noqa: E402
from verdicts import classify_findings, item_id  # noqa: E402

# Порядок — от строгой отметки к мягкой: при повторе id побеждает строгая.
MET = ("no", "unverifiable", "yes")

# Поля схем живут здесь, а не в файлах: при выключенном ключе модель обязана
# получить файл схемы побайтно прежним.
_EVIDENCE = {"type": "string"}
_SCHEMA_ITEMS: dict[str, dict[str, Any]] = {
    "verdict": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "met": {"type": "string", "enum": ["yes", "no", "unverifiable"]},
            "evidence": _EVIDENCE,
            "note": {"type": "string"},
        },
        "required": ["id", "met"],
        "additionalProperties": False,
    },
    "report": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "status": {"type": "string",
                       "enum": ["met", "not_met", "partial"]},
            "evidence": _EVIDENCE,
        },
        "required": ["id", "status"],
        "additionalProperties": False,
    },
}

# Имя теста без пути: test_x, TestFoo, TestClass.test_x[param].
_TEST_NAME = re.compile(r"(?:\w+\.)*[Tt]est\w*(?:\[.*\])?")
# Хвост после пути: `::test_x`, `:12`, `:12-20`, `#L12`.
_LOCATION = re.compile(r"(::.*|:\d[\d:-]*|#L\d.*|:)$")


def enabled(config: dict[str, Any]) -> bool:
    # Только булев true: строка "false" из toml не должна включать проверку.
    return config.get("acceptance_check") is True


def items(task: dict[str, Any]) -> list[tuple[str, str]]:
    """Пункты приёмки с id."""
    return [(f"A{n}", str(a))
            for n, a in enumerate(task.get("acceptance") or [], 1)]


def undeclared(config: dict[str, Any], task: dict[str, Any],
               report: Any) -> list[str]:
    """id пунктов, о которых исполнитель годной отметки не дал."""
    if not enabled(config):
        return []
    raw = report.get("acceptance") if isinstance(report, dict) else None
    named = {item_id(d.get("id")) for d in (raw if isinstance(raw, list) else [])
             if isinstance(d, dict)
             and d.get("status") in ("met", "not_met", "partial")}
    return [key for key, _ in items(task) if key not in named]


def declared_unmet(config: dict[str, Any], task: dict[str, Any],
                   report: Any) -> list[str]:
    """id пунктов, о невыполнении которых заявил сам исполнитель."""
    if not enabled(config):
        return []
    raw = report.get("acceptance") if isinstance(report, dict) else None
    named = {item_id(d.get("id")) for d in (raw if isinstance(raw, list) else [])
             if isinstance(d, dict) and d.get("status") in ("not_met", "partial")}
    return [key for key, _ in items(task) if key in named]


def extend_schema(text: str, kind: str) -> str:
    schema = json.loads(text)
    schema["properties"]["acceptance"] = {
        "type": "array", "items": _SCHEMA_ITEMS[kind]}
    return json.dumps(schema, ensure_ascii=False, indent=2)


def executor_block() -> str:
    return """
## Acceptance report
The same JSON object MUST also carry `acceptance`: one entry for EVERY item id
above, {"id": "A1", "status": "met | not_met | partial",
"evidence": "path:line or test name"}. `not_met` and `partial` are honest
answers: report them as they are, do not bend the work or the report to say met.
"""


def reviewer_block(task: dict[str, Any]) -> str:
    text = """
## Acceptance check
Fill `acceptance` with one entry for EVERY item id above: {"id", "met":
"yes | no | unverifiable", "evidence", "note"}. `yes` requires evidence that
points to code or a test in the repository (`path:line` or a test name). What
cannot be established by reading is `unverifiable`, never `yes`.
If the diff edits an existing test, list every removed or weakened assertion and
judge whether the acceptance justifies it; an unjustified one is a finding with
severity=major, category=tests.
"""
    dropped = [d for d in task.get("dropped_acceptance") or []
               if isinstance(d, dict)]
    if dropped:
        text += ("\n## Dropped by the planner\n" + "\n".join(
            f"- {d.get('text')} (reason: {d.get('reason')})" for d in dropped)
            + "\nDo not require these items, but report as a finding any item "
              "dropped without grounds.\n")
    return text


def _marks(verdict: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Отметки вердикта по id; форма не гарантирована (salvage, openrouter)."""
    raw = verdict.get("acceptance")
    found: dict[str, dict[str, Any]] = {}
    for m in raw if isinstance(raw, list) else []:
        if not isinstance(m, dict) or m.get("met") not in MET:
            continue
        key = item_id(m.get("id"))
        if key not in found or MET.index(m["met"]) < MET.index(found[key]["met"]):
            found[key] = m
    return found


def _evidence(state: Any, evidence: Any) -> tuple[bool, str]:
    """(есть ли на что сослаться, путь файла для находки)."""
    words = str(evidence or "").split()
    if not words:
        return False, ""
    token = words[0].strip("`'\",;()")
    root = pathlib.Path(state.root)
    if _TEST_NAME.fullmatch(token):
        # Имя обязано быть в репозитории: выдуманный тест — не доказательство.
        name = token.partition("[")[0].rpartition(".")[2]
        return state.git("grep", "-q", "--untracked", "-wF",
                         "-e", name, "--", ".",
                         ":(exclude).swarm").returncode == 0, ""
    rel = _LOCATION.sub("", token)
    try:
        # Строка пришла от модели: за корень репозитория не выходим.
        if not pathsafe.escapes_root(root, rel) and (root / rel).is_file():
            return True, rel
    except (OSError, ValueError, RuntimeError):
        return False, ""
    return False, ""


def _number(value: Any, default: float) -> float:
    ok = isinstance(value, int | float) and not isinstance(value, bool)
    return float(value) if ok else default


def on_verdict(loop: Any, task: dict[str, Any], verdict: dict[str, Any],
               report: Any, iteration: int, was_confirmation: bool, *,
               diff_sha: str, rounds_left: int,
               suppressed: list[dict[str, Any]]) -> dict[str, Any]:
    """Вердикт после сверки приёмки и реестра находок.

    Одобрение с открытой major/blocker — не одобрение; по открытым minor
    возможна доводка (`polish: true`).
    """
    result = _check_acceptance(loop, task, verdict, report, iteration)
    # Метка только наша: из ответа модели она отключала бы несходимость.
    result = {k: v for k, v in result.items() if k != "polish"}
    records = loop.finding_rows = ledger.update(
        loop.state, task, loop.finding_rows, result, suppressed, iteration, diff_sha,
        was_confirmation,
        (getattr(loop.agents, "last_tuning", None) or {}).get("model"))
    if result.get("verdict") != "approve":
        return result
    open_rows = [r for r in records if r.get("status") == "open"]
    serious = [r for r in open_rows if r.get("severity") in ledger.SERIOUS]
    if serious:
        loop.state.log("open_major_blocks", task=task["id"], round=iteration,
                       count=len(serious))
        return dict(result, verdict="request_changes", findings=serious)
    limit = _number(loop.config.get("minor_fix_rounds"), 0)
    if was_confirmation or loop.polish_rounds >= limit or rounds_left <= 0:
        return result
    floor = _number(loop.config.get("minor_fix_min_confidence"), 0.7)
    _, mechanical = classify_findings(open_rows)
    sure = [r for r in mechanical
            if _number(r.get("confidence"), -1.0) >= floor]
    if not sure:
        return result
    loop.polish_rounds += 1
    loop.state.log("polish_round", task=task["id"], round=iteration,
                   count=len(sure))
    return dict(result, verdict="request_changes", findings=sure, polish=True)


def _check_acceptance(loop: Any, task: dict[str, Any],
                      verdict: dict[str, Any], report: Any,
                      iteration: int) -> dict[str, Any]:
    """Отметки проверены, невыполненное — не approve."""
    if not enabled(loop.config):
        return verdict
    texts = dict(items(task))
    marks = {k: v for k, v in _marks(verdict).items() if k in texts}
    files: dict[str, str] = {}
    for key, mark in marks.items():
        ok, files[key] = _evidence(loop.state, mark.get("evidence"))
        if mark["met"] == "yes" and not ok:
            marks[key] = dict(mark, met="unverifiable")
            loop.state.log("acceptance_evidence_missing", task=task["id"],
                           round=iteration, item=key,
                           evidence=str(mark.get("evidence") or "")[:200])

    silent = undeclared(loop.config, task, report)
    if silent:
        # Не стоп: отметка ревьюера независима и обязательна. Но молчание
        # исполнителя — не «выполнено», и в журнале это видно.
        loop.state.log("acceptance_undeclared", task=task["id"],
                       round=iteration, items=silent)
    added: list[dict[str, Any]] = []
    if verdict.get("verdict") == "approve":
        unmet = [k for k in texts if marks.get(k, {}).get("met") == "no"]
        if unmet:
            loop.state.log("acceptance_unmet", task=task["id"],
                           round=iteration, items=unmet)
        added = [{"severity": "major", "category": "correctness",
                  "file": files.get(k, ""), "confidence": 1.0,
                  "issue": f"пункт приёмки {k} не выполнен: {texts[k]}"}
                 for k in unmet]
        # intent: невыполнение, заявленное самим исполнителем, решает
        # оператор, а не очередной раунд и не тихое закрытие.
        added += [{"severity": "major", "category": "scope", "file": "",
                   "confidence": 1.0, "intent": True,
                   "issue": f"исполнитель заявил невыполнение пункта {k}: "
                            f"{texts[k]}"}
                  for k in declared_unmet(loop.config, task, report)]
    result = dict(verdict, acceptance=[
        dict(marks[k], id=k) for k in texts if k in marks])
    if added:
        result["verdict"] = "request_changes"
        result["findings"] = [*(verdict.get("findings") or []), *added]
    return result


def done_fields(loop: Any, task: dict[str, Any], verdict: dict[str, Any],
                report: Any) -> dict[str, Any]:
    """Поля закрытой задачи: открытые находки и отметки по пунктам."""
    del report  # подпись — точка расширения (FAC-011/012)
    fields: dict[str, Any] = {}
    left = ledger.carry(loop.state, task, loop.finding_rows)
    if left:
        fields["open_findings"] = [
            {k: r.get(k)
             for k in ("fid", "severity", "file", "line", "issue")}
            for r in left]
    if not enabled(loop.config):
        return fields
    marks = _marks(verdict)
    # Отдельное поле: `acceptance` как список строк читают все роли, и
    # возврат закрытой задачи в работу не должен их ломать.
    return {**fields, "acceptance_marks": [
        {"id": key, "text": text,
         "met": marks.get(key, {}).get("met", "unverifiable"),
         "evidence": str(marks.get(key, {}).get("evidence") or "")}
        for key, text in items(task)]}


def lines(task: dict[str, Any]) -> list[str]:
    """Пункты с отметками для `report` и `why`; без отметок — пусто."""
    label = {"yes": "   да          ", "no": "!! НЕ ВЫПОЛНЕН ",
             "unverifiable": "?? НЕ ПРОВЕРЕН "}
    out = []
    for a in task.get("acceptance_marks") or []:
        if isinstance(a, dict):
            ev = f" ({a['evidence']})" if a.get("evidence") else ""
            out.append(f"  {label.get(str(a['met']), label['unverifiable'])}"
                       f"[{a.get('id')}] {a.get('text')}{ev}")
    return out
