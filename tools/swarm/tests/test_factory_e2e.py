#!/usr/bin/env python3
"""FAC-010: весь путь фабрики офлайн — исполнитель opencode, настоящий гейт,
ревью, подтверждение, коммит. Подменены только бинари `opencode` и `claude`
(в PATH) и endpoint OpenRouter (127.0.0.1)."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "swarm"))

import agents as ag  # noqa: E402
from tests.fake_openrouter import FakeOpenRouter, reply  # noqa: E402
from tests.test_budget_guard import RepoCase  # noqa: E402
from tests.test_engine_opencode import PRICE, SLUG, config  # noqa: E402

REVIEW, CONFIRM = "fake/review", "fake/confirm"
# Цена вызова фикстуры при PRICE*100: два шага по 0.12.
RUN_COST = 0.24
CLAUDE_COSTS = (0.11, 0.12, 0.13)

FAKE_CLAUDE = """
import json, os, pathlib, sys
out = pathlib.Path(os.environ["FAKE_OC_DIR"])
call = len(list(out.glob("claude-*.txt")))
(out / f"claude-{call}.txt").write_text(sys.stdin.read())
verdicts = json.loads((out / "verdicts.json").read_text())
item = verdicts[call]
if "refusal" in item:
    print(json.dumps(item["refusal"]))
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "structured_output": item["verdict"], "usage": {},
                  "total_cost_usd": item["cost"],
                  "terminal_reason": "completed"}))
"""


def verdict(kind="approve", findings=(), marks=None):
    out = {"verdict": kind, "findings": list(findings),
           "out_of_scope_notes": [],
           "analysis": "разобрал дифф целиком и сверил каждый пункт приёмки",
           "summary": "вердикт по диффу и пунктам приёмки"}
    if marks:
        out["acceptance"] = [
            {"id": key, "met": met, "evidence": evidence}
            for key, met, evidence in marks]
    return out


class Factory(RepoCase):
    def setUp(self):
        super().setUp()
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        (self.root / "test_calc.py").write_text(
            "import unittest\n\nimport calc\n\n\n"
            "class TestAdd(unittest.TestCase):\n    def test_add(self):\n"
            "        self.assertEqual(calc.add(1, 2), 3)\n")
        (self.root / ".gitignore").write_text("__pycache__/\n.swarm/\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "calc")
        self.state.save_tasks({"goal": "цель", "tasks": [{
            "id": "aaaa", "title": "Добавить mul", "status": "pending",
            "deps": [], "type": "feature",
            "paths": ["calc.py", "test_calc.py"],
            "acceptance": ["mul(3, 4) == 12", "есть тест на mul"]}]})

        tmp = pathlib.Path(tempfile.mkdtemp(prefix="factory-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.out = tmp
        (tmp / "opencode").symlink_to(HERE / "fake_opencode.py")
        (tmp / "claude").write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}")
        (tmp / "claude").chmod(0o755)
        dead = "http://127.0.0.1:9"  # всё, кроме фейка, наружу не выйдет
        patch = mock.patch.dict(os.environ, {
            "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
            "FAKE_OC_DIR": str(tmp), "FAKE_OC_SCENARIO": "success",
            "OPENROUTER_API_KEY": "dummy", "HTTP_PROXY": dead,
            "HTTPS_PROXY": dead, "http_proxy": dead, "https_proxy": dead,
            "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})
        patch.start()
        self.addCleanup(patch.stop)
        # Хелперы с ключом ходят в ollama.com.
        os.environ.pop("OLLAMA_API_KEY", None)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout

    def openrouter(self, *queue, code="allow", **extra):
        """(конфиг с ревью через фейковый OpenRouter, сам фейк)."""
        fake = FakeOpenRouter(*queue)
        self.addCleanup(fake.close)
        record = {"order": ["x"], "price": PRICE}
        return config(
            review_engine="openrouter", review_model=REVIEW,
            confirm_model=CONFIRM, **extra,
            openrouter={"code": code, "base_url": fake.url,
                        "models": {SLUG: record, REVIEW: record,
                                   CONFIRM: record}}), fake

    def run_loop(self, cfg):
        cfg["gate_command"] = [sys.executable, "-m", "unittest", "-q"]
        agents = ag.Agents(self.state, cfg)
        # Loop из той же копии модуля, что и исключения агентов.
        return agents.loop_mod.Loop(
            self.state, cfg, agents, ui=lambda *a: None).run()

    def calls(self, pattern):
        return sorted(self.out.glob(pattern))

    def task(self):
        return self.state.load_tasks()["tasks"][0]

    def rows(self, phase):
        text = self.state.metrics_path.read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines())
                if r.get("phase") == phase]


class TestFactory(Factory):
    def test_claude_review_rejects_then_approves_and_commits(self):
        finding = {"file": "test_calc.py", "severity": "major",
                   "category": "tests", "confidence": 1.0,
                   "issue": "на mul нет ни одного теста"}
        good = verdict(marks=[("A1", "yes", "calc.py:5"),
                              ("A2", "yes", "test_mul")])
        first = verdict("request_changes", [finding], [
            ("A1", "yes", "calc.py:5"), ("A2", "no", "")])
        (self.out / "verdicts.json").write_text(json.dumps([
            {"verdict": v, "cost": c}
            for v, c in zip((first, good, good), CLAUDE_COSTS, strict=True)]))
        cfg = config(review_engine="claude", acceptance_check=True)
        cfg["openrouter"]["models"][SLUG]["price"] = [p * 100 for p in PRICE]

        self.assertEqual(self.run_loop(cfg), {"aaaa": "done"})

        self.assertEqual(self.task()["status"], "done")
        prompts = self.calls("prompt-*.txt")
        self.assertEqual(len(prompts), 2)
        self.assertNotIn(finding["issue"], prompts[0].read_text())
        self.assertIn(finding["issue"], prompts[1].read_text())
        self.assertEqual(len(self.calls("claude-*.txt")), 3)
        self.assertEqual(self.git("rev-list", "--count", "HEAD").strip(), "3")
        self.assertIn("def mul", self.git("show", "HEAD:calc.py"))
        self.assertIn("def test_mul", self.git("show", "HEAD:test_calc.py"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(
            [m["met"] for m in self.task()["acceptance_marks"]],
            ["yes", "yes"])
        # Отметки исполнителя дошли: отчёт разобран целиком (FAC-019).
        journal = (self.state.dir / "log" / "run.jsonl").read_text("utf-8")
        self.assertNotIn("acceptance_undeclared",
                         [json.loads(x)["kind"] for x in journal.splitlines()])
        rows = self.rows("implement")
        self.assertEqual([r["engine"] for r in rows], ["opencode"] * 2)
        for row in rows:
            self.assertAlmostEqual(row["cost_usd"], RUN_COST)
        self.assertEqual(self.state.total_spend(),
                         round(2 * RUN_COST + sum(CLAUDE_COSTS), 2))

    def test_exhausted_claude_window_pauses_the_task(self):
        """Окно Claude кончилось на ревью: ожидание и пауза, не авария."""
        refusal = {"type": "result", "subtype": "success", "is_error": True,
                   "api_error_status": 429, "terminal_reason": "api_error",
                   "result": "You've hit your 5-hour limit · resets 3:20am",
                   "usage": {}, "total_cost_usd": 0}
        (self.out / "verdicts.json").write_text(
            json.dumps([{"refusal": refusal}] * 2))
        cfg = config(review_engine="claude", quota_backoff_s=[0])

        with self.assertRaisesRegex(Exception, "5-hour limit"):
            self.run_loop(cfg)

        self.assertEqual(self.task()["status"], "pending")
        self.assertTrue(self.task()["stash"])
        journal = (self.state.dir / "log" / "run.jsonl").read_text("utf-8")
        kinds = [json.loads(x)["kind"] for x in journal.splitlines()]
        self.assertIn("quota_wait", kinds)
        self.assertIn("quota_pause", kinds)
        self.assertNotIn("review_failed", kinds)

    def test_openrouter_review_uses_only_named_models_with_provider(self):
        approve = reply(("submit_verdict", verdict()))
        cfg, fake = self.openrouter(approve, approve)

        self.assertEqual(self.run_loop(cfg), {"aaaa": "done"})

        self.assertEqual(self.task()["status"], "done")
        self.assertEqual([b["model"] for b in fake.bodies], [REVIEW, CONFIRM])
        for body in fake.bodies:
            self.assertEqual(body["provider"]["order"], ["x"])
            self.assertIs(body["provider"]["allow_fallbacks"], False)
            self.assertEqual(body["provider"]["data_collection"], "deny")
        self.assertEqual(self.calls("claude-*.txt"), [])

    def test_code_deny_sends_nothing(self):
        cfg, fake = self.openrouter(code="deny")

        results = self.run_loop(cfg)

        self.assertNotEqual(results.get("aaaa"), "done")
        self.assertEqual((fake.bodies, fake.gets), ([], []))
        self.assertEqual(self.calls("prompt-*.txt"), [])
        self.assertEqual(self.calls("claude-*.txt"), [])
        self.assertIn('code = "allow"', self.task()["diagnosis"])

    def test_executor_401_keeps_the_task_and_its_rounds(self):
        os.environ["FAKE_OC_SCENARIO"] = "401"
        cfg = config(review_engine="claude", max_iterations=1)

        results = self.run_loop(cfg)

        self.assertEqual(results, {"_executor": "unavailable"})
        self.assertEqual(self.task()["status"], "pending")
        self.assertNotIn("iterations", self.task())
        self.assertEqual(len(self.calls("prompt-*.txt")), 1)
        self.assertEqual(self.calls("claude-*.txt"), [])
        self.assertNotIn("round_futile", self.state.journal_path.read_text())


if __name__ == "__main__":
    unittest.main()
