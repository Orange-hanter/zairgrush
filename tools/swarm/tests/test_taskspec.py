#!/usr/bin/env python3
"""Постановка задачи (FAC-015): карта всего репозитория, план из файла,
сверка ссылок на код. Модель не вызывается."""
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
taskspec = planner.taskspec

GATE = [sys.executable, "-c", "print('гейт прошёл')"]


def task(**kw):
    t = {"id": "cccc", "title": "t", "type": "feature", "milestone": "M",
         "gate": "full", "paths": ["src/app.ts"], "test_module": "t",
         "spec": "правка в src/app.ts:2", "acceptance": ["ok"], "deps": [],
         "status": "pending"}
    t.update(kw)
    return t


def diff(*bodies, op="add"):
    return {"analysis": "a", "summary": "s", "ops": [
        {"op": op, "id": b.get("id", "cccc"), "task": b, "reason": "r"}
        for b in bodies]}


class Repo(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.write("src/app.ts", "a\nb\nc\n")
        self.write("src/deep/util.ts", "x\n")
        self.write("app/(group)/[id]/page.ts", "x\n")
        self.write(".gitignore", "secret/\n.swarm/\n")
        self.write("secret/key.ts", "k\n")
        self.state = cli.state_mod.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main(["--root", str(self.root), *argv])
        return code, buf.getvalue()

    def queue(self):
        return self.state.load_tasks()["tasks"]


class TestMap(Repo):
    def test_typescript_repository_is_visible(self):
        files, _ = planner.repo_map(self.root, GATE, None)
        self.assertEqual(files.splitlines(),
                         [".gitignore", "app/(group)/[id]/page.ts",
                          "src/app.ts", "src/deep/util.ts"])

    def test_deleted_file_is_not_listed(self):
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        (self.root / "src/deep/util.ts").unlink()
        self.assertNotIn("src/deep/util.ts", taskspec.files(self.root))

    def test_suite_state_comes_from_the_gate(self):
        _, suite = planner.repo_map(self.root, GATE, None)
        self.assertEqual(suite, "код 0: гейт прошёл")
        _, suite = planner.repo_map(self.root, ["нет-такой-команды"], None)
        self.assertIn("неизвестно", suite)

    def test_huge_listing_collapses_to_directories(self):
        names = [f"src/m{i % 7}/f{i}.ts" for i in range(50)]
        with mock.patch.object(taskspec, "MAX_FILES", 10):
            text = taskspec.listing(names)
        self.assertIn("файлов 50", text)
        self.assertIn("src/m0/ — 8", text)
        self.assertNotIn("f1.ts", text)

    def test_cli_hands_both_to_the_planner(self):
        (self.root / "swarm.toml").write_text(
            f"gate_command = {json.dumps(GATE, ensure_ascii=False)}\n",
            encoding="utf-8")
        real, prompts = subprocess.run, []

        def fake(argv, **kw):
            if argv[0] != "claude":
                return real(argv, **kw)
            prompts.append(kw["input"])
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"structured_output": diff(task())}), "")

        with mock.patch.object(subprocess, "run", fake):
            code, out = self.run_cli("plan", "--goal", "цель")
        self.assertEqual(code, 0, out)
        self.assertIn("src/app.ts", prompts[0])
        self.assertIn("гейт прошёл", prompts[0])


class TestRule(unittest.TestCase):
    def test_both_prompts_carry_the_rule(self):
        for text in (planner.plan_prompt("цель", [], "f", "ok"),
                     planner.replan_prompt(task(), "", [], "f", "ok")):
            self.assertIn(taskspec.SPEC_RULE, text)


class TestRefs(Repo):
    def errors(self, *bodies, tasks=(), op="add"):
        return taskspec.ref_errors(diff(*bodies, op=op), list(tasks),
                                   self.root)

    def test_true_references(self):
        for text in ("src/app.ts:3", "`src/app.ts:1-3`", "util.ts:1",
                     "см. (src/app.ts:2).", "[src/app.ts:2]",
                     "app/(group)/[id]/page.ts:1"):
            with self.subTest(text):
                self.assertEqual(self.errors(task(spec=text)), [])

    def test_false_references_are_named(self):
        for text, why in (("src/app.ts:4", "3 строк"),
                          ("src/app.ts:2-9", "3 строк"),
                          ("src/app.ts:0", "считаются с 1"),
                          ("src/app.ts:3-1", "раньше начала"),
                          ("src/none.ts:1", "нет"), ("none.ts:1", "нет"),
                          ("../out.ts:1", "вне репозитория")):
            with self.subTest(text):
                (err,) = self.errors(task(spec=text))
                self.assertIn("cccc", err)
                self.assertIn(why, err)

    def test_acceptance_and_update_are_checked(self):
        self.assertTrue(self.errors(task(spec="", acceptance=["src/x.ts:1"])))
        self.assertTrue(self.errors({"spec": "src/x.ts:1"}, op="update"))

    def test_not_references(self):
        for text in ("db.local:5432", "http://h.dev/a.ts:3", "10:30",
                     "v1.2:3", "python -m a.b:c"):
            with self.subTest(text):
                self.assertEqual(self.errors(task(spec=text)), [])

    def test_file_created_by_the_plan_is_allowed(self):
        body = task(spec="src/new.ts:1")
        self.assertTrue(self.errors(body))
        neighbour = task(id="dddd", paths=["src/new.ts"], spec="s")
        self.assertEqual(self.errors(body, neighbour), [])
        self.assertEqual(self.errors(body, tasks=[neighbour]), [])

    def test_wrong_reference_goes_to_the_retry(self):
        answers = [diff(task(spec="src/app.ts:99")), diff(task())]
        prompts = []

        def fake(prompt, *_a, **_kw):
            prompts.append(prompt)
            return answers.pop(0), None

        with mock.patch.object(planner, "call_planner", fake):
            got, errs, _ = planner.plan_with_retry(
                "П", "plan", [], root=self.root, ui=lambda _s: None)
        self.assertEqual(errs, [])
        self.assertEqual(got["ops"][0]["task"]["spec"], task()["spec"])
        self.assertIn("src/app.ts:99", prompts[1])


class TestPlanFromFile(Repo):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(
            planner, "call_planner", side_effect=AssertionError("модель"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, value, *extra):
        path = self.root / ".swarm" / "plan.json"
        path.write_text(value if isinstance(value, str)
                        else json.dumps(value), encoding="utf-8")
        return self.run_cli("plan", "--from", str(path), *extra)

    def test_valid_plan_is_applied(self):
        code, out = self.plan(diff(task(source_ref="PBR-075")),
                              "--goal", "новая")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.queue()[0]["source_ref"], "PBR-075")
        self.assertEqual(self.state.load_tasks()["goal"], "новая")

    def test_dry_run_changes_nothing(self):
        code, out = self.plan(diff(task()), "--dry-run")
        self.assertEqual((code, self.queue()), (0, []), out)

    def test_bad_plans_are_rejected(self):
        for value, needle in (
                (diff(task(spec="src/app.ts:99")), "src/app.ts:99"),
                (diff(task(paths="src/app.ts")), "paths"),
                (diff(task(paths=[])), "пустой paths"),
                (diff(task(spec=" ")), "пустой spec"),
                (diff(task(type="feat")), "type"),
                (diff(task(title=5)), "title"),
                (diff(task(speс="кириллица")), "неизвестное поле"),
                (diff(task(deps=["zzzz"])), "zzzz"),
                ([], "дифф не объект"), ("{", "не читается")):
            with self.subTest(needle):
                code, out = self.plan(value)
                self.assertEqual((code, self.queue()), (2, []), out)
                self.assertIn(needle, out)
                self.assertNotIn("вопрос оператору", out)

    def test_missing_file_and_missing_goal(self):
        self.assertEqual(self.run_cli("plan", "--from", "нет.json")[0], 2)
        self.assertEqual(self.run_cli("plan")[0], 2)

    def test_statement_without_facts_is_flagged(self):
        _, out = self.plan(diff(task(spec="сделать хорошо")), "--dry-run")
        self.assertIn("⚠ постановка", out)
        _, out = self.plan(diff(task()), "--dry-run")
        self.assertNotIn("⚠ постановка", out)


if __name__ == "__main__":
    unittest.main()
