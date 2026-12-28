"""Механика вердиктов, квот и решений петли (§4–§5).

Чистые функции и исключения, которые раньше жили в loop.py: разбор
вердикта ревьюера, фильтрация политиками, классификация находок,
принятие решения по раунду, а также детекторы отказов по квоте.
Вынесены в отдельный модуль, чтобы петля и её потребители могли
использовать их без загрузки всего конечного автомата.
"""
import datetime as dt
import re
import zoneinfo
from typing import Any

MAX_ITER = 3
SEVERITIES = {"blocker", "major", "minor"}
CATEGORIES = {"correctness", "tests", "style", "scope", "architecture"}

# Категории, которые задевают ЗАМЫСЕЛ, а не исполнение: их нельзя чинить
# автоматически, потому что правильный ответ зависит от намерения автора
# задачи. Приём заимствован у FuguNano: человека дёргают только по таким
# находкам, механические уходят исполнителю в тот же раунд.
INTENT_CATEGORIES = {"architecture", "scope"}

# Исходы цикла и коды возврата — машинный контракт для внешнего скрипта.
DONE, CONFIRM, CONTINUE, ASK_USER = "done", "confirm", "continue", "ask_user"
ESCALATE_MAX, ESCALATE_NONCONV = "escalate_max", "escalate_nonconvergent"

EXIT_OK = 0          # задача закрыта
EXIT_WORKING = 10    # петля продолжает сама
EXIT_ASK_USER = 11   # нужен ответ человека по замыслу
EXIT_ESCALATE = 20   # разбирается человеком целиком
MIN_ANALYSIS = 40
MIN_SUMMARY = 20

QUOTA_MARKERS = ("session limit", "rate limit", "quota", "usage limit",
                 "429", "too many requests")
# Замеренный формат: «You've hit your session limit · resets 3:10pm
# (Europe/Minsk)»; понимаем и 24-часовую форму, и «resets 3pm».
_QUOTA_RESET_RE = re.compile(
    r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
    r"(?:\s*\(([^)]+)\))?", re.IGNORECASE)


def parse_quota_reset(message: str,
                      now: dt.datetime | None = None) -> dt.datetime | None:
    """Момент сброса квоты из текста провайдера, если он там назван.

    Часовой пояс — из скобок после времени; не назван или незнаком —
    время читается в поясе машины (оператор и провайдер в одном поясе —
    замеренный случай). Названное время уже прошло — значит, завтра.
    Ничего не разобрано -> None: наверху решают fallback-паузой, а не
    выдуманным временем.
    """
    m = _QUOTA_RESET_RE.search(message or "")
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if not m.group(2) and not ampm:
        return None          # голое «resets 3» — слишком мало, не гадаем
    if ampm == "pm" and hour != 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None
    moment = now or dt.datetime.now(dt.UTC)
    tz: dt.tzinfo | None = None
    if m.group(4):
        try:
            tz = zoneinfo.ZoneInfo(m.group(4).strip())
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, KeyError):
            tz = None        # незнакомый пояс = пояс машины, честный дефолт
    if tz is None:
        tz = moment.astimezone().tzinfo
    local_now = moment.astimezone(tz)
    target = local_now.replace(hour=hour, minute=minute,
                               second=0, microsecond=0)
    if target <= local_now:
        target += dt.timedelta(days=1)
    return target


class ExecutorUnavailableError(Exception):
    """Исполнитель не запускается: мгновенная авария процесса.

    Это окружение, а не работа: квота провайдера, битый бинарь, отозванный
    токен. Жечь об это раунды и блокировать задачи с диагнозом «слишком
    крупная» — вдвойне ложь; на пилоте каскад мгновенных аварий за минуты
    прошёлся по трём задачам очереди. Прогон останавливается целиком,
    задача возвращается в pending: она ни в чём не виновата.
    """


class QuotaExceededError(Exception):
    """Провайдер отказал по квоте: петля ждёт, а не блокирует задачу (§5.3)."""


def quota_exception(exc: BaseException) -> bool:
    """Это отказ по квоте? Сверка по ИМЕНИ класса, а не по identity.

    Модули петли грузятся по путям (importlib), и разные копии loop могли
    бы иметь разные объекты класса QuotaExceededError, если бы он жил в
    loop.py. Сейчас единое определение — в verdicts.py, но детекция по имени
    сохранена: исключение может прийти из чужой копии модуля или вообще от
    отдельного класса с тем же именем, а `except QuotaExceededError` ловит
    только исключение с точно таким же объектом класса. Имя класса остаётся
    стабильным контрактом независимо от того, как загружен модуль.
    """
    return type(exc).__name__ == "QuotaExceededError"


class EscalationError(Exception):
    """Ситуация, которую обязан разобрать человек (§1.1)."""


def quota_error(envelope: Any) -> str | None:
    """Отказ провайдера, который лечится ожиданием, а не ретраем ответа.

    Первый сигнал — формулировки квоты (QUOTA_MARKERS) и HTTP 429: текст
    провайдер меняет («You've hit your 5-hour limit» меток не содержал, и
    исчерпанное окно блокировало задачу, FAC-020).
    Второй — замеренная на PILOT-1 транзиентная кромка
    session limit: HTTP 403 «Failed to authenticate» с НУЛЕВОЙ работой
    (нет ни токенов, ни стоимости — провайдер отверг запрос до начала).
    Прямой probe минутами позже отвечал OK, а петля тем временем
    классифицировала оба захода как invalid_verdict и сожгла
    ~50-минутный раунд исполнителя терминальным блоком.

    Постоянный 403 (отозванный токен) отсюда не отличим — и не нужно:
    он исчерпает лестницу бэкоффа и поставит на паузу ВЕСЬ прогон с этим
    же сообщением провайдера. Это правильный исход и для него — в
    отличие от блокировки невиновной задачи с ложным диагнозом.

    403 С выполненной работой (токены потрачены) — не квота: провайдер
    что-то делал, и отказ надо разбирать, а не пережидать.
    """
    if not isinstance(envelope, dict) or not envelope.get("is_error"):
        return None
    text = str(envelope.get("result") or "").lower()
    if (envelope.get("api_error_status") == 429
            or any(m in text for m in QUOTA_MARKERS)):
        return str(envelope.get("result") or "HTTP 429")[:200]
    usage = envelope.get("usage") or {}
    # «Нулевая работа» — ни одного токена ЛЮБОГО вида, включая кэш:
    # отказ, пришедший после чтения кэша, — работа провайдера, и его
    # разбирают, а не пережидают. Ужесточение безопасно в одну сторону:
    # сомнительный конверт остаётся настоящим отказом, как до фикса.
    no_work = not (envelope.get("total_cost_usd")
                   or usage.get("input_tokens") or usage.get("output_tokens")
                   or usage.get("cache_read_input_tokens")
                   or usage.get("cache_creation_input_tokens"))
    if envelope.get("api_error_status") == 403 and no_work:
        return str(envelope.get("result")
                   or "HTTP 403 без выполненной работы")[:200]
    return None


# AUD-003: вызов ревью, умерший без вердикта по вине ПРОВАЙДЕРА. Деньги
# такого вызова потрачены и обязаны оставаться в total_spend (иначе потолок
# прогона врёт в другую сторону), но руке он не принадлежит: в знаменатель
# «мажоров на доллар» он не идёт. Невалидный вердикт от живой модели —
# другое дело: это провал руки (`invalid_verdict`), он в знаменателе.
PROVIDER_FAILURES = ("quota", "safeguard", "timeout", "network", "auth")
SAFEGUARD_MARKERS = ("safeguards flagged", "safeguard")
AUTH_MARKERS = ("failed to authenticate", "api error: 401", "api error: 403")


def auth_error(envelope: Any) -> bool:
    """401/403: провайдер не пустил к модели."""
    if not isinstance(envelope, dict) or not envelope.get("is_error"):
        return False
    text = str(envelope.get("result") or "").lower()
    return (envelope.get("api_error_status") in (401, 403)
            or any(m in text for m in AUTH_MARKERS))


def provider_failure(envelope: Any, run_reason: str | None) -> str | None:
    """Причина отказа провайдера — quota | safeguard | auth | timeout | network.

    None — отказа провайдера нет (вердикт мог быть и невалидным: это уже
    вина руки). `network` — любая ошибка API/транспорта без более узкого
    признака: провайдер не дал ответа, модель тут ни при чём. Живой
    случай — d4rn (2026-09-20): `is_error` при `subtype: "success"`,
    terminal_reason api_error, «Opus 5's safeguards flagged this
    message», $0.50 и 8 ходов оплаченной работы без вердикта.
    """
    if quota_error(envelope):
        return "quota"
    if isinstance(envelope, dict) and envelope.get("is_error"):
        text = str(envelope.get("result") or "").lower()
        if any(m in text for m in SAFEGUARD_MARKERS):
            return "safeguard"
        if auth_error(envelope):
            return "auth"
        if (envelope.get("terminal_reason") == "api_error"
                or text.startswith("api error")):
            return "network"
    if run_reason in ("silence", "wall_clock"):
        return "timeout"
    if run_reason == "crash" and not isinstance(envelope, dict):
        return "network"
    return None


def item_id(value: Any) -> str:
    """id из ответа модели: `[a2] ` — тот же пункт, что `A2`."""
    return str(value).strip().strip("[]").strip().upper()


def validate_verdict(v: Any, acceptance_ids: list[str] | None = None) -> bool:
    """Форма И смысл (§4.2): схема не ловит заглушку вроде analysis='test'.

    Один список правил на двоих с `verdict_problem`: пока проверка и её
    объяснение были разными кусками кода, они могли разойтись — и тогда
    повтору называлась бы причина, по которой его никто не отвергал.
    """
    return verdict_problem(v, acceptance_ids) is None


def verdict_problem(v: Any,
                    acceptance_ids: list[str] | None = None) -> str | None:
    """Чем именно вердикт не прошёл — словами, для ПОВТОРНОГО запроса.

    `validate_verdict` отвечает «нет», и повтор уходил с тем же самым
    промптом: модель второй раз угадывала, что от неё хотели. На E13
    два вызова из пяти были отвергнуты за заглушку (`analysis: "Test"`),
    и назвать причину дешевле, чем оплатить ещё одну догадку.
    """
    if not isinstance(v, dict):
        return "ответ не разобран как объект вердикта"
    if v.get("verdict") not in ("approve", "request_changes", "blocked"):
        return (f"поле verdict={v.get('verdict')!r} — не одно из "
                f"approve|request_changes|blocked")
    # Вердикт из разбора хвоста (salvage) схему не проходил: findings не
    # той формы должен дать отказ с повтором, а не исключение.
    findings = v.get("findings", [])
    if not isinstance(findings, list) or not all(
            isinstance(f, dict) for f in findings):
        return "поле findings — не список объектов находок"
    for f in findings:
        if f.get("severity") not in SEVERITIES:
            return f"severity={f.get('severity')!r} вне закрытого списка"
        if f.get("category") not in CATEGORIES:
            return f"category={f.get('category')!r} вне закрытого списка"
    if v["verdict"] == "approve" and any(
            f["severity"] in ("blocker", "major") for f in v.get("findings", [])):
        return "approve при находке severity=blocker/major"
    if v["verdict"] in ("request_changes", "blocked") and not v.get("findings"):
        return f"{v['verdict']} без единой находки"
    if len((v.get("analysis") or "").strip()) < MIN_ANALYSIS:
        return (f"analysis короче {MIN_ANALYSIS} символов — это заглушка, "
                f"а не разбор")
    if len((v.get("summary") or "").strip()) < MIN_SUMMARY:
        return f"summary короче {MIN_SUMMARY} символов"
    if acceptance_ids:
        marks = v.get("acceptance")
        # str(): вердикт из salvage схему не проходил, id может быть чем угодно.
        got = {item_id(m.get("id"))
               for m in (marks if isinstance(marks, list) else [])
               if isinstance(m, dict)
               and m.get("met") in ("yes", "no", "unverifiable")}
        missing = [i for i in acceptance_ids if i not in got]
        if missing:
            return f"в acceptance нет пунктов: {', '.join(missing)}"
    return None


def apply_policies(findings: list[dict[str, Any]],
                   policies: list[dict[str, Any]],
                   ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Развести находки на действующие и подавленные политиками прогона.

    Фильтрация живёт ЗДЕСЬ, а не в промпте ревьюера, сознательно: инструкция
    «не выноси findings по этой теме» роняет recall (это уже измерялось на
    «сообщай только важное»), а фильтр на стороне оркестратора оставляет
    ревьюера зрячим и сохраняет подавленное в журнале для метрик.

    Сопоставление механическое, без LLM (§7.1): совпадение ключевого слова
    в тексте находки. `blocker` не подавляется никогда — политика может
    снять требование к оформлению, но не к корректности.
    """
    active, suppressed = [], []
    for f in findings or []:
        if f.get("severity") == "blocker":
            active.append(f)
            continue
        text = " ".join(str(f.get(k, "")) for k in
                        ("issue", "suggestion", "category")).lower()
        hit = next((p for p in policies
                    if any(m.lower() in text for m in p.get("match") or [])), None)
        if hit:
            suppressed.append(dict(f, suppressed_by=hit["pid"]))
        else:
            active.append(f)
    return active, suppressed


def classify_findings(findings: list[dict[str, Any]] | None,
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Разделить находки на задевающие замысел и механические.

    Смысл различения: «переименуй переменную» исполнитель чинит сам, а
    «эта абстракция лишняя» или «работа вышла за границы задачи» —
    решение о замысле, и правильный ответ знает только человек.
    """
    intent: list[dict[str, Any]] = []
    mechanical: list[dict[str, Any]] = []
    for f in findings or []:
        marked = f.get("intent")
        is_intent = (marked if isinstance(marked, bool)
                     else f.get("category") in INTENT_CATEGORIES)
        (intent if is_intent else mechanical).append(f)
    return intent, mechanical


def decide(round_no: int, verdict: dict[str, Any],
           history: list[dict[str, Any]], max_rounds: int = MAX_ITER,
           confirmations: int = 2, diff_sha: str | None = None,
           confirming: bool = False) -> tuple[str, int]:
    """Решение цикла по вердикту и истории раундов.

    Порядок проверок важен и заимствован у FuguNano:
      1. approve засчитывается, но DONE требует N независимых подтверждений
         — верификация вероятностна, один зелёный вердикт не терминал;
      2. исчерпание раундов — эскалация;
      3. несходимость (те же категории находок / число не убывает) —
         отдельный исход: нужен ДИАГНОЗ, а не очередной повтор;
      4. находки о замысле — вопрос человеку;
      5. иначе — продолжаем.
    """
    if verdict["verdict"] == "approve":
        # Подтверждение — свойство ОДНОГО состояния кода, а не задачи:
        # approve, полученный до последующего исправления, относится к
        # другому диффу и в счёт не идёт. Пока approvals считались по всей
        # истории, цепочка approve → флип на подтверждении → фикс → approve
        # закрывала задачу, финальный код которой видел ровно один ревьюер.
        approvals = sum(
            1 for r in history
            if r.get("verdict") == "approve"
            and (diff_sha is None or r.get("diff_sha") == diff_sha)) + 1
        return ((DONE, EXIT_OK) if approvals >= confirmations
                else (CONFIRM, EXIT_WORKING))

    if verdict["verdict"] == "blocked":
        return ESCALATE_MAX, EXIT_ESCALATE

    if round_no >= max_rounds:
        return ESCALATE_MAX, EXIT_ESCALATE

    findings = verdict.get("findings") or []
    # Сходимость меряется по исправительным раундам. Подтверждающий ревьюит
    # ТОТ ЖЕ дифф — часто другой рукой жребия, — и его находки говорят о
    # разбросе ревьюеров, а не о динамике задачи: сравнение с ним (или его
    # самого с прошлым) объявляло несходимость там, где исполнитель ещё
    # ничего не менял. Расхождение на одном диффе ловит и называет
    # _reviewers_disagreed, здесь ему делать нечего.
    # Доводка (RSF-011) — не исправление: с ней не сравнивают ни в ту, ни в
    # другую сторону, иначе одобренная задача уходит в эскалацию.
    prev = (None if confirming or verdict.get("polish") else next(
        (r for r in reversed(history)
         if not (r.get("confirming") or r.get("polish"))), None))
    if prev:
        same_class = ({f.get("category") for f in findings}
                      == set(prev.get("categories") or []))
        not_shrinking = len(findings) >= (prev.get("findings") or 0)
        if same_class and not_shrinking:
            return ESCALATE_NONCONV, EXIT_ESCALATE

    intent, _ = classify_findings(findings)
    if intent:
        return ASK_USER, EXIT_ASK_USER
    return CONTINUE, EXIT_WORKING
