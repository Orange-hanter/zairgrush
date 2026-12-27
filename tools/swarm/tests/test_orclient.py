#!/usr/bin/env python3
"""OpenRouter: настройки и клиент (FAC-002). Ни одного запроса наружу."""
import importlib.util
import os
import pathlib
import sys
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


engines = _load("engines")
oc = _load("orconfig")
or_ = _load("orclient")

SLUG = "vendor/model-1"


def cfg(table=None, **top):
    base = {"review_engine": "openrouter", "review_model": SLUG,
            "openrouter": {"code": "allow",
                           "models": {SLUG: {"order": ["host"],
                                             "price": [1.0, 2.0, 0.5]}}}}
    base["openrouter"].update(table or {})
    base.update(top)
    return base


class TestConfig(unittest.TestCase):
    def test_good_config_has_no_problems(self):
        self.assertEqual(oc.validate(cfg()), [])
        self.assertEqual(oc.validate({}), [])

    def test_role_model_without_record(self):
        for top in ({"review_model": "vendor/other"},
                    {"confirm_model": "vendor/other"},
                    {"review_model_pool": [SLUG, "vendor/other"]},
                    {"review_arm_pool": [["vendor/other", "high"]]},
                    {"triage_arm": ["vendor/other", "low"]}):
            with self.subTest(top=top):
                self.assertIn("vendor/other", " ".join(oc.validate(cfg(**top))))

    def test_typos_and_types_are_problems(self):
        for table in ({"zrd": True}, {"code": "yes"}, {"zdr": "yes"},
                      {"base_url": "http://example.com/v1"},
                      {"models": {SLUG: {"order": [], "price": [1, 2, 3]}}},
                      {"models": {SLUG: {"order": ["h"]}}},
                      {"models": {SLUG: {"order": ["h"], "price": [1, 2, 3],
                                         "max_token": 5}}}):
            with self.subTest(table=table):
                self.assertTrue(oc.validate(cfg(table)))

    def test_key_pasted_as_key_env_is_not_echoed(self):
        pasted = "sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa"
        bad = cfg({"key_env": pasted})
        self.assertNotIn(pasted, " ".join(oc.validate(bad)))
        with self.assertRaises(engines.EngineError) as cm:
            oc.api_key(bad)
        self.assertNotIn(pasted, str(cm.exception))

    def test_broken_key_is_refused_without_quoting_it(self):
        broken = {"OPENROUTER_API_KEY": "abc\ndef-secret"}
        with (mock.patch.dict(os.environ, broken),
              self.assertRaises(engines.EngineError) as cm):
            oc.api_key(cfg())
        self.assertNotIn("secret", str(cm.exception))

    def test_unknown_engine_is_not_claude(self):
        with self.assertRaises(engines.EngineError):
            oc.engine_for({"review_engine": "openrouer"}, "review")

    def test_engine_fallbacks(self):
        conf = {"review_engine": "openrouter"}
        self.assertEqual(oc.engine_for(conf, "audit"), "openrouter")
        self.assertEqual(oc.engine_for(conf, "review", True), "openrouter")
        conf["confirm_engine"] = "claude"
        self.assertEqual(oc.engine_for(conf, "review", True), "claude")
        self.assertEqual(oc.engine_for(conf, "review"), "openrouter")

    def test_provider_object(self):
        self.assertEqual(oc.provider_object(cfg(), SLUG), {
            "order": ["host"], "allow_fallbacks": False,
            "require_parameters": True, "data_collection": "deny"})
        full = cfg({"zdr": True})
        full["openrouter"]["models"][SLUG]["quantizations"] = ["fp8"]
        got = oc.provider_object(full, SLUG)
        self.assertEqual((got["zdr"], got["quantizations"]), (True, ["fp8"]))

    def test_allowed_and_cost(self):
        self.assertFalse(oc.allowed({}))
        self.assertTrue(oc.allowed(cfg()))
        spec = oc.model(cfg(), SLUG)
        self.assertEqual(spec.max_tokens, 16000)
        self.assertAlmostEqual(
            oc.cost(spec, 1_000_000, 2_000_000, 4_000_000), 1.0 + 4.0 + 2.0)


KEY = "testkey-0123456789abcdef"
# Тот же ключ, записанный в JSON экранированно: в сырых байтах его нет.
ESCAPED = "".join(f"\\u{ord(c):04x}" for c in KEY)
SPEC = oc.ModelSpec(order=["host"], allow_fallbacks=False, quantizations=[],
                    reasoning=None, price=(1000.0, 2000.0, 500.0),
                    max_tokens=100)


class TestClient(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, *queue):
        fake = FakeOpenRouter(*queue)
        self.addCleanup(fake.close)
        return fake

    def loop(self, fake, **over):
        kwargs = {"base_url": fake.url, "key": KEY, "model": SLUG,
                  "provider": {"order": ["host"]}, "reasoning": None,
                  "max_tokens": 100, "system": "s", "user": "u", "tools": [],
                  "handlers": {"echo": lambda a: str(a.get("x"))},
                  "submit_tool": "submit", "max_turns": 5, "max_cost": None,
                  "timeout": 30, "on_event": lambda _e: None,
                  "estimate": lambda i, o, c: oc.cost(SPEC, i, o, c)}
        kwargs.update(over)
        return or_.run_tools(**kwargs)

    def test_history_keeps_assistant_message_whole(self):
        first = reply(("echo", {"x": 1}), ("echo", {"x": 2}),
                      reasoning_details=[{"type": "r", "data": "xyz"}])
        fake = self.serve(first, reply(("submit", {"ok": 1})))
        run = self.loop(fake)
        history = fake.bodies[1]["messages"]
        self.assertEqual(history[2], first["choices"][0]["message"])
        self.assertEqual(
            [(m["role"], m["tool_call_id"], m["content"]) for m in history[3:]],
            [("tool", "call-0-echo", "1"), ("tool", "call-1-echo", "2")])
        self.assertEqual((run.stop, run.result, run.turns),
                         ("submitted", {"ok": 1}, 2))
        self.assertAlmostEqual(run.cost_usd, 0.02)
        self.assertEqual(run.usage, {"input_tokens": 120, "output_tokens": 20,
                                     "cache_read_input_tokens": 80})

    def test_every_body_asks_for_usage_and_provider(self):
        fake = self.serve(reply(("echo", {})), reply(("submit", {})))
        self.loop(fake, reasoning={"effort": "low"})
        for body in fake.bodies:
            self.assertEqual(body["provider"], {"order": ["host"]})
            self.assertEqual(body["usage"], {"include": True})
            self.assertEqual(body["reasoning"], {"effort": "low"})
            self.assertNotIn("tool_choice", body)

    def test_text_answer_gets_one_forced_request(self):
        fake = self.serve(reply(content="ок"), reply(content="всё равно текст"))
        run = self.loop(fake)
        self.assertEqual(run.stop, "no_submit")
        self.assertEqual(len(fake.bodies), 2)
        self.assertEqual(fake.bodies[1]["tool_choice"]["function"]["name"],
                         "submit")

    def test_last_turn_is_forced(self):
        fake = self.serve(reply(("echo", {})), reply(("echo", {})))
        run = self.loop(fake, max_turns=2)
        self.assertEqual(run.stop, "max_turns")
        self.assertNotIn("tool_choice", fake.bodies[0])
        self.assertIn("tool_choice", fake.bodies[1])

    def test_max_cost_stops_before_the_next_request(self):
        fake = self.serve(reply(("echo", {}), cost=0.5),
                          reply(("submit", {})))
        run = self.loop(fake, max_cost=0.5)
        self.assertEqual(run.stop, "max_cost")
        self.assertEqual(len(fake.bodies), 1)

    def test_missing_cost_marks_it_unknown(self):
        fake = self.serve(reply(("echo", {}), cost=0.25),
                          reply(("submit", {}), cost=None))
        run = self.loop(fake)
        # 0.25 названных провайдером и 0.1 оценки за ход без цены.
        self.assertAlmostEqual(run.cost_usd, 0.35)
        self.assertTrue(run.cost_unknown)

    def test_missing_cost_is_charged_by_the_token_counts(self):
        fake = self.serve(reply(("echo", {}), cost=None),
                          reply(("submit", {})))
        run = self.loop(fake, max_cost=0.05)
        # (60 * 1000 + 10 * 2000 + 40 * 500) / 1e6 = 0.1
        self.assertAlmostEqual(run.cost_usd, 0.1)
        self.assertEqual((run.stop, run.cost_unknown, len(fake.bodies)),
                         ("max_cost", True, 1))

    def test_missing_usage_is_charged_by_size_and_max_tokens(self):
        silent = reply(("echo", {}))
        del silent["usage"]
        fake = self.serve(silent, reply(("submit", {})))
        run = self.loop(fake, system="s" * 3000, max_cost=0.5)
        # 3000 символов / 3 по цене входа плюс max_tokens по цене выхода.
        self.assertGreaterEqual(run.cost_usd, 1000 * 1000 / 1e6 + 0.2)
        self.assertEqual((run.stop, len(fake.bodies)), ("max_cost", 1))

    def test_bad_usage_numbers_go_to_the_conservative_estimate(self):
        def usage(prompt=100, completion=10, cached=0, **cost):
            return {"prompt_tokens": prompt, "completion_tokens": completion,
                    "prompt_tokens_details": {"cached_tokens": cached}, **cost}

        nan, inf = float("nan"), float("inf")
        for bad in (usage(cost=nan), usage(cost=inf), usage(cost=-1),
                    usage(cost=True), usage(cost=10**400),
                    usage(prompt=0, completion=0), usage(prompt=-5),
                    usage(completion=-100000), usage(prompt=True),
                    usage(cached=101), usage(cached=-1), usage(prompt=10**400),
                    usage(prompt=nan)):
            with self.subTest(usage=str(bad)[:120]):
                answer = reply(("echo", {}))
                # Негодны и счётчики: цена берётся по размеру и max_tokens.
                if "cost" in bad:
                    bad["prompt_tokens"] = None
                answer["usage"] = bad
                fake = self.serve(answer, reply(("submit", {})))
                run = self.loop(fake, system="s" * 3000, max_cost=0.5)
                self.assertGreaterEqual(run.cost_usd, 1.2)
                self.assertEqual((run.stop, run.cost_unknown, len(fake.bodies)),
                                 ("max_cost", True, 1))
                self.assertEqual(set(run.usage.values()), {0})

    def test_cut_error_body_is_not_quoted(self):
        body = f'{{"error": {{"message": "{ESCAPED} {"x" * 5000}"}}}}'.encode()
        fake = self.serve((401, body, {}))
        with self.assertRaises(or_.OrError) as cm:
            or_.chat(fake.url, KEY, {}, 10)
        self.assertEqual(str(cm.exception), "HTTP 401: Unauthorized")

    def test_slow_error_body_does_not_hold_the_call(self):
        fake = self.serve((500, {"error": {"message": "x" * 40}}, {}, 0.1))
        started = time.monotonic()
        with self.assertRaises(or_.OrError) as cm:
            or_.chat(fake.url, KEY, {}, 0.5)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(cm.exception.status, 500)

    def test_escaped_key_is_redacted_but_history_is_untouched(self):
        first = reply(("echo", {}), reasoning_details=[{KEY: f"is {KEY}"}])
        second = reply(("submit", f'{{"note": "{ESCAPED}"}}'))
        fake = self.serve(first, second)
        run = self.loop(fake)
        self.assertEqual(fake.bodies[1]["messages"][2],
                         first["choices"][0]["message"])
        self.assertNotIn(KEY, repr(run.result))
        self.assertNotIn(KEY, repr(run.transcript))
        self.assertIn("[REDACTED]", repr(run.transcript[2]))

    def test_escaped_key_in_an_error_body(self):
        raw = f'{{"error": {{"message": "bad {ESCAPED}"}}}}'.encode()
        for status in (401, 200):
            with self.subTest(status=status):
                fake = self.serve((status, raw, {}))
                with self.assertRaises(or_.OrError) as cm:
                    or_.chat(fake.url, KEY, {}, 10)
                text = str(cm.exception)
                self.assertNotIn(KEY, text)
                self.assertNotIn(ESCAPED, text)

    def test_error_keeps_paid_turns(self):
        fake = self.serve(reply(("echo", {})), (429, {}, {"Retry-After": "7"}))
        run = self.loop(fake)
        self.assertEqual((run.stop, run.error.status, run.error.retry_after),
                         ("error", 429, 7.0))
        self.assertAlmostEqual(run.cost_usd, 0.01)

    def test_key_is_never_in_an_error(self):
        echo = {"error": {"message": f"bad key {KEY} " + "x" * 400}}
        for queued in ((401, echo, {}), echo):
            with self.subTest(queued=type(queued).__name__):
                fake = self.serve(queued)
                with self.assertRaises(or_.OrError) as cm:
                    or_.chat(fake.url, KEY, {}, 10)
                self.assertNotIn(KEY[:12], str(cm.exception))
                self.assertIsNone(cm.exception.__cause__)

    def test_redirect_does_not_carry_the_key(self):
        other = self.serve()
        fake = self.serve((302, {}, {"Location": other.url}))
        with self.assertRaises(or_.OrError) as cm:
            or_.chat(fake.url, KEY, {}, 10)
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual(other.headers, [])

    def test_refused_connection_is_status_zero(self):
        fake = FakeOpenRouter()
        fake.close()
        with self.assertRaises(or_.OrError) as cm:
            or_.chat(fake.url, KEY, {}, 5)
        self.assertEqual(cm.exception.status, 0)


if __name__ == "__main__":
    unittest.main()
