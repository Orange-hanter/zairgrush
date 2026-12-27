#!/usr/bin/env python3
"""Планировщик называет отброшенные пункты приёмки источника (RSF-008).

Модель не вызывается: `claude` подменён готовым план-диффом.
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"
spec = importlib.util.spec_from_file_location("cli", ROOT_DIR / "cli.py")
cli = importlib.util.module_from_spec(spec)
sys.modules["cli"] = cli
spec.loader.exec_module(cli)
planner = cli.load_mod("planner")

ITEM = "Кэш сбрасывается после коммита"
REASON = "перенесено в соседнюю задачу"


def task(**kw):
    t = {"id": "cccc", "title": "t", "type": "feature", "milestone": "M",
         "gate": "full", "paths": ["c.py"], "test_module": "tests.test_c",
         "spec": "s", "acceptance": ["ok"], "deps": [], "status": "pending",
         "source_ref": "PBR-006",
         "dropped_acceptance": [{"text": ITEM, "reason": REASON}]}
    t.update(kw)
    return t


def diff(body, op="add"):
    return {"analysis": "a", "summary": "s",
            "ops": [{"op": op, "id": "cccc", "task": body, "reason": "r"}]}


class TestValidator(unittest.TestCase):
    def assertRejected(self, d, needle, tasks=()):
        errs = planner.validate_plan_diff(d, list(tasks))
        self.assertTrue(any(needle in e for e in errs),
                        f"{needle!r} не найдено в {errs}")

    def test_fields_are_valid(self):
        self.assertEqual(planner.validate_plan_diff(diff(task()), []), [])

    def test_dropped_without_source_ref(self):
        t = task()
        del t["source_ref"]
        self.assertRejected(diff(t), "без source_ref")

    def test_empty_or_short_reason(self):
        for reason in ("", "   ", "не нужно", "         x", None):
            with self.subTest(reason=reason):
                t = task(dropped_acceptance=[{"text": ITEM, "reason": reason}])
                self.assertRejected(diff(t), "reason")

    def test_duplicate_of_acceptance_ignores_case_and_spaces(self):
        t = task(acceptance=["  кэш   СБРАСЫВАЕТСЯ\nпосле коммита "])
        self.assertRejected(diff(t), "дублирует пункт acceptance")

    def test_malformed_values_are_errors_not_crashes(self):
        for dropped, needle in (("x", "не список"), (["x"], "без text"),
                                ([{"reason": REASON}], "без text")):
            with self.subTest(dropped=dropped):
                t = task(dropped_acceptance=dropped)
                self.assertRejected(diff(t), needle)
        self.assertRejected(diff(task(source_ref=6)), "должен быть строкой")

    def test_update_is_checked_against_merged_task(self):
        old = [task()]
        # source_ref уже в очереди — повторять его в update не нужно.
        ok = diff({"dropped_acceptance": [{"text": "другой", "reason": REASON}]},
                  "update")
        self.assertEqual(planner.validate_plan_diff(ok, old), [])
        self.assertRejected(diff({"acceptance": [ITEM]}, "update"),
                            "дублирует", old)
        self.assertRejected(diff({"source_ref": ""}, "update"),
                            "без source_ref", old)

    def test_update_keeps_fields(self):
        (t,) = planner.apply_plan_diff(diff({"spec": "новая"}, "update"),
                                       [task()])
        self.assertEqual(t["source_ref"], "PBR-006")
        self.assertEqual(t["dropped_acceptance"][0]["text"], ITEM)


class TestPrompts(unittest.TestCase):
    def test_both_prompts_carry_the_rule(self):
        for text in (planner.plan_prompt("цель", [], "files", "ok"),
                     planner.replan_prompt(task(), "", [], "files", "ok")):
            self.assertIn("`source_ref`", text)
            self.assertIn("`dropped_acceptance`", text)
            self.assertIn("omit an item silently", text)


class TestCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.state = cli.state_mod.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})

    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main(["--root", str(self.root), *argv])
        return code, buf.getvalue()

    def test_plan_prints_and_stores_dropped(self):
        real = subprocess.run

        def fake(argv, **kw):
            if argv[0] != "claude":
                return real(argv, **kw)
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"structured_output": diff(task())}), "")

        with mock.patch.object(subprocess, "run", fake):
            code, out = self.run_cli("plan", "--goal", "цель")
        self.assertEqual(code, 0, out)
        self.assertIn(f"отброшено: {ITEM} — {REASON}", out)
        (t,) = self.state.load_tasks()["tasks"]
        self.assertEqual(t, task())

    def test_add_source_ref_and_split_keeps_fields(self):
        code, out = self.run_cli("task", "add", "из источника", "--path", "a.py",
                                 "--acceptance", "ok", "--source-ref", "PBR-006")
        self.assertEqual(code, 0, out)
        data = self.state.load_tasks()
        (t,) = data["tasks"]
        self.assertEqual(t["source_ref"], "PBR-006")
        t["dropped_acceptance"] = task()["dropped_acceptance"]
        self.state.save_tasks(data)

        code, out = self.run_cli("task", "split", t["id"],
                                 "--part", "раз", "--part", "два")
        self.assertEqual(code, 0, out)
        for part in self.state.load_tasks()["tasks"][1:]:
            self.assertEqual(part["source_ref"], "PBR-006")
            self.assertEqual(part["dropped_acceptance"],
                             task()["dropped_acceptance"])

    def test_split_returning_item_to_acceptance_undrops_it(self):
        self.state.save_tasks({"goal": "", "tasks": [task()]})
        code, out = self.run_cli("task", "split", "cccc", "--part", "раз",
                                 "--part", "два", "--acceptance", ITEM.upper())
        self.assertEqual(code, 0, out)
        for part in self.state.load_tasks()["tasks"][1:]:
            self.assertNotIn("dropped_acceptance", part)


if __name__ == "__main__":
    unittest.main()
