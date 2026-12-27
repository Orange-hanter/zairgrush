"""Слой запуска агентов (§6.0): AgentDriver с heartbeat и рестартом.

Заменяет `subprocess.run(...)` раннера, который не умел ничего из §5.2:
не видел, что агент замолчал, не отличал «жив, но думает» от «завис»,
не сохранял незакоммиченную работу при крахе.

Ключевые свойства:
- события обоих CLI нормализуются в один поток Event — конечный автомат
  не знает, Kimi на том конце или Claude;
- `last_activity` обновляется на каждом событии: тишина дольше
  `silence_timeout` — повод ПРОВЕРИТЬ состояние, а не слепо убивать
  (жив ли процесс, движется ли вывод);
- отдельный жёсткий `wall_clock_cap`: агент, исправно сыплющий события по
  кругу, иначе крутится часами;
- kill не роняет петлю: возвращается RunResult с причиной, решение
  принимает конечный автомат.
"""
import contextlib
import hashlib
import json
import os
import pathlib
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

TEXT, TOOL_CALL, TOOL_RESULT, USAGE, DONE, ERROR = (
    "text", "tool_call", "tool_result", "usage", "done", "error")

# Работа агента — это TEXT/TOOL_*/USAGE. Служебные DONE и ERROR — вехи
# самого драйвера, и в счёт активности они не входят: пока входили, поток
# реальной 403-аварии (баннер версии + терминальный ERROR) давал events=2,
# и порог «мгновенная авария = пустой поток» в петле не срабатывал.
ACTIVITY = frozenset({TEXT, TOOL_CALL, TOOL_RESULT, USAGE})


class Event:
    __slots__ = ("kind", "payload", "ts")

    kind: str
    payload: dict[str, Any]
    ts: float

    def __init__(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        self.kind = kind
        self.payload = payload or {}
        self.ts = time.time()

    def __repr__(self) -> str:
        return f"Event({self.kind}, {list(self.payload)[:3]})"


class RunResult:
    __slots__ = ("events", "reason", "report", "returncode", "wall_s")

    reason: str
    report: dict[str, Any] | None
    events: int
    wall_s: float
    returncode: int | None

    def __init__(self, reason: str, report: dict[str, Any] | None = None,
                 events: int = 0, wall_s: float = 0.0,
                 returncode: int | None = None) -> None:
        self.reason = reason          # done | silence | wall_clock | crash | error
        self.report = report          # извлечённый structured output
        self.events = events
        self.wall_s = wall_s
        self.returncode = returncode

    @property
    def ok(self) -> bool:
        return self.reason == "done" and self.report is not None

    def __repr__(self) -> str:
        return (f"RunResult({self.reason}, report={bool(self.report)}, "
                f"events={self.events}, {self.wall_s:.1f}s)")


def parse_kimi(line: str) -> Event | None:
    """stream-json Kimi -> Event. Урок SMOKE-1: финальный JSON лежит в
    content последнего assistant-события, а не в последней строке потока."""
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    role = ev.get("role")
    if role == "assistant":
        if ev.get("tool_calls"):
            names = [t.get("function", {}).get("name") for t in ev["tool_calls"]]
            return Event(TOOL_CALL, {"tools": names})
        return Event(TEXT, {"content": ev.get("content") or ""})
    if role == "tool":
        return Event(TOOL_RESULT, {"content": (ev.get("content") or "")[:200]})
    if role == "meta":
        # Баннер версии — первая строка ЛЮБОГО запуска kimi, включая тот,
        # что умрёт через секунду об квоту. Считать его завершением (DONE)
        # значило приписывать мёртвому процессу прожитую жизнь: на пилоте
        # ровно этот фантомный «done» дал events=2 у мгновенной аварии, и
        # детектор ExecutorUnavailableError (events <= 1) не сработал.
        if ev.get("type") == "system.version":
            return None
        return Event(DONE, {"session_id": ev.get("session_id")})
    return None


def parse_claude(line: str) -> Event | None:
    """stream-json Claude -> Event: у него `type`, а не `role`.

    Смысл разбора здесь — ЖИВОСТЬ, а не содержание: конечному автомату
    важно, что события идут, а вердикт снимается отдельно, из финального
    result-события (см. extract_result_envelope). Поэтому дельты
    (`stream_event`) не расшифровываются — каждая из них и так признак
    жизни, ради которого ревьюер и переведён на поток.
    """
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    kind = ev.get("type")
    if kind in ("assistant", "stream_event"):
        return Event(TEXT, {})
    if kind == "user":                 # результаты инструментов приходят так
        return Event(TOOL_RESULT, {})
    if kind == "result":
        return Event(DONE, {"subtype": ev.get("subtype")})
    return None


def extract_result_envelope(stream: str) -> dict[str, Any] | None:
    """Конверт из потока Claude: последняя строка с `type == "result"`.

    Тот же объект, что отдаёт `--output-format json` целиком:
    structured_output, total_cost_usd, is_error, terminal_reason.
    Сканируем с конца — result-событие завершает поток, и брать первое
    попавшееся с начала значило бы отдать конверт из процитированного
    в TEXT-содержимом куска.
    """
    for line in reversed(stream.splitlines()):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            return ev
    return None


def parse_opencode(line: str) -> Event | None:
    """`opencode run --format json` -> Event (форма — tests/fixtures/opencode)."""
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    if not isinstance(ev, dict):
        return None
    kind = ev.get("type")
    if kind == "error":
        err = _dict(ev.get("error"))
        data = _dict(err.get("data"))
        return Event(ERROR, {"reason": "api_error",
                             "statusCode": data.get("statusCode"),
                             "retryable": bool(data.get("isRetryable")),
                             "message": f"{err.get('name')}: {data.get('message')}"})
    part = _dict(ev.get("part"))
    if kind == "text":
        return Event(TEXT, {"content": str(part.get("text") or "")})
    if kind == "tool_use":
        args = json.dumps(_dict(part.get("state")).get("input"), sort_keys=True)
        name = str(part.get("tool"))
        digest = hashlib.sha256(args.encode()).hexdigest()
        return Event(TOOL_CALL, {"tools": [name], "call": f"{name}:{digest}"})
    if kind == "step_finish" and isinstance(part.get("tokens"), dict):
        raw = part["tokens"]
        cache = _dict(raw.get("cache"))
        return Event(USAGE, {"tokens": {
            "input": _count(raw.get("input")),
            "output": _count(raw.get("output")),
            "reasoning": _count(raw.get("reasoning")),
            "cache_read": _count(cache.get("read")),
            "cache_write": _count(cache.get("write")),
        }})
    return None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    return value if isinstance(value, int) else 0


def extract_opencode_envelope(stream: str) -> dict[str, Any]:
    """Итог потока: последний текст после последнего tool_use, сумма токенов
    по шагам (None — ни одного шага с токенами) и первая ошибка."""
    text = ""
    tokens: dict[str, int] | None = None
    error: dict[str, Any] | None = None
    for line in stream.splitlines():
        ev = parse_opencode(line)
        if ev is None:
            continue
        if ev.kind == TEXT:
            text = ev.payload["content"]
        elif ev.kind == TOOL_CALL:
            text = ""
        elif ev.kind == USAGE:
            tokens = tokens or {}
            for key, value in ev.payload["tokens"].items():
                tokens[key] = tokens.get(key, 0) + value
        elif ev.kind == ERROR and error is None:
            error = ev.payload
    return {"text": text, "tokens": tokens, "error": error}


def opencode_stderr_error(line: str) -> str | None:
    """Отказ провайдера из лога OpenCode -> строка-событие потока.

    429/5xx/обрыв связи OpenCode повторяет сам и бесконечно, не печатая в
    stdout ничего. Окончательный отказ обычно есть и в stdout, но не всегда
    (проба: каталог с негодным `.git` — пустой stdout при коде 0), поэтому
    берётся любой ответ с HTTP-кодом. JSON разбирается, а не ищется
    регуляркой: в той же строке
    лежит тело запроса с промптом.
    """
    head, sep, tail = line.partition(" error=")
    if not (sep and head.startswith("ERROR ") and " service=llm " in head):
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(tail)
    except ValueError:
        return None
    err = _dict(_dict(obj).get("error"))
    if not (err.get("isRetryable") or err.get("statusCode")):
        return None
    data = {"statusCode": err.get("statusCode"),
            "isRetryable": bool(err.get("isRetryable")),
            "message": str(err.get("responseBody") or err.get("message") or "")[:500]}
    return json.dumps({"type": "error", "error": {
        "name": str(err.get("name")), "data": data}}) + "\n"


def last_structured_output(stream: str) -> dict[str, Any] | None:
    """Аргумент ПОСЛЕДНЕГО вызова инструмента StructuredOutput в потоке.

    Нужен там, где конверт пуст, а работа сделана: провайдер отклонил
    форму вызова и исчерпал свои ретраи, но САМ вызов в потоке остался —
    вместе с суждением, за которое уже заплачено. Берём последний:
    предыдущие — отвергнутые попытки той же мысли.
    """
    found: dict[str, Any] | None = None
    for line in stream.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        message = ev.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        for blk in blocks or ():
            if (isinstance(blk, dict) and blk.get("type") == "tool_use"
                    and blk.get("name") == "StructuredOutput"
                    and isinstance(blk.get("input"), dict)):
                found = blk["input"]
    return found


class Run:
    """Один запуск агента. Поток-читатель складывает события в очередь,
    основной поток ждёт их с таймаутом — так тишина отличима от активности."""

    def __init__(self, cmd: list[str], cwd: str | pathlib.Path,
                 parser: Callable[[str], Event | None],
                 silence_timeout: float, wall_clock_cap: float,
                 stdin_text: str | None = None,
                 env: Mapping[str, str | None] | None = None,
                 stderr_event: Callable[[str], str | None] | None = None) -> None:
        self.cmd = cmd
        self.stderr_event = stderr_event
        self.parser = parser
        self.silence_timeout = silence_timeout
        self.wall_clock_cap = wall_clock_cap
        # В очереди СЫРЫЕ строки; None — маркер конца потока.
        self._q: queue.Queue[str | None] = queue.Queue()
        self._last_activity = time.time()
        self._started = time.time()
        self._lines: list[str] = []
        # stdin ЗАКРЫТ (DEVNULL), а не унаследован — кроме случая, когда
        # промпт едет через него (stdin_text, см. engines.prompt_delivery).
        # Два разных дефекта одним аргументом: агент, у которого stdin —
        # терминал оператора, читает его нажатия (мы запускаем его молча,
        # отвечать ему некому), а агент, запущенный из фона без терминала,
        # ЖДЁТ ввода — claude тратит на это 3 секунды каждого вызова и
        # говорит об этом в stderr. Оба исхода — про канал, которым петля
        # не пользуется.
        self.proc = subprocess.Popen(
            cmd, cwd=cwd,
            # None в добавке убирает унаследованную переменную.
            env={k: v for k, v in {**os.environ, **env}.items()
                 if v is not None} if env else None,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        if stdin_text is not None:
            # Писать в stdin должен отдельный поток: 3.7 млн символов не
            # влезают в буфер канала (~64 КБ), и синхронная запись здесь
            # встала бы навстречу процессу, который ещё не начал читать.
            threading.Thread(
                target=self._feed, args=(stdin_text,), daemon=True
            ).start()
        self._err: list[str] = []
        self._reader = threading.Thread(target=self._pump, daemon=True)
        # stderr обязан вычитываться ПАРАЛЛЕЛЬНО, а не после завершения.
        # Kimi шлёт туда thinking и прогресс: на ~64 КБ (размер буфера
        # канала) процесс блокируется на записи, драйвер видит тишину и
        # heartbeat убивает живого агента с готовым отчётом. На коротких
        # задачах приёмки это не проявлялось.
        self._err_reader = threading.Thread(target=self._drain_err, daemon=True)
        self._err_reader.start()
        self._reader.start()

    def _feed(self, text: str) -> None:
        """Запись промпта в stdin процесса. Падение канала (агент умер,
        не дочитав) — не авария драйвера: читающая сторона увидит конец
        потока сама, а тут падать в фоновом потоке молча нельзя."""
        try:
            # getattr, а не прямой доступ: тестовые двойники процесса
            # (FakeClaudeProc и др.) канала stdin не имеют, и падение
            # было бы в фоновом потоке и молча.
            pipe = getattr(self.proc, "stdin", None)
            if pipe is not None:
                pipe.write(text)
                pipe.close()
        except (OSError, ValueError):
            pass

    def _pump(self) -> None:
        try:
            # Каналы созданы с PIPE, но тип этого не гарантирует:
            # без проверки падение было бы в фоновом потоке и молча.
            for line in self.proc.stdout or ():
                self._q.put(line)
        finally:
            if self.stderr_event:
                # События из stderr обязаны встать в очередь до конца потока.
                self._err_reader.join(timeout=5)
            self._q.put(None)          # сигнал конца потока

    def _drain_err(self) -> None:
        """Осушение stderr: содержимое копим для журнала, канал держим пустым."""
        try:
            for line in self.proc.stderr or ():
                self._err.append(line)
                synthetic = self.stderr_event(line) if self.stderr_event else None
                if synthetic:
                    self._q.put(synthetic)
                # stderr — тоже признак жизни: агент думает вслух
                self._last_activity = time.time()
                if len(self._err) > 2000:
                    del self._err[:1000]
        except (OSError, ValueError):
            pass

    def last_activity(self) -> float:
        return self._last_activity

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        if self.alive():
            self.proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=10)
        self._close_pipes()

    def _close_pipes(self) -> None:
        """Без этого длинный прогон течёт дескрипторами: каждый убитый
        агент оставляет открытыми stdout/stderr (и stdin, если промпт
        ехал через него)."""
        for pipe in (self.proc.stdout, self.proc.stderr,
                     getattr(self.proc, "stdin", None)):
            try:
                if pipe and not pipe.closed:
                    pipe.close()
            except (OSError, ValueError):
                pass

    def events(self) -> Iterator[Event]:
        """Поток нормализованных событий. Прерывается по тишине или
        wall-clock; сам решение не принимает — только сообщает причину."""
        while True:
            if time.time() - self._started > self.wall_clock_cap:
                self.kill()
                yield Event(ERROR, {"reason": "wall_clock"})
                return
            try:
                line = self._q.get(timeout=1.0)
            except queue.Empty:
                silent_for = time.time() - self._last_activity
                if silent_for > self.silence_timeout:
                    # §5.2: тишина — повод проверить состояние, а не убивать.
                    if not self.alive():
                        yield Event(ERROR, {"reason": "crash",
                                            "returncode": self.proc.returncode})
                        return
                    self.kill()
                    yield Event(ERROR, {"reason": "silence",
                                        "silent_for": round(silent_for, 1)})
                    return
                continue
            if line is None:
                rc = self.proc.wait()
                if rc != 0:
                    yield Event(ERROR, {"reason": "crash", "returncode": rc})
                else:
                    yield Event(DONE, {"returncode": rc})
                return
            self._last_activity = time.time()
            self._lines.append(line)
            ev = self.parser(line)
            if ev is not None:
                yield ev

    def collect(self,
                extract_report: Callable[[str], dict[str, Any] | None],
                stop_when: Callable[[Event], str | None] | None = None,
                ) -> RunResult:
        """Прогнать поток до конца и собрать результат.

        `events` считает только АКТИВНОСТЬ агента (см. ACTIVITY): по этому
        числу петля отличает «работал и упал» от «не смог начать».
        `stop_when` видит каждое событие; вернул причину — процесс убит.
        """
        count = 0
        reason = "done"
        for ev in self.events():
            if ev.kind in ACTIVITY:
                count += 1
            if ev.kind == ERROR:
                reason = ev.payload.get("reason", "error")
                if reason == "api_error":     # событие агента: он ещё жив
                    self.kill()
                break
            stopped = stop_when(ev) if stop_when else None
            if stopped:
                reason = stopped
                self.kill()
                break
        self._close_pipes()
        report = extract_report("".join(self._lines))
        if reason == "done" and report is None:
            reason = "no_report"
        return RunResult(reason, report, count, time.time() - self._started,
                         self.proc.returncode)

    def raw_stream(self) -> str:
        """Сырой поток агента целиком — для журнала прогона.

        Публичный метод, а не чтение `_lines` снаружи: буфер копится
        фоновым потоком, и внешнее обращение к нему было обращением к
        чужому изменяемому состоянию без всякого договора о том, когда
        оно полно.
        """
        return "".join(self._lines)

    def stderr_tail(self, limit: int = 2000) -> str:
        """Kimi шлёт thinking/прогресс в stderr — в журнал для человека.

        Читаем из накопленного осушителем: обращаться к каналу здесь
        нельзя — он уже вычитан до конца параллельным потоком.
        """
        return ("".join(self._err))[-limit:]


class AgentDriver:
    """Единый интерфейс запуска (§6.0). Конкретный CLI — деталь конфига."""

    def __init__(self, cwd: str | pathlib.Path, silence_timeout: float = 600,
                 wall_clock_cap: float = 1800) -> None:
        self.cwd = cwd
        self.silence_timeout = silence_timeout
        self.wall_clock_cap = wall_clock_cap

    def start(self, cmd: list[str],
              parser: Callable[[str], Event | None] = parse_kimi,
              stdin_text: str | None = None,
              env: Mapping[str, str | None] | None = None,
              stderr_event: Callable[[str], str | None] | None = None) -> Run:
        return Run(cmd, self.cwd, parser, self.silence_timeout,
                   self.wall_clock_cap, stdin_text=stdin_text, env=env,
                   stderr_event=stderr_event)
