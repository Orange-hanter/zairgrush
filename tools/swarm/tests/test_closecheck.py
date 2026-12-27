#!/usr/bin/env python3
"""Сверка приёмки по пунктам (RSF-012). Ревьюер — фейковый OpenRouter.

closecheck не импортируется: тесты смотрят на поведение петли и обязаны
быть красными на коде без сверки, а не падать на импорте.
"""
import json
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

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

SCHEMA = ROOT_DIR.parent / "schemas" / "verdict-v1.schema.json"
TASK = {"id": "t1", "title": "t", "spec": "s", "type": "feature",
        "status": "pending", "paths": ["mod.py"],
        "acceptance": ["раз", "два", "три"]}


def mark(key, met="yes", evidence="mod.py:2"):
    return {"id": key, "met": met, "evidence": evidence}


ALL = [mark("A1"), mark("A2"), mark("A3")]


def approve(*marks):
    return submit(dict(VERDICT, acceptance=list(marks or ALL)))


class Case(ReviewCase):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "mod.py")
        self.head = self.git("rev-parse", "HEAD")

    def run_task(self, *queue, report=None, check=True,
                 batch=False):
        self.state.save_tasks({"goal": "цель", "tasks": [dict(TASK)]})
        config = {"gate_command": ["true"], "confirmations": 1}
        if check:
            config["acceptance_check"] = True
        if batch:
            config["review_mode"] = "batch"
        agents = self.agents(*queue, **config)
        self.feedback = []

        def implement(task, feedback, iteration):
            self.feedback.append(feedback)
            (self.root / "mod.py").write_text(f"def f():\n    return {iteration}0\n")
            return {"status": "done", "summary": "готово", **(report or {})}

        agents.implement = implement
        agents.commit_message = lambda task, diff: "t1: работа"
        loop = lp.Loop(self.state, agents.config, agents, ui=lambda *a: None)
        return loop.run_task(dict(TASK))

    def task(self):
        return self.state.load_tasks()["tasks"][0]

    def journal(self, kind):
        text = self.state.journal_path.read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines())
                if r.get("kind") == kind]


class TestLoop(Case):
    def test_unmet_item_turns_approve_into_request_changes(self):
        result = self.run_task(
            approve(mark("A1"), mark("A2", "no", ""), mark("A3")), approve())
        self.assertEqual(self.journal("round")[0]["verdict"], "request_changes")
        finding = self.feedback[1]["findings"][0]
        self.assertEqual((finding["severity"], finding["category"]),
                         ("major", "correctness"))
        self.assertIn("A2 не выполнен: два", finding["issue"])
        self.assertEqual(self.journal("acceptance_unmet")[0]["items"], ["A2"])
        self.assertEqual(result, "done")

    def test_executor_not_met_asks_the_operator(self):
        for status in ("not_met", "partial"):
            with self.subTest(status=status):
                result = self.run_task(approve(), report={"acceptance": [
                    {"id": " [a3]", "status": status}, "мусор"]})
                self.assertEqual(
                    self.journal("acceptance_undeclared")[-1]["items"],
                    ["A1", "A2"])
                self.assertEqual(result, "ask_user")
                task = self.task()
                self.assertEqual((task["status"], task["reason"]),
                                 ("blocked", "ask_user"))
                self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
                self.assertIn("невыполнение пункта A3: три",
                              self.journal("question")[-1]["question"])

    def test_missing_evidence_downgrades_yes(self):
        (self.root.parent / "outside.py").write_text("x = 1\n")
        (self.root / "test_mod.py").write_text("def test_three():\n    pass\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "tests")
        result = self.run_task(approve(
            mark("A1", evidence="нет/такого.py:3"),
            mark("A2", evidence="../outside.py:1"),
            mark("A3", evidence="T.test_three[x]")))
        self.assertEqual(result, "done")
        self.assertEqual([a["met"] for a in self.task()["acceptance_marks"]],
                         ["unverifiable", "unverifiable", "yes"])
        self.assertEqual(
            [r["item"] for r in self.journal("acceptance_evidence_missing")],
            ["A1", "A2"])

    def test_closed_task_carries_marks_and_report_prints_them(self):
        self.run_task(approve(
            mark("[A1]"), mark("A2", "unverifiable", ""), mark("a3")))
        self.assertEqual(self.task()["acceptance_marks"][1], {
            "id": "A2", "text": "два", "met": "unverifiable", "evidence": ""})
        for command in (["report"], ["why", "t1"]):
            out = subprocess.run(
                [sys.executable, str(ROOT_DIR / "cli.py"), "--root",
                 str(self.root), *command],
                capture_output=True, text=True, check=True).stdout
            self.assertIn("?? НЕ ПРОВЕРЕН [A2] два", out)
            self.assertIn("да          [A1] раз (mod.py:2)", out)

    def test_invented_test_name_is_not_evidence(self):
        self.run_task(approve(
            mark("A1"), mark("A2", evidence="test_invented"), mark("A3")))
        self.assertEqual(self.task()["acceptance_marks"][1]["met"],
                         "unverifiable")

    def test_closed_task_can_go_back_to_work(self):
        self.run_task(approve())
        task = self.task()
        self.assertEqual(task["acceptance"], TASK["acceptance"])
        self.assertIn("- раз\n", self.agents().handoff(task, None, None))

    def test_declared_unmet_is_not_deferred_to_the_batch(self):
        for status, asked in (("met", 0), ("not_met", 1)):
            with self.subTest(status=status), mock.patch.dict(
                    TASK, milestone="M1"):
                self.run_task(approve(), batch=True, report={"acceptance": [
                    {"id": "A3", "status": status}]})
                self.assertEqual(len(self.fake.bodies), asked)

    def test_key_off_changes_nothing(self):
        result = self.run_task(submit(), report={"acceptance": [
            {"id": "A3", "status": "not_met"}]}, check=False)
        self.assertEqual(result, "done")
        self.assertNotIn("acceptance_marks", self.task())


class TestReview(Case):
    def test_missing_id_is_retried_by_name(self):
        agents = self.agents(approve(mark("A1"), mark("A3", "maybe")),
                             approve(), acceptance_check=True)
        verdict = agents.review(dict(TASK), "OK", 1)
        self.assertEqual(len(verdict["acceptance"]), 3)
        self.assertIn("в acceptance нет пунктов: A2, A3",
                      self.fake.bodies[1]["messages"][1]["content"])

    def test_schema_depends_on_the_key(self):
        for check in (False, True):
            with self.subTest(check=check):
                agents = self.agents(approve(), acceptance_check=check)
                seen = []
                reviewer = sys.modules["reviewer"]
                run = reviewer.reviewbackend.run

                def spy(*args, seen=seen, run=run):
                    seen.append(args[5])
                    return run(*args)

                with mock.patch.object(reviewer.reviewbackend, "run", spy):
                    agents.review(dict(TASK), "OK", 1)
                sent = self.fake.bodies[0]["tools"][-1]["function"]["parameters"]
                if check:
                    self.assertEqual(
                        sent["properties"]["acceptance"]["items"]["required"],
                        ["id", "met"])
                else:
                    self.assertEqual(seen, [SCHEMA.read_text()])

    def test_prompts(self):
        task = dict(TASK, dropped_acceptance=[
            {"text": "четыре", "reason": "вынесено в другую задачу"}])
        off = self.agents()
        on = self.agents(acceptance_check=True)
        builder = sys.modules["promptbuilder"]

        def parts(check):
            return builder.review_prompt_parts(
                task, "OK", "diff", acceptance_check=check)

        self.assertEqual(parts(False),
                         builder.review_prompt_parts(task, "OK", "diff"))
        rules, mid, tail = parts(True)
        self.assertEqual((rules, tail), (parts(False)[0], parts(False)[2]))
        for text in ("- [A1] раз", "- [A3] три", "removed or weakened",
                     "Dropped by the planner", "четыре"):
            self.assertIn(text, mid)
        self.assertNotIn("Dropped by", parts(False)[1])
        handoff = on.handoff(task, None, None)
        self.assertIn("- [A2] два", handoff)
        self.assertIn("MUST also carry `acceptance`", handoff)
        plain = off.handoff(task, None, None)
        self.assertIn("\n- раз\n- два\n", plain)
        self.assertNotIn("acceptance`", plain)


if __name__ == "__main__":
    unittest.main()
