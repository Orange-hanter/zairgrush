#!/usr/bin/env python3
"""Бюджет прогона на OpenRouter (FAC-008): фейковый endpoint и opencode.

Прогоны идут настоящим CLI отдельным процессом: часть дефектов здесь —
про то, какая копия класса исключения досталась ролям, и внутри процесса
тестов этого не увидеть.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
for _dir in (HERE.parent / "swarm", HERE):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

import orclient  # noqa: E402
import spending  # noqa: E402
import state as state_mod  # noqa: E402
from fake_openrouter import FakeOpenRouter, reply  # noqa: E402

KEY = "testkey-0123456789abcdef"
EXEC = "deepseek/flash"
JUDGE = "mistralai/judge"
VERDICT = {"verdict": "approve", "findings": [], "out_of_scope_notes": [],
           "analysis": "разобрал дифф целиком, замечаний по существу не нашлось",
           "summary": "работа соответствует спецификации"}
CAPS = {"total_budget_usd": 5.0, "executor_budget_usd": 1.0,
        "review_budget_usd": 1.0}
FIXTURES = HERE / "fixtures" / "opencode"


def key_reply(usage=0.0, limit=100.0, remaining=100.0):
    return {"data": {"label": "sk-or-v1-abc", "usage": usage, "limit": limit,
                     "limit_remaining": remaining}}


class Stand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = pathlib.Path(tmp.name).resolve()
        self.root, self.bin = base / "repo", base / "bin"
        self.root.mkdir()
        self.bin.mkdir()
        self.fake = FakeOpenRouter()
        self.addCleanup(self.fake.close)
        self.env = {**os.environ, "OPENROUTER_API_KEY": KEY,
                    "no_proxy": "127.0.0.1",
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@t"]):
            self.git(*args)
        (self.root / "a.py").write_text("x = 1\n")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, check=True,
                       capture_output=True)

    def stand(self, drop=(), **extra):
        top = {**CAPS, "gate_command": ["true"], "confirmations": 1,
               "executor_engine": "opencode", "executor_model": EXEC,
               "review_engine": "openrouter", "review_model": JUDGE, **extra}
        lines = [f"{k} = {json.dumps(v)}" for k, v in top.items()
                 if k not in drop]
        lines += ["[openrouter]", 'code = "allow"',
                  f"base_url = {json.dumps(self.fake.url)}"]
        for slug in (EXEC, JUDGE, "deepseek/pro"):
            lines += [f'[openrouter.models."{slug}"]', 'order = ["host/x"]',
                      "price = [0.0, 0.0, 0.0]"]
        (self.root / "swarm.toml").write_text("\n".join(lines) + "\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.state = state_mod.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": [
            {"id": "aaaa", "title": "задача", "status": "pending",
             "deps": [], "type": "feature", "paths": ["a.py"]}]})

    def opencode(self, fixture):
        """Подставной `opencode`: правит a.py и отдаёт фикстуру."""
        stream = self.bin / "out"
        stream.write_text((FIXTURES / fixture[0]).read_text().replace(*fixture[1:])
                          if len(fixture) > 1
                          else (FIXTURES / fixture[0]).read_text())
        script = self.bin / "opencode"
        script.write_text(
            "#!/bin/sh\n"
            '[ "$1" = --version ] && { echo 1.16.2; exit 0; }\n'
            f'echo "x = 2" > "{self.root}/a.py"\n'
            f'cat "{stream}"\n')
        script.chmod(0o755)

    def swarm(self, *args):
        done = subprocess.run(
            [sys.executable, "-B", str(HERE.parent / "swarm" / "cli.py"),
             "--root", str(self.root), *args],
            env=self.env, capture_output=True, text=True, timeout=120,
            check=False)
        self.assertNotIn(KEY, done.stdout + done.stderr)
        return done.returncode, done.stdout + done.stderr

    def journal(self, kind):
        path = self.state.journal_path
        rows = [json.loads(x) for x in path.read_text().splitlines()] \
            if path.exists() else []
        return [r for r in rows if r["kind"] == kind]

    def task_status(self):
        return self.state.load_tasks()["tasks"][0]["status"]


class TestPreflight(Stand):
    def test_stand_without_caps_does_not_start(self):
        for cap in ("total_budget_usd", "executor_budget_usd",
                    "review_budget_usd"):
            with self.subTest(cap=cap):
                self.setUp()
                self.stand(drop=(cap,))
                code, out = self.swarm("run")
                self.assertEqual(code, 2, out)
                self.assertIn(f"в swarm.toml: {cap}", out)
                self.assertEqual((self.fake.gets, self.fake.bodies), ([], []))

    def test_pure_function(self):
        self.assertEqual(spending.openrouter_preflight({}), [])
        self.assertEqual(spending.openrouter_preflight(
            {"review_engine": "claude", "spending": "capped"}), [])
        self.assertEqual(
            spending.openrouter_preflight({"executor_engine": "opencode"}),
            ["total_budget_usd", "executor_budget_usd"])
        self.assertEqual(
            spending.openrouter_preflight({"executor_model": "opencode:a/b"}),
            ["total_budget_usd", "executor_budget_usd"])
        for key in spending.OPENROUTER_REVIEW_KEYS:
            self.assertEqual(
                spending.openrouter_preflight({key: "openrouter",
                                               "total_budget_usd": 1,
                                               "review_budget_usd": 0}),
                ["review_budget_usd"], key)

    def test_stand_without_openrouter_roles_asks_nothing(self):
        self.stand(executor_engine="claude", executor_model="m",
                   review_engine="claude",
                   drop=("total_budget_usd", "executor_budget_usd",
                         "review_budget_usd"))
        script = self.bin / "claude"
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o755)
        code, out = self.swarm("run")
        self.assertNotEqual(code, 2, out)
        self.assertIn("=== aaaa", out)
        self.assertEqual(self.fake.gets, [])


class TestUnknownCost(Stand):
    def test_two_unknown_calls_count_at_their_caps(self):
        self.stand()
        for _ in range(2):
            self.state.metric(task="aaaa", phase="review", cost_unknown=True,
                              cost_cap=0.4)
        self.assertEqual(self.state.total_spend(), 0.8)
        with self.assertRaises(spending.BudgetExhaustedError):
            spending.guard({"total_budget_usd": 0.7}, self.state)
        event = self.journal("cost_unknown")[0]
        self.assertEqual((event["task"], event["phase"], event["cap"]),
                         ("aaaa", "review", 0.4))

    def test_estimate_and_cap_are_not_added(self):
        cost = state_mod.row_cost
        unknown = {"cost_unknown": True, "cost_cap": 0.4}
        self.assertEqual(cost({**unknown, "cost_usd": 0.1}), 0.4)
        self.assertEqual(cost({**unknown, "cost_usd": 0.9}), 0.9)
        self.assertEqual(cost({"cost_usd": 0.1, "cost_cap": 0.4}), 0.1)
        # money_bin: потолка нет — остаётся оценка, а без неё ноль.
        self.assertEqual(cost({"cost_unknown": True, "cost_cap": None,
                               "cost_usd": 0.1}), 0.1)
        self.assertEqual(cost({"cost_unknown": True, "cost_cap": None}), 0.0)


class TestKey(Stand):
    def run_402(self):
        self.stand()
        self.opencode(("error-401.jsonl", "401", "402"))
        return self.swarm("run")

    def test_small_remainder_refuses_to_start(self):
        self.fake.keys = [key_reply(remaining=1.0)]
        code, out = self.run_402()
        self.assertEqual(code, 2, out)
        self.assertIn("$1.0 меньше остатка бюджета прогона $5.0", out)
        self.assertEqual(self.fake.gets, ["/v1/key"])
        self.assertEqual(self.task_status(), "pending")

    def run_with_claude_review(self, remaining):
        self.fake.keys = [key_reply(remaining=remaining)]
        self.stand(review_engine="claude", review_model="opus")
        self.opencode(("error-401.jsonl", "401", "402"))
        return self.swarm("run")

    def test_claude_review_does_not_need_the_key(self):
        """Бюджет прогона включает ревью Claude, ключ его не оплачивает."""
        code, out = self.run_with_claude_review(2.0)
        self.assertEqual(code, 12, out)
        self.assertIn("ключ может кончиться раньше", out)

    def test_key_must_cover_one_executor_call(self):
        code, out = self.run_with_claude_review(0.5)
        self.assertEqual(code, 2, out)
        self.assertIn("$0.5 меньше потолка одного вызова $1.0", out)
        self.assertEqual(self.task_status(), "pending")

    def test_unlimited_key_warns_and_starts(self):
        self.fake.keys = [key_reply(limit=None, remaining=None)]
        code, out = self.run_402()
        self.assertIn("ключ без лимита: предел только счётчик петли", out)
        self.assertEqual(code, 12, out)
        self.assertIsNone(self.journal("openrouter_key")[0]["limit"])

    def test_failed_request_warns_and_starts(self):
        self.fake.keys = [(500, {"error": {"message": f"boom {KEY}"}}, {})]
        code, out = self.run_402()
        self.assertIn("ключ OpenRouter не проверен", out)
        self.assertIn("Traceback", out + "".join(
            p.read_text() for p in self.state.dir.rglob("diag.jsonl")))
        self.assertEqual(code, 12, out)

    def test_key_info_returns_three_fields(self):
        self.fake.keys = [key_reply(1.5, 10, -0.5)]
        self.assertEqual(orclient.key_info(self.fake.url, KEY),
                         {"usage": 1.5, "limit": 10, "limit_remaining": -0.5})


class TestCreditExhausted(Stand):
    def assert_budget_stop(self, code, out, role):
        self.assertEqual(code, 12, out)
        self.assertIn("КРЕДИТ OpenRouter ИСЧЕРПАН", out)
        self.assertEqual(self.task_status(), "pending")
        event = self.journal("budget_exhausted")[0]
        self.assertEqual(event["why"], "openrouter_credit", role)
        self.assertEqual(self.journal("task_crashed"), [])

    def test_402_in_the_executor_round(self):
        self.stand()
        self.opencode(("error-401.jsonl", "401", "402"))
        self.fake.keys = [key_reply()]
        self.assert_budget_stop(*self.swarm("run"), "executor")
        self.assertEqual(self.fake.bodies, [])

    def test_402_in_review(self):
        self.stand()
        self.opencode(("success.jsonl",))
        self.fake.keys = [key_reply()]
        self.fake.queue = [(402, {}, {})]
        self.assert_budget_stop(*self.swarm("run"), "review")
        self.assertIsNotNone(self.journal("budget_exhausted")[0]["stash"])


class TestReconcile(Stand):
    def reconcile(self, command, spent):
        self.stand()
        self.opencode(("success.jsonl",))
        self.fake.keys = [key_reply(2.0), key_reply(2.0 + spent)]
        self.fake.queue = [reply(("submit_verdict", VERDICT), cost=0.70)]
        code, out = self.swarm(command)
        self.assertEqual(code, 0, out)
        event = self.journal("spend_reconciled")[0]
        self.assertEqual((event["journal"], event["key"]), (0.7, spent))
        return event, self.swarm("report")[1]

    def test_drift_is_reported(self):
        event, report = self.reconcile("run", 1.0)
        self.assertEqual(event["drift"], 0.3)
        self.assertIn("ВНИМАНИЕ, расход расходится", report)
        self.assertIn("даст ложное расхождение", report)

    def test_small_drift_is_silent(self):
        _event, report = self.reconcile("go", 0.72)
        self.assertIn("сверка расхода", report)
        self.assertNotIn("расход расходится", report)


class TestDoctorLive(Stand):
    def test_one_tiny_request_per_model(self):
        self.stand(confirm_model=JUDGE)
        ok = {**reply(content="p", cost=0.000001), "provider": "Host"}
        self.fake.queue = [ok, ok]
        _code, out = self.swarm("doctor", "--live")
        self.assertEqual([b["model"] for b in self.fake.bodies], [EXEC, JUDGE])
        for body in self.fake.bodies:
            self.assertEqual(body["max_tokens"], 1)
            self.assertEqual(body["provider"]["order"], ["host/x"])
            self.assertEqual(body["messages"],
                             [{"role": "user", "content": "ping"}])
        self.assertIn(f"{JUDGE} провайдер Host, usage.cost 1e-06", out)
        self.assertNotIn("того же семейства", out)

    def test_without_the_flag_nothing_is_sent(self):
        self.stand()
        self.swarm("doctor")
        self.assertEqual((self.fake.bodies, self.fake.gets), ([], []))

    def test_data_policy_and_same_family(self):
        self.stand(review_model="deepseek/pro")
        text = "No endpoints found matching your data policy"
        self.fake.queue = [(404, {"error": {"message": text}}, {})] * 2
        code, out = self.swarm("doctor", "--live")
        self.assertEqual(code, 1)
        self.assertIn("data_collection/zdr исключают закреплённого провайдера "
                      "host/x", out)
        self.assertIn("[ПРОБЛ] deepseek/pro верификатор того же семейства", out)


if __name__ == "__main__":
    unittest.main()
