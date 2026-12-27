"""Вызов исполнителя: прямой прогон и chat-fill (E10). Вынесено из
agents.py: функции получают объект Agents первым аргументом (AgentsLike),
класс держит делегаты — точки вызова не изменились.
"""

import ast
import contextlib
import json
import os
import pathlib
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
SCHEMAS = HERE.parent / "schemas"

_HERE = str(HERE)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import closecheck  # noqa: E402
import engines  # noqa: E402
import gitguard  # noqa: E402
import modlock  # noqa: E402
import parsing as parsing_mod  # noqa: E402
import pathsafe  # noqa: E402
import promptbuilder  # noqa: E402
import spending  # noqa: E402
from agents_types import AgentsLike  # noqa: E402

# Имя логера оставлено "agents": журнал наблюдаемости — контракт,
# переименование модуля не должно менять имена потоков.
log = modlock.load_module("obs").get_logger("agents")


def outcome(
    kind: str,
    agents: AgentsLike,
    task: dict[str, Any],
    iteration: int,
    result: Any,
    model: str = "",
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Разбор конверта по классу исполнения — единый dispatch исхода.

    Раньше if/elif стоял в implement(): новый CLI-движок требовал правки
    в трёх местах сразу, и они уже разъезжались. kimi — пасsthrough: его
    поток цены не несёт, и слово исхода — слово драйвера. Класс без
    разбора отказывает громко, как в stream_pipeline: молчаливый откат
    в kimi-семантику означал бы ложный диагноз исхода.

    Ветка claude НЕ глотает квоту: QuotaExceededError из claude_outcome
    поднимается к вызывающему как есть — квота лечится ожиданием (§5.3),
    а не превращением в «нет отчёта».
    """
    if kind == "claude":
        return claude_outcome(agents, task, iteration, result)
    if kind == "zcode":
        return zcode_outcome(result)
    if kind == "opencode":
        return opencode_outcome(agents, task, iteration, result, model)
    if kind == "kimi":
        return result.report, result.reason, {}
    raise engines.EngineError(f"исход класса исполнения {kind!r} не разобран")


def implement(
    agents: AgentsLike, task: dict[str, Any], feedback: str | None, iteration: int
) -> dict[str, Any] | None:
    # Поле задачи читается ТОЛЬКО за флагом: с flag=off implement()
    # обязан остаться байт-в-байт сегодняшним (E10, замер против
    # исходного поведения). Ключ прогона `executor_engine` флагом не
    # закрыт — это не эксперимент, а ответ на вопрос «кем исполнять»:
    # у роли исполнителя до сих пор не было запасного пути, и отказ
    # одной подписки останавливал петлю целиком.
    engine, model = engines.resolve(
        agents.config, task if skeleton_on(agents) else None
    )
    kind = engines.run_kind(engine)
    if kind == "fill":
        return implement_fill(agents, task, feedback, iteration, model)
    prompt = promptbuilder.handoff(
        agents,
        task,
        feedback,
        promptbuilder.repo_map(agents, task),
        memory=promptbuilder.memory_block(agents, task) or None,
        unclear=promptbuilder.unclear_block(agents, task) or None,
        docs=promptbuilder.docs_block(agents, task) or None,
    )
    work = str(getattr(agents, "work_root", None) or agents.state.root)
    schema = report_schema() if kind == "claude" else ""
    if schema and closecheck.enabled(agents.config):
        schema = closecheck.extend_schema(schema, "report")
    # Разборщик потока и способ достать отчёт — свойства ДВИЖКА, а не
    # роли: у kimi финальный JSON лежит в assistant-событии, у claude —
    # в конверте финального result-события (тот же путь, которым живёт
    # ревьюер), у zcode — один объект `--json` на весь stdout.
    drv = agents.driver.AgentDriver(
        # Дерево плеча, не корень состояния: теневое плечо дуэли живёт в
        # worktree, и запусти мы его в общем дереве — два исполнителя
        # переписали бы работу друг друга, а замер сравнил бы кашу.
        cwd=work,
        silence_timeout=agents.config.get("silence_timeout", 600),
        wall_clock_cap=agents.config.get("wall_clock_cap", 1800),
    )
    parser, extract = engines.stream_pipeline(kind, agents.driver)
    # Страж потолка прогона ДО диспетча: между раундами проверка была,
    # а ход из нескольких вызовов пробивал потолок на любую величину.
    spending.guard(agents.config, agents.state, "executor",
                   "executor_budget_usd")
    # Промпт не едет в argv: ARG_MAX ограничивает командную строку, а
    # промпт с диффом задачи эту границу уже пробивал (NXT-006). Канал —
    # свойство движка: stdin у claude, временный файл у kimi и zcode.
    with (opencode_call(agents, kind, model) as (start_kw, collect_kw),
          engines.prompt_delivery(engine, prompt) as dlv):
        cmd = engines.executor_argv(
            engine, model, dlv, agents.config, schema, cwd=work
        )
        # Пока идёт вызов — единственная запись о происходящем: метрика
        # появится только после (state.phase).
        guard = gitguard.for_call(
            agents.state, agents.config, work,
            {**os.environ, **start_kw.get("env", {})})
        if guard:
            start_kw["env"] = {**start_kw.get("env", {}), **guard}
        with agents.state.phase("implement", task["id"], iter=iteration,
                                engine=engine, model=model or None):
            run = drv.start(cmd, parser=parser, stdin_text=dlv.stdin,
                            **start_kw)
            result = run.collect(extract, **collect_kw)
    # Метка плеча в имени файла. Без неё оба исполнителя дуэли писали бы
    # сырьё в ОДИН путь из двух потоков: поток теневого плеча затирал бы
    # поток живого, и разбираться потом было бы не по чему — ровно та
    # беда, что уже случилась с двумя вердиктами ревьюера в одном файле.
    # Метка извне, значит — через тот же санитайзер, что и id задачи.
    tag = pathsafe.safe_filename(str(getattr(agents, "log_tag", "") or ""))
    # id задачи — данные недоверенные: в имя файла он идёт только через
    # санитайзер, иначе '../..' в id уводил запись лога за пределы
    # каталога состояния. Санитайзер защищает ИМЯ, не путь: сверяем ещё и
    # containment, иначе симлинк log/ или state.dir наружу увёл бы запись
    # при честном имени. Улика не пишется — аварией это не считается.
    raw_rel = (
        f"log/{pathsafe.safe_filename(task['id'])}-"
        f"i{iteration}-executor{tag}.jsonl"
    )
    if pathsafe.escapes_root(agents.state.dir, raw_rel):
        log.warning(
            "сырьё исполнителя не записано: путь выходит за пределы каталога",
            extra={"swarm_task": str(task.get("id"))},
        )
    else:
        raw = agents.state.dir / raw_rel
        raw.write_text(run.raw_stream(), encoding="utf-8")
    report, reason, facts = outcome(kind, agents, task, iteration, result,
                                    model)
    # Плечо в метрике: без него теневой вызов дуэли неотличим от живого,
    # и `total_spend()` показывает одну сумму, в которой ЗАМЕР и РАБОТА
    # смешаны. Деньги в бюджет входят и там и там — они настоящие, — но
    # оператор обязан видеть, за что заплатил: на v9lb (2026-08-24) из
    # $7.30 задачи $2.76 стоило теневое плечо, и в отчёте это выглядело
    # как второй исполнитель, а не как прибор. Сравнение по ЗНАЧЕНИЮ
    # метки (loop.py ставит engines.SHADOW_LOG_TAG теневому плечу дуэли,
    # pair.py — `-pair-a`/`-pair-b` армам парного стенда), а не по
    # непустоте: будущая метка живого плеча не должна притвориться
    # теневым в arm.
    tag = str(getattr(agents, "log_tag", "") or "")
    if tag == engines.SHADOW_LOG_TAG:
        arm = "shadow"
    elif tag.startswith("-"):
        # Армы парного стенда (`-pair-a`/`-pair-b`): тот же контракт
        # различимости, своя метка (pair.py).
        arm = tag.lstrip("-")
    else:
        arm = None
    agents.state.metric(
        task=task["id"],
        iter=iteration,
        phase="implement",
        reason=reason,
        wall_s=round(result.wall_s, 1),
        report=bool(report),
        events=result.events,
        engine=engine,
        model=model or None,
        arm=arm,
        **facts,
    )
    # Цена записана — следующий вызов этого же хода (ревьюер, повтор)
    # не имеет права уйти, если потолок уже пробит.
    spending.guard(agents.config, agents.state, "executor")
    if report is None or reason != "done":
        # stderr — единственное место, где провайдер объясняет отказ.
        # Пока он не сохранялся, диагноз «квота Kimi исчерпана» занял
        # шесть запросов вместо чтения одной строки журнала: три
        # мгновенные аварии подряд выглядели как «нет отчёта».
        stderr = run.stderr_tail(400).strip()
        agents.last_implement_failure = {
            "reason": reason,
            "wall_s": result.wall_s,
            "events": result.events,
            "stderr": stderr,
        }
        agents.state.log(
            "executor_failed",
            task=task["id"],
            round=iteration,
            reason=reason,
            wall_s=round(result.wall_s, 1),
            events=result.events,
            engine=engine,
            stderr=stderr,
        )
    else:
        agents.last_implement_failure = None
        _stamp_diffstat(agents, report)
    return report


def _stamp_diffstat(agents: AgentsLike, report: dict[str, Any]) -> None:
    """Размер работы в evidence пишет ОРКЕСТРАТОР, не исполнитель.

    До сих пор «работает» подтверждалось одной строкой прогона тестов,
    которую исполнитель цитировал сам. Ревьюеру она и не видна (отчёта он
    не получает — так и задумано), но человек и пост-анализ опирались на
    неё, а процитировать её неверно ничего не мешало.

    Считается по `work_diff`, а не по голому `git diff --stat`: голый diff
    не показывает СОЗДАННЫЕ файлы, и evidence о задаче, состоящей из новых
    файлов, был бы пустым — ровно та ловушка, которую петля уже прошла на
    диффе для ревьюера (см. `reviewer.review`).

    Граница деградации: улика не имеет права стоить раунда. Не собралась —
    остаётся отчёт без неё, но с записью в диагностику.
    """
    try:
        files, lines = parsing_mod.diff_size(agents.work_diff())
    except Exception:
        log.exception("evidence: diffstat не собрался")
        return
    evidence = report.get("evidence")
    if not isinstance(evidence, dict):
        evidence = {}
        report["evidence"] = evidence
    evidence["diffstat"] = f"{files} файл(ов), {lines} изменённых строк"


def report_schema() -> str:
    """Схема отчёта исполнителя как ТЕКСТ: `--json-schema` принимает саму
    схему, а не путь к ней (так же читает свою схему ревьюер)."""
    return (SCHEMAS / "report-v1.schema.json").read_text(encoding="utf-8")


def zcode_outcome(result: Any) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Разбор конверта zcode: отчёт из `response`, токены без выдуманной цены.

    Квоту по словам claude не читаем: форма отказа ZCode не замерена,
    и угаданный маркер превратил бы настоящую аварию в паузу.
    """
    env = result.report
    facts = engines.zcode_facts(env)
    report = engines.report_from_zcode(env)
    reason = result.reason
    if report is None and reason == "done":
        reason = "no_report"
    return report, reason, facts


def opencode_cost(tokens: dict[str, int],
                  price: tuple[float, float, float]) -> float:
    """$ по прайсу закреплённого провайдера: поле cost у OpenCode равно нулю
    для модели, объявленной в конфиге. Запись кэша — по цене входа."""
    into, out, cached = price
    return ((tokens["input"] + tokens["cache_write"]) * into
            + (tokens["output"] + tokens["reasoning"]) * out
            + tokens["cache_read"] * cached) / 1e6


def opencode_stop(
    agents: AgentsLike, price: tuple[float, float, float]
) -> Callable[[Any], str | None]:
    """Останов по ходу потока: деньги, зацикливание, шаги."""
    cap = spending.call_cap(agents.config, "executor_budget_usd")
    # `steps` самого OpenCode — только просьба модели закругляться (проба:
    # 200+ вызовов при steps=8), поэтому потолок держит драйвер.
    max_steps = int(agents.config.get("opencode_steps", engines.OPENCODE_STEPS))
    spent, steps, same, last = 0.0, 0, 0, ""

    def stop(ev: Any) -> str | None:
        nonlocal spent, steps, same, last
        if ev.kind == agents.driver.USAGE:
            spent += opencode_cost(ev.payload["tokens"], price)
            steps += 1
            if cap is not None and spent > cap:
                return "budget_exhausted"
            if steps > max_steps:
                return "max_steps"
        elif ev.kind == agents.driver.TOOL_CALL:
            same = same + 1 if ev.payload["call"] == last else 1
            last = ev.payload["call"]
            if same >= 5:
                return "loop"
        return None

    return stop


@contextlib.contextmanager
def opencode_call(
    agents: AgentsLike, kind: str, model: str
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """(добавки к start, добавки к collect) на время вызова; у прочих
    движков пусто. Все отказы стенда — здесь, до запуска процесса."""
    if kind != "opencode":
        yield {}, {}
        return
    # Движок бывает выбран самой задачей (executor_model = "opencode:…"),
    # мимо предстартовой проверки конфига.
    missing = spending.openrouter_preflight(
        {**agents.config, "executor_engine": kind, "review_engine": "claude"})
    if missing:
        msg = f"opencode без потолков не запускается: {', '.join(missing)}"
        raise engines.EngineError(msg)
    with tempfile.TemporaryDirectory(prefix="swarm-opencode-",
                                     ignore_cleanup_errors=True) as xdg:
        env = engines.opencode_env(agents.config, model, xdg)
        engines.check_opencode_version(env)
        engines.opencode_seed(xdg)
        # Только имена: значения убранных переменных не пишутся никуда.
        dropped = sorted(k for k, v in env.items() if v is None)
        if dropped:
            agents.state.log("env_scrubbed", names=dropped)
        price = engines.openrouter_model(agents.config, model).price
        yield (
            {"env": env, "stderr_event": agents.driver.opencode_stderr_error},
            {"stop_when": opencode_stop(agents, price)},
        )


def opencode_outcome(
    agents: AgentsLike,
    task: dict[str, Any],
    iteration: int,
    result: Any,
    model: str,
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Отчёт из текста, цена из токенов, отказ провайдера — исключением."""
    env = result.report
    tokens = env["tokens"]
    facts: dict[str, Any]
    if tokens is None:
        facts = {"cost_unknown": True,
                 "cost_cap": agents.config.get("executor_budget_usd")}
    else:
        price = engines.openrouter_model(agents.config, model).price
        facts = {"cost_usd": round(opencode_cost(tokens, price), 6),
                 "tokens_in": tokens["input"],
                 "tokens_out": tokens["output"] + tokens["reasoning"],
                 "cache_read": tokens["cache_read"],
                 "cache_write": tokens["cache_write"]}
    reason = result.reason
    error = env["error"]
    if reason == "api_error" and error:
        _raise_provider_error(agents, task, iteration, error, facts)
        if error["statusCode"] is None and tokens is None:
            # Неверная модель и подобное: работа не начиналась. «crash» —
            # слово, по которому петля останавливает прогон после двух подряд.
            reason = "crash"
    report = parsing_mod.report_in(env["text"]) if reason == "done" else None
    if reason == "done" and report is None:
        reason = "no_report"
    return report, reason, facts


def _raise_provider_error(
    agents: AgentsLike,
    task: dict[str, Any],
    iteration: int,
    error: dict[str, Any],
    facts: dict[str, Any],
) -> None:
    """402 — тот же исход, что потолок прогона; 401/403 и 404 «нет
    endpoint» — стоп прогона; 429/5xx/таймаут — ожидание. Цена уже
    сделанных шагов пишется в ту же строку: исключение обходит метрику."""
    status = error["statusCode"]
    message = str(error["message"])[:500]
    # 404 «No endpoints found»: order или политика данных не оставили
    # провайдера — это конфиг, повтор раунда ответит тем же.
    no_endpoint = status == 404 and "no endpoints found" in message.lower()
    if status == 402:
        agents.state.metric(task=task["id"], iter=iteration, phase="implement",
                            engine="opencode", reason="credit_exhausted",
                            provider_message=message, **facts)
        # Статус и stash — дело петли (_budget_stop).
        raise spending.CreditExhaustedError(
            agents.state.total_spend(),
            spending.run_budget(agents.config) or 0.0, "executor")
    if status in (401, 403) or no_endpoint:
        if no_endpoint:
            message = f"OpenRouter не нашёл endpoint под конфиг: {message}"
        else:
            message = f"OpenRouter отклонил ключ ({status}): {message}"
        agents.state.metric(task=task["id"], iter=iteration, phase="implement",
                            engine="opencode", reason="executor_unavailable",
                            provider_message=message, **facts)
        # Петля считает, что задача уже в pending (так делает её ветка
        # мгновенной аварии).
        agents.state.set_status(task["id"], "pending",
                                reason="executor_unavailable")
        raise agents.loop_mod.ExecutorUnavailableError(message)
    lowered = message.lower()
    if (error["retryable"] or status in (408, 429)
            or (isinstance(status, int) and status >= 500)
            or "timeout" in lowered or "timed out" in lowered):
        agents.state.metric(task=task["id"], iter=iteration, phase="implement",
                            engine="opencode", quota_wait=True,
                            provider_message=message, **facts)
        raise agents.loop_mod.QuotaExceededError(message)


def claude_outcome(
    agents: AgentsLike, task: dict[str, Any], iteration: int, result: Any
) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Разбор конверта claude: отчёт, причина исхода, числа для метрики.

    Движок claude отдаёт то, чего поток kimi не содержит вовсе, — цену,
    токены и список отклонённых вызовов. Пока исполнитель был только на
    kimi, `total_spend()` честно не знал цены целой роли; теперь она
    известна, и не считать её значило бы врать бюджету прогона.

    Отказ по квоте поднимается исключением, а не превращается в
    «нет отчёта»: квота лечится ожиданием (§5.3), и у петли для этого
    есть механика — ровно та же, что у ревьюера.
    """
    env = result.report
    quota = agents.loop_mod.quota_error(env)
    if quota:
        agents.state.metric(
            task=task["id"],
            iter=iteration,
            phase="implement",
            quota_wait=True,
            provider_message=quota,
        )
        raise agents.loop_mod.QuotaExceededError(quota)
    facts = engines.envelope_facts(env)
    denied = engines.denied_commands(env)
    if denied:
        # Отказ по deny-списку не авария: работа могла быть сделана и без
        # запрещённой команды. Но это единственное место, где видно, что
        # исполнитель ПЫТАЛСЯ выйти за правило, и терять такой факт
        # нельзя — на нём держится ответ на вопрос, работает ли запрет
        # как правило или как пожелание.
        agents.state.log(
            "executor_denied",
            task=task["id"],
            round=iteration,
            count=len(denied),
            commands=denied[:5],
        )
    report = engines.report_from_envelope(env)
    reason = result.reason
    if report is None and reason in ("done", "crash"):
        # Обрыв по деньгам — не плохая работа и не авария, а раунд, в
        # котором работу не о чем судить: петля обязана назвать его тем,
        # чем он был (правило честности бюджета раундов, §5.3).
        #
        # «crash» здесь разбирается наравне с «done», и это не
        # перестраховка. CLI выходит НЕНУЛЁВЫМ кодом, когда обрубает
        # себя по потолку стоимости, драйвер по коду возврата честно
        # говорит «crash» — и диагноз получается противоположный
        # правде: оператор идёт искать аварию вместо того, чтобы
        # поднять executor_budget_usd или разбить задачу. Поймано на
        # плечах E9 (2026-08-24): оба потеряли первый раунд на потолке
        # в $3, журнал обоих сказал «крах». Конверт при этом ЕСТЬ и сам
        # называет причину, а настоящая смерть процесса конверта не
        # оставляет — поэтому слово конверта сильнее кода возврата.
        if engines.budget_truncated(env):
            reason = "budget_exhausted"
        elif reason == "done":
            reason = "no_report"
    return report, reason, facts


def skeleton_on(agents: AgentsLike) -> bool:
    """E10 за флагом (§1, 06-док): опечатка в имени эксперимента не
    обязана включать умолчание — незнакомый ключ гейт уже подсвечивает
    в cli.load_config, здесь просто явный дефолт "выключено"."""
    return bool((agents.config.get("experiments") or {}).get("skeleton", False))


def fill_target(agents: AgentsLike, task: dict[str, Any]) -> pathlib.Path | None:
    """Единственный конкретный существующий файл задачи, либо None.

    Ответ chat-fill — весь файл в ОДНОМ fence: формат не умеет назвать,
    к какому из нескольких файлов относится код. Контракт ломается уже
    на втором пути или на маске, а не на исполнении.

    Raises ValueError, если путь задачи выходит за пределы корня
    (абсолютный, '..', симлинк наружу) — это не None: вызывающий обязан
    превратить отказ в fill_misconfigured.
    """
    paths = task.get("paths") or []
    if len(paths) != 1 or not isinstance(paths[0], str):
        return None
    rel = paths[0]
    if any(ch in rel for ch in "*?[]"):
        return None
    if pathsafe.escapes_root(agents.state.root, rel):
        # Абсолютный путь, '..' или симлинк за пределы корня: контракт
        # chat-fill — перезапись существующего файла ЗАДАЧИ, а не
        # произвольная запись по адресу из спецификации. Отказ поднимается
        # до любого write_text — implement_fill обязан превратить его в
        # fill_misconfigured, а не ронять петлю.
        raise ValueError(f"путь задачи выходит за пределы корня: {rel!r}")
    full = agents.state.root / rel
    return full if full.is_file() else None


def fill_failure(
    agents: AgentsLike,
    task_id: str,
    iteration: int,
    wall_s: float,
    model: str,
    reason: str,
    detail: str,
) -> None:
    """Общий выход провала chat-fill: метрика + диагноз, НИКОГДА raise.

    Причина в last_implement_failure — то же место, что и у обычного
    исполнителя: петля различает провалы одинаково, независимо от
    того, каким путём implement() до них дошёл (§7.3, тот же принцип
    fail-open, что и у хелперов третьего контура)."""
    agents.state.metric(
        task=task_id,
        iter=iteration,
        phase="implement",
        reason=reason,
        wall_s=wall_s,
        report=False,
        fill=True,
        model=model,
    )
    agents.last_implement_failure = {"reason": reason, "detail": detail}
    return


def implement_fill(
    agents: AgentsLike,
    task: dict[str, Any],
    feedback: str | None,
    iteration: int,
    model: str = "",
) -> dict[str, Any] | None:
    """E10: заполнение контракта дешёвой чат-моделью (`ollama:` префикс).

    Формат вывода дешёвых чат-моделей на Ollama Cloud снят на пробе
    (2026-08-18): один ```python fence без посторонней прозы, сигнатуры
    целы, обрезание ловится по `done_reason`. Контракт держится не на
    CLI-конверте (его тут нет), а на механическом разборе ответа —
    отсюда строгость формы.
    """
    task_id = str(task.get("id"))
    try:
        target = fill_target(agents, task)
    except ValueError as e:
        # fill_target обязан был отказать ДО любой записи (путь уходил
        # за пределы корня). Тот же общий выход, что и у прочих
        # провалов chat-fill: метрика + диагноз, НИКОГДА raise (§7.3).
        fill_failure(agents, task_id, iteration, 0.0, "", "fill_misconfigured", str(e))
        return None
    if target is None:
        agents.last_implement_failure = {
            "reason": "fill_misconfigured",
            "detail": f"paths обязан быть ровно один конкретный "
            f"существующий файл: {task.get('paths')!r}",
        }
        return None
    try:
        content = target.read_text(encoding="utf-8")
    except OSError as e:
        agents.last_implement_failure = {
            "reason": "fill_misconfigured",
            "detail": str(e),
        }
        return None
    acc = "\n".join("- " + a for a in task.get("acceptance") or [])
    fb = ""
    if feedback:
        fb = (
            "\n## Feedback — you must address it\n"
            + json.dumps(feedback, ensure_ascii=False, indent=1)
            + "\n"
        )
    prompt = f"""You are filling in a contracted stub file. Your reply is \
parsed by machine.

## Task
{task_id}: {task.get("spec") or task.get("title", "")}

Acceptance:
{acc}
{fb}
## Current file ({target.relative_to(agents.state.root)})
```python
{content}
```

## Output contract
Return the COMPLETE file in ONE fenced block ```python ...```; do not change
any signature or docstring of existing defs; no elision; no text outside the
fence.
"""
    if not model:
        # Модель обязана быть названа явно. resolve() вернул пустую
        # строку, и без проверки дальше уходило бы str(None) == "None"
        # или "" — поздний отказ API вместо честного диагноза конфига.
        raw_model = task.get("executor_model")
        model = (
            raw_model.removeprefix("ollama:") if isinstance(raw_model, str) else ""
        )
    if not model:
        fill_failure(
            agents,
            task_id,
            iteration,
            0.0,
            "",
            "fill_misconfigured",
            "chat-fill не знает модель: задайте executor_model вида "
            "ollama:<имя> в конфиге прогона или в задаче",
        )
        return None
    if agents.helpers is None:
        try:
            agents.helpers = modlock.load_module("helpers")
        except Exception:
            log.warning(
                "хелперы недоступны для chat-fill",
                exc_info=True,
                extra={"swarm_task": task_id},
            )
            fill_failure(
                agents,
                task_id,
                iteration,
                0.0,
                model,
                "fill_no_reply",
                "модуль хелперов не загружен",
            )
            return None
        agents.helpers.configure(agents.state.dir / "helper-metrics.jsonl")
    max_tokens = agents.config.get("fill_num_predict", 8000)
    t0 = time.time()
    try:
        reply = agents.helpers.ollama_chat(
            prompt, "fill", max_tokens=max_tokens, model=model
        )
    except Exception:
        # ollama_chat сам fail-open (§7.3) и не должен бросать, но
        # chat-fill обязан пережить и дефект самого хелпера — это его
        # СОБСТВЕННОЕ обещание "никогда не роняет петлю", не только
        # обещание вызываемого модуля.
        log.warning(
            "chat-fill упал при вызове модели",
            exc_info=True,
            extra={"swarm_task": task_id},
        )
        reply = None
    wall_s = round(time.time() - t0, 1)
    if not reply:
        fill_failure(
            agents,
            task_id,
            iteration,
            wall_s,
            model,
            "fill_no_reply",
            "модель не ответила",
        )
        return None
    code = parsing_mod.extract_fenced_code(reply)
    if code is None:
        fill_failure(
            agents,
            task_id,
            iteration,
            wall_s,
            model,
            "fill_no_fence",
            "ответ не прошёл контракт: не один чистый fence",
        )
        return None
    if target.suffix == ".py":
        try:
            ast.parse(code)
        except SyntaxError as e:
            fill_failure(
                agents, task_id, iteration, wall_s, model, "fill_syntax", str(e)
            )
            return None
    try:
        # Лог ответа пишем ДО цели. Если запись лога невозможна, отказ
        # честен: на диске ещё ничего не изменено. Обратный порядок
        # соврал бы метрике — цель уже записана, задача сделана, а в
        # журнале фаза ушла бы провалом, и петля перезапустила бы
        # НЕидемпотентное заполнение по уже изменённому файлу.
        # Тот же containment для лога ответа: имя санитизировано, но
        # письмо идёт через state.dir/log, а симлинк любого из них увёл
        # бы сырой ответ модели за пределы каталога состояния.
        log_rel = f"log/{pathsafe.safe_filename(task_id)}-i{iteration}-fill.txt"
        if pathsafe.escapes_root(agents.state.dir, log_rel):
            fill_failure(
                agents,
                task_id,
                iteration,
                wall_s,
                model,
                "fill_misconfigured",
                f"каталог лога выходит за пределы состояния: {log_rel!r}",
            )
            return None
        log_path = agents.state.dir / log_rel
        log_path.write_text(reply, encoding="utf-8")
        # TOCTOU (ai-review): между проверкой в fill_target и этой
        # записью файл или его родитель могли стать симлинком наружу.
        # Повторяем сверку непосредственно перед write_text — резолв
        # увидит подмену. ОКНО ОСТАЁТСЯ, и это осознанно: между резолвом
        # и open() проходят микросекунды, и закрыть его полностью мог бы
        # только O_NOFOLLOW на финальном компоненте — но он запретил бы
        # и честные in-root симлинки, а модель угрозы здесь — путь из
        # спецификации задачи, а не гонка с процессом, имеющим доступ к
        # дереву состояния: такой процесс мог бы подменить файл и после
        # open(). Полная гарантия — забота оператора (права на .swarm).
        rel_target = target.relative_to(agents.state.root)
        if pathsafe.escapes_root(agents.state.root, rel_target):
            fill_failure(
                agents,
                task_id,
                iteration,
                wall_s,
                model,
                "fill_misconfigured",
                f"путь изменился и вышел за пределы корня: {task.get('paths')!r}",
            )
            return None
        target.write_text(code, encoding="utf-8")
    except (OSError, ValueError) as e:
        # ValueError — в первую очередь из target.relative_to(root):
        # контракт chat-fill — «НИКОГДА raise» (§7.3), и этот путь не
        # имеет права ронять петлю. Маршрут тот же, что у прочих
        # провалов заполнения: метрика + диагноз, а не исключение.
        fill_failure(
            agents, task_id, iteration, wall_s, model, "fill_misconfigured", str(e)
        )
        return None
    agents.state.metric(
        task=task_id,
        iter=iteration,
        phase="implement",
        reason="done",
        wall_s=wall_s,
        report=True,
        fill=True,
        model=model,
    )
    agents.last_implement_failure = None
    return {
        "status": "done",
        "summary": "заполнение по контракту применено",
        "fill": True,
    }
