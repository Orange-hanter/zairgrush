"""Инструменты верификатора: только чтение, всё на Python (FAC-002).

Аргументы приходят от модели, то есть это недоверенный вход: путь не
выходит за корень (и по симлинку тоже), файлы с секретами закрыты, любой
вывод проходит секрет-фильтр, а стоимость вызова ограничена. Отказ —
строка-ответ инструмента, не исключение: модель обязана его прочитать.
"""
import fnmatch
import importlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from functools import cache
from typing import Any

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import boundarynote  # noqa: E402 — каталог добавлен строкой выше
import orclient  # noqa: E402
import pathsafe  # noqa: E402
import verify  # noqa: E402

# Внутренний разбор шаблона re (3.11+): по нему считается цена перебора.
_sre: Any = importlib.import_module("re._parser")

SUBMIT = "submit_verdict"
MAX_LINES = 400
MAX_CHARS = 20_000
MAX_MATCHES = 50
MAX_ENTRIES = 200
MAX_FILE_BYTES = 1_000_000
MAX_SCAN_BYTES = 20_000_000
SCAN_SECONDS = 5.0
MAX_PATTERN = 100
GREP_LINE = 400
# Верхняя граница числа путей перебора на строку (с учётом всех стартовых
# позиций): пускает два неограниченных повтора, три — уже нет. Нужна потому,
# что один re.search по таймеру не прервать.
MAX_PATHS = 100_000_000
# Каталоги, которые grep и glob не обходят: они съедали бы весь лимит.
SKIP_DIRS = frozenset({"node_modules", ".venv", "__pycache__", "target"})
CLOSED = (".git", ".swarm", ".env*", "*.pem", "*_rsa", "id_ed25519",
          ".netrc", "credentials.json")
# Те же запреты для git show: там имя файла приходит из истории.
CLOSED_PATHSPECS = tuple(
    f":(exclude,icase,glob)**/{name}{suffix}"
    for name in CLOSED if name != ".git" for suffix in ("", "/**"))


def denied(parts: tuple[str, ...]) -> bool:
    """Закрытое имя в любом месте пути. Регистр и формы Unicode не в счёт:
    ФС macOS открывает `.ſwarm` как `.swarm`."""
    return any(fnmatch.fnmatchcase(
        unicodedata.normalize("NFKC", part).casefold(), name)
        for part in parts for name in CLOSED)


def close_files(diff: str) -> str:
    """Дифф для внешнего API: у закрытых файлов вместо содержимого пометка.

    Пометка, а не пропуск: ревьюер обязан видеть, что файл изменён.
    """
    out = []
    for section in re.split(r"(?m)^(?=diff --git )", diff):
        head = section.partition("\n")[0]
        # Заголовок целиком — ради прежнего имени: у переименованного .env
        # diff_files называет только новое.
        parts = [tuple(re.split(r'[\s/"]+', head))] + [
            pathlib.PurePath(n).parts for n in boundarynote.diff_files(section)]
        if any(denied(p) for p in parts):
            out.append(head + "\n[closed file: changed, "
                       "content withheld from the external API]\n")
        else:
            out.append(section)
    return "".join(out)


def refuse_request(request: Any) -> str | None:
    """Проверки исполнением, закрытые для сторонней модели."""
    if not isinstance(request, dict):
        return None
    if request.get("kind") == "python":
        return "код от внешней модели не исполняется; назови тест (unittest)"
    path = str(request.get("arg") or "").partition(":")[2]
    if request.get("kind") == "git_show" and denied(
            pathlib.PurePath(path.strip()).parts):
        return "файл закрыт для чтения"
    return None


class Refused(Exception):  # noqa: N818 — это ответ инструмента, а не авария
    """Отказ инструмента; текст уходит модели."""


def _paths(seq: Any, inside: bool = False) -> int:
    """Число путей перебора, которые шаблон может породить на строке."""
    total = 1
    for op, arg in seq:
        name = str(op)
        if name.endswith("_REPEAT"):
            low, high, body = arg
            if inside or low > GREP_LINE:
                raise Refused("отказ: вложенный или слишком большой повтор")
            if _paths(body, inside=True) != 1:
                raise Refused("отказ: выбор внутри повтора")
            total *= min(high, GREP_LINE) - low + 1
        elif name == "BRANCH":
            total *= sum(_paths(b, inside) for b in arg[1])
        elif name == "SUBPATTERN":
            total *= _paths(arg[-1], inside)
        elif name == "ATOMIC_GROUP":
            total *= _paths(arg, inside)
        elif name in ("ASSERT", "ASSERT_NOT"):
            total *= _paths(arg[1], inside)
        elif name == "GROUPREF_EXISTS":
            total *= sum(_paths(b, inside) for b in arg[1:] if b is not None)
        if total > MAX_PATHS:
            raise Refused("отказ: слишком дорогой шаблон — упростите его")
    return total


def compile_safe(pattern: str) -> re.Pattern[str]:
    if len(pattern) > MAX_PATTERN:
        raise Refused(f"отказ: шаблон длиннее {MAX_PATTERN} символов")
    try:
        if _paths(_sre.parse(pattern)) * GREP_LINE > MAX_PATHS:
            raise Refused("отказ: слишком дорогой шаблон — упростите его")
        return re.compile(pattern)
    except (re.error, RecursionError, OverflowError) as e:
        raise Refused(f"отказ: шаблон не разобран: {e}") from None


def _matches(pattern: str, rel: str) -> bool:
    """Glob по сегментам: `**` — любое число каталогов. fnmatch не копит
    перебор на `*`, в отличие от самодельного перевода в regex."""
    want, have = pattern.split("/"), rel.split("/")

    @cache
    def go(i: int, j: int) -> bool:
        if i == len(want):
            return j == len(have)
        if want[i] == "**":
            return go(i + 1, j) or (j < len(have) and go(i, j + 1))
        return (j < len(have) and fnmatch.fnmatchcase(have[j], want[i])
                and go(i + 1, j + 1))

    return go(0, 0)


def _short(value: Any, name: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_PATTERN:
        raise Refused(f"отказ: {name} — строка не длиннее {MAX_PATTERN}")
    return value


class Toolbox:
    def __init__(self, root: pathlib.Path, key: str) -> None:
        self.root = root.resolve()
        self.key = key

    def _clean(self, text: str) -> str:
        return orclient.redact(text, self.key)

    def _resolve(self, rel: Any) -> pathlib.Path:
        if not isinstance(rel, str) or not rel or "\0" in rel:
            raise Refused("отказ: нужен путь относительно корня")
        if pathsafe.escapes_root(self.root, rel):
            raise Refused("отказ: путь за пределами репозитория")
        path = (self.root / rel).resolve()
        # И запрошенное имя, и то, куда оно ведёт: симлинк на .env.
        if (denied(pathlib.PurePath(rel).parts)
                or denied(path.relative_to(self.root).parts)):
            raise Refused("отказ: файл закрыт для чтения")
        return path

    def _text(self, path: pathlib.Path) -> str:
        """Содержимое файла, уже вычищенное: grep по сырому тексту дал бы
        угадывать секрет по совпадениям."""
        if not path.is_file():
            raise Refused("отказ: это не обычный файл")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise Refused("отказ: файл слишком большой")
        data = path.read_bytes()
        if b"\0" in data:
            raise Refused("отказ: двоичный файл")
        return self._clean(data.decode("utf-8", "replace"))

    def _walk(self) -> Iterator[tuple[str, pathlib.Path]]:
        for base, dirs, files in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs
                             if d not in SKIP_DIRS and not denied((d,)))
            for name in sorted(files):
                rel = (pathlib.Path(base) / name).relative_to(self.root)
                try:
                    yield rel.as_posix(), self._resolve(str(rel))
                except (Refused, OSError, RuntimeError):
                    continue

    def read_file(self, args: dict[str, Any]) -> str:
        lines = self._text(self._resolve(args.get("path"))).splitlines()
        start = args.get("start_line", 1)
        end = args.get("end_line", len(lines))
        if not isinstance(start, int) or not isinstance(end, int):
            raise Refused("отказ: start_line и end_line — целые числа")
        start = max(start, 1)
        end = min(max(end, 0), len(lines))
        chunk = lines[start - 1:min(end, start - 1 + MAX_LINES)]
        out = "\n".join(f"{start + i}\t{line}" for i, line in enumerate(chunk))
        if len(out) > MAX_CHARS or start - 1 + len(chunk) < end:
            out = out[:MAX_CHARS] + f"\n[обрезано; всего строк {len(lines)}]"
        return out or "[пусто]"

    def grep(self, args: dict[str, Any]) -> str:
        pattern = _short(args.get("pattern"), "pattern")
        glob = args.get("glob")
        if glob is not None:
            glob = _short(glob, "glob")
        limit = args.get("max", MAX_MATCHES)
        if not isinstance(limit, int):
            raise Refused("отказ: max — целое число")
        limit = min(max(limit, 1), MAX_MATCHES)
        rx = compile_safe(pattern)
        deadline = time.monotonic() + SCAN_SECONDS
        scanned = 0
        out: list[str] = []
        for rel, path in self._walk():
            if time.monotonic() > deadline or scanned > MAX_SCAN_BYTES:
                out.append("[поиск прерван по лимиту — сузьте glob]")
                break
            if glob and not _matches(glob, rel if "/" in glob else path.name):
                continue
            try:
                text = self._text(path)
            except (Refused, OSError):
                continue
            scanned += len(text)
            for number, line in enumerate(text.splitlines(), 1):
                if time.monotonic() > deadline:
                    break
                if rx.search(line[:GREP_LINE]):
                    out.append(f"{rel}:{number}: {line[:GREP_LINE]}")
                    if len(out) >= limit:
                        return self._clean("\n".join(out))
        return self._clean("\n".join(out)) or "[совпадений нет]"

    def glob(self, args: dict[str, Any]) -> str:
        pattern = _short(args.get("pattern"), "pattern")
        deadline = time.monotonic() + SCAN_SECONDS
        out: list[str] = []
        for rel, _path in self._walk():
            if len(out) >= MAX_ENTRIES or time.monotonic() > deadline:
                out.append("[список обрезан]")
                break
            if _matches(pattern, rel):
                out.append(rel)
        return self._clean("\n".join(out)) or "[файлов нет]"

    def list_dir(self, args: dict[str, Any]) -> str:
        path = self._resolve(args.get("path") or ".")
        if not path.is_dir():
            raise Refused("отказ: это не каталог")
        names = sorted(p.name + ("/" if p.is_dir() else "")
                       for p in path.iterdir() if not denied((p.name,)))
        if len(names) > MAX_ENTRIES:
            names = [*names[:MAX_ENTRIES], "[список обрезан]"]
        return self._clean("\n".join(names)) or "[пусто]"

    def git_show(self, args: dict[str, Any]) -> str:
        ref = args.get("ref")
        # `-x` git читает как опцию; `ref:path` шаблон не пропускает вовсе.
        shape = verify._GIT_REF  # noqa: SLF001 — один шаблон ссылки на петлю
        if (not isinstance(ref, str) or ref.startswith("-")
                or not shape.fullmatch(ref)):
            raise Refused("отказ: недопустимая ссылка git")
        # `^{commit}`: по sha блоба git отдал бы содержимое закрытого файла.
        done = subprocess.run(
            ["git", "show", "--no-ext-diff", "--no-textconv",
             "--end-of-options", f"{ref}^{{commit}}", "--", ".",
             *CLOSED_PATHSPECS],
            cwd=self.root, capture_output=True, check=False, timeout=30)
        if done.returncode != 0:
            raise Refused("отказ: git не нашёл такой коммит")
        out = self._clean(done.stdout.decode("utf-8", "replace"))
        return out if len(out) <= MAX_CHARS else out[:MAX_CHARS] + "\n[обрезано]"

    def handlers(self, batch: bool) -> dict[str, orclient.Handler]:
        tools: list[Callable[[dict[str, Any]], str]] = [
            self.read_file, self.grep, self.glob, self.list_dir]
        if batch:
            tools.append(self.git_show)
        return {tool.__name__: self._guarded(tool) for tool in tools}

    def _guarded(self, tool: Callable[[dict[str, Any]], str]) -> orclient.Handler:
        def call(args: dict[str, Any]) -> str:
            try:
                return tool(args)
            except Refused as e:
                return self._clean(str(e))
            except (OSError, ValueError, RuntimeError,
                    subprocess.SubprocessError) as e:
                # RuntimeError — петля симлинков при resolve().
                return f"отказ: {type(e).__name__}"
        return call


def _function(name: str, description: str,
              parameters: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters}}


def _object(required: list[str], **properties: str) -> dict[str, Any]:
    return {"type": "object", "required": required,
            "properties": {k: {"type": v} for k, v in properties.items()}}


def definitions(schema_text: str, batch: bool) -> list[dict[str, Any]]:
    tools = [
        _function("read_file", f"Read a file, at most {MAX_LINES} lines.",
                  _object(["path"], path="string", start_line="integer",
                          end_line="integer")),
        _function("grep", "Search files by a simple Python regular expression.",
                  _object(["pattern"], pattern="string", glob="string",
                          max="integer")),
        _function("glob", "List files matching a glob such as src/**/*.py.",
                  _object(["pattern"], pattern="string")),
        _function("list_dir", "List a directory.",
                  _object(["path"], path="string")),
    ]
    if batch:
        tools.append(_function("git_show", "Show one commit by its ref.",
                               _object(["ref"], ref="string")))
    tools.append(_function(SUBMIT, "Submit the final verdict, exactly once.",
                           json.loads(schema_text)))
    return tools
