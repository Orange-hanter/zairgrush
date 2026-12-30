#!/usr/bin/env python3
"""Контракт задачи и тесты из модели (FAC-023).

Dafny подменена скриптом, который понимает одну модель: скидку от порога.
Всё остальное настоящее: репозиторий, гейт, петля, границы.
"""
import contextlib
import copy
import io
import json
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
for _dir in (HERE.parent / "swarm", HERE):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import cli  # noqa: E402
import contract  # noqa: E402
import planner  # noqa: E402
from test_review_openrouter import (  # noqa: E402
    VERDICT,
    ReviewCase,
    lp,
    submit,
)

MODEL = """\
// Скидка от порога.
function Discount(total: nat): nat {
  if total >= 100 then total / 10 else 0
}
lemma L1_NothingBelow(total: nat)
  requires total < 100
  ensures Discount(total) == 0
{}
lemma L2_TenthFrom(total: nat)
  requires total >= 100
  ensures Discount(total) == total / 10
{}
"""
# Порог 100 верен; ниже него ломается первый закон, выше — второй.
FAKE_DAFNY = """
import json, pathlib, re, sys, time
text = pathlib.Path(sys.argv[-1]).read_text()
if "HANG" in text:
    time.sleep(8)
if "SYNTAX" in text:
    print("model.dfy(1,0): Error: rbrace expected")
    sys.exit(2)
limit = int(re.search(r"if total >= (\\d+)", text)[1])
if sys.argv[1] == "verify":
    if limit == 100 or "BLIND" in text:
        sys.exit(0)
    lemma = "lemma L1_" if limit < 100 else "lemma L2_"
    line = 1 + next(i for i, x in enumerate(text.splitlines()) if lemma in x)
    why = "timed out after 1 seconds" if "SLOW" in text else "could not be proved"
    print(f"model.dfy({line + 3},0): Error: a postcondition {why}")
    sys.exit(4)
print("Dafny program verifier did not attempt verification")
for total in ([0, 500] if "NARROW" in text else [0, 60, 99, 100, 120, 500]):
    want = total // 10 if total >= limit else 0
    print(json.dumps({"in": {"total": total}, "want": want}))
print(json.dumps({"in": {"total": 0}, "want": 0}))
"""
BINDING = """\
import json
import pathlib
import unittest

import shop


class TestContract(unittest.TestCase):
    def test_scenarios(self):
        path = pathlib.Path(__file__).with_name("discount.json")
        for row in json.loads(path.read_text()):
            got = shop.discount(row["in"]["total"])
            if got != row["want"]:
                self.fail(f"FAIL in={row['in']} want={row['want']} got={got}")
"""
CONTRACT = {
    "signature": "discount(total: int) -> int",
    "requires": ["total >= 0"],
    "laws": [{"id": "L1", "text": "до 100 скидки нет"},
             {"id": "L2", "text": "от 100 скидка — десятая часть"}],
    "assumptions": [{"id": "D1", "text": "сумма уже с налогом"}],
    "call_sites": ["shop.py:4"],
    "model": "proofs/discount.dfy",
    "scenarios": "discount.json",
    "test": "test_discount_contract.py",
    "breaks": [{"law": "L1", "find": ">= 100 then", "replace": ">= 50 then"},
               {"law": "L2", "find": ">= 100 then", "replace": ">= 200 then"}],
}
FILES = [CONTRACT["model"], CONTRACT["scenarios"], CONTRACT["test"]]
TASK = {"id": "t1", "title": "Скидка", "spec": "скидка 10% от 100",
        "type": "feature", "status": "pending", "deps": [],
        "paths": ["shop.py"], "acceptance": ["скидка от 100 включительно"]}
RIGHT = "def discount(total):\n    return total // 10 if total >= 100 else 0\n"
WRONG = "def discount(total):\n    return total // 10 if total > 100 else 0\n"


def task(**changes):
    return {**copy.deepcopy(TASK),
            "contract": {**copy.deepcopy(CONTRACT), **changes}}


class TestShape(unittest.TestCase):
    def errors(self, drop=(), **changes):
        t = task(**changes)
        for key in drop:
            del t["contract"][key]
        return contract.errors(t)

    def test_valid(self):
        self.assertEqual(self.errors(), [])
        self.assertEqual(contract.errors(TASK), [])
        # Законы без модели законны: модель добавит оператор.
        self.assertEqual(
            self.errors(drop=("model", "scenarios", "test", "breaks")), [])

    def test_rejected(self):
        law = {"id": "L1", "text": "x"}
        for expected, kwargs in (
                ("id вида L1", {"laws": [{"text": "x"}]}),
                ("id вида L1", {"laws": [{"id": "D1", "text": "x"}]}),
                ("L1 без text", {"laws": [{"id": "L1", "text": " "}]}),
                ("повтор L1", {"laws": [law, law]}),
                ("id вида D1", {"assumptions": [{"id": "", "text": "x"}]}),
                ("D1 без text", {"assumptions": [{"id": "D1"}]}),
                ("laws без call_sites", {"call_sites": []}),
                ("model без laws", {"laws": []}),
                ("задаются вместе", {"drop": ["scenarios"]}),
                ("нет поломки", {"breaks": CONTRACT["breaks"][:1]}),
                ("закона L9 нет", {"breaks": [
                    *CONTRACT["breaks"],
                    {"law": "L9", "find": "a", "replace": "b"}]}),
                ("внутри репозитория", {"model": "../m.dfy"}),
                ("внутри репозитория", {"model": "a/.GIT/hooks/x"}),
                ("внутри репозитория", {"test": "swarm.toml"}),
                ("внутри репозитория", {"model": "./proofs/discount.dfy"}),
                ("внутри репозитория", {"test": ".Swarm/x"}),
                ("один и тот же файл", {"scenarios": CONTRACT["model"]}),
                ("неизвестное поле", {"lemmas": []})):
            with self.subTest(expected):
                self.assertIn(expected, " ".join(self.errors(**kwargs)))

    def test_plan_validator(self):

        def errors(kind, body, tasks):
            diff = {"analysis": "x" * 30, "ops": [
                {"op": kind, "id": "aaaa", "reason": "r", "task": body}]}
            return " ".join(planner.validate_plan_diff(diff, tasks))

        broken = {"laws": [{"id": "L1", "text": "x"}]}
        full = {**TASK, "id": "aaaa", "contract": broken}
        self.assertIn("laws без call_sites", errors("add", full, []))
        self.assertIn("laws без call_sites", errors(
            "update", {"contract": broken}, [{**TASK, "id": "aaaa"}]))


class TestPrompts(ReviewCase):
    def prompts(self, t):
        review = sys.modules["promptbuilder"].review_prompt_parts(t, "OK", "diff")
        return self.agents().handoff(t, None, None), "".join(review)

    def test_no_contract_changes_nothing(self):
        t = task()
        with_c, plain = self.prompts(t), self.prompts(TASK)
        for text, block, old in zip(
                with_c, (contract.executor_block(t), contract.reviewer_block(t)),
                plain, strict=True):
            self.assertIn("[L1] до 100 скидки нет", block)
            self.assertIn("[D1] сумма уже с налогом", block)
            self.assertIn("shop.py:4", block)
            self.assertEqual(text.replace(block, ""), old)
            self.assertNotIn("Contract", old)
        # Пустой блок не оставляет даже перевода строки: отпечатки кэша прежние.
        item = "Acceptance:\n- скидка от 100 включительно\n"
        self.assertIn(item + "\n## Constraints", plain[0])
        self.assertIn(item + "\n## Diff", plain[1])
        self.assertIn("WITHOUT the rule", with_c[1])
        self.assertIn("read-only for you", with_c[0])

    def test_laws_without_a_model_promise_no_proof(self):
        t = task()
        for key in ("model", "scenarios", "test", "breaks"):
            del t["contract"][key]
        for text in self.prompts(t):
            self.assertIn("[L1]", text)
            self.assertNotIn("proved model", text)
            self.assertNotIn("The laws are proved", text)

    def test_planner_rule(self):
        for text in (planner.plan_prompt("цель", [], "", ""),
                     planner.replan_prompt(TASK, "спор", [], "", "")):
            self.assertIn("from the STATEMENT, never from the code", text)
            self.assertIn("No contract for plain reading and writing", text)


class ContractCase(ReviewCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "mod.py")
        (self.root / ".gitignore").write_text("__pycache__/\n")
        (self.root / "shop.py").write_text("def discount(total):\n    return 0\n")
        (self.root / "test_shop.py").write_text(
            "import unittest\nimport shop\n\n\nclass T(unittest.TestCase):\n"
            "    def test_zero(self):\n"
            "        self.assertEqual(shop.discount(0), 0)\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "shop")
        self.dafny = self.root / ".swarm" / "dafny.py"
        self.dafny.write_text(FAKE_DAFNY)
        self.put(MODEL)

    def sha(self, t):
        base = contract.store(self.root, t["id"])
        return contract.fingerprint(t["contract"], *(
            (base / t["contract"][k]).read_bytes() for k in ("model", "test")))

    def put(self, model, binding=BINDING):
        base = contract.store(self.root, "t1")
        contract.install(base, {CONTRACT["model"]: model.encode(),
                                CONTRACT["test"]: binding.encode()})

    @property
    def config(self):
        return {"dafny_command": [sys.executable, str(self.dafny)],
                "dafny_timeout": 5, "confirmations": 1,
                "gate_command": [sys.executable, "-B", "-m", "unittest", "-q"]}

    def run_task(self, *works, reviews=(), t=None, approved=True,
                 dead=False, **config):
        """works — что исполнитель делает в каждом раунде."""
        t = t or task()
        if t.get("contract") and approved:
            t["contract_sha"] = self.sha(t)
        self.state.save_tasks({"goal": "цель", "tasks": [t]})
        agents = self.agents(*reviews, **{**self.config, **config})
        self.feedback, queue = [], list(works)

        def implement(_task, feedback, _iteration):
            self.feedback.append(feedback)
            queue.pop(0)()
            if dead:
                agents.last_implement_failure = {
                    "reason": "crash", "wall_s": 1, "events": 0}
                return None
            return {"status": "done", "summary": "готово"}

        agents.implement = implement
        agents.commit_message = lambda _task, _diff: "t1: работа"
        loop = lp.Loop(self.state, agents.config, agents, ui=lambda *a: None)
        return loop.run_task(copy.deepcopy(t))

    def write(self, text):
        return lambda: (self.root / "shop.py").write_text(text)

    def journal(self, kind):
        text = self.state.journal_path.read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines())
                if r.get("kind") == kind]


class TestBuild(ContractCase):
    def failure(self, model=MODEL, t=None, **config):
        self.put(model)
        with self.assertRaises(contract.ContractError) as e:
            contract.build(self.root, t or task(), {**self.config, **config})
        return str(e.exception)

    def test_scenarios_repeat_byte_for_byte(self):
        first, count = contract.build(self.root, task(), self.config)
        again, _ = contract.build(self.root, task(), self.config)
        self.assertEqual(first, again)
        self.assertEqual(count, 6)
        rows = json.loads(first[CONTRACT["scenarios"]])
        self.assertIn({"in": {"total": 100}, "want": 10}, rows)

    def test_command(self):
        self.state.save_tasks({"goal": "цель", "tasks": [task()]})
        (self.root / "swarm.toml").write_text(
            f"dafny_command = [{json.dumps(sys.executable)}, "
            f"{json.dumps(str(self.dafny))}]\n")

        def run():
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = cli.main(["--root", str(self.root), "contract", "t1"])
            return code, out.getvalue()

        code, text = run()
        self.assertEqual(code, 0, text)
        self.assertIn("сценариев: 6", text)
        stored = contract.store(self.root, "t1") / CONTRACT["scenarios"]
        self.assertEqual(len(json.loads(stored.read_text())), 6)
        self.assertFalse((self.root / CONTRACT["scenarios"]).exists())
        self.assertEqual(self.state.load_tasks()["tasks"][0]["contract_sha"],
                         self.sha(task()))
        self.put(MODEL.replace(">= 100 then", ">= 90 then"))
        code, text = run()
        self.assertEqual(code, 1)
        self.assertIn("L1_NothingBelow", text)

    def test_command_during_a_run_approves_nothing(self):
        """Прогон держит замок: командой мог воспользоваться исполнитель."""
        self.state.save_tasks({"goal": "цель", "tasks": [task()]})
        (self.root / "swarm.toml").write_text(
            f"dafny_command = [{json.dumps(sys.executable)}, "
            f"{json.dumps(str(self.dafny))}]\n")
        err = io.StringIO()
        with self.state, contextlib.redirect_stderr(err):
            code = cli.main(["--root", str(self.root), "contract", "t1"])
        self.assertEqual(code, 1)
        self.assertIn("идёт прогон", err.getvalue())
        self.assertNotIn("contract_sha", self.state.load_tasks()["tasks"][0])

    def test_lemma_in_a_comment_is_not_a_lemma(self):
        name = "lemma L1_NothingBelow"
        for text in (f"/* /* */\n{name}() {{}}\n*/\n",
                     f'const s := @"\n{name}() {{}}\n"\n'):
            self.assertIn("нет леммы для L1", self.failure(
                text + MODEL.replace(name, "lemma Other")), text)

    def test_lone_carriage_return_is_refused(self):
        with self.assertRaises(contract.ContractError):
            contract._no_cheats("// x\rlemma {:/**/axiom} X()\n")
        contract._no_cheats("// x\r\nlemma X() {}\r\n")

    def test_code_keeps_positions(self):
        text = "a /* x\n/* y */ */ b // c\nx' := '\"'; y := \"/*\"; z'\n"
        self.assertEqual(contract._code(text), "\n".join([
            "a " + " " * 4, " " * 10 + " b " + " " * 4,
            "x' := " + " " * 3 + "; y := " + " " * 4 + "; z'", ""]))

    def test_unproved_lemma_is_named(self):
        text = self.failure(MODEL.replace(">= 100 then", ">= 90 then"))
        self.assertIn("не доказано: L1_NothingBelow", text)

    def test_timeout(self):
        self.assertIn("не уложилась в 1 с",
                      self.failure(MODEL + "// HANG", dafny_timeout=1))

    def test_break_that_still_proves(self):
        self.assertIn("L1: леммы закона поломку не заметили",
                      self.failure(MODEL + "// BLIND"))

    def test_break_that_only_ran_out_of_time(self):
        self.assertIn("поломку не заметили", self.failure(MODEL + "// SLOW"))

    def test_break_of_another_law(self):
        breaks = [dict(CONTRACT["breaks"][0], law="L2"), CONTRACT["breaks"][0]]
        self.assertIn("L2: леммы закона поломку не заметили, ошибка только в L1_",
                      self.failure(t=task(breaks=breaks)))

    def test_break_that_does_not_parse(self):
        breaks = [dict(b, replace=b["replace"] + " SYNTAX")
                  for b in CONTRACT["breaks"]]
        self.assertIn("не проверила модель (код 2)",
                      self.failure(t=task(breaks=breaks)))

    def test_break_unseen_by_scenarios(self):
        self.assertIn("сценарии не замечают", self.failure(MODEL + "// NARROW"))

    def test_break_must_match_once(self):
        breaks = [dict(b, find="total") for b in CONTRACT["breaks"]]
        self.assertIn("ровно один раз", self.failure(t=task(breaks=breaks)))

    def test_cheats(self):
        for cheat in ("lemma X() { assume false; }", "lemma {:axiom} X()",
                      "lemma {:verify false} X() {}", "@Axiom lemma X()",
                      "@Verify(false) lemma X() {}", 'include "x.dfy"',
                      'const s := "//"; lemma X() { assume false; }',
                      "lemma {:/* */axiom} X()", "@/**/Axiom lemma X()"):
            with self.subTest(cheat):
                self.assertIn("обход доказательства", self.failure(MODEL + cheat))

    def test_dafny_that_did_not_work_is_not_a_refutation(self):
        self.assertIn("не проверила модель (код 2)", self.failure(MODEL + "// SYNTAX"))
        self.dafny.write_text("import sys\nsys.exit(124)\n")
        self.assertIn("остановлена по времени", self.failure())
        self.dafny.write_text(
            "import os, sys\nprint('limit', os.environ['DAFNY_TIMEOUT'])\n"
            "sys.exit(255)\n")
        self.assertIn("(код 255): limit 7", self.failure(dafny_timeout=7))

    def test_error_after_the_lemma_is_not_its_own(self):
        text = "lemma L1_x()\n{}\n\nconst Limit: nat := 5\ntype T = nat\n"
        for line, name in ((2, "L1_x"), (4, "Limit"), (5, "T")):
            self.assertEqual(contract._lemmas(
                text, f"model.dfy({line},3): Error: x", timeouts=True), [name])

    def test_every_law_has_a_lemma(self):
        self.assertIn("нет леммы для L2",
                      self.failure(MODEL.replace("L2_", "Other_")))

    def test_missing_files(self):
        t = {**task(call_sites=["shop.py:1", "gone.py:3"]), "id": "t1"}
        diff = {"analysis": "x" * 30, "ops": [
            {"op": "add", "id": "t1", "reason": "r", "task": t}]}
        errs = " ".join(planner.plan_errors(diff, [], self.root))
        self.assertIn("файла gone.py нет", errs)
        self.assertNotIn("shop.py нет", errs)
        self.assertNotIn("model — нет файла", errs)
        (contract.store(self.root, "t1") / CONTRACT["model"]).unlink()
        self.assertIn("model — нет файла", " ".join(
            planner.plan_errors(diff, [], self.root)))


class TestLoop(ContractCase):
    def test_wrong_code_goes_back_and_right_code_closes(self):
        """Ошибка на границе: ревьюер зовётся один раз, на верном коде."""
        result = self.run_task(self.write(WRONG), self.write(RIGHT),
                               reviews=[submit(VERDICT)])
        self.assertEqual(result, "done")
        self.assertEqual(len(self.fake.bodies), 1)
        tests = self.feedback[1]["tests"]
        self.assertIn("in={'total': 100} want=10 got=0", tests)
        # Файлы контракта вошли в коммит, но не в дифф для ревьюера.
        committed = self.git("show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(sorted(committed), sorted([*FILES, "shop.py"]))
        prompt = json.dumps(self.fake.bodies[0], ensure_ascii=False)
        self.assertIn("b/shop.py", prompt)
        for name in FILES:
            self.assertNotIn(f"b/{name}", prompt)
        self.assertEqual(self.journal("contract_proved")[0]["scenarios"], 6)

    def test_unproved_model_stops_the_task(self):
        self.put(MODEL.replace(">= 100 then", ">= 90 then"))
        self.assertEqual(self.run_task(), "blocked")
        self.assertEqual(self.feedback, [])
        self.assertIn("L1_NothingBelow",
                      self.journal("contract_unproved")[0]["reason"])
        saved = self.state.load_tasks()["tasks"][0]
        self.assertEqual(saved["reason"], "contract_unproved")

    def test_contract_changed_after_approval_stops_the_task(self):
        """Файлы будущей задачи мог переписать исполнитель предыдущей."""
        first = self.sha(task())
        for change in (lambda: self.put(MODEL + "\n"),
                       lambda: self.put(MODEL, BINDING + "\n")):
            change()
            self.assertEqual(self.run_task(
                t={**task(), "contract_sha": first}, approved=False), "blocked")
            self.assertIn("swarm contract t1",
                          self.journal("contract_unproved")[-1]["reason"])
        self.assertEqual(self.feedback, [])
        self.assertNotEqual(first, self.sha(task(requires=["total > 0"])))

    def test_dafny_does_not_see_secrets(self):
        self.dafny.write_text(FAKE_DAFNY + "\nimport os\n"
                              "assert 'OPENROUTER_API_KEY' not in os.environ\n")
        contract.build(self.root, task(), {**self.config, "gate_env": "scrubbed"})
        with self.assertRaises(contract.ContractError):
            contract.build(self.root, task(), self.config)

    def test_test_outside_the_gate_stops_the_task(self):
        """Гейт не видит файл теста: зелёный ничего бы не значил."""
        self.put(MODEL, "import unittest\n")
        self.assertEqual(self.run_task(), "blocked")
        self.assertEqual(self.feedback, [])
        self.assertIn("тест не исполняется",
                      self.journal("contract_unproved")[0]["reason"])
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_red_gate_alone_does_not_connect_the_test(self):
        """Гейт краснеет от чужой причины, а тест контракта не исполняется."""
        (self.root / "test_shop.py").write_text(
            "import json, pathlib, unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_json(self):\n"
            "        p = pathlib.Path('discount.json')\n"
            "        rows = json.loads(p.read_text()) if p.exists() else []\n"
            "        if rows:\n"
            "            self.fail('FAIL lint')\n")
        self.git("commit", "-qam", "lint")
        self.put(MODEL, "import unittest\n")
        self.assertEqual(self.run_task(), "blocked")
        self.assertEqual(self.feedback, [])

    def test_dead_executor_leaves_a_clean_tree(self):
        with self.assertRaises(lp.ExecutorUnavailableError):
            self.run_task(*[lambda: None] * 2, dead=True)
        self.assertEqual(self.git("status", "--porcelain").strip(), "")

    def test_executor_cannot_touch_the_contract(self):
        def tamper(name, data):
            def work():
                self.write(RIGHT)()
                path = self.root / name
                if data is None:
                    path.unlink()
                else:
                    path.write_text(data)
            return work

        # Каждая подмена оставляет гейт зелёным и названа в paths.
        works = [tamper(CONTRACT["model"], "// пусто\n"),
                 tamper(CONTRACT["scenarios"], "[]"),
                 tamper(CONTRACT["test"], None)]
        result = self.run_task(*works, self.write(RIGHT),
                               reviews=[submit(VERDICT)],
                               t={**task(), "paths": ["shop.py", *FILES]})
        self.assertEqual(result, "done")
        self.assertEqual(
            [r["protected"] for r in self.journal("scope_violation")],
            [[name] for name in FILES])
        self.assertEqual(self.git("show", f"HEAD:{CONTRACT['test']}").strip(),
                         BINDING.strip())

    def test_operator_draft_in_the_tree_is_kept(self):
        draft = self.root / CONTRACT["test"]
        draft.write_text("# черновик\n")
        self.assertEqual(self.run_task(), "blocked")
        self.assertEqual(draft.read_text(), "# черновик\n")

    def test_task_without_contract(self):
        self.assertEqual(self.run_task(self.write(RIGHT), t=copy.deepcopy(TASK),
                                       reviews=[submit(VERDICT)],
                                       dafny_command=["/нет"]), "done")

    def test_contract_is_not_deferred_to_the_batch(self):
        batch = sys.modules["batchreview"]
        config = {"review_mode": "batch"}
        self.assertEqual(batch.immediate_reason(
            config, {**task(), "milestone": "m"}, ""), "contract")


if __name__ == "__main__":
    unittest.main()
