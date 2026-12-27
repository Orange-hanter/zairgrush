#!/usr/bin/env python3
"""Ступени исполнителя и запасная модель ревью (RSF-004)."""
import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"
for _dir in (ROOT_DIR, pathlib.Path(__file__).resolve().parent):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from test_review_failure import patch_claude_popen  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load("state")
lp = _load("loop")
ag = _load("agents")
cli = _load("cli")
clirun = _load("clirun")
engines = sys.modules["engines"]
ladder = _load("ladder")
spending = sys.modules["spending"]
orconfig = sys.modules["orconfig"]

ANALYSIS = "разобрал дифф целиком, выводы подробно изложены здесь"
SUMMARY = "итог разбора работы по задаче"
APPROVE = {"verdict": "approve", "findings": [], "analysis": ANALYSIS,
           "summary": SUMMARY}
FINDING = {"severity": "major", "category": "correctness", "issue": "не то"}
CHANGES = {**APPROVE, "verdict": "request_changes", "findings": [FINDING]}
BLOCKED = {**CHANGES, "verdict": "blocked"}
DONE = {"status": "done", "summary": "сделано"}


class RepoCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@t"]):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        (self.root / "mod.py").write_text("x = 0\n")
        (self.root / ".gitignore").write_text(".swarm/\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.root,
                       check=True)
        self.state = st.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})

    def events(self, kind):
        path = self.state.journal_path
        rows = map(json.loads, path.read_text(encoding="utf-8").splitlines())
        return [r for r in rows if r["kind"] == kind]


class FakeAgents:
    """Исполнитель и ревьюер по сценарию; строка в отчёте — причина отказа."""

    def __init__(self, root, config, reports, verdicts):
        self.root, self.config = root, config
        self.reports, self.verdicts = list(reports), list(verdicts)
        self.calls, self.feedback = [], []
        self.last_implement_failure = None
        self.last_review_failure = None
        self.writes = 0

    def implement(self, task, feedback, iteration):
        self.calls.append(engines.resolve(self.config, task))
        self.feedback.append(feedback)
        report = self.reports.pop(0) if self.reports else DONE
        if isinstance(report, str):
            self.last_implement_failure = {"reason": report, "wall_s": 100}
            return None
        self.writes += 1
        name = report.get("file", "mod.py")
        (self.root / name).write_text(report.get("body", f"x = {self.writes}\n"))
        return report

    def review(self, task, tail, iteration, confirming=False):
        verdict = self.verdicts.pop(0) if self.verdicts else APPROVE
        if isinstance(verdict, Exception):
            raise verdict
        return verdict

    def commit_message(self, task, diff):
        return "m"


class LoopCase(RepoCase):
    def run_queue(self, reports=(), verdicts=(), tasks=("t1",), extra=None,
                  **config):
        cfg = {"gate_command": ["true"], "confirmations": 1,
               "executor_model": "kimi:base", "executor_ladder": ["claude:sonnet"],
               **config}
        rows = [{"id": t, "title": t, "spec": "s", "acceptance": ["ок"],
                 "paths": ["mod.py"], "status": "pending", **(extra or {})}
                for t in tasks]
        self.state.save_tasks({"goal": "цель", "tasks": rows})
        self.agents = FakeAgents(self.root, cfg, reports, verdicts)
        self.loop = lp.Loop(self.state, cfg, self.agents)
        with contextlib.redirect_stdout(io.StringIO()):
            return [self.loop.run_task(dict(t)) for t in rows]

    def engines_used(self):
        return [f"{e}:{m}" for e, m in self.agents.calls]


BASE, RUNG = "kimi:base", "claude:sonnet"


class TestLadderLoop(LoopCase):
    def test_max_rounds_switches_and_task_closes(self):
        got = self.run_queue(
            verdicts=[CHANGES, CHANGES, APPROVE], max_iterations=1,
            extra={"executor_model": "kimi:field"},
            experiments={"skeleton": True})
        self.assertEqual(got, ["done"])
        self.assertEqual(self.engines_used(), ["kimi:field", RUNG, RUNG])
        row = self.events("executor_escalated")[0]
        self.assertEqual((row["from"], row["to"], row["why"], row["round"]),
                         ("kimi:field", RUNG, "max_rounds", 1))
        fed = self.agents.feedback[1]
        self.assertIn("previous executor did not converge", fed["note"])
        self.assertEqual(fed["findings"], [FINDING])

    def test_nonconvergence_switches(self):
        got = self.run_queue(verdicts=[CHANGES, CHANGES], max_iterations=5)
        self.assertEqual(got, ["done"])
        self.assertEqual(self.engines_used(), [BASE, BASE, RUNG])
        self.assertEqual(self.events("executor_escalated")[0]["why"],
                         "nonconvergent")

    def test_red_gate_exhaustion_switches(self):
        got = self.run_queue(
            reports=[{**DONE, "body": "bad\n"}], max_iterations=1,
            gate_command=["sh", "-c", "! grep -q bad mod.py"])
        self.assertEqual(got, ["done"])
        self.assertEqual(self.engines_used(), [BASE, RUNG])
        self.assertIn("gate-1.log", self.agents.feedback[1]["tests"])

    def test_two_executor_failures_in_a_row_switch(self):
        for reason in ("no_report", "silence"):
            with self.subTest(reason=reason):
                got = self.run_queue(reports=[reason, reason])
                self.assertEqual(got, ["done"])
                self.assertEqual(self.engines_used(), [BASE, BASE, RUNG])

    def test_last_findings_survive_executor_failures(self):
        self.run_queue(reports=[DONE, "crash", "crash"], verdicts=[CHANGES],
                       max_iterations=5)
        self.assertEqual(self.agents.feedback[-1]["findings"], [FINDING])

    def test_futile_limit_with_executor_failure_last_switches(self):
        self.run_queue(reports=["no_report"], max_futile_rounds=1)
        self.assertEqual(self.engines_used(), [BASE, RUNG])

    def test_rung_is_used_once(self):
        got = self.run_queue(verdicts=[CHANGES] * 5, max_iterations=1,
                             ladder_rounds=1)
        self.assertEqual(got, ["blocked"])
        self.assertEqual(self.engines_used(), [BASE, RUNG])
        self.assertEqual(len(self.events("executor_escalated")), 1)
        self.assertEqual(self.state.questions()[0]["qkind"], "escalate_max")

    def test_rung_gets_ladder_rounds(self):
        other = {**CHANGES, "findings": [{**FINDING, "category": "tests"}]}
        self.run_queue(verdicts=[CHANGES, CHANGES, other, CHANGES],
                       max_iterations=1, ladder_rounds=3)
        self.assertEqual(self.engines_used(), [BASE, RUNG, RUNG, RUNG])

    def test_what_does_not_switch(self):
        dispute = {"status": "dispute", "summary": "спор"}
        stray = {**DONE, "file": "stray.py"}
        cases = {
            "blocked": {"verdicts": [BLOCKED]},
            "dispute": {"reports": [dispute]},
            "scope": {"reports": [stray, stray], "max_futile_rounds": 2},
            "money": {"reports": ["budget_exhausted"] * 2,
                      "max_futile_rounds": 2},
            "apart": {"reports": ["no_report", DONE, "no_report"],
                      "verdicts": [CHANGES], "max_iterations": 5},
        }
        for name, case in cases.items():
            with self.subTest(name=name):
                before = len(self.events("executor_escalated")) if (
                    self.state.journal_path.exists()) else 0
                self.run_queue(**case)
                self.assertEqual(len(self.events("executor_escalated")), before)
                self.assertNotIn(RUNG, self.engines_used())

    def test_next_task_starts_with_the_base_executor(self):
        got = self.run_queue(verdicts=[CHANGES, APPROVE, APPROVE],
                             tasks=("t1", "t2"), max_iterations=1)
        self.assertEqual(got, ["done", "done"])
        self.assertEqual(self.engines_used(), [BASE, RUNG, BASE])
        self.assertEqual(self.agents.config["executor_model"], BASE)
        self.assertEqual(self.loop.config["executor_model"], BASE)

    def test_review_channel_failure_does_not_spend_rounds(self):
        quota = lp.QuotaExceededError("quota")
        got = self.run_queue(verdicts=[quota, APPROVE], max_iterations=1,
                             quota_backoff_s=[0])
        self.assertEqual(got, ["done"])
        self.assertEqual(self.events("executor_escalated"), [])


class TestLadderConfig(unittest.TestCase):
    def test_bad_shapes_are_refused(self):
        for bad in ("claude:sonnet", [1], ["sonnet"], ["claude:"],
                    ["nope:x"], [""]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as cm:
                    ladder.rungs({"executor_ladder": bad})
                self.assertIn("executor_ladder", str(cm.exception))
        for bad in (0, "2", True, 1.5):
            with self.subTest(rounds=bad), self.assertRaises(ValueError):
                ladder.rounds({"ladder_rounds": bad})

    def test_preflight_refuses_bad_keys(self):
        for bad in ({"executor_ladder": ["sonnet"]}, {"ladder_rounds": 0},
                    {"review_fallback_model": 5}):
            with self.subTest(bad=bad):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertFalse(clirun._engine_preflight(bad))
                self.assertIn(next(iter(bad)), err.getvalue())
                self.assertIn(next(iter(bad)), cli.KNOWN_CONFIG_KEYS)

    def test_opencode_rung_needs_caps(self):
        missing = spending.openrouter_preflight(
            {"executor_ladder": ["opencode:v/m"]})
        self.assertEqual(missing, ["total_budget_usd", "executor_budget_usd"])

    def test_openrouter_fallback_must_be_in_the_catalogue(self):
        problems = orconfig.validate(
            {"review_engine": "openrouter", "review_model": "a",
             "review_fallback_model": "b",
             "openrouter": {"models": {"a": {"order": ["h"],
                                             "price": [1, 1, 1]}}}})
        self.assertIn('review: модели "b" нет в [openrouter.models]', problems)


SAFEGUARD = {"is_error": True, "terminal_reason": "api_error",
             "result": "Opus safeguards flagged this message"}
DENIED = {"is_error": True, "api_error_status": 401,
          "result": "Failed to authenticate. API Error: 401"}
ZERO_403 = {"is_error": True, "api_error_status": 403,
            "result": "Failed to authenticate. API Error: 403"}
GOOD = {"structured_output": APPROVE, "total_cost_usd": 0.1}
JUNK = {"structured_output": {"verdict": "мусор"}}


class TestReviewFallback(RepoCase):
    TASK = {"id": "t1", "title": "t", "spec": "s", "acceptance": ["ок"],
            "paths": ["mod.py"], "type": "feature"}

    def review(self, *replies, fallback="spare"):
        (self.root / "mod.py").write_text("x = 1\n")
        config = {"review_model": "main"}
        if fallback:
            config["review_fallback_model"] = fallback
        self.agents = ag.Agents(self.state, config)
        self.models = []

        def reply(argv):
            self.models.append(argv[argv.index("--model") + 1])
            return replies[len(self.models) - 1]

        patch_claude_popen(self, reply)
        return self.agents.review(dict(self.TASK), "OK", 1)

    def test_safeguard_is_retried_then_goes_to_the_spare(self):
        self.assertEqual(self.review(SAFEGUARD, SAFEGUARD, GOOD), APPROVE)
        self.assertEqual(self.models, ["main", "main", "spare"])
        row = self.events("review_fallback")[0]
        self.assertEqual((row["from"], row["to"], row["why"], row["round"]),
                         ("main", "spare", "safeguard", 1))

    def test_three_refusals_give_a_diagnosis(self):
        self.assertIsNone(self.review(SAFEGUARD, SAFEGUARD, SAFEGUARD))
        self.assertEqual(self.models, ["main", "main", "spare"])
        self.assertEqual(self.agents.last_review_failure, "safeguard")
        self.assertIn("safeguard",
                      self.agents.loop_mod.REVIEW_DIAGNOSIS["safeguard"])

    def test_invalid_verdict_never_calls_the_spare(self):
        self.assertIsNone(self.review(JUNK, JUNK))
        self.assertEqual(self.models, ["main", "main"])

    def test_denied_model_is_not_retried(self):
        self.assertEqual(self.review(DENIED, GOOD), APPROVE)
        self.assertEqual(self.models, ["main", "spare"])

    def test_denied_model_is_named(self):
        self.assertIsNone(self.review(DENIED, fallback=None))
        self.assertEqual(self.models, ["main"])
        self.assertEqual(self.agents.last_review_failure, "auth")
        self.assertIn("модель недоступна: main",
                      self.agents.loop_mod.REVIEW_DIAGNOSIS["auth"])

    def test_zero_work_403(self):
        with self.assertRaises(Exception) as cm:
            self.review(ZERO_403, fallback=None)
        self.assertEqual(type(cm.exception).__name__, "QuotaExceededError")
        self.assertEqual(self.review(ZERO_403, GOOD), APPROVE)
        self.assertEqual(self.models, ["main", "spare"])


if __name__ == "__main__":
    unittest.main()
