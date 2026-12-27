#!/usr/bin/env python3
"""Реестр находок задачи и доводка по открытым minor (RSF-011).

findings импортируется внутри тестов: тесты петли обязаны быть красными на
коде без реестра, а не падать на импорте.
"""
import json
import pathlib
import subprocess
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from test_review_openrouter import (  # noqa: E402
    ROOT_DIR,
    VERDICT,
    ReviewCase,
    lp,
    submit,
)

TASK = {"id": "t1", "title": "t", "spec": "s", "type": "feature",
        "status": "pending", "paths": ["mod.py"]}


def finding(issue, severity="minor", category="style", confidence=0.8):
    return {"file": "mod.py", "line": 2, "severity": severity,
            "category": category, "confidence": confidence, "issue": issue}


def approve(*found):
    return submit(dict(VERDICT, findings=list(found)))


def rework(*found):
    return submit(dict(VERDICT, verdict="request_changes",
                       findings=list(found)))


class Case(ReviewCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "mod.py")
        self.head = self.git("rev-parse", "HEAD")

    def run_task(self, *queue, same_diff=False, spoil=False, **config):
        self.state.save_tasks({"goal": "цель", "tasks": [dict(TASK)]})
        config = {"gate_command": ["true"], "confirmations": 1, **config}
        agents = self.agents(*queue, **config)
        self.feedback = []
        self.seen = []

        def implement(task, feedback, iteration):
            self.feedback.append(feedback)
            self.seen.append((self.root / "mod.py").read_text())
            if spoil:  # исполнителю каталог петли доступен на запись
                for path in (self.state.dir / "findings").glob("*.jsonl"):
                    path.unlink()
            value = 1 if same_diff else iteration
            (self.root / "mod.py").write_text(f"def f():\n    return {value}0\n")
            return {"status": "done", "summary": "готово"}

        agents.implement = implement
        agents.commit_message = lambda task, diff: "t1: работа"
        loop = lp.Loop(self.state, config, agents)
        return loop.run_task(self.state.load_tasks()["tasks"][0])

    def task(self):
        return self.state.load_tasks()["tasks"][0]

    def journal(self, kind):
        text = self.state.journal_path.read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines())
                if r.get("kind") == kind]

    def ledger(self):
        path = self.state.dir / "findings" / "t1.jsonl"
        return {r["issue"]: r for r in map(
            json.loads, path.read_text(encoding="utf-8").splitlines())}

    def open_issues(self):
        return [f["issue"] for f in self.task().get("open_findings", [])]

    def cli(self, *command):
        return subprocess.run(
            [sys.executable, str(ROOT_DIR / "cli.py"), "--root",
             str(self.root), *command],
            capture_output=True, text=True, check=True).stdout


class TestLedger(Case):
    def test_gone_minor_is_fixed_and_left_minor_is_carried(self):
        result = self.run_task(
            rework(finding("первая"), finding("вторая", category="tests")),
            approve(finding("вторая", category="tests")))
        self.assertEqual(result, "done")
        ledger = self.ledger()
        self.assertEqual((ledger["первая"]["status"],
                          ledger["первая"]["closed_round"]), ("fixed", 2))
        self.assertEqual(ledger["вторая"]["status"], "carried")
        self.assertEqual(self.open_issues(), ["вторая"])

    def test_confirmation_without_findings_closes_nothing(self):
        result = self.run_task(approve(finding("осталась")), approve(),
                               confirmations=2)
        self.assertEqual(result, "done")
        self.assertEqual(self.open_issues(), ["осталась"])

    def test_approve_over_open_major_does_not_close(self):
        major = finding("дыра", severity="major", category="correctness")
        result = self.run_task(rework(major), approve(), same_diff=True)
        self.assertEqual(result, "blocked")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.journal("open_major_blocks")[0]["count"], 1)

    def test_executor_cannot_erase_the_ledger(self):
        major = finding("дыра", severity="major", category="correctness")
        result = self.run_task(rework(major), approve(), same_diff=True,
                               spoil=True)
        self.assertEqual(result, "blocked")
        self.assertEqual(self.ledger()["дыра"]["status"], "open")

    def test_softer_severity_on_the_same_diff_is_not_a_fix(self):
        major = finding("дыра", severity="major", category="correctness")
        minor = finding("дыра", category="correctness")
        self.assertEqual(self.run_task(rework(major), approve(minor),
                                       same_diff=True), "blocked")
        self.assertEqual(self.ledger()["дыра"]["severity"], "major")
        # Код изменился — новая оценка действует.
        self.assertEqual(self.run_task(rework(major), approve(minor)), "done")

    def test_suppressed_is_waived_and_blocked_closes_nothing(self):
        import findings as ledger

        def update(found, suppressed, round_no, sha, verdict="request_changes"):
            return {r["issue"]: r["status"] for r in ledger.update(
                self.state, dict(TASK), ledger.task_rows(self.state, "t1"),
                {"verdict": verdict, "findings": found}, suppressed,
                round_no, sha, False, "m")}

        update([finding("A"), finding("B")], [], 1, "d1")
        self.assertEqual(update([], [finding("A")], 2, "d2", "blocked"),
                         {"A": "waived", "B": "open"})
        self.assertEqual(update([], [], 3, "d1"), {"A": "waived", "B": "open"})
        self.assertEqual(update([], [], 4, "d3")["B"], "fixed")
        # Откат к коду, на котором находка стояла, открывает её снова.
        self.assertEqual(update([], [], 5, "d1")["B"], "open")
        self.assertEqual(update([], [], 6, "d3")["B"], "fixed")
        self.assertEqual(update([finding("  b ")], [], 5, "d4")["  b "], "open")

    def test_every_diff_of_a_finding_is_remembered(self):
        import findings as ledger

        rows = []

        def update(sha, *found, suppressed=()):
            nonlocal rows
            rows = ledger.update(
                self.state, dict(TASK), rows,
                {"verdict": "request_changes", "findings": list(found)},
                list(suppressed), 1, sha, False, "m")
            return rows[0]["status"], rows[0]["severity"]

        blocker = finding("дыра", severity="blocker")
        major = finding("дыра", severity="major")
        self.assertEqual(update("d1", blocker), ("open", "blocker"))
        self.assertEqual(update("d1", major), ("open", "blocker"))
        self.assertEqual(update("d1", suppressed=[major]), ("open", "blocker"))
        self.assertEqual(update("d2", major), ("open", "major"))
        self.assertEqual(update("d1"), ("open", "blocker"))
        self.assertEqual(update("d3"), ("fixed", "blocker"))
        self.assertEqual(update("d1"), ("open", "blocker"))
        self.assertEqual(update("d4", suppressed=[major]), ("waived", "major"))
        self.assertEqual(update("d4"), ("waived", "major"))
        self.assertEqual(update("d1"), ("open", "blocker"))

    def test_hostile_id_and_broken_line(self):
        import findings as ledger

        ledger.update(self.state, {"id": "../x"}, [],
                      {"verdict": "approve", "findings": [finding("A")]},
                      [], 1, "d", False, None)
        files = list((self.state.dir / "findings").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertFalse((self.state.dir / "x.jsonl").exists())
        with files[0].open("a", encoding="utf-8") as f:
            f.write('{оборвано\n[1]\n{"fid": 5}\n')
        self.assertEqual([r["issue"] for r in ledger.load(self.state)], ["A"])
        self.assertIn("A", self.cli("findings"))


class TestPolish(Case):
    def test_one_polish_round(self):
        result = self.run_task(
            approve(finding("раз"), finding("два")), approve(finding("три")),
            approve(), approve(), approve(), minor_fix_rounds=1,
            confirmations=2)
        self.assertEqual(result, "done")
        self.assertEqual(len(self.feedback), 2)
        self.assertEqual([f["issue"] for f in self.feedback[1]["findings"]],
                         ["раз", "два"])
        self.assertEqual([r["count"] for r in self.journal("polish_round")], [2])
        self.assertEqual(self.open_issues(), ["три"])

    def test_polish_is_not_nonconvergence(self):
        result = self.run_task(
            rework(finding("а"), finding("б")),
            approve(finding("в"), finding("г")), approve(), minor_fix_rounds=1)
        self.assertEqual(result, "done")
        self.assertEqual(len(self.journal("polish_round")), 1)

    def test_approved_round_is_not_rolled_back(self):
        major = finding("дыра", severity="major", category="correctness")
        result = self.run_task(
            rework(major), approve(finding("а"), finding("б")), approve(),
            minor_fix_rounds=1)
        self.assertEqual(result, "done")
        # Доводка начинает с одобренного дерева, а не с первого раунда.
        self.assertIn("return 20", self.seen[2])

    def test_past_polish_round_is_not_compared(self):
        import verdicts

        verdict = {"verdict": "request_changes",
                   "findings": [finding("а")]}
        past = {"categories": ["style"], "findings": 1}
        self.assertEqual(verdicts.decide(2, verdict, [past])[0],
                         verdicts.ESCALATE_NONCONV)
        self.assertEqual(
            verdicts.decide(2, verdict, [dict(past, polish=True)])[0],
            verdicts.CONTINUE)

    def test_no_rounds_left_keeps_approve(self):
        result = self.run_task(approve(finding("а")), minor_fix_rounds=1,
                               max_iterations=1)
        self.assertEqual(result, "done")
        self.assertEqual(self.journal("polish_round"), [])

    def test_unsure_and_intent_findings_are_not_polished(self):
        result = self.run_task(
            approve(finding("неуверенно", confidence=0.5),
                    finding("замысел", category="scope")),
            minor_fix_rounds=1)
        self.assertEqual(result, "done")
        self.assertEqual(len(self.feedback), 1)

    def test_defaults_close_as_before(self):
        self.assertEqual(self.run_task(approve(finding("а"))), "done")
        self.assertEqual(len(self.feedback), 1)
        self.assertEqual(self.journal("polish_round"), [])


class TestOutput(Case):
    def test_findings_command_report_and_board(self):
        self.run_task(rework(finding("ушла")),
                      approve(finding("осталась", category="tests")))
        rows = [json.loads(line) for line in
                self.cli("findings", "--open", "--json").splitlines()]
        self.assertEqual([(r["issue"], r["status"]) for r in rows],
                         [("осталась", "carried")])
        self.assertIn("ушла", self.cli("findings", "t1"))
        self.assertNotIn("ушла", self.cli("findings", "--open"))
        report = self.cli("report")
        self.assertIn("открытых находок: 1 (major 0)", report)
        self.assertIn("t1: 1", report)
        self.cli("board")
        self.assertIn("открытых находок",
                      (self.state.dir / "board.html").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
