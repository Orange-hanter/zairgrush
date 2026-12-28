"""Постановка задачи: что видит планировщик и чему обязан ответить план.

Исполнитель — дешёвая модель: он делает написанное и не достраивает
недосказанное. Поэтому факты в описании сверяются с деревом механически, а
списком файлов служит весь репозиторий, а не только Python: на TypeScript
прежняя карта была пустой, и планировщик ставил задачи вслепую.
"""
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import helpers  # noqa: E402 — каталог добавлен строкой выше
import pyindex  # noqa: E402
import state as state_mod  # noqa: E402

# Потолок списка в промпте: дальше — каталоги с числом файлов.
MAX_FILES = 2000

SPEC_RULE = """\
- Task statement. The executor is a cheap model: it does what is written and
  does not fill in what is missing. Read the code before you write a task, then
  put into `spec`:
  * facts from the code as `path/file.ext:line` — where the behaviour lives,
    who calls it, which existing place to copy. Cite only lines you have opened:
    every citation is checked against the working tree, and a wrong one rejects
    the plan. Call an assumption an assumption;
  * what to do, naming functions, fields and events. Make the decisions here;
    leave no choice to the executor;
  * what must not be touched, and the traps of this place (transactions, tenant
    filters, order of side effects, generated files).
  New code must be called by something: name the call site in `acceptance`. For
  behaviour, name a test that fails before the change. If an acceptance item
  needs a file outside `paths`, the task is not ready: widen `paths` or split."""

# Ссылка на строку: `src/a.ts:12`, `src/a.ts:12-20`. Имя без каталога — только
# со знакомым расширением: иначе `db.local:5432` сошёл бы за файл.
_REF = re.compile(r"(?<![\w/.:@-])"
                  r"((?:[\w.@$][\w.@()\[\]$+-]*/(?:[\w.@()\[\]$+-]+/)*)?"
                  r"[\w.@$+-]*\w"
                  r"\.([A-Za-z]\w{0,9})):(\d+)(?:[-–](\d+))?(?![\w/])")
_CODE = frozenset({
    "py", "pyi", "ts", "tsx", "js", "jsx", "mjs", "cjs", "vue", "svelte",
    "rs", "go", "java", "kt", "cs", "c", "h", "cpp", "hpp", "rb", "php",
    "swift", "scala", "sql", "sh", "toml", "yaml", "yml", "json", "md",
    "css", "scss", "html", "prisma", "proto", "graphql", "ini", "cfg", "txt",
})

_TASK_FIELDS: dict[str, Any] = json.loads(
    (pathlib.Path(__file__).resolve().parent.parent / "schemas"
     / "plan-diff.schema.json").read_text(encoding="utf-8")
)["properties"]["ops"]["items"]["properties"]["task"]["properties"]
_LISTS = ("paths", "acceptance", "deps")
_ADD_REQUIRED = ("title", "type", "spec")


def files(root: pathlib.Path) -> list[str]:
    """Файлы репозитория без игнорируемых и владений петли."""
    try:
        names = state_mod.git_z(root, "ls-files", "-z", "--cached", "--others",
                                "--exclude-standard")
    except (state_mod.StateError, OSError):
        names = [p.relative_to(root).as_posix() for p in root.rglob("*")]
    return sorted({n for n in names
                   if not pyindex.excluded(root / n, root)
                   and n not in state_mod.OWNED_ROOTS
                   and (root / n).is_file()})


def listing(names: list[str]) -> str:
    if len(names) <= MAX_FILES:
        return "\n".join(names)
    counts: dict[str, int] = {}
    for depth in range(8, 0, -1):
        counts = {}
        for name in names:
            key = "/".join(name.split("/")[:-1][:depth]) or "."
            counts[key] = counts.get(key, 0) + 1
        if len(counts) <= MAX_FILES:
            break
    head = (f"(файлов {len(names)}, список свёрнут до каталогов; "
            "имена смотри через Glob)")
    return "\n".join([head, *(f"{k}/ — {n}" for k, n in
                              sorted(counts.items())[:MAX_FILES])])


def suite(root: pathlib.Path, gate_command: Any, timeout: float,
          env: dict[str, str] | None = None) -> str:
    """Состояние тестов стенда: его гейт, а без гейта — unittest."""
    cmd = (gate_command if isinstance(gate_command, list) and gate_command
           else ["python3", "-m", "unittest", "discover",
                 "-s", "tests", "-t", "."])
    # Красный сьют — не ошибка вызова, а факт о стенде, который
    # планировщику как раз и нужно знать: он идёт в промпт.
    try:
        r = subprocess.run([str(c) for c in cmd], capture_output=True,
                           text=True, errors="replace", cwd=root,
                           timeout=timeout, check=False, env=env)
    except subprocess.TimeoutExpired:
        # Зависший сьют не имеет права вешать `swarm plan`/`go`: в промпт
        # идёт честное «неизвестно» вместо вечного молчаливого ожидания.
        return (f"неизвестно — прогон тестов не уложился "
                f"в {timeout}с и был остановлен")
    except OSError as e:
        return f"неизвестно — команда гейта не запустилась: {e}"
    tail = helpers.scrub(r.stdout + r.stderr).strip().splitlines()[-2:]
    return " ".join([f"код {r.returncode}:", *(t[:300] for t in tail)])


def _lines(path: pathlib.Path) -> int:
    with path.open("rb") as f:
        return sum(1 for _ in f)


def _ref_error(root: pathlib.Path, names: list[str], ref: str,
               last: int) -> str | None:
    target = root / ref
    if not target.resolve().is_relative_to(root.resolve()):
        return "вне репозитория"
    found = [target] if target.is_file() else [
        root / n for n in names if "/" not in ref and n.endswith("/" + ref)]
    if not found:
        return "такого файла нет"
    longest = max(_lines(p) for p in found)
    return None if last <= longest else f"в файле {longest} строк"


def refs(task: dict[str, Any]) -> list[tuple[str, int, int]]:
    """Ссылки `файл:строка` из описания и приёмки."""
    items = task.get("acceptance")
    text = "\n".join([str(task.get("spec") or ""),
                      *map(str, items if isinstance(items, list) else [])])
    return [(m[1], int(m[3]), int(m[4] or m[3])) for m in _REF.finditer(text)
            if "/" in m[1] or m[2].lower() in _CODE]


def _bodies(diff: Any) -> list[tuple[Any, Any, dict[str, Any]]]:
    ops = diff.get("ops") if isinstance(diff, dict) else None
    return [(op.get("op"), op.get("id"), op["task"])
            for op in (ops if isinstance(ops, list) else [])
            if isinstance(op, dict) and isinstance(op.get("task"), dict)]


def ref_errors(diff: Any, tasks: list[dict[str, Any]],
               root: pathlib.Path) -> list[str]:
    """Ссылки плана, которых в рабочем дереве нет."""
    bodies = _bodies(diff)
    # Файл, который создаёт задача очереди, ещё не существует законно.
    planned: set[str] = set()
    for t in [*tasks, *(b for _, _, b in bodies)]:
        paths = t.get("paths")
        planned |= {p for p in (paths if isinstance(paths, list) else [])
                    if isinstance(p, str)}
    names = files(root) if any(refs(b) for _, _, b in bodies) else []
    out = []
    for _, tid, body in bodies:
        for ref, first, last in refs(body):
            if ref in planned and not (root / ref).exists():
                continue
            why = ("строки считаются с 1" if first < 1 else
                   "конец раньше начала" if last < first else
                   _ref_error(root, names, ref, last))
            if why:
                out.append(f"{tid}: ссылка {ref}:{first} неверна — {why}")
    return list(dict.fromkeys(out))


def warnings(task: dict[str, Any]) -> list[str]:
    if (task.get("type") == "feature" and str(task.get("spec") or "").strip()
            and not refs(task)):
        return [("в описании нет ни одной ссылки файл:строка — исполнитель "
                 "будет искать место правки сам")]
    return []


def shape_errors(diff: Any) -> list[str]:
    """Форма плана из файла. У модели её держит --json-schema, у файла —
    никто: строка вместо списка paths дошла бы до проверки границ."""
    out = []
    for op, tid, body in _bodies(diff):
        out += [f"{tid}: неизвестное поле {k!r}"
                for k in body if k not in _TASK_FIELDS]
        out += [f"{tid}: {k} — не список строк" for k in _LISTS
                if k in body and not (isinstance(body[k], list) and all(
                    isinstance(x, str) and x.strip() for x in body[k]))]
        for k, spec in _TASK_FIELDS.items():
            if k not in body:
                continue
            if "enum" in spec and body[k] not in spec["enum"]:
                out.append(f"{tid}: {k} — допустимы {', '.join(spec['enum'])}")
            elif spec.get("type") == "string" and not isinstance(body[k], str):
                out.append(f"{tid}: {k} — не строка")
        if op == "add":
            out += [f"{tid}: пустой {k}" for k in _ADD_REQUIRED
                    if not str(body.get(k) or "").strip()]
    return out
