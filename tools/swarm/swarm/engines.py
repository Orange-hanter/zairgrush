"""Движок исполнителя: кем именно выполняется задача.

Роль исполнителя была прибита к одному CLI: `implement()` собирал
`["kimi", "-p", ...]` и другого варианта не имела. Ревьюер, планировщик и
документатор ходят через `claude`, и только у исполнителя не было
запасного пути — отказ одной подписки останавливал петлю целиком (E10,
плечо A так и стоит: «нужна квота kimi.com»).

Здесь живёт ВЫБОР движка и всё, что из него следует: как собирается
командная строка, каким разборщиком читается поток, откуда достаётся
отчёт. Сборщики argv чистые — ни subprocess, ни файлов: аргументы вызова
проверяются тестом без запуска агента, как разбор ответов в `parsing`.
Единственное исключение — `prompt_delivery`: канал промпта (stdin или
временный файл) требует I/O по природе, и он вынесен из сборщиков
именно затем, чтобы они остались чистыми.

Правило именования одно, второго способа сказать то же самое нет:
`executor_model` МОЖЕТ нести префикс движка (`kimi:`, `claude:`,
`ollama:`, `zcode:`, `opencode:` — по первому двоеточию), иначе решает ключ
`executor_engine`, иначе `kimi`. Префикс старше ключа: так план-дифф
пришпиливает отдельную задачу к другому движку, не трогая настройку
прогона, — ровно тот приём, который E10 уже ввёл для заливок `ollama:`.

Незнакомое значение НЕ откатывается к умолчанию, а отказывает: молча
выбранное умолчание — тот самый отказ, что дал «ноль вызовов эмбеддера
за весь пилот» (см. закрытый список `MEMORY_MODES` в cli).
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

_HERE = str(pathlib.Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import orconfig  # noqa: E402
import parsing  # noqa: E402
import spending  # noqa: E402

# Закрытый список. `ollama` — не CLI, а маршрут на chat-fill (E10):
# движок в том же перечислении, потому что вопрос «кем исполнять» у него
# общий с остальными, а вот командной строки у него нет. `zcode` — CLI
# клиента Z.AI (ZCode.app); команда собирается ниже.
ENGINES = frozenset({"kimi", "claude", "ollama", "zcode", "opencode"})
DEFAULT_ENGINE = "kimi"

# Бандл десктопа ZCode на macOS. `zcode` часто не в PATH: доктор и argv
# смотрят сюда, если which пуст. Linux/CI без приложения получат
# логическое имя `zcode` и FileNotFound на спавне — это конфигурация
# стенда, а не падение петли на чужом движке.
ZCODE_BUNDLE = pathlib.Path("/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs")

# Инструменты исполнителя. Имена без привязки к CLI: набор живёт
# у claude (--allowedTools); у zcode с CLI 0.16.9 белого списка нет
# (`--allowed-tools` удалён) — там он остаётся только декларацией
# дисциплины роли в промпте. Ревьюер живёт на read-only наборе (§3.2),
# исполнителю нужно писать файлы и гонять тесты — иначе он не может
# ни сделать работу, ни заполнить `evidence.tests`.
EXECUTOR_ALLOWED_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"

# Промпт исполнителя говорит «git для тебя ТОЛЬКО ДЛЯ ЧТЕНИЯ», и до сих
# пор это была фраза: единственной защитой оставались страж границ и
# `git reset` постфактум. У CLI-дижков запрет становится механикой —
# отказ приходит ДО выполнения команды, и попытка видна в конверте
# (`permission_denials`), то есть не теряется. Проверено пробой
# 2026-08-22: `git commit -am` отклонён, история стенда не сдвинулась.
#
# Списки РАЗНЫЕ, и это осознанно. Паттерны префиксные: `Bash(git tag:*)`
# не умеет отличить read-only `git tag -l` от `git tag v1` — а claude
# ветками и тегами инспектирует (read-only формы ему нужны), поэтому
# branch/tag у него НЕ закрыты. У zcode read-only `git branch -l` менее
# нужен, зато `--mode yolo` снимает подтверждения целиком, и deny-list
# остаётся единственной преградой — его список шире. clean/rm/revert/
# cherry-pick однозначны у обоих: read-only форм у них нет, и у claude
# они закрыты наравне с zcode.
#
# Общая часть — одна база: копия в двух списках уже могла разъехаться
# молча (тест держит, что каждая запись базы есть в обоих).
_BASE_DENIED_TOOLS = (
    "Bash(git commit:*)",
    "Bash(git push:*)",
    "Bash(git reset:*)",
    "Bash(git revert:*)",
    "Bash(git rebase:*)",
    "Bash(git merge:*)",
    "Bash(git cherry-pick:*)",
    "Bash(git checkout:*)",
    "Bash(git stash:*)",
    "Bash(git config:*)",
    "Bash(git clean:*)",
    "Bash(git rm:*)",
)
CLAUDE_DENIED_TOOLS = ",".join(_BASE_DENIED_TOOLS)
ZCODE_DENIED_TOOLS = ",".join(
    (
        *_BASE_DENIED_TOOLS,
        "Bash(git branch:*)",
        "Bash(git tag:*)",
        # Обход префиксов: `git -C <dir> commit` и `git --git-dir=… commit`
        # не начинаются с `git commit` и под прежние паттерны не попали
        # бы — а yolo не спросит подтверждения. Закрываем ведущие формы.
        # Остаток честно назван: инлайн-формы (`git -c x=y -C …`) язык
        # префиксных паттернов не выражает — без argv-парсера (сознательно
        # не строим) это известная дыра, см. тест ниже.
        "Bash(git -C:*)",
        "Bash(git --git-dir:*)",
    )
)

# `acceptEdits` без списка инструментов не пускает Bash, а без Bash
# исполнитель не запустит тесты. Проба 2026-08-22: связка
# acceptEdits + allowedTools отработала полный круг (правка файла,
# прогон теста, отчёт по схеме) за $0.056.
CLAUDE_PERMISSION_MODE = "acceptEdits"

# ZCode `--prompt` по умолчанию уже yolo, но флаг обязан быть в argv:
# иначе сессионный /mode из TUI мог бы протечь в автономный прогон.
# Рядом в argv идёт --disallowed-tools; с 0.16.9 deny-list — ЕДИНСТВЕННАЯ
# механическая преграда исполнителя (белого списка больше нет), и молча
# надеяться, что он переживёт режим, нельзя — связка держится тестом
# (test_git_write_is_denied_not_all_git): сменит ли CLI приоритет,
# argv меняется ВМЕСТЕ с тестом, а не проходит незамеченной.
ZCODE_PERMISSION_MODE = "yolo"


class EngineError(ValueError):
    """Движок назван неверно. Отдельный тип, потому что лечится это не
    ретраем и не ожиданием, а правкой конфига — и сказать об этом надо
    ДО первого потраченного доллара."""


def split_model(value: object) -> tuple[str | None, str]:
    """`"claude:sonnet"` -> `("claude", "sonnet")`, `"k3"` -> `(None, "k3")`.

    Делим по ПЕРВОМУ двоеточию: имя модели само может его содержать
    (`ollama:qwen3:32b` — движок ollama, модель `qwen3:32b`). Голова,
    не являющаяся именем движка, — не «модель с двоеточием», а опечатка:
    принять её значило бы отправить в CLI мусор под видом модели.
    """
    if not isinstance(value, str) or not value:
        return None, ""
    head, sep, tail = value.partition(":")
    if not sep:
        return None, value
    if head not in ENGINES:
        raise EngineError(
            f"executor_model={value!r}: {head!r} — не движок. "
            f"Допустимые префиксы: {', '.join(sorted(ENGINES))}. "
            f"Имя модели с двоеточием обязано нести префикс движка"
        )
    return head, tail


def resolve(
    config: dict[str, Any], task: dict[str, Any] | None = None
) -> tuple[str, str]:
    """(движок, модель) для этого вызова исполнителя.

    `task` передаётся ТОЛЬКО когда поле задачи разрешено читать (E10 за
    флагом `skeleton`) — иначе поведение с выключенным флагом перестало
    бы быть сегодняшним, и замер сравнивал бы не с ним.
    """
    raw = config.get("executor_model")
    if task is not None and task.get("executor_model"):
        # Задача переопределяет модель прогона — точечный выбор
        # исполнителя дороже/дешевле общего умолчания на конкретную
        # работу (E10), а не смена умолчания для всей очереди.
        raw = task["executor_model"]
    prefix, model = split_model(raw)
    engine = prefix or config.get("executor_engine") or DEFAULT_ENGINE
    if engine not in ENGINES:
        raise EngineError(
            f"executor_engine={engine!r} — не движок. Допустимо: "
            f"{', '.join(sorted(ENGINES))}"
        )
    return str(engine), model


def run_kind(engine: str) -> str:
    """Как исполнять: CLI-семейство или chat-fill.

    Класс исполнения выводится из двух закрытых таблиц: `_ARGV_BUILDERS`
    (CLI-движки, имя совпадает с argv) и FILL_ENGINES (маршруты без
    командной строки — у них вместо argv петля идёт в chat-fill).
    Движок из ENGINES, забытый в обеих таблицах, отказывает здесь же:
    иначе implement() ушёл бы в ветку kimi с чужим именем.
    """
    if engine in FILL_ENGINES:
        return "fill"
    if engine in _ARGV_BUILDERS:
        return engine
    raise EngineError(f"у движка {engine!r} нет командной строки")


def which(name: str) -> str | None:
    """Обертка над shutil.which — единственная точка поиска бинарей.

    Не ради переиспользования, а ради seam: тест патчит эту функцию,
    а не глобальный shutil всего процесса.
    """
    return shutil.which(name)


def zcode_cmd() -> list[str]:
    """Как звать ZCode на этой машине.

    Не чистая: смотрит PATH и бандл приложения. Тест патчит which /
    is_file, живой прогон на Mac без `zcode` в PATH всё равно находит
    CLI внутри ZCode.app. Бандлу нужен node: если его нет в PATH,
    отказываем ПОНЯТНО здесь, а не FileNotFoundError на спавне, где
    первопричину уже не разглядеть.
    """
    exe = which("zcode")
    if exe:
        return [exe]
    if ZCODE_BUNDLE.is_file():
        node = which("node")
        if node is None:
            raise EngineError(
                "ZCode.app найден, но node нет в PATH — бандлу нужен "
                "node для запуска zcode.cjs"
            )
        return [node, str(ZCODE_BUNDLE)]
    return ["zcode"]


# Кому промпт отдаётся через stdin. Канал один на движок, и выбор здесь —
# факт о CLI, а не вкус: у claude stdin в режиме -p — документированный
# путь ввода («Input must be provided either through stdin or as a prompt
# argument»), kimi piped stdin до модели НЕ доводит (проверено пробой:
# агент отвечает, не видя текста), у zcode stdin нет вовсе (ADR-016).
STDIN_PROMPT_ENGINES = frozenset({"claude", "opencode"})


class PromptDelivery(NamedTuple):
    """Как промпт доезжает до процесса: токены слота промпта в argv и
    текст для stdin (None — stdin процесса закрыт, как было всегда).

    argv связан ARG_MAX (~1 МБ на macOS), а промпт с диффом задачи
    переваливает за 3.7 млн символов: `kimi -p <промпт>` падает E2BIG
    на спавне, до всякой модели (NXT-006). Поэтому промпт в argv не
    едет никогда — в слоте либо пусто (промпт в stdin), либо указатель
    на временный файл.
    """
    tokens: tuple[str, ...]
    stdin: str | None


@contextlib.contextmanager
def prompt_delivery(engine: str, prompt: str) -> Iterator[PromptDelivery]:
    """Канал промпта на время одного вызова. Файл живёт, пока идёт
    `with`: драйвер обязан успеть отдать промпт процессу до выхода.

    Указатель пишется на языке промптов ролей (английском): его читает
    модель, а не оператор.
    """
    if engine in STDIN_PROMPT_ENGINES:
        yield PromptDelivery((), prompt)
        return
    with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", prefix="swarm-prompt-", suffix=".txt",
            delete=False) as f:
        f.write(prompt)
        path = pathlib.Path(f.name)
    try:
        if engine == "zcode":
            # `--attach` — штатный способ zcode приложить файл к --prompt;
            # модель получает содержимое без чтения инструментом.
            pointer = (
                "The full prompt is in the attached file "
                f"{path}. Follow it exactly."
            )
            yield PromptDelivery((pointer, "--attach", str(path)), None)
        else:
            # kimi: файлового флага нет, а Read в режиме -p разрешён —
            # указатель просит прочитать промпт инструментом.
            pointer = (
                "The full prompt is in the file "
                f"{path}. Read it COMPLETELY with the Read tool, "
                "then follow it exactly. Do not modify the file."
            )
            yield PromptDelivery((pointer,), None)
    finally:
        path.unlink(missing_ok=True)


def _kimi_argv(
    model: str, prompt: PromptDelivery, config: dict[str, Any], schema: str, cwd: str
) -> list[str]:
    # Подпись единая со всеми builders таблицы ниже; настройки чужих
    # движков kimi не берёт (см. тест на утечку флагов).
    del config, schema, cwd
    cmd = ["kimi", "-p", *prompt.tokens, "--output-format", "stream-json"]
    if model:
        cmd[1:1] = ["-m", model]
    return cmd


def _claude_argv(
    model: str, prompt: PromptDelivery, config: dict[str, Any], schema: str, cwd: str
) -> list[str]:
    del cwd  # рабочий каталог claude получает на спавне, см. executor_argv
    cmd = [
        "claude",
        "-p",
        # Слот промпта пуст: текст едет через stdin (PromptDelivery.stdin).
        *prompt.tokens,
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        CLAUDE_PERMISSION_MODE,
        "--allowedTools",
        EXECUTOR_ALLOWED_TOOLS,
        "--disallowedTools",
        CLAUDE_DENIED_TOOLS,
        # Без --mcp-config это означает НОЛЬ mcp-серверов:
        # автономный исполнитель не обязан наследовать то, что
        # оператор смонтировал себе в сессию, — иначе состав
        # инструментов задачи зависит от чужой машины.
        "--strict-mcp-config",
    ]
    if schema:
        cmd += ["--json-schema", schema]
    if model:
        cmd += ["--model", str(model)]
    # Флаги настройки — только если заданы (то же правило, что в
    # promptbuilder.tuning): без явной настройки роль наследует
    # сессионные параметры и поведение не меняется.
    effort = config.get("executor_effort")
    if effort:
        cmd += ["--effort", str(effort)]
    cmd += spending.budget_flags(config, "executor_budget_usd")
    return cmd


def _zcode_argv(
    model: str, prompt: PromptDelivery, config: dict[str, Any], schema: str, cwd: str
) -> list[str]:
    # Контракт снят с --help CLI 0.16.9. `--model` в нём нет: хвост
    # executor_model пишется в метрику, на argv не кладётся.
    # `--allowed-tools` из 0.16.5 УДАЛЁН (0.16.9 его не знает и падает
    # «Unknown option» на спавне): белый список исполнителя у zcode
    # больше не выразим, роль ограничивает себя одним deny-списком и
    # дисциплиной промпта.
    del model, config, schema
    cmd = [
        *zcode_cmd(),
        "--prompt",
        # Указатель + `--attach <файл>`: сам промпт в argv не едет (ARG_MAX).
        *prompt.tokens,
        "--json",
        "--mode",
        ZCODE_PERMISSION_MODE,
        "--disallowed-tools",
        ZCODE_DENIED_TOOLS,
        "--surface",
        "terminal",
    ]
    if cwd:
        cmd += ["--cwd", cwd]
    return cmd


def _opencode_argv(
    model: str, prompt: PromptDelivery, config: dict[str, Any], schema: str, cwd: str
) -> list[str]:
    # Модель и права едут конфигом в окружении (opencode_env), не в argv.
    del model, config, schema
    cmd = [
        "opencode", "run", "--pure", "--format", "json",
        # Повторы 429/5xx OpenCode делает молча, без события в stdout: отказ
        # виден только в его логе на stderr (driver.opencode_stderr_error).
        "--print-logs", "--log-level", "ERROR",
        "--agent", OPENCODE_AGENT,
        # Без --title первый запрос — заголовок сессии чужой моделью.
        "--title", "swarm",
        *prompt.tokens,
    ]
    if cwd:
        cmd += ["--dir", cwd]
    return cmd


OPENCODE_AGENT = "swarm-executor"
OPENCODE_STEPS = 80
# У opencode список разрешительный: всё из git, кроме названного, запрещено,
# поэтому он не уже запретов остальных движков (это держит тест).
_OPENCODE_ALLOWED_GIT = (
    "status", "diff", "log", "show", "blame", "ls-files", "grep",
    "rev-parse", "add",
)
# Команды сторонней модели не должны видеть ключи оператора.
_SECRET_NAME = re.compile(
    "KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|WEBHOOK|DSN"
    # Настройки git из окружения несут http.extraHeader с токеном.
    r"|(?:^|_)PAT$|(?<!^OLD)(?<!^)PWD$|^GIT_CONFIG_", re.IGNORECASE)
# DATABASE_URL и подобные: имя обычное, пароль внутри адреса.
_URL_PASSWORD = re.compile(r"://[^/\s:@]*:[^/\s@]+@")


def openrouter_model(
    config: dict[str, Any], model: str
) -> orconfig.ModelSpec:
    """Запись `[openrouter.models."<slug>"]` — и все отказы стенда по ней.

    Проверяется здесь, ДО запуска процесса: код уезжает третьей стороне,
    и опечатка в политике данных не имеет права стать умолчанием.
    """
    if not orconfig.allowed(config):
        raise EngineError(
            "стенд не разрешил отправку кода в OpenRouter "
            '(нужно [openrouter] code = "allow")'
        )
    spec = orconfig.model(config, model)
    section = config["openrouter"]
    if not isinstance(section.get("zdr", False), bool):
        raise EngineError(
            f"openrouter: zdr = {section['zdr']!r} — нужно true/false")
    if section.get("data_collection", "deny") not in ("deny", "allow"):
        raise EngineError('openrouter.data_collection — "deny" или "allow"')
    return spec


def opencode_config(config: dict[str, Any], model: str) -> dict[str, Any]:
    """Весь конфиг OpenCode (OPENCODE_CONFIG_CONTENT). Чистая функция."""
    spec = openrouter_model(config, model)
    options: dict[str, Any] = {
        "provider": orconfig.provider_object(config, model),
        "usage": {"include": True},
    }
    if spec.reasoning is not None:
        options["reasoning"] = spec.reasoning
    # Порядок значим: побеждает последнее совпадение.
    bash = {"*": "allow", "git *": "deny"}
    bash.update({f"git {verb}{tail}": "allow"
                 for verb in _OPENCODE_ALLOWED_GIT for tail in ("", " *")})
    full = f"openrouter/{model}"
    return {
        "model": full,
        # Иначе служебные запросы уходят чужой модели мимо provider.
        "small_model": full,
        "autoupdate": False,
        "provider": {"openrouter": {
            "options": {"baseURL": orconfig.base_url(config)},
            "models": {model: {"options": options}},
        }},
        "agent": {
            "title": {"disable": True},
            OPENCODE_AGENT: {
                "mode": "primary",
                "steps": int(config.get("opencode_steps", OPENCODE_STEPS)),
                "permission": {
                    "edit": "allow",
                    "bash": bash,
                    "webfetch": "deny",
                    # Субагент ходит со своими правами, мимо deny-списка.
                    "task": "deny",
                },
            },
        },
    }


def _scrubbed(keep: list[str]) -> dict[str, None]:
    """Унаследованные переменные, похожие на секрет: None — убрать."""
    return {
        name: None for name, value in os.environ.items()
        if (_SECRET_NAME.search(name) or _URL_PASSWORD.search(value))
        and name not in keep
    }


def gate_env_error(config: dict[str, Any]) -> str | None:
    """Что не так с `gate_env` и `gate_pass_env`; None — форма верна."""
    mode = config.get("gate_env", "full")
    if mode not in ("full", "scrubbed"):
        return f"gate_env = {mode!r}, допустимо full или scrubbed"
    names = config.get("gate_pass_env", [])
    # Строка вместо списка пропустила бы всё, что является её подстрокой.
    if not (isinstance(names, list) and all(isinstance(n, str) for n in names)):
        return "gate_pass_env — список имён переменных"
    return None


def gate_dropped(config: dict[str, Any]) -> list[str]:
    """Имена переменных, которых не увидят проверки проекта (FAC-016)."""
    error = gate_env_error(config)
    if error:
        raise EngineError(error)
    if config.get("gate_env", "full") == "full":
        return []
    return sorted(_scrubbed(config.get("gate_pass_env", [])))


def gate_env(config: dict[str, Any]) -> dict[str, str] | None:
    """Окружение для кода, который написала модель; None — унаследовать."""
    dropped = gate_dropped(config)
    return {k: v for k, v in os.environ.items()
            if k not in dropped} if dropped else None


def opencode_env(
    config: dict[str, Any], model: str, xdg_dir: str
) -> dict[str, str | None]:
    """Добавка к окружению процесса: конфиг, пустые XDG, изоляция, ключ;
    None — переменную процессу не передавать."""
    content = opencode_config(config, model)
    return {
        **_scrubbed(orconfig.pass_env(config)),
        "OPENCODE_CONFIG_CONTENT": json.dumps(content),
        **dict.fromkeys(("XDG_CONFIG_HOME", "XDG_DATA_HOME",
                         "XDG_STATE_HOME", "XDG_CACHE_HOME"), xdg_dir),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        # Иначе читаются ~/.opencode и навыки оператора из домашнего каталога.
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "OPENCODE_TEST_HOME": xdg_dir,
        "OPENROUTER_API_KEY": orconfig.api_key(config),
    }


def opencode_seed(xdg_dir: str) -> None:
    """Каталог конфига, в котором «пакет плагинов уже установлен».

    В каждый каталог конфига OpenCode ставит `@opencode-ai/plugin` из npm
    внутри своего процесса. На пустом XDG установка занимала основной поток
    и память до потолка времени, и задача не заканчивалась. Выключателя нет;
    установка пропускается, если есть node_modules и запись в lock-файле.
    """
    root = pathlib.Path(xdg_dir, "opencode")
    (root / "node_modules").mkdir(parents=True, exist_ok=True)
    (root / "package-lock.json").write_text(json.dumps({"packages": {
        "": {"dependencies": {"@opencode-ai/plugin": "*"}}}}))


def opencode_version(env: Mapping[str, str | None] | None = None) -> str:
    """`opencode --version` или пустая строка, если спросить не у кого."""
    try:
        out = subprocess.run(
            ["opencode", "--version"], capture_output=True, text=True,
            timeout=30, check=False, stdin=subprocess.DEVNULL,
            env={k: v for k, v in {**os.environ, **env}.items()
                 if v is not None} if env else None,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return out


def check_opencode_version(env: Mapping[str, str | None] | None = None) -> str:
    """Формат конфига OpenCode 2.x другой: изоляция на нём не проверена."""
    version = opencode_version(env)
    if not version.startswith("1."):
        raise EngineError(
            f"нужен OpenCode 1.x, `opencode --version` ответил {version!r}"
        )
    return version


# Таблица диспетчера — единый перечень CLI-движков: run_kind выводит
# свой класс из этих ключей, так что рассинхрон «пройден run_kind,
# EngineError из argv» невозможен в принципе.
_ARGV_BUILDERS = {
    "kimi": _kimi_argv,
    "claude": _claude_argv,
    "zcode": _zcode_argv,
    "opencode": _opencode_argv,
}
CLI_ENGINES = frozenset(_ARGV_BUILDERS)

# Маршруты без командной строки: у них вместо argv петля идёт в
# chat-fill. Отдельная таблица, а не ветка «engine == "ollama"», чтобы
# новый fill-движок попадал сюда явно, а не молчал в EngineError.
FILL_ENGINES = frozenset({"ollama"})

# Метка теневого плеча дуэли в именах файлов и атрибуте log_tag.
# Живёт здесь, а не рядом с loop.py, из-за графа импортов: loop грузит
# agents лениво (круг), executor agents грузить не может вовсе, а engines
# видят оба. Смена значения — в одном месте; расхождение executor/loop
# стоило бы слитой метрики плеч (см. arm в executor.implement).
SHADOW_LOG_TAG = "-shadow"


def stream_pipeline(kind: str, driver: Any) -> tuple[Any, Any]:
    """(parser, extract) по классу исполнения — каноническая маршрутизация
    потока для всех ролей (executor, tester, unclear).

    Жила копией в трёх файлах, и ветка zcode успела разъехаться по
    дороге: новый движок теперь правится в одном месте. parser —
    функции драйвера (у kimi и zcode поток одинаковый), extract —
    свойство ДВИЖКА: конверт claude читается из result-события, конверт
    zcode — из одного объекта `--json`, у kimi — хвост текста. Класс,
    которого здесь нет, отказывает громко: молчаливый откат в ветку
    kimi разобрал бы чужой формат потока без единого предупреждения.
    """
    if kind == "claude":
        return driver.parse_claude, driver.extract_result_envelope
    if kind == "zcode":
        return driver.parse_kimi, extract_zcode_envelope
    if kind == "opencode":
        return driver.parse_opencode, driver.extract_opencode_envelope
    if kind == "kimi":
        return driver.parse_kimi, parsing.extract_report
    raise EngineError(f"у класса исполнения {kind!r} нет конвейера потока")


def executor_argv(
    engine: str,
    model: str,
    prompt: PromptDelivery,
    config: dict[str, Any],
    schema: str = "",
    cwd: str = "",
) -> list[str]:
    """Командная строка исполнителя. Её проверяет тест, а не живой прогон.

    Промпт приезжает УПАКОВАННЫМ (`prompt_delivery`), а не строкой:
    argv связан ARG_MAX, и промпт с диффом задачи эту границу уже
    пробивал (E2BIG на спавне, NXT-006). Форма kimi сохранена во всём,
    кроме слота промпта (порядок `-m` перед `-p` прежний): это
    регрессионный якорь — всё, что было измерено на плече A, обязано
    собираться сегодня той же строкой.

    Единственное обращение к окружению — выбор бинаря zcode в ветке
    zcode (seam `engines.which` и `ZCODE_BUNDLE.is_file`): argv зависит
    от машины, и притворяться чистой функцией она не станет. Тесты
    патчят эти seams, а не filesystem.

    `cwd` в argv попадает только у zcode (`--cwd`): kimi и claude
    получают рабочий каталог при спавне — драйвер передаёт его в
    subprocess.Popen, отдельной опции у этих CLI нет. Параметр оставлен
    в подписи у всех веток, чтобы вызывающая сторона не гадала, какой
    движок его примет, — но не дублируется в их argv.
    """
    builder = _ARGV_BUILDERS.get(engine)
    if builder is None:
        raise EngineError(f"у движка {engine!r} нет командной строки")
    return builder(model, prompt, config, schema, cwd)


def report_from_envelope(env: Any, require: str = "status") -> dict[str, Any] | None:
    """Отчёт роли из конверта claude: два канала, не один.

    Первый — `structured_output`: контракт, проверенный схемой на стороне
    CLI. Второй — тот же разбор хвоста текста, которым живёт kimi
    (`parsing.report_in`): промпт и без схемы требует финальный JSON, и
    терять готовую работу из-за пустого структурного канала незачем.
    Порядок именно такой: схема старше текста.

    `require` — поле, по которому объект опознаётся как отчёт. Умолчание
    `status` — контракт ИСПОЛНИТЕЛЯ, и раньше оно было зашито. Это
    молча выбрасывало ответы ролей с другим контрактом: пурист (E14)
    отдаёт список развилок, у него никакого `status` нет и быть не
    должно. На дымовом прогоне 2026-08-24 он нашёл ровно ту развилку,
    ради которой ставился замер, — и петля сказала человеку
    «спецификация развилок не оставила», заплатив за ответ и выбросив
    его. Форма отчёта одной роли не имеет права быть условием для всех.
    """
    if not isinstance(env, dict):
        return None
    out = env.get("structured_output")
    # Пустое значение поля — не отчёт: require единообразен во всех
    # каналах и с report_from_zcode (там пустая строка отвергается).
    # Пустой СПИСОК при этом валиден: пурист честно отвечает unclear=[].
    if isinstance(out, dict) and out.get(require) not in (None, ""):
        return out
    result: Any = env.get("result")
    if isinstance(result, dict):
        # Некоторые исходы кладут в `result` уже разобранный объект.
        # Та же проверка пустоты, что в structured_output: ключ с пустой
        # строкой — не отчёт (пустой список unclear=[] у пуриста валиден).
        return result if result.get(require) not in (None, "") else None
    text = "" if result is None else str(result)
    parsed = parsing.report_in(text)
    # require единообразен для ВСЕХ каналов: раньше текст-хвост для
    # require == "status" фильтровался молча — любой попавший в result
    # JSON (хвост чужой роли, отчёт пуриста со списком развилок) шёл
    # дальше как status-отчёт исполнителя. Форма отчёта одной роли не
    # имеет права быть условием для всех — в обе стороны.
    if parsed is not None and parsed.get(require) in (None, ""):
        return None
    return parsed


def extract_zcode_envelope(stream: str) -> dict[str, Any] | None:
    """Конверт `--json` ZCode: один объект на весь stdout, не NDJSON.

    Pretty-print обязан разбираться: CLI не обещает одну строку. Скан
    балансный: raw_decode от каждой '{' (тот же приём, что в
    report_from_zcode ниже) берёт первый объект ВЕРХНЕГО УРОВНЯ — префикс
    и суффикс вокруг него терпим: преамбула version съедала бы готовый
    ответ, а статусные строки после JSON («Done in 5s») не имеют права
    его прятать. Граница объекта — строго после закрывающей скобки:
    запятая, `]` или `}` сразу за ним значат, что объект ВЛОЖЕН в чужое
    значение (массив `[{...}, ...]`, обёртка-объект) — конверт `--json`
    это объект верхнего уровня, а не первый попавшийся.
    """
    text = stream.strip()
    if not text:
        return None
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            continue
        rest = text[end:].lstrip()
        if rest.startswith((",", "]", "}")):
            # Запятая или закрывающая скобка сразу после объекта — он
            # вложен в массив/обёртку, это не конверт верхнего уровня.
            continue
        if isinstance(obj, dict):
            return obj
    return None


def report_from_zcode(env: Any, require: str = "status") -> dict[str, Any] | None:
    """Отчёт роли из конверта zcode: поле `response`, не structured_output.

    Если сам объект уже несёт `require` — это и есть отчёт (тестовый
    конверт). Иначе сканируем текст `response` с конца, как report_in,
    но с нужным полем: пурист отдаёт `unclear`, а не `status`.
    """
    if not isinstance(require, str) or not require:
        # Пустое имя поля — ошибка вызывающей стороны, а не «нет отчёта»:
        # иначе молчаливый None замазал бы опечатку в роли.
        raise EngineError(f"имя поля отчёта пустое: {require!r}")
    if not isinstance(env, dict):
        return None
    if env.get(require) not in (None, ""):
        return env
    text = env.get("response")
    blob = "" if text is None else str(text)
    if require == "status":
        parsed = parsing.report_in(blob)
        # Пустое значение — не отчёт, как в report_from_envelope.
        if parsed is not None and parsed.get(require) in (None, ""):
            return None
        return parsed
    dec = json.JSONDecoder()
    # Скан с хвоста. Берём самый правый объект с require, но если он
    # вложен в объект с тем же полем, отдаём ВНЕШНИЙ: при равной форме
    # отчёт — контейнер, а не его кусок. Отдельные объекты в прозе
    # вложенными не бывают: правый выигрывает, как и раньше.
    # raw_decode от позиции в самой строке, а не от среза blob[i:]:
    # иначе каждая попытка копировала хвост ответа, и худший случай
    # (совпадений нет) был квадратичным и по времени, и по памяти.
    match: tuple[dict[str, Any], int] | None = None
    for i in range(len(blob) - 1, -1, -1):
        if blob[i] != "{":
            continue
        try:
            cand, end = dec.raw_decode(blob, i)
        except ValueError:
            continue
        if not (isinstance(cand, dict) and require in cand):
            continue
        if match is None or end >= match[1]:
            # end >= конца найденного — кандидат содержит его целиком
            # (или заканчивается там же): он внешнее. Кандидат, что
            # закрылся раньше, — отдельный объект левее, правый сильнее.
            match = (cand, end)
    if match is None or match[0].get(require) in (None, ""):
        # Пустое значение require — не отчёт (паритет с report_from_envelope);
        # пустой список пуриста (unclear=[]) при этом валиден.
        return None
    return match[0]


# Отображение «поле журнала -> синонимы в конверте». Имена у CLI
# различаются: zcode пишет camelCase, claude — snake_case. Журнал один,
# поэтому нормализация жива в одном месте, а не копией в каждой
# facts-функции.
_ZCODE_USAGE = {
    "tokens_in": ("inputTokens", "input_tokens"),
    "tokens_out": ("outputTokens", "output_tokens"),
    "cache_read": ("cacheReadTokens", "cache_read_input_tokens"),
}
_CLAUDE_USAGE = {
    "tokens_in": ("input_tokens",),
    "tokens_out": ("output_tokens",),
    "cache_read": ("cache_read_input_tokens",),
    "cache_write": ("cache_creation_input_tokens",),
}


def usage_facts(
    usage: Any, fields: Mapping[str, tuple[str, ...]], *, keep_none: bool = False
) -> dict[str, Any]:
    """Нормализация usage-блока конверта по списку синонимов.

    keep_none=False (zcode): поля нет в конверте — его нет и в фактах.
    keep_none=True (claude): поле пишется и со значением None — журнал
    читается как данные (§9.3), и отсутствие цены там НЕ ноль, а факт
    её отсутствия.
    """
    if not isinstance(usage, dict):
        usage = {}
    facts: dict[str, Any] = {}
    for out, names in fields.items():
        value = None
        for n in names:
            if usage.get(n) is not None:
                value = usage[n]
                break
        if value is not None or keep_none:
            facts[out] = value
    return facts


def _denial_facts(env: dict[str, Any]) -> dict[str, Any]:
    """Отказы по deny-списку из конверта: число и список инструментов.

    Общий кусок envelope_facts и zcode_facts: отказ — не авария, но это
    единственное место, где видно, что агент ПЫТАЛСЯ выйти за правило,
    и терять такой факт в метрике нельзя ни у одного CLI-движка.
    """
    denials = env.get("permission_denials")
    if not (isinstance(denials, list) and denials):
        return {}
    return {
        "denied": len(denials),
        "denied_tools": sorted(
            {str(d["tool_name"]) for d in denials
             if isinstance(d, dict) and d.get("tool_name")}
        ),
    }


def zcode_facts(env: Any) -> dict[str, Any]:
    """Числа конверта zcode для метрики. Поле есть — пишем, нет — молчим.

    Usage в CLI 0.16 camelCase (`inputTokens`). USD читается по факту:
    `total_cost_usd` есть в конверте — пишем в cost_usd, нет — молчим
    (в захваченном на пробе конверте его не было). Нулевую цену выдумывать
    нельзя — как у kimi. Отказы по deny-списку пишем наравне с claude:
    конверт CLI-движков их несёт, и терять их значит ослепнуть на
    вопрос, работает ли запрет как правило или как пожелание.
    """
    if not isinstance(env, dict):
        return {}
    facts = usage_facts(env.get("usage"), _ZCODE_USAGE)
    facts.update(_denial_facts(env))
    cost = env.get("total_cost_usd")
    if cost is not None:
        facts["cost_usd"] = cost
    return facts


def envelope_facts(env: Any) -> dict[str, Any]:
    """Числа конверта claude для метрики: цена, токены, отказы.

    Поле отсутствует — значит его НЕТ, а не ноль: журнал читается как
    данные (§9.3). Именно поэтому здесь None, а не 0.0, и именно поэтому
    у движка kimi этих полей не будет вовсе — его поток их не содержит.
    """
    if not isinstance(env, dict):
        return {}
    facts: dict[str, Any] = {
        "cost_usd": env.get("total_cost_usd"),
        "terminal_reason": env.get("terminal_reason"),
        **usage_facts(env.get("usage"), _CLAUDE_USAGE, keep_none=True),
    }
    facts.update(_denial_facts(env))
    return facts


# Обрыв по потолку `--max-budget-usd` CLI называет ДВУМЯ словами: в
# `terminal_reason` конверта и в `subtype` результата, и совпадают они не
# всегда. Читаются оба: одного мало, а промах здесь стоит не метрики, а
# диагноза — раунд, обрубленный по деньгам, выглядит аварией.
BUDGET_TRUNCATIONS = frozenset({"budget_exhausted", "error_max_budget_usd"})


def budget_truncated(env: Any) -> bool:
    """Конверт сам говорит, что прогон упёрся в потолок стоимости.

    Слово конверта сильнее кода возврата: CLI выходит НЕНУЛЁВЫМ кодом,
    когда обрубает себя по деньгам, и драйвер по коду честно говорит
    «crash» — а настоящая смерть процесса конверта не оставляет вовсе.
    Поэтому наличие конверта с этим именем и есть отличие «денег не
    хватило» от «процесс умер».
    """
    if not isinstance(env, dict):
        return False
    for key in ("terminal_reason", "subtype"):
        if str(env.get(key) or "") in BUDGET_TRUNCATIONS:
            return True
    return False


def denied_commands(env: Any) -> list[str]:
    """Что именно исполнителю не дали сделать — для журнала человека.

    Отказ по deny-списку не авария: работа могла быть сделана и без него.
    Но это единственное место, где видно, что агент ПЫТАЛСЯ выйти за
    правило, и терять такой факт нельзя — на нём держится разговор о
    том, работает ли запрет как правило или как пожелание.
    """
    if not isinstance(env, dict):
        return []
    out = []
    for d in env.get("permission_denials") or []:
        if not isinstance(d, dict):
            continue
        arg = d.get("tool_input")
        detail = ""
        if isinstance(arg, dict):
            detail = str(arg.get("command") or arg.get("file_path") or "")
        elif arg is not None:
            detail = json.dumps(arg, ensure_ascii=False)[:120]
        out.append(f"{d.get('tool_name')}: {detail}"[:200])
    return out
