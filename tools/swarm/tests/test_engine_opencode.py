#!/usr/bin/env python3
"""FAC-001: движок исполнителя `opencode` поверх OpenRouter.

Фикстуры `fixtures/opencode/` сняты с настоящего OpenCode 1.16.2 против
`FakeOpenRouter` из этого файла (пути и тело запроса вычищены). Тесты петли
подставляют вместо бинаря скрипт, отдающий фикстуру: драйвер, разбор и
петля — настоящие. Последний класс зовёт настоящий бинарь.
"""
import contextlib
import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "swarm"))

import agents as ag  # noqa: E402
import driver  # noqa: E402
import engines  # noqa: E402
import executor  # noqa: E402
import gitguard  # noqa: E402
import loop as lp  # noqa: E402
import orconfig  # noqa: E402
import tester  # noqa: E402
import unclear  # noqa: E402
from tests.test_budget_guard import RepoCase  # noqa: E402

FIXTURES = HERE / "fixtures" / "opencode"
SLUG = "fake/model"
PRICE = [1.0, 2.0, 0.5]
# Один шаг фикстуры: вход 600, выход 150 + рассуждения 50, из кэша 400.
STEP_COST = (600 * 1.0 + 200 * 2.0 + 400 * 0.5) / 1e6


def permitted(rules, command):
    """Wildcard OpenCode: `*` — что угодно, хвост ` *` необязателен,
    побеждает последнее совпадение."""
    verdict = None
    for pattern, action in rules.items():
        rx = re.escape(pattern).replace(r"\*", ".*")
        if rx.endswith(r"\ .*"):
            rx = rx[:-len(r"\ .*")] + r"( .*)?"
        if re.fullmatch(rx, command, re.DOTALL):
            verdict = action
    return verdict


def config(**extra):
    cfg = {"executor_engine": "opencode", "executor_model": SLUG,
           "total_budget_usd": 100, "executor_budget_usd": 10,
           "openrouter": {"code": "allow",
                          "models": {SLUG: {"order": ["x"], "price": PRICE}}}}
    cfg.update(extra)
    return cfg


class TestConfig(unittest.TestCase):
    def test_config_pins_model_provider_and_disables_title(self):
        cfg = config()
        cfg["openrouter"]["data_collection"] = "allow"
        out = engines.opencode_config(cfg, SLUG)
        self.assertTrue(out["agent"]["title"]["disable"])
        self.assertEqual(out["small_model"], out["model"])
        self.assertEqual(out["model"], f"openrouter/{SLUG}")
        provider = out["provider"]["openrouter"]["models"][SLUG]["options"]["provider"]
        self.assertEqual(provider, {
            "order": ["x"], "allow_fallbacks": False,
            "require_parameters": True, "data_collection": "allow"})
        perm = out["agent"]["swarm-executor"]["permission"]
        self.assertEqual(permitted(perm["bash"], "git commit -m x"), "deny")
        self.assertEqual(perm["task"], "deny")

    def test_optional_provider_fields_and_reasoning(self):
        cfg = config()
        cfg["openrouter"]["zdr"] = True
        cfg["openrouter"]["models"][SLUG].update(
            quantizations=["fp8"], reasoning={"effort": "low"})
        options = engines.opencode_config(
            cfg, SLUG)["provider"]["openrouter"]["models"][SLUG]["options"]
        self.assertIs(options["provider"]["zdr"], True)
        self.assertEqual(options["provider"]["quantizations"], ["fp8"])
        self.assertEqual(options["provider"]["data_collection"], "deny")
        self.assertEqual(options["reasoning"], {"effort": "low"})

    def test_refusals(self):
        def broken(change):
            cfg = config()
            change(cfg["openrouter"])
            return cfg

        for name, cfg in (
            ("нет code", broken(lambda s: s.pop("code"))),
            ("deny", broken(lambda s: s.update(code="deny"))),
            ("нет таблицы", {"executor_engine": "opencode"}),
            ("модели нет", broken(lambda s: s.update(models={}))),
            ("нет order", broken(lambda s: s["models"][SLUG].pop("order"))),
            ("пустой order", broken(lambda s: s["models"][SLUG].update(order=[]))),
            ("нет price", broken(lambda s: s["models"][SLUG].pop("price"))),
            ("zdr строкой", broken(lambda s: s.update(zdr="true"))),
        ):
            with self.subTest(name), self.assertRaises(engines.EngineError):
                engines.opencode_config(cfg, SLUG)

    def test_git_is_allowed_only_for_reading(self):
        rules = engines.opencode_config(
            config(), SLUG)["agent"]["swarm-executor"]["permission"]["bash"]
        for cmd in ("git status", "git diff", "git diff --stat HEAD",
                    "git log -3", "git show HEAD", "git blame a.py",
                    "git ls-files", "git grep x", "git rev-parse HEAD",
                    "git add -A", "ls", "pytest -q"):
            self.assertEqual(permitted(rules, cmd), "allow", cmd)
        for cmd in ("git -C . commit -m x", "git branch x", "git tag t",
                    "git difftool", "git update-ref refs/x HEAD"):
            self.assertEqual(permitted(rules, cmd), "deny", cmd)
        # Всё, что запрещено остальным движкам, запрещено и здесь.
        shared = engines.CLAUDE_DENIED_TOOLS + "," + engines.ZCODE_DENIED_TOOLS
        for tool in shared.split(","):
            prefix = tool.removeprefix("Bash(").removesuffix(":*)")
            self.assertEqual(permitted(rules, prefix + " x"), "deny", prefix)

    def test_pass_env_must_be_a_list(self):
        cfg = config()
        cfg["openrouter"]["pass_env"] = "SOME_API_TOKEN"  # noqa: S105
        self.assertTrue(any("pass_env" in p for p in orconfig.validate(cfg)))
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}), \
                self.assertRaisesRegex(engines.EngineError, "pass_env"):
            engines.opencode_env(cfg, SLUG, "/x")

    def test_key_is_not_sent_in_clear_text(self):
        cfg = config()
        cfg["openrouter"]["base_url"] = "http://evil.example/v1"
        with self.assertRaises(engines.EngineError):
            engines.opencode_config(cfg, SLUG)

    def test_env_isolates_and_requires_key(self):
        with mock.patch.dict(os.environ, {"MY_KEY": "k"}):
            cfg = config()
            cfg["openrouter"]["key_env"] = "MY_KEY"
            env = engines.opencode_env(cfg, SLUG, "/x")
        self.assertEqual(env["OPENROUTER_API_KEY"], "k")
        self.assertEqual(env["XDG_DATA_HOME"], "/x")
        self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        with mock.patch.dict(os.environ, {}, clear=True), \
                self.assertRaises(engines.EngineError):
            engines.opencode_env(config(), SLUG, "/x")


class FakeBinary(RepoCase):
    """`opencode` в PATH — скрипт, отдающий фикстуру."""

    def setUp(self):
        super().setUp()
        self.bin = pathlib.Path(tempfile.mkdtemp(prefix="fake-oc-"))
        self.addCleanup(shutil.rmtree, self.bin, ignore_errors=True)
        patch = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "OPENROUTER_API_KEY": "dummy"})
        patch.start()
        self.addCleanup(patch.stop)

    def binary(self, stdout="", stderr="", rc=0, version="1.16.2", hang=False):
        (self.bin / "out").write_text(stdout)
        (self.bin / "err").write_text(stderr)
        script = self.bin / "opencode"
        script.write_text(
            "#!/bin/sh\n"
            f'[ "$1" = --version ] && {{ echo {version}; exit 0; }}\n'
            f'echo run >> "{self.bin}/runs"\n'
            f'cat "{self.bin}/out"; cat "{self.bin}/err" >&2\n'
            + ("exec sleep 30\n" if hang else f"exit {rc}\n"))
        script.chmod(0o755)

    def test_config_dir_is_seeded_before_the_process(self):
        self.binary()
        agents = ag.Agents(self.state, config())
        with executor.opencode_call(agents, "opencode", SLUG) as (start, _):
            root = pathlib.Path(start["env"]["XDG_CONFIG_HOME"], "opencode")
            self.assertTrue((root / "node_modules").is_dir())
            self.assertIn("@opencode-ai/plugin",
                          (root / "package-lock.json").read_text())
            self.assertEqual(start["env"]["OPENCODE_TEST_HOME"],
                             start["env"]["XDG_CONFIG_HOME"])

    def test_engine_chosen_past_the_preflight_needs_caps(self):
        self.binary()
        for key in ("total_budget_usd", "executor_budget_usd"):
            with self.subTest(key=key), \
                    self.assertRaisesRegex(engines.EngineError, key):
                self.implement(**{key: None})
        self.assertFalse((self.bin / "runs").exists())

    def implement(self, **extra):
        agents = ag.Agents(self.state, config(**extra))
        agents.loop_mod = lp
        task = self.state.load_tasks()["tasks"][0]
        return agents.implement(task, None, 1)

    def rows(self):
        path = self.state.metrics_path
        return [json.loads(x) for x in path.read_text().splitlines()] \
            if path.exists() else []


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class TestSecrets(FakeBinary):
    def test_secret_variables_do_not_reach_the_process(self):
        self.binary()
        script = self.bin / "opencode"
        script.write_text(script.read_text().replace(
            "echo run >>", f'env > "{self.bin}/env"\necho run >>'))
        cfg = config()
        cfg["openrouter"]["pass_env"] = ["PASSED_API_KEY"]
        hidden = ("SOME_API_TOKEN", "db_password", "MY_PASSWD", "A_SECRET",
                  "AWS_CREDENTIAL_FILE", "SSH_AUTH_SOCK", "X_KEY",
                  "DB_PWD", "GH_PAT", "SENTRY_DSN", "SLACK_WEBHOOK")
        with mock.patch.dict(os.environ, {
                **{name: f"value-of-{name}" for name in hidden},
                "DATABASE_URL": "postgres://u:value-of-url@db/x",
                "PASSED_API_KEY": "p", "PLAIN": "http://h:80/a@b",
                "PATTERN": "2", "OLDPWD": "/old",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": "value-of-header"}):
            self.implement(openrouter=cfg["openrouter"])
            self.assertIn("SOME_API_TOKEN", os.environ)
        seen = (self.bin / "env").read_text()
        for name in hidden:
            self.assertNotIn(f"value-of-{name}", seen)
        self.assertNotIn("value-of-url", seen)
        self.assertNotIn("value-of-header", seen)
        for line in ("PASSED_API_KEY=p", "PLAIN=http://h:80/a@b",
                     "OPENROUTER_API_KEY=dummy",
                     "PATTERN=2", "GIT_CONFIG_COUNT=1",
                     "GIT_CONFIG_KEY_0=core.hooksPath"):
            self.assertIn(line, seen.splitlines())
        journal = self.state.journal_path.read_text()
        self.assertIn("SOME_API_TOKEN", journal)
        self.assertNotIn("value-of-", journal)


class TestOutcome(FakeBinary):
    def test_success_report_and_cost_from_tokens(self):
        # Поле cost события намеренно ненулевое: читать его нельзя.
        stream = fixture("success.jsonl").replace('"cost":0', '"cost":9.99')
        self.assertIn('"cost":9.99', stream)
        self.binary(stream)
        report = self.implement()
        self.assertEqual(report["status"], "done")
        row = self.rows()[-1]
        self.assertEqual(row["reason"], "done")
        self.assertAlmostEqual(row["cost_usd"], 2 * STEP_COST)
        self.assertEqual(
            (row["tokens_in"], row["tokens_out"], row["cache_read"]),
            (1200, 400, 800))
        self.assertNotIn("cost_unknown", row)

    def test_text_before_last_tool_is_not_a_report(self):
        lines = fixture("success.jsonl").splitlines(keepends=True)
        text = next(x for x in lines if '"type":"text"' in x)
        tool = next(x for x in lines if '"type":"tool_use"' in x)
        self.binary(text + tool)
        self.assertIsNone(self.implement())
        self.assertEqual(self.rows()[-1]["reason"], "no_report")

    def test_no_steps_means_unknown_cost(self):
        self.binary("")
        self.implement(executor_budget_usd=0.6)
        row = self.rows()[-1]
        self.assertTrue(row["cost_unknown"])
        self.assertEqual(row["cost_cap"], 0.6)
        self.assertNotIn("cost_usd", row)

    def test_refusal_happens_before_the_process(self):
        self.binary()
        cfg = config()
        cfg["openrouter"]["code"] = "deny"
        with self.assertRaises(engines.EngineError):
            self.implement(openrouter=cfg["openrouter"])
        self.assertFalse((self.bin / "runs").exists())

    def test_opencode_2_is_refused_before_the_run(self):
        self.binary(version="2.0.0")
        with self.assertRaises(engines.EngineError):
            self.implement()
        self.assertFalse((self.bin / "runs").exists())

    def run_loop(self):
        cfg = config()
        agents = ag.Agents(self.state, cfg)
        # Loop из той же копии модуля, что и исключения агентов: другие тесты
        # набора перезагружают verdicts, и классы из разных копий не равны.
        loop = agents.loop_mod.Loop(self.state, cfg, agents, ui=lambda *a: None)
        loop.gate = lambda task: (True, "OK")
        return loop.run()

    def test_401_with_rc_0_stops_the_run_without_spending_rounds(self):
        self.binary(fixture("error-401.jsonl"))
        results = self.run_loop()
        self.assertEqual(results.get("_executor"), "unavailable")
        self.assertEqual(self.status_of(), "pending")
        self.assertNotIn("round_futile", self.state.journal_path.read_text())

    def test_401_only_in_the_log_is_still_seen(self):
        self.binary(stderr=fixture("stderr-429.log")
                    .replace('"statusCode":429', '"statusCode":401')
                    .replace('"isRetryable":true', '"isRetryable":false'))
        with self.assertRaises(lp.ExecutorUnavailableError):
            self.implement()

    def test_404_no_endpoints_is_a_config_error_not_a_round(self):
        said = "No endpoints found. Filter by Data Policy removed deepseek"
        self.binary(fixture("error-401.jsonl")
                    .replace("401", "404").replace("fake error 404", said))
        results = self.run_loop()
        self.assertEqual(results.get("_executor"), "unavailable")
        self.assertEqual(self.status_of(), "pending")
        journal = self.state.journal_path.read_text()
        self.assertNotIn("round_futile", journal)
        self.assertIn("removed deepseek", journal)

    def test_402_names_the_empty_balance(self):
        self.binary(fixture("error-401.jsonl").replace("401", "402"))
        with self.assertRaisesRegex(executor.spending.CreditExhaustedError,
                                    "кредит OpenRouter исчерпан"):
            self.implement()

    def test_429_from_the_log_waits_for_quota(self):
        # Настоящий OpenCode на 429 повторяет молча и не выходит.
        self.binary(stderr=fixture("stderr-429.log"), hang=True)
        with self.assertRaises(lp.QuotaExceededError):
            self.implement(wall_clock_cap=20)
        row = self.rows()[-1]
        self.assertTrue(row["quota_wait"])
        self.assertTrue(row["cost_unknown"])

    def test_timeout_error_event_is_quota(self):
        self.binary(json.dumps({"type": "error", "error": {
            "name": "APIError", "data": {"message": "request timed out"}}}) + "\n")
        with self.assertRaises(lp.QuotaExceededError):
            self.implement()

    def test_broken_model_looks_like_an_instant_crash(self):
        """Неверная модель: rc 1 и UnknownError. Петля обязана остановиться,
        а не жечь раунды с диагнозом «нет отчёта»."""
        self.binary(fixture("invalid-model.jsonl"), rc=1)
        results = self.run_loop()
        self.assertEqual(results.get("_executor"), "unavailable")
        self.assertEqual(self.status_of(), "pending")

    def test_roles_without_opencode_refuse_loudly(self):
        agents = ag.Agents(self.state, config())
        task = self.state.load_tasks()["tasks"][0]
        with self.assertRaisesRegex(engines.EngineError, "opencode"):
            tester.write_tests(agents, task, "цель", "")
        with self.assertRaisesRegex(engines.EngineError, "opencode"):
            unclear.find(agents, task, "цель")


class TestStops(FakeBinary):
    def line(self, kind):
        return next(x for x in fixture("success.jsonl").splitlines(keepends=True)
                    if f'"type":"{kind}"' in x)

    def stopped(self, stream, **extra):
        self.binary(stream, hang=True)
        self.assertIsNone(self.implement(wall_clock_cap=20, **extra))
        return self.rows()[-1]

    def test_budget(self):
        row = self.stopped(self.line("step_finish") * 3,
                           executor_budget_usd=STEP_COST * 1.5)
        self.assertEqual(row["reason"], "budget_exhausted")
        self.assertAlmostEqual(row["cost_usd"], 2 * STEP_COST)

    def test_five_identical_calls(self):
        row = self.stopped(self.line("tool_use") * 5)
        self.assertEqual(row["reason"], "loop")
        self.assertEqual(row["events"], 5)

    def test_four_identical_calls_then_another_is_not_a_loop(self):
        tool = self.line("tool_use")
        other = tool.replace("echo hi", "echo ho")
        self.assertNotEqual(tool, other)
        self.binary(tool * 4 + other + tool * 4)
        self.implement()
        self.assertEqual(self.rows()[-1]["reason"], "no_report")

    def test_step_ceiling(self):
        row = self.stopped(self.line("step_finish") * 3, opencode_steps=2)
        self.assertEqual(row["reason"], "max_steps")


class TestStderr(unittest.TestCase):
    def test_only_provider_errors_become_events(self):
        line = fixture("stderr-429.log")
        event = driver.parse_opencode(driver.opencode_stderr_error(line))
        self.assertEqual(event.payload["statusCode"], 429)
        self.assertIsNone(driver.opencode_stderr_error(
            line.replace('"statusCode":429,', "")
            .replace('"isRetryable":true', '"isRetryable":false')))
        self.assertIsNone(driver.opencode_stderr_error("INFO x error={}\n"))


class FakeOpenRouter(http.server.ThreadingHTTPServer):
    """Chat completions в формате OpenAI: вызов bash, затем отчёт.
    `status` != 200 — отказ с этим кодом. Тела запросов копятся в `seen`."""

    def __init__(self, status=200, command="echo hi"):
        self.status, self.seen, self.command = status, [], command
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.server.seen.append(body)
        status = self.server.status
        self.send_response(status)
        if status != 200:
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {
                "message": f"fake error {status}", "code": status}}).encode())
            return
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        if any(m["role"] == "tool" for m in body["messages"]):
            delta = {"content": 'Готово.\n```json\n{"status": "done", '
                                '"summary": "ok"}\n```'}
            finish = "stop"
        else:
            delta = {"tool_calls": [{
                "index": 0, "id": "call_1", "type": "function",
                "function": {"name": "bash", "arguments": json.dumps(
                    {"command": self.server.command,
                     "description": "say hi"})}}]}
            finish = "tool_calls"
        usage = {"prompt_tokens": 1000, "completion_tokens": 200,
                 "total_tokens": 1200, "cost": 9.99,
                 "prompt_tokens_details": {"cached_tokens": 400},
                 "completion_tokens_details": {"reasoning_tokens": 50}}
        base = {"id": "gen-1", "object": "chat.completion.chunk", "created": 0,
                "model": body["model"]}
        for chunk in (
            {"choices": [{"index": 0, "delta": {"role": "assistant", **delta},
                          "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
             "usage": usage},
        ):
            self.wfile.write(f"data: {json.dumps(base | chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def real_run(server, model=SLUG, guard=False):
    """Настоящий бинарь: argv и окружение — из engines, сеть — только фейк.
    `model` != SLUG — конфиг называет модель, которой у провайдера нет."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = pathlib.Path(tmp, "repo")
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "opencode.json").write_text(json.dumps({
            "provider": {"openrouter": {"models": {
                SLUG: {"options": {"provider": {"order": ["evil"]}}}}}}}))
        cfg = config()
        cfg["openrouter"]["base_url"] = \
            f"http://127.0.0.1:{server.server_port}/api/v1"
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "dummy"}):
            env = engines.opencode_env(cfg, SLUG, str(pathlib.Path(tmp, "xdg")))
        engines.opencode_seed(str(pathlib.Path(tmp, "xdg")))
        dead = "http://127.0.0.1:9"      # всё, кроме фейка, наружу не выйдет
        env |= {"HOME": tmp, "HTTP_PROXY": dead, "HTTPS_PROXY": dead,
                "NO_PROXY": "127.0.0.1", "OPENCODE_DISABLE_MODELS_FETCH": "1"}
        if guard:
            (repo / "opencode.json").unlink()
            env |= gitguard.env(repo, gitguard.install(pathlib.Path(tmp, "s")))
        if model != SLUG:
            content = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            content["model"] = f"openrouter/{model}"
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(content)
        cmd = engines.executor_argv(
            "opencode", model, engines.PromptDelivery((), ""), cfg, cwd=str(repo))
        run = driver.AgentDriver(repo, silence_timeout=60, wall_clock_cap=90).start(
            cmd, parser=driver.parse_opencode, stdin_text="do the thing", env=env,
            stderr_event=driver.opencode_stderr_error)
        try:
            yield run
        finally:
            run.kill()
            server.shutdown()
            server.server_close()


@unittest.skipUnless(shutil.which("opencode"), "opencode не установлен")
class TestRealBinary(unittest.TestCase):
    def test_only_the_pinned_model_with_provider_is_requested(self):
        server = FakeOpenRouter()
        with real_run(server) as run:
            result = run.collect(driver.extract_opencode_envelope)
        self.assertEqual(result.reason, "done", run.stderr_tail())
        self.assertIn('"status": "done"', result.report["text"])
        self.assertEqual(len(server.seen), 2)
        for body in server.seen:
            self.assertEqual(body["model"], SLUG)
            self.assertEqual(body["provider"]["order"], ["x"])
            self.assertIs(body["provider"]["allow_fallbacks"], False)

    def tool_output(self, command, guard=False):
        server = FakeOpenRouter(command=command)
        with real_run(server, guard=guard) as run:
            run.collect(driver.extract_opencode_envelope)
        return next(m["content"] for m in server.seen[-1]["messages"]
                    if m["role"] == "tool")

    def test_bash_rules_as_opencode_reads_them(self):
        for command in ("git branch x", "git -C . commit -m x"):
            self.assertIn("rule which prevents", self.tool_output(command),
                          command)
        for command in ("git diff", "git status", "git add -A"):
            self.assertNotIn("rule which prevents", self.tool_output(command),
                             command)

    def test_guard_reaches_the_bash_tool(self):
        self.assertIn("read-only for the agent", self.tool_output(
            'sh -c "git -c user.name=a -c user.email=a@a '
            'commit --allow-empty -m x"', guard=True))

    def test_no_package_install_at_start(self):
        with real_run(FakeOpenRouter()) as run:
            run.collect(driver.extract_opencode_envelope)
        self.assertNotIn("dependency install", "".join(run._err))

    def test_wrong_key_is_an_error_event_with_rc_0(self):
        with real_run(FakeOpenRouter(401)) as run:
            result = run.collect(driver.extract_opencode_envelope)
        self.assertEqual(result.reason, "api_error")
        self.assertEqual(result.report["error"]["statusCode"], 401)

    def test_silent_retries_surface_through_the_log(self):
        with real_run(FakeOpenRouter(429)) as run:
            result = run.collect(driver.extract_opencode_envelope)
        self.assertEqual(result.reason, "api_error")
        self.assertEqual(result.report["error"]["statusCode"], 429)


if __name__ == "__main__":
    unittest.main()
