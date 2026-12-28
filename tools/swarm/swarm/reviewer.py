"""Вызов ревьюера: промпт, раунды, разбор вердикта, проверка исполнением.
Вынесено из agents.py: функции получают объект Agents первым аргументом
(AgentsLike), класс держит делегаты — точки вызова не изменились.

Журнальная заметка о границах пишется ОДИН раз на (задача, текст):
повтор раундов не дублирует строку, смена диффа — да.
"""
import contextlib
import hashlib
import json
import pathlib
import sys
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
SCHEMAS = HERE.parent / "schemas"

_HERE = str(HERE)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import boundarynote  # noqa: E402
import closecheck  # noqa: E402
import engines  # noqa: E402
import modlock  # noqa: E402
import orconfig  # noqa: E402
import parsing as parsing_mod  # noqa: E402
import pathsafe  # noqa: E402
import promptbuilder  # noqa: E402
import reviewbackend  # noqa: E402
import reviewtools  # noqa: E402
import spending  # noqa: E402
import triage as triage_mod  # noqa: E402
from agents_types import AgentsLike  # noqa: E402

# Имя логера оставлено "agents": журнал наблюдаемости — контракт,
# переименование модуля не должно менять имена потоков.
log = modlock.load_module("obs").get_logger("agents")

_NOTED: set[tuple[str, str]] = set()
_NOTED_CAP = 10_000
_BLAST_NOTED: set[tuple[str, str]] = set()

AUTH_DIAGNOSIS = (
    "ключ или модель OpenRouter недоступны: вердикта нет, работа "
    "исполнителя цела. Проверь ключ, slug модели и политику данных "
    "в [openrouter]"
)


def _boundary_note_for(agents: AgentsLike, task: dict[str, Any],
                       diff: str, iteration: int) -> str | None:
    """Предревью-заметка о границах: собрать, журналануть, fail-open.

    Разбор диффа и сверка границ — детерминированный код, но любая его
    ошибка обязана стоить НОЛЬ: вызов ревьюера не откладывается из-за
    заметки (§7.3 — fail-open на API каждого помощника). Сбой ловится,
    пишется warning, ревьюер идёт без заметки, как шло до REV-005.
    """
    try:
        files = boundarynote.diff_files(diff)
        note = boundarynote.boundary_note(
            task, files, agents.config.get("protected_paths"))
    except Exception:
        log.warning("предревью-заметка о границах не собрана", exc_info=True)
        return None
    if note and (task["id"], note) not in _NOTED:
        if len(_NOTED) >= _NOTED_CAP:
            _NOTED.clear()
        _NOTED.add((task["id"], note))
        agents.state.log("boundary_note", task=task["id"],
                         round=iteration, note=note[:300])
    return note



def _blast_index(agents: AgentsLike) -> Any:
    """Индекс для blast-заметки, кэшированный по отпечатку дерева.

    Та же инвалидация, что у repo_map (executor.py): между раундами одной
    задачи дерево меняется в границах paths, и пересборка индекса на
    каждом раунде — чистые потери (на 3.2k файлов ~16 с).
    """
    key = (promptbuilder.tree_fingerprint(agents), 0)
    cache = getattr(agents, "blast_cache", None)
    if cache is not None and cache[0] == key:
        return cache[1]
    if agents.codemap is None:
        agents.codemap = modlock.load_module("codemap")
    idx = agents.codemap.HybridIndex(
        getattr(agents, "work_root", None) or agents.state.root)
    # Протокол старше атрибута: кэш недоступен — индекс без кэша,
    # заметка всё равно собирается (fail-open на оптимизацию).
    with contextlib.suppress(AttributeError):
        agents.blast_cache = (key, idx)
    return idx


def _blast_note_for(agents: AgentsLike, task: dict[str, Any],
                    diff: str, iteration: int) -> str | None:
    """Blast radius изменённых символов (E3-C): кто их вызывает. Fail-open.

    За флагом review_blast (по умолчанию ВЫКЛ — замер REV-008 решает,
    включать ли секцию в петле). Геометрия как у boundary_note: сбой
    заметки стоит ноль, ревьюер идёт без неё; на чистом диффе и при
    отсутствии затронутых определений промпт не меняется ни на байт.
    """
    try:
        blastnote = modlock.load_module("blastnote")
        symbols = blastnote.changed_symbols(diff)
        if not symbols:
            return None
        note = blastnote.blast_note(_blast_index(agents), symbols)
    except Exception:
        log.warning("blast radius не собран", exc_info=True)
        return None
    if note and (task["id"], note) not in _BLAST_NOTED:
        if len(_BLAST_NOTED) >= _NOTED_CAP:
            _BLAST_NOTED.clear()
        _BLAST_NOTED.add((task["id"], note))
        agents.state.log("blast_note", task=task["id"], round=iteration,
                         symbols=symbols, note=note[:300])
    return note if isinstance(note, str) else None


def _giant_excluded(agents: AgentsLike, task: dict[str, Any],
                    diff_files: int, diff_lines: int, diff_chars: int,
                    iteration: int) -> str | None:
    """NXT-012: детерминированное исключение гиганта ДО триажа; fail-open.

    Гигантский дифф не отправляется в LLM-ревью вообще (g1nt/c4rp ломали
    прогоны: таймауты, пустой вывод, rubber-stamping), поэтому проверка
    стоит до бэнды: триаж выбирает руку для вызова, а здесь вызова нет.
    Сбой предиката стоит ноль — обычный путь триажа, как до правила.
    """
    try:
        reason = triage_mod.giant_reason(diff_lines, diff_chars,
                                         agents.config)
    except Exception:
        log.warning("проверка гиганта не решена — обычный путь",
                    exc_info=True)
        return None
    if reason is None:
        return None
    agents.state.log("giant_excluded", task=task["id"], round=iteration,
                     reason=reason, diff_files=diff_files,
                     diff_lines=diff_lines, diff_chars=diff_chars)
    return reason


def _triage(agents: AgentsLike, task: dict[str, Any], raw_diff: str,
            diff_files: int, diff_lines: int, iteration: int
            ) -> tuple[str, tuple[Any, Any] | None]:
    """Маршрут P1-триажа (ADR-027) с журнальными событиями; fail-open.

    События — данные замера экономии: band_hit фиксирует маршрут
    (skip / cheap / full при незаданной руке), guard_block — причину, по
    которой дифф бэнды ушёл на полное ревью. Любой сбой классификатора
    стоит ноль: полное ревью, как до введения полосы (§7.3 fail-open).
    """
    try:
        decision = triage_mod.decide(raw_diff, diff_files, diff_lines,
                                     agents.config)
    except Exception:
        log.warning("триаж не решён — полное ревью", exc_info=True)
        return "full", None
    block = decision.get("guard_block")
    if block:
        agents.state.log("guard_block", task=task["id"], round=iteration,
                         reason=block, diff_files=diff_files,
                         diff_lines=diff_lines)
        return "full", None
    route = str(decision.get("route"))
    if route == "skip":
        agents.state.log("band_hit", task=task["id"], round=iteration,
                         action="skip", docs_only=True,
                         diff_files=diff_files, diff_lines=diff_lines)
        return "skip", None
    if route != "cheap":
        return "full", None
    arm = triage_mod.cheap_arm(agents.config)
    if arm is None or not arm[0]:
        # Код без дешёвой руки пропустить нельзя (skip — только docs_only),
        # а одобрять триаж не вправе: fail-open, но факт — в журнал,
        # иначе несостоявшаяся экономия неотличима от отсутствия бэнды.
        agents.state.log("band_hit", task=task["id"], round=iteration,
                         action="full", reason="triage_arm не задана",
                         diff_files=diff_files, diff_lines=diff_lines)
        return "full", None
    agents.state.log("band_hit", task=task["id"], round=iteration,
                     action="cheap", model=arm[0], effort=arm[1],
                     diff_files=diff_files, diff_lines=diff_lines)
    return "cheap", arm



def _severity_counts(verdict: dict[str, Any] | None) -> dict[str, int]:
    """Находки по тяжести — разложение, без которого счёт находок нем.

    Строка метрик несла одно число `findings`, и «мажоров на доллар» из
    неё не считался: три minor и три blocker выглядели одинаково. Порог
    эскалации руки и цена принятой задачи опираются на тяжесть, а не на
    количество, — значит тяжесть обязана быть в журнале, а не только в
    вердикте.

    Журнал читается как ДАННЫЕ (§9.3): находка не той формы (не словарь,
    severity вне enum) не роняет замер и не подменяет собой другую
    тяжесть — она просто не попадает ни в один счётчик. Поэтому сумма
    трёх полей может быть меньше `findings`, и это честнее, чем ноль на
    всей строке из-за одной кривой записи.
    """
    counts = {"blockers": 0, "majors": 0, "minors": 0}
    key = {"blocker": "blockers", "major": "majors", "minor": "minors"}
    findings = (verdict or {}).get("findings")
    if not isinstance(findings, list):
        return counts
    for item in findings:
        if isinstance(item, dict):
            name = key.get(str(item.get("severity")))
            if name:
                counts[name] += 1
    return counts


def review(agents: AgentsLike, task: dict[str, Any], gate_tail: str, iteration: int,
           attempt: int = 1,
           verify_results: list[dict[str, Any]] | None = None,
           confirming: bool = False,
           retry_note: str = "",
           diff: str | None = None,
           fallback: str | None = None,
           role: str = "review") -> dict[str, Any] | None:
    # Голый `git diff` не показывает созданные файлы: ревьюер получал
    # пустоту и мог одобрить её, а `git add -A` вносил непроверенное
    # в историю. Единый источник — state.work_diff (intent-to-add).
    # Пакетное ревью (§5.8) судит уже закоммиченную работу: его дифф
    # собран по коммитам пакета (batchreview.batch_diff), и рабочее
    # дерево к нему отношения не имеет. Своё имя, а не `diff`: строкой
    # ниже `diff` переприсваивается свёрнутым диффом, и проверка
    # «пакет ли это» по нему была бы истинной для любого ревью.
    batch_diff = diff
    raw_diff = agents.work_diff() if batch_diff is None else batch_diff
    diff = parsing_mod.condense_diff(raw_diff)
    diff_files, diff_lines = parsing_mod.diff_size(raw_diff)
    # NXT-012: гигант исключается ДО триажа — дифф за порогом не уходит
    # ни в один LLM-вызов ревью. Синтетический blocked (не approve, как у
    # docs_only: работу никто не судил) петля эскалирует штатным путём
    # вердикта blocked: state.ask в инбокс владельца + статус blocked —
    # флаг ручного ревью без новых механизмов.
    giant = _giant_excluded(agents, task, diff_files, diff_lines,
                            len(raw_diff), iteration)
    if giant is not None:
        agents.state.metric(task=task["id"], iter=iteration, phase="review",
                          attempt=attempt, dur_s=0.0, run_reason="triaged",
                          cost_usd=0.0, verdict="blocked", findings=1,
                          blockers=0, majors=1, minors=0,
                          diff_files=diff_files, diff_lines=diff_lines,
                          valid=True, triage="giant-excluded",
                          confirming=confirming)
        return {"verdict": "blocked", "triaged": "giant-excluded",
                "findings": [
                    {"severity": "major", "category": "scope",
                     "issue": f"дифф гигантский ({diff_files} ф., "
                              f"{diff_lines} строк, {len(raw_diff)} "
                              f"символов; сработал порог «{giant}») — "
                              f"LLM-ревью детерминированно исключено "
                              f"(NXT-012)",
                     "suggestion": "ручное ревью владельца; стратегический "
                                   "split-and-process — отдельная задача"}],
                "analysis": "дифф превысил порог гиганта и не отправлен "
                            "ни в один LLM-вызов ревью: на g1nt/c4rp такие "
                            "вызовы обрывались таймаутом или давали "
                            "резиновый approve; отметка giant_excluded "
                            "в журнале",
                "summary": "гигантский дифф исключён из ревью — "
                           "нужно ручное ревью владельца"}
    # P1-триаж (ADR-027): бэнда читает ТЕ ЖЕ diff_files/diff_lines, что
    # уходят в метрику ниже, — второй редакции размера у полосы нет.
    # Мимо бэнды маршрут "full", и путь дальше не меняется ни на байт.
    triage_route, triage_arm = _triage(agents, task, raw_diff, diff_files,
                                       diff_lines, iteration)
    if triage_route == "skip":
        # docs_only + guard: ревью пропускается с отметкой band_hit.
        # Контракт петли требует вердикт, поэтому возвращается явный
        # approve с пометкой `triaged` — отличим от вердикта руки и в
        # журнале, и в метрике. Код этим путём не идёт никогда.
        agents.state.metric(task=task["id"], iter=iteration, phase="review",
                          attempt=attempt, dur_s=0.0, run_reason="triaged",
                          cost_usd=0.0, verdict="approve", findings=0,
                          blockers=0, majors=0, minors=0,
                          diff_files=diff_files, diff_lines=diff_lines,
                          valid=True, triage="skip", confirming=confirming)
        return {"verdict": "approve", "findings": [], "triaged": "skip",
                "analysis": "дифф документационный (docs_only): ревью "
                            "пропущено триажем P1 по ADR-027, отметка "
                            "band_hit в журнале",
                "summary": "docs_only: полное ревью пропущено (триаж P1)"}
    # Предревью-заметка о границах (REV-005, P4): та же геометрия, что у
    # стража gitops.scope_check, но со стороны рецензента и до вызова.
    # 7/7 споров пилота удовлетворены — постановка, а не код; ревьюер,
    # увидевший расслоение «paths ↔ дифф» до вызова, не сжигает раунд
    # на спор о границах. Fail-open: на чистом диффе note is None и
    # промпт не меняется ни на байт (параметр по умолчанию пуст).
    note = _boundary_note_for(agents, task, diff, iteration)
    # Blast radius (E3-C): за флагом review_blast (по умолчанию выкл).
    # Заметка производная от диффа и потому живёт в его хвосте — та же
    # геометрия, что у boundary_note; пустая строка при выключенном
    # флаге не меняет промпт ни на байт, и плечи замера сравнимы.
    blast = ""
    if agents.config.get("review_blast"):
        blast = _blast_note_for(agents, task, diff, iteration) or ""
    schema = (SCHEMAS / "verdict-v1.schema.json").read_text()
    # Пакетное ревью отметок не спрашивает: сверять их там некому.
    check = closecheck.enabled(agents.config) and batch_diff is None
    ids = [i for i, _ in closecheck.items(task)] if check else None
    if check:
        schema = closecheck.extend_schema(schema, "verdict")
    # Самый дорогой вызов системы шёл в обход слоя живости: голый
    # subprocess.run с жёстким таймаутом, который не отличал «думает»
    # от «завис», а по истечении ронял исключением всю очередь.
    # Теперь ревьюер идёт через тот же драйвер, что и исполнитель:
    # stream-json как признак жизни, heartbeat по тишине, жёсткий
    # потолок стены времени — и любой исход возвращается результатом,
    # а не исключением. Конверт (`--output-format json` целиком) лежит
    # в финальном result-событии потока.
    # Линза — свойство ПОДТВЕРЖДАЮЩЕГО раунда (E10, confirm_lens), тем же
    # правилом, что confirm_model/confirm_effort в _tuning: обычный
    # проход о ней не знает, иначе A/B по флагу меряет не то.
    lens = str(agents.config.get("confirm_lens", "")) if confirming else ""
    engine = orconfig.engine_for(agents.config, role, confirming)
    if engine == "openrouter":
        # Из полного диффа: свёртка могла бы вынести имя файла из секции.
        diff = parsing_mod.condense_diff(reviewtools.close_files(raw_diff))
    rules_part, task_part, tail_part = promptbuilder.review_prompt_parts(
        task, gate_tail, diff,
        want_verification=(verify_results is None
                           and wants_verification(agents, task)),
        verify_results=verify_results,
        memory=promptbuilder.norms_for(agents, task), lens=lens,
        retry_note=retry_note, boundary_note=note or "", blast=blast,
        acceptance_check=check)
    # sha1[:12] стабильных частей — не для секретности, а как отпечаток
    # (Feature 4): мутация «неизменного» блока меняет rules_sha ровно
    # так же, как мутация кода меняет sha256 в condense_diff — метрика
    # ловит расхождение между тем, что промпт ОБЯЗАН быть, и тем, чем
    # он стал, без повторного чтения текста промпта глазами.
    rules_sha = hashlib.sha1(rules_part.encode(),
                             usedforsecurity=False).hexdigest()[:12]
    task_sha = hashlib.sha1(task_part.encode(),
                            usedforsecurity=False).hexdigest()[:12]
    # Роли audit и arbiter без своих ключей падают обратно на review_*.
    prefix = role if agents.config.get(f"{role}_model") else "review"
    model, effort = promptbuilder.tuning_choice(agents, prefix, confirming)
    if role != "review":
        effort = agents.config.get(f"{role}_effort", effort)
        agents.last_tuning = {"model": model, "effort": effort}
    if triage_route == "cheap" and triage_arm is not None:
        # Дешёвая рука заменяет жребий ЦЕЛИКОМ, а не подмешивается в пул:
        # бэнда — детерминированный маршрут, и рука в нём — свойство
        # маршрута, а не лотереи. Вердикт остаётся полным контрактом.
        model, effort = triage_arm
        agents.last_tuning = {"model": model, "effort": effort}
    if fallback:
        model = fallback
        agents.last_tuning = {"model": model, "effort": effort}
    # Запасная модель: не у запасной же и не у пакетного ревью.
    spare = str(agents.config.get("review_fallback_model") or "")
    if fallback or batch_diff is not None or spare == str(model or ""):
        spare = ""

    def again(attempt: int, to: str | None = None,
              note: str = "") -> dict[str, Any] | None:
        return review(agents, task, gate_tail, iteration, attempt=attempt,
                      verify_results=verify_results, confirming=confirming,
                      role=role, retry_note=note, diff=batch_diff, fallback=to)

    def use_spare(why: str) -> dict[str, Any] | None:
        agents.state.log("review_fallback", task=task["id"], round=iteration,
                         to=spare, why=why, **{"from": str(model or "")})
        # attempt=3: свои имена файлов и без повтора.
        return again(3, spare)

    # Страж потолка прогона ДО диспетча: ревьюер — самый дорогой вызов
    # хода, и до стража он уходил даже с уже пробитым бюджетом.
    spending.guard(agents.config, agents.state, "review",
                   "review_budget_usd")
    cap = spending.call_cap(agents.config, "review_budget_usd")
    call = reviewbackend.run(
        agents, engine, model, effort, (rules_part, task_part, tail_part),
        schema, batch_diff is not None, cap)
    env = call.envelope
    money: dict[str, Any] = {"engine": engine}
    if call.cost_unknown:
        money.update(cost_unknown=True, cost_cap=cap)
    # Фаза входит в имя: второй проход (после верификации) писал в тот
    # же файл и затирал первый вердикт — на пилоте так потерялся
    # валидный approve за $1.22, и разбираться было не по чему.
    phase = "v" if verify_results is not None else "a"
    # id задачи — данные недоверенные: в stem он идёт только через
    # санитайзер, иначе '../..' в id уводил запись лога за пределы
    # каталога состояния (тот же вектор, что закрыт в tester/unclear).
    # Для обычных id (aaaa, s1ch) санитайзер тождественен — доска и
    # `swarm why` находят файлы по прежнему glob.
    stem = f"{pathsafe.safe_filename(task['id'])}-i{iteration}-{phase}{attempt}"
    # Конверт — под прежним именем (его читают доска и `swarm why`);
    # полный поток — рядом, под именем, которое их глобы не ловят.
    # Поток — УЛИКА, и она не имеет права затираться. Задача, возвращённая
    # в очередь (`swarm retry`), начинает нумерацию раундов заново и берёт
    # тот же stem: на E13 повтор стёр поток единственного отказа, который
    # и надо было разбирать. Конверт остаётся под прежним именем (его
    # читают доска и `swarm why`), а поток уходит в свободное имя рядом —
    # глоб `*-review-stream.jsonl` ловит их все.
    stream_rel = f"log/{stem}-review-stream.jsonl"
    if pathsafe.escapes_root(agents.state.dir, stream_rel):
        # Симлинк log/ или state.dir наружу: угроза — не авария роли.
        # Улика не пишется, но вердикт разбирается как обычно.
        log.warning(
            "поток ревью не записан: путь выходит за пределы каталога",
            extra={"swarm_task": str(task.get("id"))},
        )
    else:
        free_path(agents.state.dir / "log",
                  f"{stem}-review-stream", ".jsonl").write_text(
            call.raw_stream, encoding="utf-8")
    # Тот же containment для конверта: симлинк log/ увёл бы его наружу
    # вместе с потоком — писать безусловно значило бы закрыть один
    # вектор и оставить соседний на том же каталоге.
    env_rel = f"log/{stem}-review.json"
    if pathsafe.escapes_root(agents.state.dir, env_rel):
        log.warning(
            "конверт ревью не записан: путь выходит за пределы каталога",
            extra={"swarm_task": str(task.get("id"))},
        )
    else:
        (agents.state.dir / env_rel).write_text(
            json.dumps(env, ensure_ascii=False) if env is not None
            else call.raw_stream, encoding="utf-8")
    if call.failure is not None:
        agents.state.metric(
            task=task["id"], iter=iteration, phase="review", attempt=attempt,
            quota_wait=call.failure in ("quota", "network") or None,
            provider_message=call.message, failure=call.failure,
            cost_usd=call.cost_usd, **money, **agents.last_tuning)
        if call.failure == "credits":
            raise spending.CreditExhaustedError(
                agents.state.total_spend(),
                spending.run_budget(agents.config) or 0.0, "review")
        if call.failure == "auth":
            if spare:
                return use_spare("auth")
            # Словарь диагнозов читает loop; строка своя у этого backend.
            # Текст провайдера называет фильтр, убравший все хосты.
            agents.loop_mod.REVIEW_DIAGNOSIS["auth"] = (
                f"{AUTH_DIAGNOSIS}. Ответ провайдера: {call.message}")
            agents.last_review_failure = "auth"
            return None
        if call.failure == "network" and spare:
            spending.guard(agents.config, agents.state, "review")
            return again(2) if attempt == 1 else use_spare("network")
        raise agents.loop_mod.QuotaExceededError(call.message)
    # Только claude: у openrouter отказ уже разобран по коду HTTP, а слово
    # «limit» в тексте ошибки 400 зациклило бы ожидание квоты.
    if env is not None and engine == "claude":
        quota = agents.loop_mod.quota_error(env)
        if quota:
            agents.state.metric(task=task["id"], phase="review",
                              quota_wait=True, provider_message=quota,
                              failure="quota")
            # 403 без работы — и квота, и закрытая модель: запасная различит.
            if spare and agents.loop_mod.auth_error(env):
                return use_spare("auth")
            raise agents.loop_mod.QuotaExceededError(quota)
    verdict: dict[str, Any] | None = call.verdict
    cost = call.cost_usd
    terminal = call.terminal_reason
    salvaged = False
    if not isinstance(verdict, dict):
        verdict = salvage(agents, task, iteration, call.raw_stream)
        salvaged = verdict is not None
    valid = agents.loop_mod.validate_verdict(verdict, ids)
    # AUD-003: вызов без вердикта различим в метрике — отказ провайдера не
    # штрафует руку в «мажорах на доллар», невалидный ответ модели штрафует.
    failure: str | None = None
    if not valid:
        failure = (agents.loop_mod.provider_failure(env, call.run_reason)
                   or "invalid_verdict")
    # usage — конверт Claude как есть: поле отсутствует на любом исходе
    # без успешного result-события, и это НЕ то же самое, что нулевые
    # токены — журнал читается как данные (§9.3), отсюда None, не 0.
    usage = call.usage
    # Выбор руки — часть замера, а не деталь запуска: жребий, не
    # попавший в журнал, делает прогон невоспроизводимым шумом.
    agents.state.metric(task=task["id"], iter=iteration, phase="review",
                      attempt=attempt, dur_s=round(call.wall_s, 1),
                      run_reason=call.run_reason,
                      cost_usd=cost, verdict=(verdict or {}).get("verdict"),
                      findings=len((verdict or {}).get("findings") or []),
                      **_severity_counts(verdict),
                      diff_files=diff_files, diff_lines=diff_lines,
                      triage=("cheap" if triage_route == "cheap" else None),
                      valid=valid, terminal_reason=terminal,
                      failure=failure,
                      salvaged=salvaged or None,
                      confirming=confirming, rules_sha=rules_sha,
                      task_sha=task_sha,
                      cache_read=usage.get("cache_read_input_tokens"),
                      cache_write=usage.get("cache_creation_input_tokens"),
                      tokens_in=usage.get("input_tokens"),
                      tokens_out=usage.get("output_tokens"),
                      **money, **agents.last_tuning)
    # Цена записана: повтор (attempt=2) или второй проход верификации
    # ниже не имеют права уйти, если потолок прогона уже пробит.
    spending.guard(agents.config, agents.state, "review")
    if not valid and terminal == "budget_exhausted":
        # Повтор обречён: тот же промпт кончится на том же месте.
        # На пилоте вторая попытка стоила ещё $3.23 и дала то же
        # самое. Детерминированный отказ ретраить нельзя — эскалируем.
        agents.last_review_failure = "budget_exhausted"
        agents.state.log("review_budget_exhausted", task=task["id"],
                       round=iteration, attempt=attempt, cost_usd=cost,
                       limit=agents.config.get("review_budget_usd", 1.0))
        return None
    lost = failure if failure in ("safeguard", "network", "timeout",
                                  "auth") else None
    if spare and lost and (lost == "auth" or attempt > 1):
        return use_spare(lost)
    if lost == "auth":
        agents.loop_mod.REVIEW_DIAGNOSIS["auth"] = (
            f"модель недоступна: {model or 'сессионная'}. Ответ провайдера: "
            f"{str((env or {}).get('result'))[:200]}")
        agents.last_review_failure = "auth"
        return None
    if not valid and attempt == 1:
        # Повтор с ТОЙ ЖЕ причиной, что назвал отказ: прежде он уходил
        # с байт-в-байт прежним промптом, и модель второй раз угадывала,
        # чего от неё хотят. На E13 два отказа из пяти были заглушкой
        # (`analysis: "Test"`), а три — вердиктом, сложенным в одно поле.
        problem = agents.loop_mod.verdict_problem(verdict, ids) if verdict is not None \
            else "структурный вывод не заполнен: полей вердикта нет вовсе"
        return again(2, fallback, str(problem))
    if not valid or verdict is None:
        # Диагноз — причина, а не факт: «убит по тишине» и «ответ не
        # прошёл схему» лечатся по-разному, и оператору отдаётся то,
        # что драйвер знает о прогоне (silence, wall_clock, crash,
        # no_report), а не общий ярлык.
        agents.last_review_failure = (call.run_reason
                                    if call.run_reason != "done" else "invalid")
        if fallback and lost in ("safeguard", "network"):
            agents.last_review_failure = lost
        return None
    agents.last_review_failure = None
    # Второй вызов с результатами — ровно один раунд на итерацию
    # (анти-петля): иначе ревьюер может запрашивать проверки бесконечно.
    requests = verdict.get("verification_requests")
    # Исполняем ТОЛЬКО когда механизм включён для этой задачи: ревьюер
    # может прислать запросы и без спроса, а каждый такой раунд удваивает
    # стоимость ревью (ADR-005: +51 %). На пилоте это случилось на первой
    # же задаче — верификация запустилась при verification="milestone" и
    # задаче без milestone_close.
    if (requests and verify_results is None
            and wants_verification(agents, task)):
        vf = modlock.load_module("verify")
        try:
            before: set[str] | None = set(
                vf.worktree_dirty(agents.state.root))
        except OSError:
            log.exception("состояние дерева до проверок не определено")
            before = None
        results = vf.run_requests(
            requests, agents.state.root,
            refuse=(reviewtools.refuse_request if engine == "openrouter"
                    else None),
            env=engines.gate_env(agents.config))
        # Сравниваем ДО и ПОСЛЕ: список изменённых файлов сам по себе
        # всегда содержит работу исполнителя и ничего не говорит о том,
        # напортили ли проверки.
        # `None` здесь означает «не смогли посмотреть», и это НЕ то же
        # самое, что «ничего не тронуто»: пустой список сказал бы
        # ревьюеру и журналу неправду о свойстве §5.1.
        touched: list[str] | None = None
        if before is not None:
            try:
                touched = sorted(
                    set(vf.worktree_dirty(agents.state.root)) - before)
            except OSError:
                log.exception("состояние дерева после проверок "
                              "не определено")
        agents.state.log("verification", task=task["id"], round=iteration,
                       requested=len(requests), executed=len(results),
                       touched_by_checks=touched)
        agents.state.metric(task=task["id"], iter=iteration,
                          phase="verification", requested=len(requests),
                          rejected=sum(1 for r in results
                                       if r.get("status") == "rejected"))
        confirmed = review(agents, task, gate_tail, iteration,
                                verify_results=vf.format_results(results),
                                confirming=confirming, diff=batch_diff,
                                role=role, fallback=fallback)
        # Верификация — УЛУЧШЕНИЕ вердикта, а не условие его силы. Если
        # второй проход не удался (бюджет, квота, невалидный ответ),
        # возвращаем первый — он был полноценным и за него уплачено.
        # Иначе задача с валидным approve уходит в blocked из-за сбоя
        # необязательного шага (поймано на первой задаче пилота).
        if confirmed is None:
            agents.state.log("verification_inconclusive", task=task["id"],
                           round=iteration,
                           kept="первый вердикт: повторный проход не удался")
            return verdict
        return confirmed
    return verdict


def free_path(directory: pathlib.Path, stem: str, suffix: str) -> pathlib.Path:
    """Свободное имя рядом: `stem.suffix`, затем `stem-2.suffix` и далее.

    Улику не затирают. Второй прогон той же задачи после `swarm retry`
    берёт тот же stem, и без этого поток первого — единственная запись
    того, что там произошло, — исчезает вместе с разбором.
    """
    candidate = directory / f"{stem}{suffix}"
    n = 1
    while candidate.exists():
        n += 1
        candidate = directory / f"{stem}-{n}{suffix}"
    return candidate


def salvage(agents: AgentsLike, task: dict[str, Any], iteration: int,
            stream: str) -> dict[str, Any] | None:
    """Вердикт из потока, когда конверт пуст: работа сделана и оплачена.

    Замеренный на E13 отказ (3 вызова из 17): модель кладёт весь вердикт
    в поле `analysis`, размечая остальные поля тегами; провайдер такой
    вызов отклоняет и исчерпывает свои ретраи, конверт приходит пустым —
    а суждение лежит в потоке целиком. Выбрасывать его значит платить
    дважды и блокировать задачу за чужую ошибку формы.

    Восстановленное НЕ получает поблажек: `validate_verdict` дальше по
    коду проверяет его наравне со всеми, и негодное будет отвергнуто
    ровно так же. Спасение видно в журнале и в метрике — вердикт,
    добытый из потока, обязан быть отличим от пришедшего конвертом.
    """
    payload = agents.driver.last_structured_output(stream)
    if payload is None:
        return None
    fixed = parsing_mod.repair_verdict(payload)
    verdict = fixed if fixed is not None else payload
    if not isinstance(verdict, dict) or not verdict.get("verdict"):
        return None
    agents.state.log("verdict_salvaged", task=task["id"], round=iteration,
                   repaired=fixed is not None,
                   verdict=verdict.get("verdict"),
                   findings=len(verdict.get("findings") or []))
    return verdict


def wants_verification(agents: AgentsLike, task: dict[str, Any]) -> bool:
    """ADR-005: механизм выборочный, а не постоянный.

    Платить +51 % за подтверждение того, что и так подтверждается,
    смысла нет. Включаем там, где цена ошибки выше цены проверки.
    """
    mode = agents.config.get("verification", "milestone")
    if mode in (True, "always"):
        return True
    if mode in (False, "never", None):
        return False
    return bool(task.get("milestone_close") or task.get("verify"))
