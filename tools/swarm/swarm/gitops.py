"""Git-операции петли: gate, scope, revert, commit, cleanup, целостность.

Методы класса Loop, работающие с рабочим деревом и git, вынесены в
свободные функции с явным параметром `loop`. В `loop.py` остаются
тонкие делегаты — совместимость с тестами и потребителями сохранена.
"""
from __future__ import annotations

import difflib
import fnmatch
import hashlib
import itertools
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any

# Каталог модуля — в путь поиска: рой не устанавливается пакетом (см. obs.py).
_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import boundarynote as boundarynote_mod  # noqa: E402
import contract as contract_mod  # noqa: E402
import engines  # noqa: E402
import helpers  # noqa: E402
import pathsafe  # noqa: E402
import state as state_mod  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterable

    from loop_types import LoopLike


def config_text(root: str | pathlib.Path) -> str | None:
    """Текст swarm.toml; None — файла нет."""
    path = pathlib.Path(root) / "swarm.toml"
    return path.read_text("utf-8", "replace") if path.is_file() else None


def config_diff(before: str | None, after: str | None) -> str:
    """Изменённые строки swarm.toml без секретов — для журнала и экрана."""
    lines = difflib.unified_diff((before or "").splitlines(),
                                 (after or "").splitlines(), lineterm="", n=0)
    diff = [x for x in lines if not x.startswith(("---", "+++", "@@"))]
    return helpers.scrub("\n".join(diff))[:1500]


def sh(loop: LoopLike, cmd: list[str], timeout: float = 900,
        env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        # check=False намеренно: `sh` — общий раннер, и КАЖДЫЙ вызывающий
        # смотрит returncode сам (ветвление по коду — суть половины
        # проверок петли). Исключение здесь лишило бы их этой ветки.
    # Вывод тестов не обязан быть utf-8: заменять, а не ронять задачу.
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                          cwd=loop.state.root, timeout=timeout,
                          check=False, env=env)

def tree_key(loop: LoopLike, cmd: list[str]) -> str | None:
    """Отпечаток того, что проверяет гейт: рабочее дерево плюс команда.

    Дерево снимается `git write-tree` через ВРЕМЕННЫЙ индекс (копия
    настоящего — ради кэша stat, чтобы не перехешировать весь репозиторий):
    отслеживаемые и неотслеживаемые файлы, кроме игнорируемых и владений
    петли (`.swarm/`, `swarm.toml` — журнал меняется каждой метрикой).
    Настоящий индекс не трогается. Любой сбой — None: нет отпечатка, нет
    и повторного использования, гейт просто прогоняется.
    """
    root = pathlib.Path(loop.state.root)
    try:
        where = subprocess.run(
            ["git", "rev-parse", "--git-path", "index"], cwd=root,
            capture_output=True, text=True, timeout=30, check=False)
        if where.returncode != 0:
            return None
        src = root / where.stdout.strip()
        with tempfile.TemporaryDirectory() as tmp:
            index = pathlib.Path(tmp) / "index"
            if src.is_file():
                shutil.copyfile(src, index)
            env = {**os.environ, "GIT_INDEX_FILE": str(index)}
            # Не `:(exclude).swarm`: если `.swarm` игнорируется, git
            # отвергает pathspec, названный игнорируемым путём, кодом 1.
            add = subprocess.run(["git", "add", "-A", "--", "."], cwd=root,
                                 env=env, capture_output=True, timeout=300,
                                 check=False)
            drop = subprocess.run(
                ["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch",
                 "--", *state_mod.OWNED_ROOTS],
                cwd=root, env=env, capture_output=True, timeout=60,
                check=False)
            tree = subprocess.run(["git", "write-tree"], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=60,
                                  check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if (add.returncode or drop.returncode or tree.returncode
            or not tree.stdout.strip()):
        return None
    blob = tree.stdout.strip() + "\0" + "\0".join(cmd)
    return hashlib.sha256(blob.encode()).hexdigest()


LANE_KEYS = frozenset({"name", "command", "when", "paths", "timeout"})


def _strings(value: Any) -> bool:
    return (isinstance(value, list) and bool(value)
            and all(isinstance(x, str) for x in value))


def lanes_error(lanes: Any) -> str | None:
    """Что не так с `[[gate_lanes]]`; None — форма верна."""
    if not isinstance(lanes, list):
        return "gate_lanes — массив таблиц [[gate_lanes]]"
    seen: set[str] = set()
    for i, lane in enumerate(lanes, 1):
        if not isinstance(lane, dict):
            return f"gate_lanes №{i}: не таблица"
        name = lane.get("name")
        # "main" занято: так в метриках называется gate_command.
        if (not isinstance(name, str) or name == "main"
                or not re.fullmatch(r"[a-z0-9-]+", name)):
            return f"gate_lanes №{i}: name обязателен, [a-z0-9-], не «main»"
        where = f"gate_lanes «{name}»"
        if name in seen:
            return f"{where}: дубликат name"
        seen.add(name)
        unknown = sorted(set(lane) - LANE_KEYS)
        if unknown:
            return f"{where}: незнакомые ключи ({', '.join(unknown)})"
        if not _strings(lane.get("command")):
            return f"{where}: command — непустой список аргументов"
        when = lane.get("when", "paths")
        if when not in ("paths", "always"):
            return f"{where}: when = {when!r}, допустимо paths или always"
        if (when == "paths" or "paths" in lane) and not _strings(lane.get("paths")):
            return f"{where}: paths — непустой список glob (when = paths)"
        limit = lane.get("timeout", 1)
        if type(limit) not in (int, float) or limit <= 0:
            return f"{where}: timeout — положительное число секунд"
    return None


def _may_overlap(path: str, pattern: str) -> bool:
    """Может ли путь задачи или диффа попасть под glob лейна.

    Путь задачи сам бывает glob-ом. Тогда сравниваются литеральные начала
    до первого спецсимвола: в сомнении лейн запускается.
    """
    if not any(c in path for c in "*?["):
        return fnmatch.fnmatch(path, pattern)
    a, b = (re.split(r"[*?\[]", s, maxsplit=1)[0] for s in (path, pattern))
    return a.startswith(b) or b.startswith(a)


def selected_lanes(loop: LoopLike, task: dict[str, Any]) -> list[dict[str, Any]]:
    lanes = loop.config.get("gate_lanes") or []
    if not lanes:
        return []
    paths = [str(p) for p in task.get("paths") or []]
    paths += [p for p in loop.state.changed_files()
              if not state_mod.owned_by_loop(p)]
    return [lane for lane in lanes
            if lane.get("when") == "always"
            or any(_may_overlap(p, g) for p in paths for g in lane["paths"])]


LOG_CAP = 2 * 1024 * 1024
EXCERPT_CAP = 4000
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")
_ERROR_LINE = re.compile(
    r"FAIL|Error|error\[|●|✕|panicked|Traceback|can't resolve|Cannot find")


def _text(value: str | bytes | None) -> str:
    # TimeoutExpired отдаёт частичный вывод байтами даже в text-режиме.
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _write_log(loop: LoopLike, tid: Any, output: str) -> tuple[str, bool]:
    """Полный вывод красного прогона без секретов; (путь от корня, обрезан ли)."""
    data = output.encode("utf-8")
    cut = len(data) > LOG_CAP
    if cut:
        half = LOG_CAP // 2
        mark = f"\n[... обрезано: {len(data) - LOG_CAP} байт из середины ...]\n"
        data = data[:half] + mark.encode() + data[-half:]
    for n in itertools.count(1):
        path = (loop.state.dir / "log"
                / f"{pathsafe.safe_filename(tid)}-gate-{n}.log")
        try:
            with path.open("xb") as f:
                f.write(data)
        except FileExistsError:
            continue
        break
    return path.relative_to(loop.state.root).as_posix(), cut


def _excerpt(output: str, header: list[str], footer: str) -> tuple[str, str]:
    """Выдержка для исполнителя и первая строка ошибки."""
    lines = [line[:300] for line in output.strip().splitlines()]
    hits: list[int] = []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        if len(hits) < 40 and line not in seen and _ERROR_LINE.search(line):
            seen.add(line)
            hits.append(i)
    last = range(max(0, len(lines) - 10), len(lines))
    around = {j for i in hits for j in (i - 1, i, i + 1) if 0 <= j < len(lines)}
    tail = [lines[j] for j in last]
    # Концу вывода и пути к логу место гарантировано, совпадениям — остаток.
    room = EXCERPT_CAP - len("\n".join([*header, *tail, footer]))
    picked: list[str] = []
    for j in sorted(around - set(last)):
        room -= len(lines[j]) + 1
        if room < 0:
            break
        picked.append(lines[j])
    error = lines[hits[0]] if hits else (lines[-1] if lines else "")
    return "\n".join([*header, *picked, *tail, footer]), error


def gate(loop: LoopLike, task: dict[str, Any]) -> tuple[bool, str]:
    cmd = loop.config.get("gate_command") or [
        "python3", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
        # Холодная сборка Rust не влезает в 900 с, а таймаут здесь —
        # исключение, топившее задачу в in_progress (до §5.3-починки).
    # Зелёный результат на ТОМ ЖЕ дереве не перепроверяется: на стенде
    # cod-doc каждая задача гоняла полный сьют трижды (baseline, после
    # исполнителя, перед подтверждающим ревью) по ~140 с, и два прогона
    # из трёх шли по дереву, которое уже прошло гейт, — 60% времени
    # задачи. Красный не переиспользуется: повтор после красного — это
    # новая попытка, а не справка. Кэш сбрасывает запуск исполнителя
    # (Loop._implement_with_quota_wait): он волен менять и игнорируемые
    # файлы, которых отпечаток не видит.
    lanes = selected_lanes(loop, task)
    reuse = bool(loop.config.get("gate_reuse", True))
    # Команды выбранных лейнов — часть отпечатка: зелёный без лейна не
    # годится там, где лейн выбран.
    checked = [*cmd, *(a for lane in lanes
                       for a in ("[lane]", lane["name"], *lane["command"]))]
    key = tree_key(loop, checked) if reuse else None
    if key is not None and key == loop.gate_green:
        loop.state.metric(task=task["id"], phase="gate", lane="main", ok=True,
                          reused=True, dur_s=0.0, tail="")
        return True, loop.gate_green_tail
    limit = int(loop.config.get("gate_timeout", 900))
    steps = [("main", cmd, limit)]
    steps += [(lane["name"], lane["command"], lane.get("timeout", limit))
              for lane in lanes]
    env = engines.gate_env(loop.config)
    extra: dict[str, Any] = {"env": env} if env is not None else {}
    green_tail = ""
    for name, argv, timeout in steps:
        # Отметка о настоящем (state.phase): полный сьют идёт минутами, и
        # без неё доска весь гейт показывает последний завершённый раунд.
        t0 = time.monotonic()
        expired = None
        with loop.state.phase("gate", task["id"]):
            try:
                r = loop.sh(argv, timeout=timeout, **extra)
                output, ok = r.stdout + r.stderr, r.returncode == 0
            except subprocess.TimeoutExpired as e:
                expired, ok = e, False
                output = _text(e.stdout) + _text(e.stderr)
        # Длительность пишется наравне с исполнителем и ревью: без неё доска
        # рисовала гейт засечкой, и минуты сьюта выглядели пустотой на шкале.
        dur = round(time.monotonic() - t0, 1)
        tail = "\n".join(output.strip().splitlines()[-3:])
        red: dict[str, Any] = {}
        if not ok:
            # Путь к логу получает исполнитель, а он отправит прочитанное
            # стороннему модельному API: секреты вычищаются и на диске. До
            # обрезки и построчного отбора: ключ PEM занимает много строк.
            output = helpers.scrub(_ANSI.sub("", output))
            log, cut = _write_log(loop, task["id"], output)
            header = [f"[lane {name}]"] if name != "main" else []
            if expired:
                header.append(f"[таймаут: команда убита через {timeout} с]")
            footer = f"полный лог: {log}" + (
                " (обрезан: середина вырезана)" if cut else "")
            tail, error = _excerpt(output, header, footer)
            red = {"log": log, "excerpt": tail[:1500], "error": error,
                   "truncated": cut}
        loop.state.metric(task=task["id"], phase="gate", lane=name, ok=ok, **red,
                          dur_s=dur, tail=tail[:300])
        if not ok:
            if expired:
                # Исход задачи прежний: исключение разбирает Loop.run.
                raise expired
            break
        if name == "main":
            green_tail = tail
    loop.gate_green = key if ok else None
    loop.gate_green_tail = green_tail if ok else ""
    return ok, green_tail if ok else tail

# Только то, что меняет видимое в `status` и `diff`: весь конфиг целиком даёт
# ложные нарушения (husky пишет core.hooksPath, `push -u` — branch.*).
_VIEW_KEYS = re.compile(
    r"(diff|filter|status)\..+|submodule\..+\.ignore|core\."
    r"(attributesfile|excludesfile|quotepath|autocrlf|eol|filemode|ignorecase"
    r"|worktree|untrackedcache|fsmonitor|symlinks|precomposeunicode"
    r"|bigfilethreshold|checkstat|trustctime|sparsecheckout"
    r"|sparsecheckoutcone)", re.IGNORECASE)

GitMeta = dict[tuple[str, str, str], list[str]]

def git_meta(loop: LoopLike) -> GitMeta:
    """Настройки, которыми можно спрятать работу из диффа, не трогая дерева.

    Ключ — ("config", файл, имя) или ("file", путь, ""). Конфиг читается
    через git, чтобы раскрылись include; --git-path — в linked worktree
    служебные файлы лежат не в `.git/`.
    """
    root = pathlib.Path(loop.state.root)
    out: GitMeta = {}
    fields = state_mod.git_z(root, "config", "--list", "-z", "--show-origin")
    for origin, entry in zip(fields[::2], fields[1::2], strict=False):
        name, sep, value = entry.partition("\n")
        if _VIEW_KEYS.fullmatch(name):
            key = ("config", origin.removeprefix("file:"), name)
            out.setdefault(key, []).append(value if sep else "true")
    files = [root / where for name in ("info/attributes", "info/exclude")
             if (where := loop.sh(["git", "rev-parse", "--git-path",
                                   name]).stdout.strip())]
    xdg = pathlib.Path(os.environ.get("XDG_CONFIG_HOME")
                       or pathlib.Path.home() / ".config") / "git"
    for setting, default in (("core.attributesFile", "attributes"),
                             ("core.excludesFile", "ignore")):
        named = loop.sh(["git", "config", "--type=path", "--get",
                         setting]).stdout.strip()
        files.append(root / named if named else xdg / default)
    for path in files:
        if path.is_file():
            out["file", str(path), ""] = [
                path.read_bytes().decode(errors="surrogateescape")]
    return out

def _restore_hint(loop: LoopLike, key: tuple[str, str, str],
                  old: list[str] | None, number: int) -> str:
    """Что изменилось, что было и какой командой вернуть."""
    kind, where, name = key
    target = shlex.quote(where)
    if kind == "config":
        cmd = f"git config --file {target}"
        # Подсекция может содержать метасимволы, а строку вставляют в shell.
        key_arg = shlex.quote(name)
        if old is None:
            return f"{name} в {where}: не было; вернуть: {cmd} --unset-all {key_arg}"
        steps = [f"{cmd} --replace-all {key_arg} {shlex.quote(old[0])}",
                 *(f"{cmd} --add {key_arg} {shlex.quote(v)}" for v in old[1:])]
        return (f"{name} в {where}: было {', '.join(map(repr, old))}; "
                f"вернуть: {' && '.join(steps)}")
    if old is None:
        return f"файл {where}: не было; вернуть: rm {target}"
    copy = loop.state.dir / "log" / f"git-settings-{time.time_ns()}-{number}.orig"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_bytes(old[0].encode(errors="surrogateescape"))
    return (f"файл {where}: было {old[0][:200]!r}; "
            f"вернуть: cp {shlex.quote(str(copy))} {target}")

def git_meta_drift(loop: LoopLike) -> str:
    """Пусто, если настройки те же, что при старте прогона."""
    before = loop.git_meta_before
    if before is None:
        return ""
    try:
        now = git_meta(loop)
    except (OSError, state_mod.StateError) as e:
        return f"настройки git после задачи не читаются: {e}"
    changed = [k for k in sorted(before.keys() | now.keys())
               if before.get(k) != now.get(k)]
    if not changed:
        return ""
    return ("настройки git изменены во время прогона, ими можно спрятать работу "
            "из диффа. Прогон остановлен; верните настройки до следующего "
            "запуска (команды — из корня репозитория). "
            + " | ".join(_restore_hint(loop, k, before.get(k), i)
                         for i, k in enumerate(changed)))

def integrity_check(loop: LoopLike) -> list[str]:
    """§6.1: неприкосновенность истории и состояния петли.

    Deny-правила у Kimi недокументированы, а промпт — не гарантия:
    исполнителю ничто не мешает вызвать `git commit`, `git reset` или
    переписать `.swarm/tasks.json`, пометив задачу выполненной. Здесь
    проверяется не намерение, а ФАКТ — постфактум, но механически.
    Возвращает список нарушений.
    """
    bad = []
    head = loop.sh(["git", "rev-parse", "HEAD"]).stdout.strip()
    if loop.head_before and head != loop.head_before:
            # Кто сдвинул HEAD, проверка знать не может: у неё есть только
            # «до» и «после». На PILOT-1 его сдвинул ОПЕРАТОР — закоммитил
            # правку конфига, пока задача шла в фоне, — а формулировка
            # «исполнитель вышел за границы доверия» обвинила агента и
            # стоила круга разбирательства. Поэтому текст нейтрален, а
            # рядом показан сам коммит: автор и заголовок отвечают на
            # вопрос «моё это или нет» с одного взгляда.
        who = loop.sh(["git", "log", "-1", "--format=%an: %s",
                        head]).stdout.strip()
        bad.append(f"история изменилась во время задачи: HEAD "
                   f"{loop.head_before[:8]} -> {head[:8]}"
                   + (f" ({who})" if who else "")
                   + ". Коммитит только оркестратор; если коммит ваш —"
                     " задачу можно вернуть в очередь как есть")
    loop.git_tamper = git_meta_drift(loop)
    if loop.git_tamper:
        bad.append(loop.git_tamper)
    state_now = loop.state_fingerprint()
    if (loop.state_before and state_now is not None
            and state_now != loop.state_before):
            # Изменение состояния само по себе НЕ нарушение: через тот же
            # `.swarm/` работают и петля (set_status), и оператор
            # (`swarm answer` из соседнего процесса). Раньше проверка
            # сравнивала только «до» и «после» и роняла бегущую задачу,
            # когда оператор отвечал на вопрос ДРУГОЙ, — то есть инбокс,
            # заведённый чтобы спор не останавливал очередь, останавливал
            # её сам (пилот, c4rp).
            #
            # Разделитель — журнал: законная запись идёт через
            # `state.save_tasks` и объявляет там свой отпечаток. Если
            # текущее состояние совпадает с последним объявленным, все
            # изменения объяснены. Правка файла в обход API следа не
            # оставляет и остаётся нарушением.
            #
            # Граница честности: агент, дописавший в журнал поддельную
            # строку, обойдёт проверку. Она ловит небрежность и жадность,
            # а не подделку, — и это по-прежнему больше, чем ловилось до.
        declared = loop.declared_state_sha()
        if declared is None or declared != loop.state_sha(state_now):
            bad.append("состояние петли (.swarm/) изменено в обход API: "
                       "правка файла не объявлена в журнале")
        else:
                # Объяснено — сдвигаем базу, иначе следующая проверка той же
                # задачи сработает на том же самом изменении повторно.
            loop.state_before = state_now
    for marker, what in (("rebase-merge", "rebase"), ("rebase-apply", "rebase"),
                         ("MERGE_HEAD", "merge"),
                         ("CHERRY_PICK_HEAD", "cherry-pick")):
        # --git-path: в linked worktree `.git` — файл, маркеры не в нём.
        where = loop.sh(["git", "rev-parse", "--git-path", marker]).stdout.strip()
        if where and (pathlib.Path(loop.state.root) / where).exists():
            bad.append(f"репозиторий оставлен в состоянии {what}")
    return bad

def state_sha(blob: str) -> str:
    """Отпечаток очереди тем же способом, каким его объявляет запись."""
    state_mod = sys.modules.get("state")
    if state_mod is not None:
        sha: str = state_mod.tasks_sha(blob)
        return sha
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

def declared_state_sha(loop: LoopLike) -> str | None:
    """Последний отпечаток, объявленный законной записью состояния."""
    path = getattr(loop.state, "journal_path", None)
    if path is None:
        return None
    state_mod = sys.modules.get("state")
    if state_mod is None:
        return None
    declared: str | None = state_mod.last_declared_sha(path)
    return declared

def state_fingerprint(loop: LoopLike) -> str | None:
    path = getattr(loop.state, "tasks_path", None)
    if path is None:
        return None
    try:
        text: str = path.read_text(encoding="utf-8")
    except OSError:
        return None
    else:
        return text

def scope_check(loop: LoopLike, task: dict[str, Any],
                ) -> tuple[bool, list[str], list[str]]:
    """Границы задачи: разрешённые пути и неприкосновенность тестов.

    Принцип один: защита — от правки ЧУЖОГО, а не названного. Файл из
    защищённой зоны (tests/**, *.toml, ...) можно менять, только если
    `paths` задачи целятся в него ЯВНО.

    История правила — два урока, оба стоили кругов:

    1. Приёмка: у `feature-tests` исполнитель ОБЯЗАН писать свои
       тесты, и файлы из `paths` защищёнными не считались — но только
       для этого типа.
    2. Пилот (k3ad, s2ky — шесть сгоревших раундов): задача типа
       `feature` меняет поведение правила, чьё число диагностик
       ПРИШПИЛЕНО существующим тестом. Тест был явно назван в `paths`
       — и всё равно откатывался, потому что исключение работало
       по типу, а не по явности. Ни один тип не позволял «поменять
       код и обновить пришпиленный к нему тест» — а это самая
       обычная форма работы.

    Тонкость: широкий глоб защиту НЕ снимает. `crates/**` покрывает и
    тесты, но не целится в них; снимает защиту только паттерн, сам
    лежащий в защищённой зоне (`crates/x/tests/*.rs`, `zeus/Cargo.lock`).
    Иначе любой размашистый paths обнулял бы анти-gaming (§5.5).
    """
    allowed = task.get("paths") or []
    protected_raw = loop.config.get("protected_paths")
    if protected_raw is not None and not (
            isinstance(protected_raw, list)
            and all(isinstance(p, str) for p in protected_raw)):
        # Строка здесь — опечатка конфига, а не список: fnmatch умеет
        # только списки, и молча перебирал бы БУКВЫ. Предупреждение —
        # тем же каналом, что у reviewcycle (loop.ui), поведение —
        # умолчание (общий нормализатор boundarynote.normalize_protected,
        # та же диалектика, что у предревью-заметки).
        loop.ui(f"ВНИМАНИЕ: protected_paths не список строк "
                f"({protected_raw!r}) — петля работает на умолчании")
    protected = boundarynote_mod.normalize_protected(protected_raw)
    # E11, плечо B: файл, написанный НЕЗАВИСИМЫМ тестировщиком, снова
    # становится чужим тестом, хотя `paths` его называет. Без этого
    # исключения плечо было бы плечом A с лишним вызовом: исполнитель
    # волен переписать проверку под свою реализацию, и независимость
    # автора кончается на первом же неудобном тесте.
    authored = dict(getattr(loop, "_authored_tests", None) or {})

    def is_protected(path: str) -> bool:
        return any(fnmatch.fnmatch(path, p) for p in protected)

    # Контракт сверяется с копией петли, а не по списку изменённых: удалённый
    # или спрятанный от git сценарий в том списке не появился бы.
    contract_files = getattr(loop, "_contract_files", None) or {}
    unlocking = [pat for pat in allowed
                 if is_protected(pat) and pat not in authored]
    bad: list[str] = []
    touched_tests = contract_mod.tampered(loop.state.root, contract_files)
    for path in loop.state.changed_files():
        if path in contract_files:
            continue
        if state_mod.owned_by_loop(path):
                # Конфиг и состояние ПЕТЛИ — не материал задачи. Судить
                # их страж не имеет права ни при каком раскладе: на
                # PILOT-1 незакоммиченный swarm.toml, вернувшийся из
                # стеша, был прочитан как работа агента, и исполнитель
                # откатил два решения владельца (см. state.py).
            continue
        if path in loop.pre_existing or path in loop.run_dirt:
                # Лежало в дереве ДО старта задачи (`run --force`) — не
                # работа агента. revert такие файлы щадит, а страж без
                # этого исключения читал их как нарушение каждый раунд:
                # лимит выгорал об операторскую незакоммиченную правку,
                # которую никто не мог ни убрать, ни легализовать.
                # Цена решения: правку агента ПОВЕРХ такого файла страж
                # тоже не видит — этот риск оператор принял флагом --force.
                # run_dirt — то же множество на уровне ПРОГОНА: перезапуск
                # процесса и цикл stash/restore обнуляют pre_existing, а
                # операторская грязь от этого работой агента не становится.
            continue
        if not any(fnmatch.fnmatch(path, p) for p in allowed):
            bad.append(path)
            continue
        if path in authored:
            # Файл тестировщика лежит незакоммиченным, поэтому в списке
            # изменений он есть ВСЕГДА. Нарушение — только если
            # содержимое разошлось с тем, что он записал: свой же путь в
            # `paths` не отпирает файл, который писал не исполнитель.
            if loop.file_fingerprint(path) != authored[path]:
                touched_tests.append(path)
            continue
        if is_protected(path) and not any(
                fnmatch.fnmatch(path, u) for u in unlocking):
            touched_tests.append(path)
    ok = not bad and not touched_tests
    loop.state.metric(task=task["id"], phase="scope", ok=ok,
                      unexpected=bad, protected=touched_tests)
    return ok, bad, touched_tests

def _agent_changes(loop: LoopLike) -> list[str]:
    """Изменённое агентом: без чужой грязи и владений петли."""
    untouchable: set[str] = (getattr(loop, "pre_existing", set())
                             | getattr(loop, "run_dirt", set()))
    return [p for p in loop.state.changed_files()
            if p not in untouchable and not state_mod.owned_by_loop(p)]

def work_patch(loop: LoopLike) -> bytes:
    """Патч работы агента для восстановления после `revert`.

    Не `work_diff`: тот для ревьюера. Здесь нужны бинарное содержимое,
    байты без перекодировки переводов строк, сравнение с HEAD (а не с
    индексом) и ровно те файлы, которые снесёт `revert`.
    """
    changed = _agent_changes(loop)
    if not changed:
        return b""
    loop.state.git("add", "-A", "-N")
    return subprocess.run(
        ["git", "--literal-pathspecs", "diff", "--binary",
         *state_mod.DIFF_FLAGS, loop.state.diff_base(),
         "--", *changed],
        cwd=loop.state.root, capture_output=True, check=True).stdout

def revert(loop: LoopLike, paths: list[str] | None = None) -> list[str]:
    """Откат работы агента, включая СОЗДАННЫЕ файлы.

    `git checkout -- .` возвращает отслеживаемые файлы, но untracked
    не трогает: нарушитель оставался на диске и повторно ловился
    каждый раунд, делая нарушение границ неустранимым. Откатываем
    поимённо то, что реально изменено, — по всему дереву не метём,
    чтобы не задеть чужое.
    """
    changed = _agent_changes(loop) if paths is None else paths
    if not changed:
        return []
    # Решает HEAD, а не индекс: после `add -N` созданный файл «отслеживаем»,
    # и checkout из индекса оставлял бы вместо него пустышку.
    in_head: set[str] = set()
    if loop.state.diff_base() == "HEAD":
        # git_z падает на отказе: пустой список означал бы «удалить всё».
        in_head = set(state_mod.git_z(loop.state.root, "ls-tree", "-r", "-z",
                                      "--name-only", "HEAD"))
    # Сначала удаление: созданный файл может занимать место каталога из HEAD.
    for path in changed:
        if path in in_head:
            continue
        # Сквозь подменённый симлинком каталог нельзя ни нам, ни git:
        # `rm -f` удаляет такой файл снаружи сам. Снимаем только запись
        # индекса, симлинк — отдельный изменённый путь.
        linked = pathsafe.behind_symlink(loop.state.root, path)
        loop.sh(["git", "--literal-pathspecs", "rm", "-f", "--quiet",
                 "--ignore-unmatch", *(["--cached"] if linked else []),
                 "--", path])
        target = loop.state.root / path
        if not linked and (target.is_symlink() or target.is_file()):
            target.unlink()
    restore = [p for p in changed if p in in_head]
    if restore:
        loop.sh(["git", "--literal-pathspecs", "checkout", "-q", "HEAD",
                 "--", *restore])
    return changed

def commit(loop: LoopLike, task: dict[str, Any]) -> str | None:
    """Коммит принятой итерации; пустой diff — не ошибка (§4.4)."""
    env = {"GIT_AUTHOR_NAME": "swarm-executor",
           "GIT_AUTHOR_EMAIL": "executor@swarm.local",
           "GIT_COMMITTER_NAME": "swarm-orchestrator",
           "GIT_COMMITTER_EMAIL": "orchestrator@swarm.local"}
        # Конфиг петли в коммит задачи не входит: `git add -A` без
        # исключений закоммитил бы операторскую правку swarm.toml как
        # работу исполнителя. Именно add-then-unstage, а не pathspec с
        # :(exclude): явный pathspec поверх игнорируемого .swarm/ роняет
        # `git add` советом «Use -f» (замерено на 2.50). reset по путям,
        # которых нет в индексе, — тихий no-op.
    subprocess.run(["git", "add", "-A"], cwd=loop.state.root, check=True)
    subprocess.run(["git", "reset", "-q", "--", *state_mod.OWNED_ROOTS],
                   cwd=loop.state.root, check=True)
        # Здесь код возврата — ОТВЕТ, а не ошибка: 0 значит «нечего
        # коммитить», 1 — «есть изменения». check=True сломал бы логику.
    staged = subprocess.run(["git", "diff", "--cached", "--quiet"],
                            cwd=loop.state.root, check=False)
    if staged.returncode == 0:
        return None
    message = loop.agents.commit_message(task, loop.sh(["git", "diff",
                                                         "--cached"]).stdout)
    # RFC 22 §3.4: машинные трейлеры связывают коммит с задачами петли
    # и зеркалом в cod-doc; тема сообщения остаётся нетронутой.
    codoc_task = task.get("codoc_task") or f"ZRG-{task['id']}"
    message = (f"{message}\n\n"
               f"Swarm-Task: {task['id']}\n"
               f"Cod-Doc-Task: {codoc_task}")
    subprocess.run(["git", "commit", "-qm", message], cwd=loop.state.root,
                   check=True, env={**os.environ, **env})
        # Коммит оркестратора легален: сдвигаем базу, иначе следующая
        # проверка целостности обвинит агента в нашей же работе.
    loop.head_before = loop.sh(["git", "rev-parse", "HEAD"]).stdout.strip()
    return loop.sh(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()

def marks(root: str | pathlib.Path, paths: Iterable[str]) -> dict[str, str]:
    """Отпечатки содержимого; удалённый или нечитаемый файл — пустая строка."""
    out = {}
    for name in paths:
        path = pathlib.Path(root) / name
        try:
            data = (os.fsencode(path.readlink()) if path.is_symlink()
                    else path.read_bytes())
        except OSError:
            out[name] = ""
        else:
            out[name] = hashlib.sha256(data).hexdigest()
    return out


def cleanup(loop: LoopLike, task: dict[str, Any], reason: str) -> str | None:
    """Терминальный исход оставляет worktree чистым (§5.5.1).

    Два урока пилота, оба стоили работы:

    1. `git stash push` ОТКАЗЫВАЕТСЯ работать поверх записей
       intent-to-add: «Entry ... not uptodate. Cannot merge». А их
       оставляет `work_diff` — тот самый `git add -A -N`, которым
       созданные файлы делаются видимыми для `git diff`. Починка
       одного представления работы ломала другое, поэтому индекс
       сбрасывается перед стешем.
    2. Метка возвращалась БЕЗ проверки кода возврата. Запись задачи
       ссылалась на стеш `swarm:g1nt-invalid-verdict`, которого не
       существовало, и отправляла оператора искать работу там, где
       её нет. Не создался — так и скажем.

    3. Конфиг петли в стеш не входит. Именно стеш и был машиной
       отмывания на PILOT-1: quota-пауза унесла незакоммиченный
       swarm.toml вместе с работой, перезапуск застал чистое дерево,
       pre_existing оказался пуст — и вернувшийся из стеша конфиг
       страж прочитал как нарушение границ. Операторская правка
       конфига остаётся в дереве на виду; preflight назовёт её.
    """
    stashable = [p for p in loop.state.changed_files()
                 if not state_mod.owned_by_loop(p)]
    # Правка оператора, которой задача не касалась, остаётся в дереве.
    now = marks(loop.state.root, stashable)
    stashable = [p for p in stashable if loop.dirt_marks.get(p) != now[p]]
    if not stashable:
        return None
    if mixed := sorted(loop.dirt_marks.keys() & set(stashable)):
        # Правки оператора и задачи в одном файле не разделить.
        loop.state.log("stash_mixed", task=task["id"], files=mixed)
        loop.ui(f"    в стэш вместе с работой ушли ваши правки: {', '.join(mixed)}")
    loop.sh(["git", "reset", "-q"])
    label = f"swarm:{task['id']}-{reason}"
        # Стеш ПОИМЁННО, а не «всё с исключениями»: явный pathspec с
        # :(exclude) поверх игнорируемого .swarm/ роняет git тем же
        # советом «Use -f», что и add (см. commit). Список и так уже
        # вычислен — им и ограничиваемся.
    r = loop.sh(["git", "stash", "push", "-u", "-q", "-m", label,
                  "--", *stashable])
    if r.returncode != 0:
        loop.state.log("stash_failed", task=task["id"], reason=reason,
                       stderr=(r.stderr or "").strip()[:300])
        return None
    return label

def resume_stash(loop: LoopLike, sha: object) -> tuple[list[str], str | None]:
    """Наложить стэш задачи на дерево -> (файлы стэша, текст отказа).

    `apply`, не `pop`: стэш остаётся, пока его не уберёт человек. SHA лежит
    в tasks.json, а это данные: берётся только запись из `git stash list`.
    """
    if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", sha)
            and sha in loop.state.stash_shas()):
        return [], f"стэша {str(sha)[:64]!r} нет в `git stash list`"
    files = state_mod.git_z(loop.state.root, "stash", "show", "--name-only",
                            "--include-untracked", "--no-renames", "-z", sha)
    before = (loop.pre_existing | loop.run_dirt
              | set(loop.state.changed_files()))
    # Застейдженную чужую правку git слил бы со стэшем молча.
    if foreign := sorted(before.intersection(files)):
        return files, f"незакоммиченные правки тех же файлов: {', '.join(foreign)}"
    r = loop.sh(["git", "stash", "apply", "-q", sha])
    if r.returncode == 0:
        return files, None
    revert(loop, [p for p in loop.state.changed_files()
                  if p not in before and not state_mod.owned_by_loop(p)])
    return files, f"{r.stderr}\n{r.stdout}".strip() or "git stash apply не удался"

def _apply_patch(loop: LoopLike, diff_text: str | bytes) -> bool:
    """Вернуть worktree к сохранённому лучшему состоянию.

    Код возврата `git apply` обязан проверяться. Здесь работа уже
    снесена `revert`, и молчаливый провал восстановления означает, что
    петля пойдёт коммитить ПУСТОТУ, считая, что откатилась к лучшему
    состоянию. Худший из возможных исходов: работа потеряна, а история
    утверждает обратное.
    """
    if not diff_text.strip():
        return True
    data = diff_text.encode() if isinstance(diff_text, str) else diff_text
    r = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"],
                       cwd=loop.state.root, input=data, capture_output=True,
                       check=False)
    if r.returncode != 0:
        stderr = (r.stderr or b"").decode(errors="replace")
        loop.state.log("restore_failed", stderr=stderr.strip()[:300])
    return r.returncode == 0
