"""Контракт задачи: законы, модель и тесты, порождённые моделью (FAC-023).

Тесты исполнителя повторяют его понимание постановки: ошибка попадает и в
код, и в проверку. Здесь ожидаемые ответы даёт модель на Dafny, которую
планировщик пишет из постановки ДО кода. Петля доказывает законы, проверяет,
что испорченная модель их нарушает, обходит сценарии и кладёт их в дерево
вместе с тестом. Исполнитель эти файлы править не может.

Файлы готовятся в `.swarm/contracts/<id задачи>/<путь в репозитории>`: до
начала задачи их в дереве нет, иначе baseline был бы красным.
"""
import concurrent.futures
import contextlib
import hashlib
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import engines  # noqa: E402 — каталог добавлен строкой выше
import helpers  # noqa: E402
import pathsafe  # noqa: E402
import state as state_mod  # noqa: E402

_STRINGS = ("signature", "model", "scenarios", "test")
_LISTS = ("requires", "call_sites")
_ITEMS = {"laws": "L", "assumptions": "D"}
_FILES = ("model", "scenarios", "test")
FIELDS = frozenset({*_STRINGS, *_LISTS, *_ITEMS, "breaks"})

_LINE = re.compile(r":\d+(?:-\d+)?$")
# Обходы доказательства: с ними Dafny отвечает «доказано», ничего не доказав.
# `include` тянет в модель файл, которого никто не видел. Ищутся и в тексте
# как есть, и без комментариев: ошибка в `_code` не станет лазейкой.
_CHEATS = re.compile(
    r"\bassume\b|\binclude\b"
    r"|\{:\s*(?:axiom|extern|only|verify\s+false)\b"
    r"|@\s*(?:axiom|extern|verifyonly|verify\s*\(\s*false)\b", re.IGNORECASE)
_DECL = re.compile(r"^\s*(?:(?:ghost|static|opaque|twostate|least|greatest"
                   r"|abstract)\s+)*"
                   r"(lemma|method|function|predicate|constructor|const|type"
                   r"|newtype|datatype|codatatype|iterator|class|trait|module)\b"
                   r"\s*(?:\{[^}]*\}\s*)*([\w']*)")
_ERROR = re.compile(r"^model\.dfy\((\d+),\d+\): Error: (.*)", re.MULTILINE)
# Код возврата Dafny «не доказано»; 2 — модель не разобрана или обойдена.
NOT_PROVED = 4
# Ожидаемый ответ, которого не даст никакой код: по нему видно, что гейт
# исполнил тест контракта и показал расхождение.
PROBE = "contract-probe"
CONCURRENT = 3


class ContractError(Exception):
    """Контракт не годен: задача исполнителю не уходит."""


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(x, str) and x.strip() for x in value)


def _item_errors(contract: dict[str, Any]) -> list[str]:
    errs = []
    for key, letter in _ITEMS.items():
        items = contract.get(key, [])
        if not isinstance(items, list):
            errs.append(f"{key} — не список")
            continue
        seen: set[str] = set()
        for item in items:
            iid = item.get("id") if isinstance(item, dict) else None
            text = item.get("text") if isinstance(item, dict) else None
            if not (isinstance(iid, str)
                    and re.fullmatch(rf"{letter}[1-9]\d*", iid)):
                errs.append(f"{key}: id вида {letter}1 обязателен, "
                            f"получено {iid!r}")
                continue
            if not isinstance(text, str) or not text.strip():
                errs.append(f"{key}: {iid} без text")
            if iid in seen:
                errs.append(f"{key}: повтор {iid}")
            seen.add(iid)
    return errs


def _model_errors(contract: dict[str, Any], laws: set[str]) -> list[str]:
    named = [k for k in _FILES if contract.get(k)]
    if not named:
        return ["breaks без model"] if contract.get("breaks") else []
    if not laws:
        return ["model без laws: доказывать нечего"]
    if len(named) < len(_FILES):
        return ["model, scenarios и test задаются вместе"]
    errs = []
    paths = [str(contract[k]) for k in _FILES]
    if len(set(paths)) < len(paths):
        errs.append("model, scenarios и test — один и тот же файл")
    for p in paths:
        # Регистр: на macOS `.GIT/hooks` — тот же каталог, что `.git/hooks`.
        parts = pathlib.PurePosixPath(p.casefold()).parts
        # `./a` и `a//b` разошлись бы с именами, которые называет git.
        if (p != str(pathlib.PurePosixPath(p)) or p.startswith("/")
                or not {"..", ".git"}.isdisjoint(parts)
                or any(c in p for c in "*?[")
                or state_mod.owned_by_loop("/".join(parts))):
            errs.append(f"{p}: нужен путь к файлу внутри репозитория")
    breaks = contract.get("breaks", [])
    if not (isinstance(breaks, list) and all(
            isinstance(b, dict) and set(b) == {"law", "find", "replace"}
            and all(isinstance(v, str) for v in b.values()) and b["find"]
            for b in breaks)):
        return [*errs, "breaks — список {law, find, replace}"]
    broken = {b["law"] for b in breaks}
    errs += [f"breaks: закона {x} нет" for x in sorted(broken - laws)]
    errs += [f"{x}: нет поломки в breaks — неизвестно, проверяет ли закон "
             "хоть что-нибудь" for x in sorted(laws - broken)]
    return errs


RULE = """\
- Contract. A rule whose answer depends on a combination of conditions (money,
  limits, statuses, permissions, dates) gets `contract`:
  * `signature` — the function that holds the rule; `requires` — what its inputs
    satisfy;
  * `laws` — [{"id": "L1", "text": ...}], statements true for ALL such inputs;
  * `assumptions` — [{"id": "D1", "text": ...}], what is taken on trust: facts
    about the rest of the system the laws rely on;
  * `call_sites` — existing files (`path` or `path:line`) where the rule must be
    applied. Search for every path that reaches the same effect: a direct SQL
    update, another service, a bulk operation, a job. A path that stays without
    the rule on purpose is an assumption.
  Derive the laws and the model from the STATEMENT, never from the code: a model
  written from the code proves the bugs of the code. A condition the statement
  does not settle is a question or an assumption, not a guess.
  `model`, `scenarios`, `test` and `breaks` name files prepared outside this
  call: leave them out, the operator adds them.
  No contract for plain reading and writing of records, wiring, UI, texts,
  renames, configuration, refactoring that keeps behaviour: ordinary acceptance
  and tests are enough there."""


def errors(task: dict[str, Any]) -> list[str]:
    """Форма контракта. Пусто — контракта нет или он верен."""
    contract = task.get("contract")
    if contract is None:
        return []
    if not isinstance(contract, dict):
        return ["contract — не объект"]
    errs = [f"неизвестное поле {k!r}" for k in sorted(set(contract) - FIELDS)]
    errs += [f"{k} — не строка" for k in _STRINGS
             if k in contract and not isinstance(contract[k], str)]
    errs += [f"{k} — не список строк" for k in _LISTS
             if k in contract and not _strings(contract[k])]
    errs += _item_errors(contract)
    if not errs:
        laws = {x["id"] for x in contract.get("laws", [])}
        if laws and not contract.get("call_sites"):
            errs.append("laws без call_sites: неизвестно, где правило "
                        "обязано вызываться")
        errs += _model_errors(contract, laws)
    return [f"contract: {e}" for e in errs]


def store(root: str | pathlib.Path, tid: Any) -> pathlib.Path:
    return (pathlib.Path(root) / ".swarm" / "contracts"
            / pathsafe.safe_filename(tid))


def file_errors(task: dict[str, Any], root: str | pathlib.Path) -> list[str]:
    """Места вызова и файлы контракта против дерева."""
    contract = task.get("contract")
    if not isinstance(contract, dict) or errors(task):
        return []
    root = pathlib.Path(root)
    errs = []
    for site in contract.get("call_sites", []):
        name = _LINE.sub("", site)
        target = root / name
        if (not target.resolve().is_relative_to(root.resolve())
                or not target.is_file()):
            errs.append(f"contract: call_sites — файла {name} нет")
    if contract.get("model"):
        base = store(root, task.get("id"))
        errs += [f"contract: {k} — нет файла {base / contract[k]}"
                 for k in ("model", "test") if not (base / contract[k]).is_file()]
    return errs


def fingerprint(contract: dict[str, Any], model: bytes, test: bytes) -> str:
    """Отпечаток того, что проверил оператор: контракт, модель и тест.

    `.swarm/contracts` лежит вне git, и правку исполнителем файлов БУДУЩЕЙ
    задачи не увидел бы ни страж границ, ни ревьюер. Отпечаток пишет в очередь
    `swarm contract`, а очередь сверяется с журналом.
    """
    sha = hashlib.sha256(
        json.dumps(contract, ensure_ascii=False, sort_keys=True).encode())
    for data in (model, test):
        sha.update(hashlib.sha256(data).digest())
    return sha.hexdigest()


# Литерал, строчный комментарий или начало блочного. Апостроф бывает и частью
# имени (`x'`), поэтому символ не начинается сразу после буквы.
_NOT_CODE = re.compile(
    r"""@"(?:[^"]|"")*"|"(?:\\.|[^"\\\n])*"|(?<![\w'?])'(?:\\[^\n]+?|[^\\'\n])'"""
    r"|//[^\n]*|/\*")


def _code(text: str) -> str:
    """Модель без комментариев и литералов; номера строк и столбцы прежние."""
    out, at = [], 0
    while m := _NOT_CODE.search(text, at):
        end = m.end()
        if m[0] == "/*":
            depth = 1                  # блочные комментарии Dafny вложенные
            for mark in re.compile(r"/\*|\*/").finditer(text, end):
                depth += 1 if mark[0] == "/*" else -1
                if not depth:
                    end = mark.end()
                    break
            else:
                end = len(text)
        out += [text[at:m.start()], re.sub(r"[^\n]", " ", text[m.start():end])]
        at = end
    return "".join([*out, text[at:]])


def _dafny(config: dict[str, Any], mode: list[str],
           text: str) -> tuple[int, str, str]:
    """Один вызов на копии модели -> (код, stdout, stderr)."""
    command = config.get("dafny_command", ["dafny"])
    if not (_strings(command) and command):
        raise ContractError("dafny_command — нужен непустой список строк")
    limit = int(config.get("dafny_timeout", 300))
    # Обёртка, уводящая вызов на другую машину, держит предел и там.
    env = {**(engines.gate_env(config) or os.environ), "DAFNY_TIMEOUT": str(limit)}
    with tempfile.TemporaryDirectory(prefix="swarm-dafny-") as tmp:
        (pathlib.Path(tmp) / "model.dfy").write_text(text, encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [*command, *mode, "model.dfy"], cwd=tmp, text=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, errors="replace",
                start_new_session=True, env=env)
        except OSError as e:
            msg = f"Dafny не запустилась: {e}"
            raise ContractError(msg) from e
        with proc:
            try:
                out, err = proc.communicate(timeout=limit)
            except subprocess.TimeoutExpired as e:
                # Доказательство ведёт процесс-потомок: снимается вся группа.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                msg = f"Dafny не уложилась в {limit} с ({mode[0]})"
                raise ContractError(msg) from e
    if proc.returncode in (124, 137, 143):
        raise ContractError(f"Dafny остановлена по времени ({mode[0]})")
    # Вывод уходит в журнал и на доску.
    return proc.returncode, helpers.scrub(out), helpers.scrub(err)


def _lemmas(text: str, output: str, *, timeouts: bool) -> list[str]:
    """Объявления модели, в которых Dafny сообщила ошибку."""
    lines = _code(text).split("\n")
    found = []
    for m in _ERROR.finditer(output):
        if not timeouts and "timed out" in m[2]:
            continue
        name = next((d[2] or d[1] for line in reversed(lines[:int(m[1])])
                     if (d := _DECL.match(line))), "вне объявлений")
        found.append(name)
    return list(dict.fromkeys(found))


def _verify(config: dict[str, Any], text: str, *,
            timeouts: bool = True) -> tuple[bool, list[str], str]:
    """-> (доказано, объявления с ошибками, первая ошибка)."""
    limit = str(int(config.get("dafny_lemma_timeout", 30)))
    code, out, err = _dafny(
        config, ["verify", "--verification-time-limit", limit], text)
    output = out + err
    first = _ERROR.search(output)
    note = first[2] if first else " ".join(output.split())[-300:]
    if code not in (0, NOT_PROVED):
        # Ошибка разбора, нет Dafny, нет связи: о законах это не говорит ничего.
        raise ContractError(f"Dafny не проверила модель (код {code}): {note}")
    return code == 0, _lemmas(text, output, timeouts=timeouts), note


def _no_cheats(text: str) -> None:
    # Одиночный \r кончает строку для Dafny, но не для разбора здесь: за ним
    # спрятался бы код, который петля считает комментарием.
    if re.search(r"\r(?!\n)", text):
        raise ContractError("в модели одиночный возврат каретки (\\r)")
    if cheat := _CHEATS.search(text) or _CHEATS.search(_code(text)):
        raise ContractError(f"в модели обход доказательства: {cheat[0]} "
                            "(слово не годится и в комментарии)")


def _enumerate(config: dict[str, Any], text: str) -> list[str]:
    """Сценарии модели: строки JSON {in, want}, которые печатает её Main."""
    code, out, err = _dafny(config, ["run", "--no-verify"], text)
    if code:
        raise ContractError("сценарии не порождены: "
                            + " ".join((err or out).split())[-300:])
    rows: dict[str, str] = {}
    for line in out.splitlines():
        if not line.startswith("{"):
            continue  # Dafny печатает и свои сообщения
        try:
            row = json.loads(line)
        except ValueError as e:
            msg = f"сценарий — не JSON: {line[:200]}"
            raise ContractError(msg) from e
        if set(row) != {"in", "want"}:
            raise ContractError(f"в сценарии нужны поля in и want: {line[:200]}")
        key = json.dumps(row["in"], ensure_ascii=False, sort_keys=True)
        if rows.setdefault(key, line) != line:
            raise ContractError(f"два ответа на один вход: {key[:200]}")
    if not rows:
        raise ContractError("модель не напечатала ни одного сценария")
    return list(rows.values())


def _belongs(lemma: str, law: str) -> bool:
    return lemma == law or lemma.startswith(law + "_")


def _check_break(config: dict[str, Any], text: str, item: dict[str, str],
                 good: list[str]) -> None:
    law = item["law"]
    if text.count(item["find"]) != 1:
        raise ContractError(f"{law}: поломка должна встречаться в модели ровно "
                            f"один раз: {item['find'][:120]!r}")
    broken = text.replace(item["find"], item["replace"])
    _no_cheats(broken)
    # Нехватка времени — не опровержение: такая лемма поломку не заметила.
    try:
        _, lemmas, _ = _verify(config, broken, timeouts=False)
    except ContractError as e:
        msg = f"{law}: с поломкой {item['replace'][:120]!r}: {e}"
        raise ContractError(msg) from e
    if not any(_belongs(x, law) for x in lemmas):
        raise ContractError(
            f"{law}: леммы закона поломку не заметили"
            + (f", ошибка только в {', '.join(lemmas)} (вспомогательную лемму "
               f"закона назовите {law}_…)" if lemmas else
               " — закон не проверяет то, что ломает поломка"))
    if _enumerate(config, broken) == good:
        raise ContractError(f"{law}: сценарии не замечают поломку закона — "
                            "в обходе нет нужного случая")


def build(root: str | pathlib.Path, task: dict[str, Any],
          config: dict[str, Any], *, approved: bool = False,
          ) -> tuple[dict[str, bytes], int]:
    """Доказать модель и породить сценарии -> ({путь: содержимое}, число).

    Без модели — пусто. Негодный контракт — ContractError с именем леммы.
    `approved` — принимать только то, что проверил оператор: сверяются те же
    прочитанные байты, что доказываются и ставятся в дерево.
    """
    if errs := errors(task) or file_errors(task, root):
        raise ContractError("; ".join(errs))
    contract = task.get("contract") or {}
    if not contract.get("model"):
        return {}, 0
    base = store(root, task["id"])
    model, test = ((base / contract[key]).read_bytes() for key in ("model", "test"))
    if approved and task.get("contract_sha") != fingerprint(contract, model, test):
        raise ContractError(
            "контракт, модель или тест не те, что проверил оператор: "
            f"посмотрите файлы и выполните swarm contract {task['id']}")
    text = model.decode("utf-8")
    _no_cheats(text)
    names = [m[2] for line in _code(text).split("\n")
             if (m := _DECL.match(line)) and m[1] == "lemma"]
    if missing := [x["id"] for x in contract["laws"]
                   if not any(_belongs(n, x["id"]) for n in names)]:
        raise ContractError(f"в модели нет леммы для {', '.join(missing)} "
                            f"(имя вида {missing[0]}_…)")
    with concurrent.futures.ThreadPoolExecutor(CONCURRENT) as pool:
        proof = pool.submit(_verify, config, text)
        listing = pool.submit(_enumerate, config, text)
        proved, lemmas, note = proof.result()
        if not proved:
            raise ContractError(
                f"не доказано: {', '.join(lemmas) or 'модель'} — {note}")
        rows = listing.result()
        list(pool.map(lambda b: _check_break(config, text, b, rows),
                      contract["breaks"]))
    blob = "[\n" + ",\n".join(rows) + "\n]\n"
    return {contract["model"]: model,
            contract["scenarios"]: blob.encode("utf-8"),
            contract["test"]: test}, len(rows)


def probe(task: dict[str, Any], files: dict[str, bytes]) -> dict[str, bytes]:
    """Те же файлы, но каждый ожидаемый ответ заведомо неверен."""
    name = task["contract"]["scenarios"]
    rows = [{"in": row["in"], "want": PROBE} for row in json.loads(files[name])]
    return {**files, name: json.dumps(rows, ensure_ascii=False).encode()}


def install(root: str | pathlib.Path, files: dict[str, bytes]) -> None:
    """Положить файлы контракта в дерево — и вернуть их после отката."""
    root = pathlib.Path(root)
    for name, data in files.items():
        if pathsafe.escapes_root(root, name) or pathsafe.behind_symlink(root, name):
            raise ContractError(f"{name}: путь ведёт за пределы репозитория")
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def tampered(root: str | pathlib.Path, files: dict[str, bytes]) -> list[str]:
    """Файлы контракта, которые в дереве изменены, подменены или удалены."""
    out = []
    for name, data in files.items():
        target = pathlib.Path(root) / name
        try:
            same = not target.is_symlink() and target.read_bytes() == data
        except OSError:
            same = False
        if not same:
            out.append(name)
    return out


def _bullets(title: str, items: list[str]) -> str:
    return f"\n{title}\n" + "\n".join(f"- {x}" for x in items) if items else ""


def _statement(contract: dict[str, Any]) -> str:
    out = ""
    if contract.get("signature"):
        out += f"\nSignature:\n```\n{contract['signature']}\n```"
    out += _bullets("Requires (what the inputs satisfy):",
                    contract.get("requires", []))
    for key, title in (
            ("laws", "Laws (true for ALL such inputs):"),
            ("assumptions", "Assumptions (taken on trust, not proved):")):
        out += _bullets(title, [f"[{x['id']}] {x['text']}"
                                for x in contract.get(key, [])])
    return out + _bullets("Call sites (the rule MUST be applied here):",
                          contract.get("call_sites", []))


def executor_block(task: dict[str, Any]) -> str:
    contract = task.get("contract")
    if not contract:
        return ""
    text = "\n## Contract" + _statement(contract) + "\n"
    if contract.get("model"):
        text += (f"\n`{contract['test']}` runs every scenario of "
                 f"`{contract['scenarios']}` against your code. The scenarios "
                 f"come from the proved model `{contract['model']}`. These "
                 "three files are read-only for you, and the gate runs the "
                 "test. A mismatch shows the input, the expected and the "
                 "actual answer: fix the code. If the expected answer "
                 "contradicts the spec, use `dispute`.\n")
    return text


def reviewer_block(task: dict[str, Any]) -> str:
    contract = task.get("contract")
    if not contract:
        return ""
    text = "\n## Contract" + _statement(contract) + "\n"
    if contract.get("model"):
        text += (f"\n`{contract['model']}`, `{contract['scenarios']}` and "
                 f"`{contract['test']}` were written before the code and not by "
                 "the executor. The laws are proved for the model and every "
                 "scenario passes; do not re-check them by hand.\n")
    return text + (
        "\nWhat no test here can see, and you must check:\n"
        "- compare the laws, conditions and assumptions with the "
        "specification: a condition that changes the answer and is missing "
        "from them is a finding;\n"
        "- search the code for paths that reach the same effect WITHOUT the "
        "rule and are not in the call sites (a direct SQL update, another "
        "service, a bulk operation, a job). Such a path is a finding unless "
        "the specification or an assumption allows it.\n")

