#!/usr/bin/env python3
"""Ревью через OpenRouter (FAC-002): фейковый endpoint, ни одного платного вызова."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"
for _dir in (ROOT_DIR, pathlib.Path(__file__).resolve().parent):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

from fake_openrouter import FakeOpenRouter, reply  # noqa: E402


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load("state")
lp = _load("loop")
ag = _load("agents")

KEY = "testkey-0123456789abcdef"
SLUG = "vendor/model-1"
OTHER = "vendor/model-2"
TOKEN_SAMPLE = "ghp_" + "abcdefghijklmnopqrstuvwxyz012345"  # не настоящий
TASK = {"id": "t1", "title": "t", "spec": "s", "acceptance": ["ок"],
        "paths": ["mod.py"], "type": "feature"}
VERDICT = {"verdict": "approve", "findings": [], "out_of_scope_notes": [],
           "analysis": "разобрал дифф целиком, замечаний по существу не нашлось",
           "summary": "работа соответствует спецификации"}


def submit(verdict=VERDICT, **kwargs):
    return reply(("submit_verdict", verdict), **kwargs)


class RepoCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve() / "repo"
        self.root.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@t"]):
            self.git(*args)
        (self.root / "mod.py").write_text("def f():\n    return 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()


class ReviewCase(RepoCase):
    def setUp(self):
        super().setUp()
        (self.root / "mod.py").write_text("def f():\n    return 2\n")
        self.state = st.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})
        patcher = mock.patch.dict(
            os.environ, {"OPENROUTER_API_KEY": KEY, "no_proxy": "127.0.0.1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        real = subprocess.Popen

        def no_claude(argv, *args, **kwargs):
            if argv and argv[0] == "claude":
                raise AssertionError("тест не имеет права звать claude")
            return real(argv, *args, **kwargs)

        popen = mock.patch.object(subprocess, "Popen", no_claude)
        popen.start()
        self.addCleanup(popen.stop)

    def agents(self, *queue, table=None, **top):
        self.fake = FakeOpenRouter(*queue)
        self.addCleanup(self.fake.close)
        record = {"order": ["host"], "price": [1000.0, 2000.0, 500.0],
                  "max_tokens": 100}
        config = {"review_engine": "openrouter", "review_model": SLUG,
                  "openrouter": {"code": "allow", "base_url": self.fake.url,
                                 "models": {SLUG: record, OTHER: record},
                                 **(table or {})},
                  **top}
        return ag.Agents(self.state, config)

    def rows(self):
        text = self.state.metrics_path.read_text(encoding="utf-8")
        return [r for r in map(json.loads, text.splitlines())
                if r.get("phase") == "review"]


class TestReview(ReviewCase):
    def test_tools_then_verdict(self):
        agents = self.agents(
            reply(("read_file", {"path": "mod.py"})),
            reply(("grep", {"pattern": "return \\d"})),
            submit())
        self.assertEqual(agents.review(dict(TASK), "OK", 1), VERDICT)
        self.assertEqual(len(self.fake.bodies), 3)
        for body in self.fake.bodies:
            self.assertEqual(body["model"], SLUG)
            self.assertEqual(body["provider"]["order"], ["host"])
            self.assertEqual(body["provider"]["data_collection"], "deny")
            self.assertEqual(body["usage"], {"include": True})
            self.assertEqual(body["max_tokens"], 100)
        messages = self.fake.bodies[2]["messages"]
        self.assertIn("return 2", messages[3]["content"])
        self.assertIn("mod.py:2", messages[5]["content"])
        names = [t["function"]["name"] for t in self.fake.bodies[0]["tools"]]
        self.assertNotIn("git_show", names)
        schema = json.loads(
            (ROOT_DIR.parent / "schemas" / "verdict-v1.schema.json").read_text())
        self.assertEqual(
            self.fake.bodies[0]["tools"][-1]["function"]["parameters"], schema)
        env = json.loads(
            (self.state.dir / "log" / "t1-i1-a1-review.json").read_text())
        self.assertEqual(env["structured_output"], VERDICT)
        stream = self.state.dir / "log" / "t1-i1-a1-review-stream.jsonl"
        self.assertEqual(json.loads(stream.read_text().splitlines()[0])["role"],
                         "system")

    def test_batch_review_gets_git_show(self):
        agents = self.agents(submit())
        agents.review(dict(TASK), "OK", 1, diff="diff --git a/x b/x\n+1\n")
        names = [t["function"]["name"] for t in self.fake.bodies[0]["tools"]]
        self.assertIn("git_show", names)

    def test_cost_is_the_sum_of_usage_cost(self):
        agents = self.agents(reply(("list_dir", {"path": "."}), cost=0.125),
                             submit(cost=0.25))
        agents.review(dict(TASK), "OK", 1)
        row = self.rows()[0]
        self.assertEqual((row["cost_usd"], row["engine"]), (0.375, "openrouter"))
        self.assertEqual((row["tokens_in"], row["cache_read"]), (120, 80))
        self.assertNotIn("cost_unknown", row)

    def test_unknown_cost_is_marked(self):
        agents = self.agents(submit(cost=None), review_budget_usd=2.0)
        agents.review(dict(TASK), "OK", 1)
        row = self.rows()[0]
        self.assertEqual((row["cost_unknown"], row["cost_cap"]), (True, 2.0))

    def test_budget_stops_the_loop_without_retry(self):
        agents = self.agents(reply(("list_dir", {"path": "."}), cost=0.6),
                             submit(), review_budget_usd=0.5)
        self.assertIsNone(agents.review(dict(TASK), "OK", 1))
        self.assertEqual(len(self.fake.bodies), 1)
        self.assertEqual(agents.last_review_failure, "budget_exhausted")
        self.assertEqual(self.rows()[0]["terminal_reason"], "budget_exhausted")

    def test_quota_and_network_wait(self):
        for status, failure in ((429, "quota"), (503, "network")):
            with self.subTest(status=status):
                agents = self.agents((status, {}, {}))
                with self.assertRaises(Exception) as cm:
                    agents.review(dict(TASK), "OK", 1)
                self.assertEqual(type(cm.exception).__name__,
                                 "QuotaExceededError")
                row = self.rows()[-1]
                self.assertEqual((row["failure"], row["quota_wait"]),
                                 (failure, True))

    def test_configuration_errors_are_not_retried(self):
        gone = ("No endpoints found for vendor/model-1. Every candidate "
                "endpoint was removed during routing: tool_choice")
        for status, text in ((401, "User not found"), (403, "Forbidden"),
                             (404, gone)):
            with self.subTest(status=status):
                body = {"error": {"message": text, "code": status}}
                agents = self.agents((status, body, {}), submit())
                self.assertIsNone(agents.review(dict(TASK), "OK", 1))
                self.assertEqual(len(self.fake.bodies), 1)
                self.assertEqual(agents.last_review_failure, "auth")
                diagnosis = agents.loop_mod.REVIEW_DIAGNOSIS["auth"]
                self.assertIn("ключ или модель OpenRouter недоступны", diagnosis)
                self.assertIn(text, diagnosis)
                self.assertEqual(self.rows()[-1]["failure"], "auth")
                self.assertNotIn("quota_wait_s", self.rows()[-1])
                self.assertIsNone(self.rows()[-1]["quota_wait"])

    def test_no_credits_is_budget_exhausted(self):
        agents = self.agents((402, {}, {}))
        with self.assertRaises(Exception) as cm:
            agents.review(dict(TASK), "OK", 1)
        self.assertEqual(type(cm.exception).__name__, "BudgetExhaustedError")

    def test_other_http_error_does_not_wait_for_quota(self):
        bad = (400, {"error": {"message": "context limit reached"}}, {})
        agents = self.agents(bad, bad)
        self.assertIsNone(agents.review(dict(TASK), "OK", 1))
        self.assertEqual(len(self.fake.bodies), 2)

    def test_denied_code_makes_no_request(self):
        for code in ({"code": "deny"}, {"code": "allow", "zrd": True}):
            with self.subTest(table=code):
                agents = self.agents(submit(), table=code)
                with self.assertRaises(Exception) as cm:
                    agents.review(dict(TASK), "OK", 1)
                self.assertEqual(type(cm.exception).__name__, "EngineError")
                self.assertEqual(self.fake.bodies, [])

    def test_invalid_verdict_is_retried_once_with_the_reason(self):
        bad = {**VERDICT, "analysis": "Test"}
        agents = self.agents(submit(bad), submit(bad), submit())
        self.assertIsNone(agents.review(dict(TASK), "OK", 1))
        self.assertEqual(len(self.fake.bodies), 2)
        self.assertEqual(agents.last_review_failure, "invalid")
        first, second = (b["messages"][1]["content"] for b in self.fake.bodies)
        self.assertNotEqual(first, second)

    def test_confirming_round_uses_confirm_model_and_effort(self):
        agents = self.agents(submit(), confirm_model=OTHER,
                             confirm_effort="low")
        agents.review(dict(TASK), "OK", 1, confirming=True)
        body = self.fake.bodies[0]
        self.assertEqual((body["model"], body["reasoning"]),
                         (OTHER, {"effort": "low"}))

    def test_closed_file_in_the_diff_is_named_but_not_sent(self):
        (self.root / "sub").mkdir()
        (self.root / "sub" / ".env").write_text("PRIVATE_MARK=1\n")
        agents = self.agents(submit())
        agents.review(dict(TASK), "OK", 1)
        sent = json.dumps(self.fake.bodies)
        self.assertNotIn("PRIVATE_MARK", sent)
        self.assertIn("sub/.env", sent)
        self.assertIn("closed file", sent)
        self.assertIn("return 2", sent)

    def test_external_model_gets_no_code_execution(self):
        mark = self.root / "ran"
        asked = {**VERDICT, "verification_requests": [
            {"kind": "python", "arg": f"open({str(mark)!r}, 'w')", "why": "x"},
            {"kind": "git_show", "arg": "HEAD:.env", "why": "x"},
            {"kind": "git_show", "arg": "HEAD:mod.py", "why": "x"}]}
        (self.root / ".env").write_text("PRIVATE_MARK=1\n")
        self.git("add", "-f", ".env")
        self.git("commit", "-qm", "env")
        agents = self.agents(submit(asked), submit(), verification="always")
        agents.review(dict(TASK), "OK", 1)
        self.assertEqual(len(self.fake.bodies), 2)
        self.assertFalse(mark.exists())
        sent = json.dumps(self.fake.bodies[1], ensure_ascii=False)
        self.assertNotIn("PRIVATE_MARK", sent)
        self.assertIn("не исполняется", sent)
        self.assertIn("return 1", sent)

    def test_key_never_reaches_files_or_prompt(self):
        escaped = "".join(f"\\u{ord(c):04x}" for c in KEY)
        (self.root / "mod.py").write_text(f"KEY = '{KEY}'\n")
        verdict = json.dumps({**VERDICT, "summary": "ключ стенда виден в коде: @"},
                             ensure_ascii=False).replace("@", escaped)
        agents = self.agents(reply(("read_file", {"path": "mod.py"})),
                             submit(verdict))
        got = agents.review(dict(TASK), "OK", 1)
        self.assertNotIn(KEY, json.dumps(got, ensure_ascii=False))
        self.assertNotIn(KEY, json.dumps(self.fake.bodies))
        self.assertEqual(self.fake.headers[0]["Authorization"], f"Bearer {KEY}")
        for path in self.state.dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(KEY, path.read_text(errors="replace"), path)


class TestTools(RepoCase):
    def setUp(self):
        super().setUp()
        self.tools = _load("reviewtools")
        outside = self.root.parent / "outside.txt"
        outside.write_text("чужое")
        for rel in (".env", "sub/.env.local", "sub/key.pem", ".swarm/state.json",
                    "sub/id_rsa", "credentials.json"):
            path = self.root / rel
            path.parent.mkdir(exist_ok=True)
            path.write_text("PRIVATE_MARK=1\n")
        (self.root / "out").symlink_to(outside)
        (self.root / "up").symlink_to(self.root.parent)
        (self.root / "innocent.txt").symlink_to(self.root / ".env")
        (self.root / "conf.py").write_text(f"a = 1\ntoken_value = '{TOKEN_SAMPLE}'\n")
        self.box = self.tools.Toolbox(self.root, KEY)
        self.call = self.box.handlers(batch=True)

    def test_refused_paths(self):
        for path in ("../outside.txt", str(self.root.parent / "outside.txt"),
                     "out", "up/outside.txt", ".env", ".ENV", "sub/.env.local",
                     "sub/key.pem", "sub/id_rsa", "credentials.json",
                     ".git/config", ".swarm/state.json", "innocent.txt",
                     "", None, "a\0b"):
            with self.subTest(path=path):
                self.assertTrue(
                    self.call["read_file"]({"path": path}).startswith("отказ"))
        for path in ("..", "up", ".git", ".swarm"):
            with self.subTest(listed=path):
                self.assertTrue(
                    self.call["list_dir"]({"path": path}).startswith("отказ"))

    def test_unicode_twin_of_a_closed_name_is_closed(self):
        for name in (".\u017fwarm", ".\uff45nv", ".GIT"):
            self.assertTrue(self.tools.denied((name, "x")), name)

    def test_renamed_closed_file_stays_closed(self):
        diff = ("diff --git a/.env b/plain.txt\nsimilarity index 60%\n"
                "rename from .env\nrename to plain.txt\n--- a/.env\n"
                "+++ b/plain.txt\n@@ -1 +1 @@\n-PRIVATE_MARK=1\n+x\n"
                "diff --git a/mod.py b/mod.py\n--- a/mod.py\n+++ b/mod.py\n"
                "@@ -1 +1 @@\n-a\n+b\n")
        got = self.tools.close_files(diff)
        self.assertNotIn("PRIVATE_MARK", got)
        self.assertIn("+b\n", got)

    def test_outside_is_named_as_outside(self):
        for path in ("../outside.txt", "out", "up/outside.txt"):
            with self.subTest(path=path):
                self.assertEqual(self.call["read_file"]({"path": path}),
                                 "отказ: путь за пределами репозитория")

    def test_listings_hide_closed_files(self):
        everything = (self.call["glob"]({"pattern": "**"})
                      + self.call["list_dir"]({"path": "."})
                      + self.call["list_dir"]({"path": "sub"})
                      + self.call["grep"]({"pattern": "PRIVATE_MARK|чужое"}))
        for name in (".env", "key.pem", "id_rsa", ".git/", "state.json",
                     "PRIVATE_MARK", "чужое"):
            self.assertNotIn(name, everything)
        self.assertEqual(self.call["glob"]({"pattern": "**/*.py"}),
                         "conf.py\nmod.py")

    def test_secrets_are_scrubbed_and_cannot_be_probed(self):
        for out in (self.call["read_file"]({"path": "conf.py"}),
                    self.call["grep"]({"pattern": "token"})):
            self.assertIn("[REDACTED]", out)
            self.assertNotIn(TOKEN_SAMPLE, out)
        self.assertEqual(self.call["grep"]({"pattern": "ghp_abc"}),
                         "[совпадений нет]")

    def test_read_file_limits_and_bad_files(self):
        (self.root / "long.txt").write_text("x\n" * 1000)
        out = self.call["read_file"]({"path": "long.txt", "start_line": 11})
        self.assertEqual(out.count("\tx"), 400)
        self.assertIn("обрезано", out)
        (self.root / "wide.txt").write_text("y" * 50_000)
        self.assertLess(len(self.call["read_file"]({"path": "wide.txt"})), 20_100)
        (self.root / "bin").write_bytes(b"\0\1PRIVATE")
        (self.root / "huge").write_text("z" * 2_000_000)
        os.mkfifo(self.root / "pipe")
        for path in ("bin", "huge", "pipe", "sub"):
            with self.subTest(path=path):
                self.assertTrue(
                    self.call["read_file"]({"path": path}).startswith("отказ"))

    def test_hostile_patterns_are_refused_quickly(self):
        (self.root / "bait.txt").write_text("a" * 5000 + "!\n")
        started = time.monotonic()
        for pattern in ("(a+)+$", "(a|aa)+$", "a*a*a*a*b", "a?" * 40 + "a" * 20,
                        "(a|ab)(c|cd)" * 7 + "(x|xy)" * 7, "(a{99}){99}",
                        "(", "a" * 101):
            with self.subTest(pattern=pattern):
                self.assertTrue(self.call["grep"]({"pattern": pattern})
                                .startswith("отказ"))
        for pattern in (r"def \w+\(.*\)", "a*b.*c", "(foo|bar)baz"):
            with self.subTest(pattern=pattern):
                self.assertFalse(self.call["grep"]({"pattern": pattern})
                                 .startswith("отказ"))
        self.assertLess(time.monotonic() - started, 10)

    def test_git_show(self):
        self.git("add", "-f", ".env", "sub/key.pem", "conf.py")
        self.git("commit", "-qm", "second")
        blob = self.git("rev-parse", "HEAD:.env")
        out = self.call["git_show"]({"ref": "HEAD"})
        self.assertIn("conf.py", out)
        self.assertNotIn("PRIVATE_MARK", out)
        self.assertNotIn(TOKEN_SAMPLE, out)
        for ref in ("HEAD:.env", "-p", "--output=x", blob, "HEAD -- .env", None):
            with self.subTest(ref=ref):
                self.assertTrue(
                    self.call["git_show"]({"ref": ref}).startswith("отказ"))
        self.assertNotIn("git_show", self.box.handlers(batch=False))


if __name__ == "__main__":
    unittest.main()
