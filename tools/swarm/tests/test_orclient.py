#!/usr/bin/env python3
"""OpenRouter: настройки (FAC-002). Ни одного запроса наружу."""
import importlib.util
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


engines = _load("engines")
oc = _load("orconfig")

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


if __name__ == "__main__":
    unittest.main()
