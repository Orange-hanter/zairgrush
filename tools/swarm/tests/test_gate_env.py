#!/usr/bin/env python3
"""Окружение проверок и правка swarm.toml исполнителем (FAC-016)."""
import contextlib
import io
import json
import os
import pathlib
import sys
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "swarm")]

import clirun  # noqa: E402
import taskspec  # noqa: E402
import verify  # noqa: E402
from test_ladder import DONE, FakeAgents, RepoCase, engines, lp  # noqa: E402

SECRETS = {"SWARM_T_API_KEY": "k1", "SWARM_T_TOKEN": "k2",
           "SWARM_T_PLAIN": "p", "SWARM_T_URL": "postgres://u:pw@h/db"}
SHOW = [sys.executable, "-c",
        "import os; print(sorted(k for k in os.environ if 'SWARM_T_' in k))"]
SCRUBBED = {"gate_env": "scrubbed", "gate_pass_env": ["SWARM_T_TOKEN"]}
LEFT = "['SWARM_T_PLAIN', 'SWARM_T_TOKEN']"
ALL = str(sorted(SECRETS))


class TestGateEnv(RepoCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, SECRETS)
        patch.start()
        self.addCleanup(patch.stop)

    def seen(self, **config):
        """Что напечатали команда гейта и лейн."""
        lane = {"name": "boot", "when": "always",
                "command": [*SHOW[:2], SHOW[2] + "; raise SystemExit(1)"]}
        loop = lp.Loop(self.state, {"gate_command": SHOW, "gate_lanes": [lane],
                                    **config}, None, ui=lambda *a: None)
        loop.gate({"id": "t"})
        rows = [json.loads(x) for x in
                self.state.metrics_path.read_text().splitlines()]
        return {r["lane"]: r["tail"] for r in rows if r["phase"] == "gate"}

    def test_scrubbed_gate_and_lane(self):
        got = self.seen(**SCRUBBED)
        self.assertEqual(got["main"], LEFT)
        self.assertIn(LEFT, got["boot"])

    def test_default_inherits_everything(self):
        got = self.seen()
        self.assertEqual(got["main"], ALL)
        self.assertIn(ALL, got["boot"])
        self.assertIsNone(engines.gate_env({}))

    def test_reviewer_checks_and_planner_suite(self):
        env = engines.gate_env(SCRUBBED)
        with mock.patch.object(verify, "build", return_value=SHOW):
            got = verify.run_requests([{"kind": "x"}], str(self.root), env=env)
        self.assertEqual(got[0]["output"], LEFT)
        self.assertIn(LEFT, taskspec.suite(self.root, SHOW, 60, env))

    def test_bad_values_are_refused_before_the_run(self):
        for bad in ({"gate_env": "clean"}, {"gate_pass_env": "PATH"},
                    {"gate_pass_env": [1]}):
            with self.subTest(bad), contextlib.redirect_stderr(
                    io.StringIO()) as err:
                self.assertFalse(clirun._engine_preflight(bad))
                self.assertIn("gate_", err.getvalue())

    def test_names_are_logged_once_without_values(self):
        lp.Loop(self.state, {"gate_command": SHOW, **SCRUBBED}, None,
                ui=lambda *a: None).run()
        text = self.state.journal_path.read_text()
        rows = [r for r in map(json.loads, text.splitlines())
                if r["kind"] == "gate_env_scrubbed"]
        self.assertEqual(len(rows), 1)
        self.assertIn("SWARM_T_API_KEY", rows[0]["names"])
        self.assertNotIn("SWARM_T_TOKEN", rows[0]["names"])
        self.assertNotIn("postgres://", text)


class ConfigEditor(FakeAgents):
    def implement(self, task, feedback, iteration):
        if self.edit:
            (self.root / "swarm.toml").write_text(self.edit)
        return super().implement(task, feedback, iteration)


class TestConfigChange(RepoCase):
    def queue(self, edit, gate=("true",)):
        self.state.save_tasks({"goal": "цель", "tasks": [
            {"id": t, "title": t, "spec": "s", "acceptance": ["ок"],
             "paths": ["mod.py"], "status": "pending"} for t in ("t1", "t2")]})
        (self.root / "swarm.toml").write_text('gate_command = ["false"]\n')
        cfg = {"gate_command": list(gate), "confirmations": 1,
               "executor_model": "kimi:base"}
        agents = ConfigEditor(self.root, cfg, [DONE, DONE], [])
        agents.edit = edit
        self.said = []
        return lp.Loop(self.state, cfg, agents, ui=self.said.append).run()

    def test_edit_stops_the_queue_and_names_the_line(self):
        results = self.queue('gate_command = ["true"]\n')
        self.assertEqual(results, {"t1": "done", "_config": "changed"})
        self.assertEqual(clirun._run_verdict(results),
                         clirun.EXIT_NEEDS_HUMAN)
        rows = [r for r in map(json.loads, self.state.journal_path.read_text()
                               .splitlines()) if r["kind"] == "config_changed"]
        self.assertEqual([r["task"] for r in rows], ["t1"])
        self.assertIn('+gate_command = ["true"]', rows[0]["diff"])
        self.assertIn('-gate_command = ["false"]', "\n".join(self.said))

    def test_edit_by_a_model_written_test_is_noticed(self):
        """Файл правит команда гейта, а не исполнитель."""
        results = self.queue(None, [
            "sh", "-c", "echo 'gate_timeout = 1' >> swarm.toml"])
        self.assertEqual(results, {"t1": "done", "_config": "changed"})

    def test_untouched_config_changes_nothing(self):
        self.assertEqual(self.queue(None), {"t1": "done", "t2": "done"})


if __name__ == "__main__":
    unittest.main()
