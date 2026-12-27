#!/usr/bin/env python3
"""Ревью, которое не состоялось: свёртка диффа, стеш, эскалация.

Всё в этом файле пришло из одного прогона пилота на ZeusLogic. Задача
`g1nt` (golden-снимок сетей) была сделана полностью: гейт зелёный, границы
чистые, тест проходит. И всё равно ушла в `blocked`, потратив $6.59 и не
дав ни одного вердикта. Разбор вскрыл три независимых дефекта:

1. Эталон на 15 894 строки ушёл ревьюеру целиком — промпт в 285 000
   токенов, вызов обрублен по `--max-budget-usd`. Читать построчно
   машинно порождённые данные ревьюеру всё равно нечего.
2. Обрыв по бюджету пошёл в retry. Тот же промпт кончается на том же
   месте — вторая попытка стоила ещё $3.23 и упала так же.
3. `git stash push` отказался работать поверх записей intent-to-add,
   которые оставляет `work_diff`; `cleanup` не проверил код возврата и
   записал в задачу метку стеша, которого не существует.

Плюс четвёртое, обнаруженное при разборе: заблокированная задача не
задала человеку ни одного вопроса. `swarm inbox` был пуст.
"""
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load("state")
lp = _load("loop")
ag = _load("agents")
pb = _load("promptbuilder")
rv = _load("reviewer")


class FakeClaudeProc:
    """Процесс-двойник ревьюера: конверт одним result-событием stream-json.

    Ревьюер ходит через драйвер (Popen + поток), а не subprocess.run, —
    двойник отдаёт ровно то, что драйвер читает: stdout построчно,
    пустой stderr, код возврата.
    """

    def __init__(self, envelope, returncode=0):
        if envelope is None:      # поток оборвался, result-события не было
            self.stdout = io.StringIO(json.dumps({"type": "assistant"}) + "\n")
        else:
            line = json.dumps({"type": "result", **envelope},
                              ensure_ascii=False)
            self.stdout = io.StringIO(line + "\n")
        self.stderr = io.StringIO("")
        # Промпт с NXT-006 едет через stdin (ARG_MAX), и двойник обязан
        # принять запись потока-кормильца драйвера.
        self.stdin = _RecordingStdin()
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


class _RecordingStdin(io.StringIO):
    """stdin двойника, читаемый ПОСЛЕ close(): драйвер закрывает канал
    после записи промпта (EOF для CLI), а тест обязан видеть, что
    доехало."""

    _saved = ""

    def close(self):
        self._saved = super().getvalue()
        super().close()

    def getvalue(self):
        try:
            return super().getvalue()
        except ValueError:
            return self._saved


def _fed_prompt(proc, timeout=5.0):
    """Промпт из stdin двойника: с NXT-006 он едет потоком, а не в argv
    (ARG_MAX). Пишет поток-кормилец драйвера — ждём запись."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = proc.stdin.getvalue()
        if text:
            return text
        time.sleep(0.01)
    raise AssertionError("промпт не доехал до stdin процесса")


def patch_claude_popen(testcase, reply):
    """Перехват ТОЛЬКО вызова ревьюера: остальные Popen идут по-настоящему.

    `reply(argv)` возвращает dict конверта. Подменяется внешний CLI, путь
    review остаётся настоящим — тот же принцип, что у прежнего перехвата
    subprocess.run. Двойники процессов складываются в testcase.claude_procs:
    промпт теперь надо читать из их stdin, а не из argv.
    """
    orig = subprocess.Popen
    testcase.claude_procs = []

    def fake_popen(argv, **kw):
        if not (argv and argv[0] == "claude"):
            return orig(argv, **kw)
        proc = FakeClaudeProc(reply(argv))
        testcase.claude_procs.append(proc)
        return proc

    subprocess.Popen = fake_popen
    testcase.addCleanup(lambda: setattr(subprocess, "Popen", orig))


def _diff_for(path, body_lines):
    """Кусок диффа на один файл с `body_lines` добавленными строками."""
    head = (f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            f"+++ b/{path}\n"
            f"@@ -0,0 +1,{len(body_lines)} @@\n")
    return head + "".join(f"+{line}\n" for line in body_lines)


class TestDiffSize(unittest.TestCase):
    """Размер диффа — факт для метрик, поэтому считается без git."""

    def test_empty_diff_is_zero(self):
        self.assertEqual(rv.parsing_mod.diff_size(""), (0, 0))

    def test_counts_files_and_changed_lines(self):
        diff = (_diff_for("src/a.py", ["one", "two"])
                + _diff_for("src/b.py", ["three"]))
        self.assertEqual(rv.parsing_mod.diff_size(diff), (2, 3))

    def test_file_headers_are_not_changes(self):
        """`+++ b/x` и `--- /dev/null` начинаются с плюса и минуса, но
        изменениями не являются: без отсечки каждый файл добавлял бы две
        строки, и размер рос бы от числа файлов сам по себе."""
        files, lines = rv.parsing_mod.diff_size(_diff_for("src/a.py", ["one"]))
        self.assertEqual((files, lines), (1, 1))

    def test_removed_lines_count_too(self):
        diff = ("diff --git a/src/a.py b/src/a.py\n"
                "--- a/src/a.py\n+++ b/src/a.py\n"
                "@@ -1,2 +1,1 @@\n-was\n-gone\n+now\n")
        self.assertEqual(rv.parsing_mod.diff_size(diff), (1, 3))

    def test_measures_the_raw_diff_not_the_condensed_one(self):
        """Замер берут ДО свёртки. Свёртка заменяет длинный файл сводкой,
        и счёт по ней занизил бы ровно те диффы, ради которых размер и
        считают, — крупные."""
        raw = _diff_for("fixtures/golden.txt", [f"line {i}" for i in range(1000)])
        self.assertEqual(rv.parsing_mod.diff_size(raw), (1, 1000))
        _files, condensed_lines = rv.parsing_mod.diff_size(ag.condense_diff(raw))
        self.assertLess(condensed_lines, 100,
                        "свёрнутый дифф и обязан быть меньше — поэтому "
                        "метрика на нём не считается")


class TestSeverityCounts(unittest.TestCase):
    """Разложение находок по тяжести: три minor и три blocker в строке
    метрик выглядели одинаково, пока было только число находок."""

    def test_no_verdict_gives_zeroes(self):
        self.assertEqual(rv._severity_counts(None),
                         {"blockers": 0, "majors": 0, "minors": 0})

    def test_counts_each_severity(self):
        verdict = {"findings": [{"severity": "blocker"}, {"severity": "major"},
                                {"severity": "major"}, {"severity": "minor"}]}
        self.assertEqual(rv._severity_counts(verdict),
                         {"blockers": 1, "majors": 2, "minors": 1})

    def test_finding_of_the_wrong_shape_does_not_break_the_metric(self):
        """Журнал читается как данные: кривая запись не роняет замер и не
        подменяет собой другую тяжесть — она просто не считается."""
        verdict = {"findings": ["строка", 17, {"severity": "critical"},
                                {"no": "severity"}, {"severity": "blocker"}]}
        self.assertEqual(rv._severity_counts(verdict),
                         {"blockers": 1, "majors": 0, "minors": 0})

    def test_findings_not_a_list_is_survived(self):
        self.assertEqual(rv._severity_counts({"findings": "нет"}),
                         {"blockers": 0, "majors": 0, "minors": 0})


class TestCondenseDiff(unittest.TestCase):
    """Свёртка — чистая функция, поэтому проверяется без git и без сети."""

    def test_empty_diff_untouched(self):
        self.assertEqual(ag.condense_diff(""), "")

    def test_short_file_passes_through_verbatim(self):
        diff = _diff_for("src/mod.py", ["def f():", "    return 1"])
        self.assertEqual(ag.condense_diff(diff), diff.rstrip("\n"))

    def test_text_without_diff_header_survives(self):
        """Не всякий вход — дифф; функция не должна его терять."""
        self.assertEqual(ag.condense_diff("просто текст"), "просто текст")

    def test_long_file_is_collapsed(self):
        diff = _diff_for("fixtures/golden.txt", [f"line {i}" for i in range(1000)])
        out = ag.condense_diff(diff)
        self.assertIn("diff --git a/fixtures/golden.txt", out,
                      "имя файла обязано остаться: без него сводка бесполезна")
        self.assertIn("свернул", out)
        self.assertLess(len(out.splitlines()), 200,
                        "свёрнутый файл всё ещё огромен")

    def test_collapse_declares_the_withholding(self):
        """Ревьюер, не знающий, что видит не всё, одобряет невиданное."""
        diff = _diff_for("fixtures/golden.txt", [f"line {i}" for i in range(1000)])
        out = ag.condense_diff(diff)
        self.assertIn("показано не всё", out)
        # Легальный выход называется словом из enum схемы: needs_changes
        # в контракте не существует, и промпт, обучающий несуществующему
        # вердикту, дважды предлагал ревьюеру невозможный ход.
        self.assertIn("request_changes", out,
                      "должен быть назван легальный выход: потребовать файл")

    def test_collapse_does_not_claim_machine_origin(self):
        """Оркестратор знает ОБЪЁМ, а не происхождение файла.

        На пилоте (e7in) под порог попали 604 строки рукописного теста, а
        ревьюеру было сказано «судя по объёму, порождён машинно». Он начал
        вердикт с опровержения и перечитал файл сам. Заявление о причине,
        которой инструмент знать не может, — тот же класс, что ложные
        обвинения проверки целостности и стража путей (§5.7.2).
        """
        diff = _diff_for("tests/hand_written.rs",
                         [f"    assert_eq!(x, {i});" for i in range(1000)])
        out = ag.condense_diff(diff)
        self.assertNotIn("порождён машинно", out,
                         "происхождение файла оркестратору неизвестно")
        self.assertIn("длиннее", out, "причина — длина, и только она")

    def test_collapse_hands_origin_judgement_to_the_reviewer(self):
        """Раз инструмент не знает происхождения, он обязан сказать это
        вслух: иначе ревьюер молча примет умолчание за факт."""
        diff = _diff_for("x.rs", [f"line {i}" for i in range(1000)])
        out = ag.condense_diff(diff)
        self.assertIn("ничего не знает", out)

    def test_collapse_keeps_an_excerpt(self):
        diff = _diff_for("fixtures/golden.txt",
                         [f"line {i}" for i in range(1000)])
        out = ag.condense_diff(diff, excerpt=5)
        self.assertIn("+line 0", out)
        self.assertIn("+line 4", out)
        self.assertNotIn("+line 900", out)

    def test_counts_added_and_removed(self):
        body = "".join(f"+added {i}\n" for i in range(500))
        body += "".join(f"-removed {i}\n" for i in range(7))
        diff = (f"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n{body}")
        out = ag.condense_diff(diff)
        self.assertIn("+500", out)
        self.assertIn("−7", out)

    def test_plus_plus_plus_is_not_counted_as_addition(self):
        """`+++ b/path` — заголовок, а не добавленная строка."""
        diff = _diff_for("x.txt", [f"l{i}" for i in range(500)])
        out = ag.condense_diff(diff)
        self.assertIn("+500", out, "заголовок посчитали содержимым")

    def test_hash_distinguishes_content_beyond_the_excerpt(self):
        """Без хэша два разных эталона дают ОДНУ сводку.

        Главный тест файла, и он намеренно построен так, что различить
        входы может только хэш: одинаковая длина, одинаковое число
        добавленных строк, одинаковые первые строки. Различие спрятано на
        500-й строке — там, куда выдержка не достаёт. Свёртка, отдающая
        одинаковую сводку на разное содержимое, превращает ревью в
        фикцию: вердикт перестаёт быть привязан к тому, что одобряют.
        """
        base = [f"line {i}" for i in range(600)]
        changed = list(base)
        changed[500] = "line 500 ИЗМЕНЕНА"
        a = ag.condense_diff(_diff_for("g.txt", base), excerpt=5)
        b = ag.condense_diff(_diff_for("g.txt", changed), excerpt=5)
        self.assertEqual(len(a.splitlines()), len(b.splitlines()),
                         "тест обязан отличаться ТОЛЬКО скрытым содержимым")
        self.assertNotEqual(a, b, "разное содержимое дало одинаковую сводку")

    def test_boundary_at_limit(self):
        """Ровно `limit` строк — ещё целиком, на одну больше — уже сводка."""
        exact = _diff_for("x.txt", [f"l{i}" for i in range(94)])
        self.assertEqual(len(exact.splitlines()), 100)
        self.assertEqual(ag.condense_diff(exact, limit=100), exact.rstrip("\n"))
        over = _diff_for("x.txt", [f"l{i}" for i in range(95)])
        self.assertIn("свернул", ag.condense_diff(over, limit=100))

    def test_short_file_survives_beside_long_one(self):
        """Свёртка одного файла не должна съедать соседний.

        Ровно этот случай и есть рабочий: код теста плюс эталон рядом.
        """
        code = _diff_for("tests/golden_test.rs", ["fn main() {}", "// hi"])
        data = _diff_for("fixtures/nets.txt", [f"net {i}" for i in range(900)])
        out = ag.condense_diff(code + data)
        self.assertIn("+fn main() {}", out, "код ревьюера потерян")
        self.assertIn("+// hi", out)
        self.assertIn("diff --git a/fixtures/nets.txt", out)
        self.assertNotIn("+net 800", out, "данные не свернулись")


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@t"]):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        (self.root / "mod.py").write_text("def f():\n    return 1\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.root, check=True)
        self.state = st.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})

    def tearDown(self):
        self.tmp.cleanup()

    def _stashes(self):
        out = subprocess.run(["git", "stash", "list"], cwd=self.root,
                             capture_output=True, text=True,
                             check=True).stdout
        return [line for line in out.splitlines() if line.strip()]


class TestCleanupStash(RepoCase):
    """Терминальный исход обязан оставить дерево чистым, а работу — findable."""

    def _loop(self):
        return lp.Loop(self.state, {}, agents=None)

    def test_clean_tree_yields_no_label(self):
        self.assertIsNone(self._loop().cleanup({"id": "t1"}, "reason"))

    def test_stash_survives_intent_to_add(self):
        """Регрессия пилота: `work_diff` делает стеш невозможным.

        `git add -A -N` нужен, чтобы созданные файлы попали в `git diff`.
        Но `git stash push` поверх intent-to-add падает с «Entry ... not
        uptodate. Cannot merge», и работа исполнителя оставалась в дереве
        при статусе «стеш такой-то».
        """
        (self.root / "new_file.txt").write_text("создано исполнителем\n")
        self.state.work_diff()                      # оставляет intent-to-add
        label = self._loop().cleanup({"id": "g1nt"}, "invalid-verdict")
        self.assertEqual(label, "swarm:g1nt-invalid-verdict")
        self.assertEqual(len(self._stashes()), 1, "стеш не создан")
        dirty = subprocess.run(["git", "status", "--porcelain", "-uall"],
                               cwd=self.root, capture_output=True,
                               text=True, check=True).stdout.strip()
        self.assertEqual(dirty, "", "дерево осталось грязным")

    def test_stashed_work_is_recoverable(self):
        """Стеш бесполезен, если из него нельзя достать работу."""
        (self.root / "new_file.txt").write_text("создано исполнителем\n")
        self.state.work_diff()
        self._loop().cleanup({"id": "g1nt"}, "invalid-verdict")
        # check=True: если стеша нет, тест обязан упасть здесь и назвать
        # причину, а не молча проверять несуществующий файл ниже.
        subprocess.run(["git", "stash", "pop"], cwd=self.root,
                       capture_output=True, text=True, check=True)
        self.assertEqual((self.root / "new_file.txt").read_text(),
                         "создано исполнителем\n")

    def test_failed_stash_reports_no_label(self):
        """Метка несуществующего стеша отправляет оператора искать пустоту."""
        loop = self._loop()
        (self.root / "new_file.txt").write_text("x\n")
        real_sh = loop.sh

        def broken(cmd, timeout=900):
            if cmd[:2] == ["git", "stash"]:
                return type("R", (), {"returncode": 1, "stdout": "",
                                      "stderr": "Cannot merge."})()
            return real_sh(cmd, timeout)

        loop.sh = broken
        self.assertIsNone(loop.cleanup({"id": "g1nt"}, "invalid-verdict"),
                          "стеш не создан, а метка выдана")

    def test_failed_stash_is_journalled(self):
        loop = self._loop()
        (self.root / "new_file.txt").write_text("x\n")
        real_sh = loop.sh

        def broken(cmd, timeout=900):
            if cmd[:2] == ["git", "stash"]:
                return type("R", (), {"returncode": 1, "stdout": "",
                                      "stderr": "Cannot merge."})()
            return real_sh(cmd, timeout)

        loop.sh = broken
        loop.cleanup({"id": "g1nt"}, "invalid-verdict")
        kinds = [json.loads(line)["kind"]
                 for line in self.state.journal_path.read_text().splitlines()]
        self.assertIn("stash_failed", kinds)


VALID = {"verdict": "approve", "findings": [],
         "analysis": "разобрал дифф целиком, замечаний по существу не нашлось",
         "summary": "работа соответствует спецификации"}


class TestBudgetExhausted(RepoCase):
    """Обрыв по бюджету детерминирован — ретраить его нельзя."""

    TASK = {"id": "g1nt", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature"}

    def _agents(self, replies, config=None):
        agents = ag.Agents(self.state, config or {"review_budget_usd": 3.0})
        self.calls = []

        def reply(argv):
            self.calls.append(argv)
            return replies[min(len(self.calls), len(replies)) - 1]

        patch_claude_popen(self, reply)
        return agents

    def test_budget_exhausted_is_not_retried(self):
        cut = {"is_error": True, "terminal_reason": "budget_exhausted",
               "total_cost_usd": 3.37}
        agents = self._agents([cut, cut])
        self.assertIsNone(agents.review(dict(self.TASK), "OK", 1))
        self.assertEqual(len(self.calls), 1,
                         "повтор обречён и стоит ещё столько же")

    def test_budget_exhausted_is_named(self):
        cut = {"is_error": True, "terminal_reason": "budget_exhausted",
               "total_cost_usd": 3.37}
        agents = self._agents([cut])
        agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(agents.last_review_failure, "budget_exhausted")

    def test_budget_exhausted_is_journalled(self):
        cut = {"is_error": True, "terminal_reason": "budget_exhausted",
               "total_cost_usd": 3.37}
        agents = self._agents([cut])
        agents.review(dict(self.TASK), "OK", 1)
        kinds = [json.loads(line)["kind"]
                 for line in self.state.journal_path.read_text().splitlines()]
        self.assertIn("review_budget_exhausted", kinds)

    def test_ordinary_garbage_is_still_retried(self):
        """Починка обрыва по бюджету не должна отменить обычный retry."""
        agents = self._agents([{"structured_output": {"verdict": "мусор"}},
                               {"structured_output": {"verdict": "мусор"}}])
        self.assertIsNone(agents.review(dict(self.TASK), "OK", 1))
        self.assertEqual(len(self.calls), 2, "повтор при мусоре потерян")

    def test_retry_that_succeeds_clears_the_failure(self):
        agents = self._agents([{"structured_output": {"verdict": "мусор"}},
                               {"structured_output": VALID,
                                "total_cost_usd": 0.5}])
        self.assertIsNotNone(agents.review(dict(self.TASK), "OK", 1))
        self.assertIsNone(agents.last_review_failure,
                          "прошлая неудача осталась висеть на удачном ревью")

    def _review_rows(self):
        text = self.state.metrics_path.read_text(encoding="utf-8")
        rows = [json.loads(x) for x in text.splitlines() if x.strip()]
        return [r for r in rows if r.get("phase") == "review"]

    def test_metric_row_measures_the_raw_diff_not_the_condensed_one(self):
        """Размер берут ДО свёртки.

        Свёртка заменяет длинный файл сводкой; если мерить по ней, занижены
        окажутся ровно крупные диффы — те, ради которых размер и считают.
        Проверяется через строку метрик, а не через саму `diff_size`: дыру
        даёт не функция, а то, какой дифф ей передали.
        """
        (self.root / "generated.txt").write_text(
            "".join(f"строка {i}\n" for i in range(2000)))
        agents = self._agents([{"structured_output": VALID,
                                "total_cost_usd": 0.5}])
        agents.review(dict(self.TASK), "OK", 1)
        rows = self._review_rows()
        self.assertTrue(rows, "строки ревью в метриках нет")
        self.assertGreaterEqual(
            rows[-1]["diff_lines"], 2000,
            "размер посчитан по свёрнутому диффу — крупные занижены")
        self.assertGreaterEqual(rows[-1]["diff_files"], 1)

    def test_batch_diff_replaces_the_work_tree(self):
        """Пакетное ревью (§5.8) судит закоммиченную работу: дифф приходит
        параметром, рабочее дерево чистое и к пакету отношения не имеет.
        Ревьюеру пакета нужен `git show` — разобрать вклад задачи по её
        коммиту; обычному ревью набор инструментов не расширяется."""
        batch = ("diff --git a/pkg.py b/pkg.py\n--- a/pkg.py\n+++ b/pkg.py\n"
                 "@@ -0,0 +1,3 @@\n+a\n+b\n+c\n")
        agents = self._agents([{"structured_output": VALID,
                                "total_cost_usd": 0.5}])
        agents.review(dict(self.TASK), "OK", 1, diff=batch)
        self.assertEqual(len(self.calls), 1, [c[-12:] for c in self.calls])
        rows = self._review_rows()
        self.assertEqual((rows[-1]["diff_files"], rows[-1]["diff_lines"]),
                         (1, 3), "ревью мерило рабочее дерево, а не пакет")
        tools = self.calls[-1][self.calls[-1].index("--allowedTools") + 1]
        self.assertIn("git show", tools)
        (self.root / "mod.py").write_text("x = 2\n")
        agents.review(dict(self.TASK), "OK", 2)
        self.assertEqual(len(self.calls), 2)
        tools = self.calls[-1][self.calls[-1].index("--allowedTools") + 1]
        self.assertNotIn("git show", tools)

    def test_metric_row_carries_severity_split(self):
        """Три minor и три blocker в строке метрик выглядели одинаково."""
        verdict = {"verdict": "request_changes",
                   "analysis": "разобрал дифф целиком и нашёл два дефекта",
                   "summary": "нужны правки",
                   "findings": [
                       {"file": "mod.py", "severity": "blocker",
                        "category": "correctness", "confidence": 0.9,
                        "issue": "падает на пустом входе"},
                       {"file": "mod.py", "severity": "minor",
                        "category": "style", "confidence": 0.5,
                        "issue": "имя переменной"}]}
        agents = self._agents([{"structured_output": verdict,
                                "total_cost_usd": 0.5}])
        agents.review(dict(self.TASK), "OK", 1)
        row = self._review_rows()[-1]
        self.assertEqual((row["blockers"], row["majors"], row["minors"]),
                         (1, 0, 1))
        self.assertEqual(row["findings"], 2)

    def test_review_prompt_gets_condensed_diff(self):
        """Ревьюер не должен получать 336 КБ сгенерированных данных."""
        (self.root / "generated.txt").write_text(
            "".join(f"строка {i}\n" for i in range(2000)))
        agents = self._agents([{"structured_output": VALID,
                                "total_cost_usd": 0.5}])
        agents.review(dict(self.TASK), "OK", 1)
        prompt = _fed_prompt(self.claude_procs[0])
        self.assertIn("свернул", prompt)
        self.assertNotIn("строка 1900", prompt,
                         "сгенерированный файл ушёл ревьюеру целиком")


class TestReviewRunFailures(RepoCase):
    """Прогон ревьюера не дожил до конверта: диагноз — причина, не ярлык.

    Раньше любой сбой без вердикта схлопывался в «invalid»: «убит по
    тишине» и «ответ не прошёл схему» — разные болезни с разным лечением,
    а оператору отдавался один ярлык на обе.
    """

    TASK = {"id": "g1nt", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature"}

    def test_stream_without_result_names_no_report(self):
        agents = ag.Agents(self.state, {})
        calls = []

        def reply(argv):
            calls.append(argv)
            return                       # поток без result-события

        patch_claude_popen(self, reply)
        self.assertIsNone(agents.review(dict(self.TASK), "OK", 1))
        self.assertEqual(len(calls), 2,
                         "сбой прогона ретраится один раз, как invalid")
        self.assertEqual(agents.last_review_failure, "no_report")

    def test_every_driver_reason_has_a_diagnosis(self):
        """Диагноз обязан называть только то, что знает (§5.7)."""
        for reason in ("silence", "wall_clock", "crash", "no_report"):
            self.assertIn(reason, lp.REVIEW_DIAGNOSIS,
                          f"причина {reason} осталась бы ярлыком invalid")

    def test_raw_stream_is_saved_beside_the_envelope(self):
        """Сырой поток — то, куда диагноз посылает оператора смотреть."""
        agents = ag.Agents(self.state, {})
        patch_claude_popen(self, lambda argv: {"structured_output": VALID,
                                               "total_cost_usd": 0.1})
        agents.review(dict(self.TASK), "OK", 1)
        log_dir = self.state.dir / "log"
        self.assertEqual(
            len(list(log_dir.glob("*review-stream.jsonl"))), 1,
            "поток ревьюера не сохранён")
        self.assertEqual(len(list(log_dir.glob("*review.json"))), 1,
                         "конверт под прежним именем не сохранён")


class StreamProc:
    """Двойник ревьюера, отдающий ПОЛНЫЙ поток, а не только конверт.

    Спасение вердикта живёт именно в потоке: конверт в этом отказе пуст,
    а вызов инструмента со всем суждением в нём остался.
    """

    def __init__(self, lines):
        self.stdout = io.StringIO("".join(
            json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
        self.stderr = io.StringIO("")
        self.stdin = _RecordingStdin()
        self.returncode = 0

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def _tool_call(payload):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "StructuredOutput", "input": payload}]}}


# Настоящая форма отказа, снятая на E13: весь вердикт в одном поле,
# остальные поля размечены тегами внутри него.
CRAMMED = {"analysis": (
    "Разобрал дифф целиком: реализация соответствует спецификации, "
    "замечаний по существу не нашлось.</analysis>\n"
    "<verdict>approve</verdict>\n"
    "<summary>Работа соответствует спецификации, замечаний нет.</summary>\n"
    "<findings>[]</findings>\n")}
PLACEHOLDER = {"analysis": "Test", "verdict": "approve", "summary": "Test",
               "findings": []}


class TestVerdictSalvagedFromStream(RepoCase):
    """E13: 3 вызова ревьюера из 17 отдали пустой конверт при готовом
    суждении в потоке. Выбросить его — заплатить дважды и заблокировать
    задачу за чужую ошибку формы."""

    TASK = {"id": "g1nt", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature"}

    def _patch(self, streams):
        self.procs = []
        orig = subprocess.Popen

        def fake(argv, **kw):
            if not (argv and argv[0] == "claude"):
                return orig(argv, **kw)
            # Индекс потока — по НОМЕРУ вызова (первый — streams[0]):
            # считаем до добавления двойника в procs.
            proc = StreamProc(streams[min(len(self.procs) + 1, len(streams)) - 1])
            self.procs.append(proc)
            return proc

        subprocess.Popen = fake
        self.addCleanup(lambda: setattr(subprocess, "Popen", orig))
        return ag.Agents(self.state, {})

    @property
    def prompts(self):
        """Промпты вызовов, прочитанные из канала доставки (NXT-006):
        в argv их больше нет — ревьюер отдаёт промпт через stdin."""
        return [_fed_prompt(p) for p in self.procs]

    def test_crammed_verdict_is_recovered(self):
        agents = self._patch([[_tool_call(CRAMMED),
                               {"type": "result", "structured_output": None,
                                "total_cost_usd": 0.12,
                                "terminal_reason":
                                    "structured_output_retry_exhausted"}]])
        verdict = agents.review(dict(self.TASK), "OK", 1)
        self.assertIsNotNone(verdict, "готовое суждение выброшено")
        self.assertEqual(verdict["verdict"], "approve")
        self.assertEqual(len(self.prompts), 1,
                         "спасённый вердикт не нуждается в повторе")

    def test_salvage_is_visible_in_the_journal(self):
        """Вердикт, добытый в обход штатного канала, обязан быть отличим
        от пришедшего конвертом — иначе поверхности покажут обычное ревью
        там, где сработало спасение."""
        agents = self._patch([[_tool_call(CRAMMED),
                               {"type": "result", "structured_output": None}]])
        agents.review(dict(self.TASK), "OK", 1)
        kinds = [json.loads(line)["kind"]
                 for line in self.state.journal_path.read_text().splitlines()]
        self.assertIn("verdict_salvaged", kinds)
        self.assertIn('"salvaged": true',
                      self.state.metrics_path.read_text())

    def test_salvaged_verdict_gets_no_leniency(self):
        """Мутационный аудит нашёл эту дыру: спасение держится на том, что
        добытое из потока проходит ТУ ЖЕ проверку. Заглушка, вытащенная из
        потока, — по-прежнему заглушка, и подтверждать ею работу нельзя."""
        agents = self._patch([
            [_tool_call(PLACEHOLDER),
             {"type": "result", "structured_output": None}],
            [{"type": "result", "structured_output": VALID}],
        ])
        verdict = agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(len(self.prompts), 2,
                         "негодное спасённое обязано уйти в повтор")
        self.assertEqual(verdict["analysis"], VALID["analysis"])

    def test_salvaged_but_broken_findings_are_refused(self):
        """Список находок, который не разобрался, — не пустой список:
        подставить [] значило бы превратить request_changes в approve."""
        broken = {"analysis": (
            "Разбор диффа целиком, замечания по существу перечислены "
            "ниже в поле findings.</analysis>\n"
            "<verdict>request_changes</verdict>\n"
            "<summary>Нужны правки по трём местам разбора.</summary>\n"
            "<findings>[{сломано</findings>\n")}
        agents = self._patch([
            [_tool_call(broken), {"type": "result", "structured_output": None}],
            [{"type": "result", "structured_output": VALID}],
        ])
        verdict = agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(verdict["verdict"], "approve",
                         "нечитаемые находки не имеют права стать вердиктом")

    def test_salvaged_null_findings_go_to_retry_not_crash(self):
        """Поток схему не проходил: `findings: null` ронял ревью TypeError
        (валидатор, затем строка метрики) вместо отказа с повтором."""
        odd = dict(VALID, verdict="request_changes", findings=None)
        agents = self._patch([
            [_tool_call(odd), {"type": "result", "structured_output": None}],
            [{"type": "result", "structured_output": VALID}],
        ])
        verdict = agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(verdict["verdict"], "approve")

    def test_nothing_to_salvage_stays_a_failure(self):
        agents = self._patch([[{"type": "result", "structured_output": None}]])
        self.assertIsNone(agents.review(dict(self.TASK), "OK", 1))

    def test_placeholder_is_not_rescued_by_salvage(self):
        """`analysis: "Test"` — не форма, а отсутствие разбора: спасение
        не имеет права выдать заглушку за суждение."""
        agents = self._patch([
            [_tool_call(PLACEHOLDER),
             {"type": "result", "structured_output": PLACEHOLDER}],
            [{"type": "result", "structured_output": VALID}],
        ])
        verdict = agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(verdict["analysis"], VALID["analysis"],
                         "заглушка обязана уйти в повтор, а не в вердикт")

    def test_retry_is_told_why_the_first_answer_was_refused(self):
        """Прежде повтор уходил с байт-в-байт прежним промптом, и модель
        второй раз угадывала, чего от неё хотят."""
        agents = self._patch([
            [{"type": "result", "structured_output": PLACEHOLDER}],
            [{"type": "result", "structured_output": VALID}],
        ])
        agents.review(dict(self.TASK), "OK", 1)
        self.assertEqual(len(self.prompts), 2)
        self.assertNotIn("Повтор", self.prompts[0],
                         "первый вызов обязан остаться прежним побайтово")
        self.assertIn("Повтор", self.prompts[1])
        self.assertIn("analysis короче", self.prompts[1],
                      "повтор обязан назвать ту же причину, что и отказ")

    def test_evidence_of_the_first_run_is_not_overwritten(self):
        """На E13 повтор задачи стёр поток единственного отказа, который
        и надо было разбирать: `swarm retry` начинает нумерацию раундов
        заново и берёт то же имя файла."""
        agents = self._patch([[{"type": "result",
                                "structured_output": VALID}]])
        agents.review(dict(self.TASK), "OK", 1)
        agents.review(dict(self.TASK), "OK", 1)
        streams = sorted(p.name for p in
                         (self.state.dir / "log").glob("*review-stream*.jsonl"))
        self.assertEqual(len(streams), 2, f"улика затёрта: {streams}")


class TestRetryNoteStaysOutOfTheCachedPrefix(unittest.TestCase):
    """Причина отказа — свойство ОДНОГО вызова. В стабильном префиксе она
    обнуляла бы кэш промпта на всю задачу (§8: кэш совпадает по префиксу).
    """

    TASK = {"id": "t1", "title": "t", "spec": "s", "acceptance": ["ок"]}

    def test_empty_note_changes_nothing(self):
        base = pb.review_prompt_parts(self.TASK, "OK", "diff")
        same = pb.review_prompt_parts(self.TASK, "OK", "diff", retry_note="")
        self.assertEqual(base, same)

    def test_note_lands_only_in_the_tail(self):
        rules, task_mid, tail = pb.review_prompt_parts(
            self.TASK, "OK", "diff", retry_note="analysis короче 40 символов")
        base_rules, base_task, _ = pb.review_prompt_parts(
            self.TASK, "OK", "diff")
        self.assertEqual(rules, base_rules)
        self.assertEqual(task_mid, base_task)
        self.assertIn("analysis короче 40 символов", tail)


class TestReviewFailureEscalates(RepoCase):
    """Молчаливый blocked оставляет оператора без единого слова."""

    TASK = {"id": "g1nt", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature", "status": "pending",
            "deps": []}

    class DeadReviewer:
        """Исполнитель отработал, ревьюер вердикта не дал."""

        last_review_failure = "budget_exhausted"

        def implement(self, task, feedback, iteration):
            return {"status": "done", "summary": "работа сделана"}

        def review(self, *a, **kw):
            return None

        def repo_map(self, task):
            return None

    def _run(self):
        self.state.save_tasks({"goal": "цель", "tasks": [dict(self.TASK)]})
        loop = lp.Loop(self.state, {"gate_command": ["true"]},
                       self.DeadReviewer())
        return loop.run_task(dict(self.TASK))

    def test_task_is_blocked(self):
        self.assertEqual(self._run(), "blocked")

    def test_operator_is_asked(self):
        self._run()
        self.assertTrue(self.state.questions(),
                        "инбокс пуст: оператор не узнает, что случилось")

    def test_question_names_the_cause(self):
        self._run()
        text = json.dumps(self.state.questions(), ensure_ascii=False)
        self.assertIn("бюджет", text,
                      "вопрос обязан назвать причину, а не факт блокировки")

    def test_failure_is_journalled(self):
        self._run()
        kinds = [json.loads(line)["kind"]
                 for line in self.state.journal_path.read_text().splitlines()]
        self.assertIn("review_failed", kinds)

    def test_status_carries_question_id(self):
        """Без ссылки на вопрос задачу и вопрос не связать."""
        self._run()
        task = next(t for t in self.state.load_tasks()["tasks"]
                    if t["id"] == "g1nt")
        self.assertEqual(task["status"], "blocked")
        self.assertTrue(task.get("question_id"))


class TestConfirmationIsNotARegression(RepoCase):
    """Подтверждающий раунд ревьюет ТОТ ЖЕ дифф — регресса там быть не может.

    На PILOT-1 (задача g2pf) первый проход дал 1 находку, подтверждающий —
    2, и петля объявила «регресс 2 против 1 — откат», хотя исполнитель в
    подтверждающем раунде не вызывался и кода никто не трогал. Это разброс
    ревьюера, а не деградация. Цена ложной тревоги — ненужный цикл
    revert + git apply поверх неизменного дерева; при сбое `git apply`
    работа была бы потеряна на ровном месте.
    """

    TASK = {"id": "c1", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature", "status": "pending",
            "deps": []}

    def _verdict(self, n):
        return {"verdict": "approve",
                "findings": [{"severity": "minor", "category": "style",
                              "confidence": 0.5, "issue": f"замечание {i}"}
                             for i in range(n)],
                "analysis": "разобрал дифф целиком и сверился со спецификацией",
                "summary": "работа соответствует требованиям задачи"}

    class Reviewer:
        """Один и тот же дифф получает 1 находку, потом 2."""

        last_review_failure = None

        def __init__(self, outer):
            self.outer, self.rounds = outer, 0

        def implement(self, task, feedback, iteration):
            (outer_root := self.outer.root / "mod.py").write_text(
                "def f():\n    return 2\n")
            _ = outer_root
            return {"status": "done", "summary": "готово"}

        def review(self, *a, **kw):
            self.rounds += 1
            return self.outer._verdict(1 if self.rounds == 1 else 2)

        def repo_map(self, task):
            return None

        def commit_message(self, task, diff):
            return "c1: правка"

    def _run(self):
        self.state.save_tasks({"goal": "цель", "tasks": [dict(self.TASK)]})
        self.reverts = []
        # confirmations=2: первый approve требует подтверждения, и только
        # тогда случается второй раунд по ТОМУ ЖЕ диффу — без этого ветка
        # регресса недостижима, и тест проходил бы вхолостую.
        loop = lp.Loop(self.state, {"gate_command": ["true"],
                                    "confirmations": 2}, self.Reviewer(self))
        real_revert = loop.revert
        loop.revert = lambda task: (self.reverts.append(task["id"]),
                                    real_revert(task))[1]
        return loop.run_task(dict(self.TASK))

    def test_no_revert_on_confirmation_round(self):
        self._run()
        self.assertEqual(self.reverts, [],
                         "откат на неизменном диффе: разброс ревьюера "
                         "принят за регресс кода")

    def test_task_still_completes(self):
        self.assertEqual(self._run(), "done")


class TestRestoreFailureIsFatal(RepoCase):
    """Молчаливый провал восстановления — худший исход из возможных."""

    def _loop(self):
        return lp.Loop(self.state, {}, agents=None)

    def test_empty_patch_is_success(self):
        self.assertTrue(self._loop()._apply_patch("   "))

    def test_bad_patch_reports_failure(self):
        self.assertFalse(self._loop()._apply_patch(
            "diff --git a/нет b/нет\n--- a/нет\n+++ b/нет\n@@ -1 +1 @@\n-нет\n+да\n"))

    def test_bad_patch_is_journalled(self):
        self._loop()._apply_patch(
            "diff --git a/нет b/нет\n--- a/нет\n+++ b/нет\n@@ -1 +1 @@\n-нет\n+да\n")
        kinds = [json.loads(line)["kind"]
                 for line in self.state.journal_path.read_text().splitlines()]
        self.assertIn("restore_failed", kinds)

    def test_good_patch_applies(self):
        (self.root / "mod.py").write_text("def f():\n    return 1\n")
        patch = ("diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n"
                 "@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 42\n")
        self.assertTrue(self._loop()._apply_patch(patch))
        self.assertIn("42", (self.root / "mod.py").read_text())


class TestRollbackToBestRound(RepoCase):
    """RSF-001: лучший раунд с СОЗДАННЫМ файлом переживает откат."""

    TASK = {"id": "r1", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py", "new.txt"], "type": "feature",
            "status": "pending", "deps": []}

    class Agents:
        """Раунд 2 хуже раунда 1; дальше всё одобрено."""

        last_review_failure = None

        def __init__(self, root):
            self.root, self.implemented, self.reviews = root, 0, 0
            self.seen = []

        def implement(self, task, feedback, iteration):
            self.implemented += 1
            new = self.root / "new.txt"
            if self.implemented == 3 and new.exists():
                self.seen.append(new.read_text())
            new.write_text(f"раунд {self.implemented}\n")
            return {"status": "done", "summary": "готово"}

        def review(self, *a, **kw):
            self.reviews += 1
            count = {1: 1, 2: 2}.get(self.reviews, 0)
            return {"verdict": "request_changes" if count else "approve",
                    "findings": [{"severity": "major",
                                  "category": "tests" if i else "style",
                                  "confidence": 0.9, "issue": f"дефект {i}"}
                                 for i in range(count)],
                    "analysis": "разобрал дифф целиком и сверился со спецификацией",
                    "summary": "разбор результата раунда по существу"}

        def repo_map(self, task):
            return None

        def commit_message(self, task, diff):
            return "r1: правка"

    def _loop(self):
        self.state.save_tasks({"goal": "цель", "tasks": [dict(self.TASK)]})
        self.agents = self.Agents(self.root)
        return lp.Loop(self.state, {"gate_command": ["true"],
                                    "confirmations": 1}, self.agents)

    def test_created_file_is_restored(self):
        self.assertEqual(self._loop().run_task(dict(self.TASK)), "done")
        self.assertEqual(self.agents.seen, ["раунд 1\n"])

    def test_failed_restore_keeps_patch_and_clean_tree(self):
        loop = self._loop()
        real = loop._apply_patch
        loop._apply_patch = lambda patch: real("diff --git broken\n")
        self.assertEqual(loop.run_task(dict(self.TASK)), "blocked")

        status = subprocess.run(
            ["git", "status", "--porcelain", "-uall", "--", ".",
             ":(exclude).swarm"],
            cwd=self.root, capture_output=True, text=True, check=True).stdout
        self.assertEqual(status, "")
        (patch,) = (self.state.dir / "log").glob("r1-i1-best-*.patch")
        task = self.state.load_tasks()["tasks"][0]
        self.assertIn(str(patch), task["diagnosis"])
        self.assertNotIn("потеряна", task["diagnosis"])
        (question,) = [q for q in self.state.questions()
                       if q["qkind"] == "restore_failed"]
        self.assertIn(str(patch), question["question"])
        subprocess.run(["git", "apply", str(patch)], cwd=self.root, check=True)
        self.assertEqual((self.root / "new.txt").read_text(), "раунд 1\n")


pl = _load("planner")


class TestPlannerTerminalFailure(RepoCase):
    """Планировщик — роль §3.1, ни разу не отработавшая на реальном проекте.

    PILOT-1: обе попытки обрублены по зашитым $1.50 ($1.63 и $1.67,
    ops=0), а оператору сказано «невалидный JSON». Диагноз ведёт искать
    поломку в схеме вместо лимита — и это ровно тот же дефект, что был
    вылечен у ревьюера, оставшийся здесь нетронутым.
    """

    GOOD = {"analysis": "разбор состояния репозитория и декомпозиция цели",
            "summary": "одна задача",
            "ops": [{"op": "add", "id": "bbbb", "reason": "нужен модуль",
                     "task": {"id": "bbbb", "title": "задача", "type": "feature",
                              "status": "pending", "paths": ["mod.py"],
                              "acceptance": ["тесты проходят"], "deps": []}}]}

    def _stub(self, *outcomes):
        """Подменяется только call_planner: политика повтора остаётся живой."""
        self.calls = []

        def fake(prompt, tag, attempt=1, root=None, budget=None,
                 model=None, effort=None, timeout=None):
            self.calls.append({"attempt": attempt, "root": root, "budget": budget})
            return outcomes[min(len(self.calls), len(outcomes)) - 1]

        orig = pl.call_planner
        pl.call_planner = fake
        self.addCleanup(lambda: setattr(pl, "call_planner", orig))

    def test_budget_exhausted_is_not_retried(self):
        self._stub((None, "budget_exhausted"))
        pl.plan_with_retry("prompt", "plan", [], ui=lambda *a: None)
        self.assertEqual(len(self.calls), 1,
                         "повтор обречён: тот же промпт кончится там же")

    def test_budget_diagnosis_names_the_setting(self):
        self._stub((None, "budget_exhausted"))
        _, errs, reason = pl.plan_with_retry("p", "plan", [], ui=lambda *a: None)
        self.assertEqual(reason, "budget_exhausted")
        self.assertIn("plan_budget_usd", errs[0])
        self.assertNotIn("невалидный JSON", errs[0],
                         "ложный диагноз отправляет чинить схему вместо лимита")

    def test_ordinary_invalid_diff_is_still_retried(self):
        self._stub(({"ops": []}, None), (self.GOOD, None))
        diff, errs, _ = pl.plan_with_retry("p", "plan", [], ui=lambda *a: None)
        self.assertEqual(len(self.calls), 2, "повтор при плохом плане потерян")
        self.assertEqual(errs, [])
        self.assertIsNotNone(diff)

    def test_second_terminal_failure_stops_too(self):
        self._stub(({"ops": []}, None), (None, "budget_exhausted"))
        _, errs, reason = pl.plan_with_retry("p", "plan", [], ui=lambda *a: None)
        self.assertEqual(reason, "budget_exhausted")
        self.assertIn("plan_budget_usd", errs[0])

    def test_budget_reaches_the_call(self):
        self._stub((self.GOOD, None))
        pl.plan_with_retry("p", "plan", [], root=self.root, budget=7.5,
                           ui=lambda *a: None)
        self.assertEqual(self.calls[0]["budget"], 7.5)
        self.assertEqual(self.calls[0]["root"], self.root)


class TestPlannerQuotaAndTimeout(RepoCase):
    """Квота и зависание — состояния вызова, которых у планировщика не было.

    Отказ по квоте шёл обычным «no_output»: повтор сжигал второй заведомо
    обречённый вызов, а диагноз посылал читать сырой ответ вместо «подожди
    и повтори». Таймаута не было вовсе: зависший claude держал бы
    `swarm go` вечно и молча — у ревьюера потолок времени был всегда.
    """

    def _claude_run(self, behave):
        orig_run = subprocess.run

        def fake_run(argv, **kw):
            if not (argv and argv[0] == "claude"):
                return orig_run(argv, **kw)
            return behave(argv, kw)

        subprocess.run = fake_run
        self.addCleanup(lambda: setattr(subprocess, "run", orig_run))

    @staticmethod
    def _refusal(text):
        return type("R", (), {"stdout": json.dumps(
            {"is_error": True, "result": text}),
            "stderr": "", "returncode": 1})()

    def test_quota_refusal_raises_not_retries(self):
        calls = []

        def behave(argv, kw):
            calls.append(argv)
            return self._refusal("You've hit your session limit")

        self._claude_run(behave)
        with self.assertRaises(pl.loop.QuotaExceededError):
            pl.plan_with_retry("p", "plan", [], root=self.root,
                               ui=lambda *a: None)
        self.assertEqual(len(calls), 1,
                         "квотный отказ повторён — второй вызов обречён")

    def test_quota_is_metered_before_the_raise(self):
        """Вызов случился и стоил времени: без строки в метриках прогон
        невоспроизводим."""
        self._claude_run(lambda argv, kw: self._refusal("rate limit"))
        with self.assertRaises(pl.loop.QuotaExceededError):
            pl.call_planner("p", "plan", root=self.root)
        rows = (self.root / ".swarm" / "plan-metrics.jsonl").read_text()
        self.assertIn('"quota"', rows)

    def test_timeout_is_a_reason_not_a_crash(self):
        def behave(argv, kw):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout") or 0)

        self._claude_run(behave)
        diff, reason = pl.call_planner("p", "plan", root=self.root)
        self.assertIsNone(diff)
        self.assertEqual(reason, "timeout")
        self.assertIn("timeout", pl.PLAN_DIAGNOSIS,
                      "причина без диагноза — ярлык, а не помощь")

    def test_timeout_reaches_subprocess(self):
        """Ручка, не доехавшая до вызова, — это ручка, которой нет."""
        seen = {}

        def behave(argv, kw):
            seen["timeout"] = kw.get("timeout")
            return type("R", (), {"stdout": "{}", "stderr": "",
                                  "returncode": 0})()

        self._claude_run(behave)
        pl.call_planner("p", "plan", root=self.root, timeout=123)
        self.assertEqual(seen["timeout"], 123)
        pl.call_planner("p", "plan", root=self.root)
        self.assertEqual(seen["timeout"], pl.DEFAULT_PLAN_TIMEOUT)

    def test_hang_is_retried_once_then_diagnosed(self):
        calls = []

        def behave(argv, kw):
            calls.append(argv)
            raise subprocess.TimeoutExpired(argv, 1)

        self._claude_run(behave)
        diff, errs, reason = pl.plan_with_retry(
            "p", "plan", [], root=self.root, ui=lambda *a: None)
        self.assertIsNone(diff)
        self.assertEqual(len(calls), 2,
                         "зависание не детерминировано — один повтор положен")
        self.assertEqual(reason, "timeout")
        self.assertIn("plan_timeout", errs[0],
                      "диагноз обязан назвать ручку, которой лечат")


class TestPlannerArtifacts(RepoCase):
    """Следы прогона по чужому репозиторию не должны оседать в самом рое."""

    def test_artifacts_go_to_project_swarm_dir(self):
        self.assertEqual(pl.artifacts_dir(self.root), self.root / ".swarm")

    def test_without_root_falls_back_to_module_dir(self):
        self.assertEqual(pl.artifacts_dir(None), pl.PLAN)

    def test_metric_writes_into_project(self):
        pl.metric(root=self.root, mode="plan", attempt=1)
        self.assertTrue((self.root / ".swarm" / "plan-metrics.jsonl").exists())
        self.assertFalse((pl.PLAN / "plan-metrics.jsonl").exists()
                         and pl.PLAN.name == self.root.name)

    def test_call_planner_runs_in_the_target_repo(self):
        """Без cwd планировщик читал бы репозиторий по каталогу процесса."""
        seen = {}
        orig_run = subprocess.run

        def fake_run(argv, **kw):
            if not (argv and argv[0] == "claude"):
                return orig_run(argv, **kw)
            seen.update(cwd=kw.get("cwd"), argv=argv)
            return type("R", (), {"stdout": json.dumps(
                {"structured_output": {"ops": []}, "total_cost_usd": 0.1}),
                "stderr": "", "returncode": 0})()

        subprocess.run = fake_run
        self.addCleanup(lambda: setattr(subprocess, "run", orig_run))
        pl.call_planner("prompt", "plan", root=self.root, budget=5.0)
        self.assertEqual(seen["cwd"], str(self.root))
        self.assertIn("5.0", seen["argv"], "бюджет не доехал до вызова")

    def test_planner_spend_counts_towards_the_run_budget(self):
        """Целая роль вне счёта — бюджет прогона перестаёт быть потолком."""
        self.state.metric(task="t1", phase="review", cost_usd=2.0)
        pl.metric(root=self.root, mode="plan", attempt=1, cost_usd=1.63)
        pl.metric(root=self.root, mode="plan", attempt=2, cost_usd=1.67)
        self.assertEqual(self.state.total_spend(), 5.30)

    def test_terminal_reason_is_extracted(self):
        orig_run = subprocess.run

        def fake_run(argv, **kw):
            if not (argv and argv[0] == "claude"):
                return orig_run(argv, **kw)
            return type("R", (), {"stdout": json.dumps(
                {"is_error": True, "terminal_reason": "budget_exhausted"}),
                "stderr": "", "returncode": 0})()

        subprocess.run = fake_run
        self.addCleanup(lambda: setattr(subprocess, "run", orig_run))
        diff, reason = pl.call_planner("p", "plan", root=self.root)
        self.assertIsNone(diff)
        self.assertEqual(reason, "budget_exhausted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
