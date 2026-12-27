"""Лейны гейта: boot smoke и интеграционные проверки по путям задачи."""
import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent / "swarm"
sys.path.insert(0, str(HERE))

import board  # noqa: E402
import cli  # noqa: E402
import loop as lp  # noqa: E402
import state as st  # noqa: E402
import vocab  # noqa: E402

GREEN = [sys.executable, "-c", "print('suite ok')"]
RED = [sys.executable, "-c",
       "print('a'); print('b'); print('boom'); raise SystemExit(1)"]
API = {"name": "api", "command": GREEN, "paths": ["src/api/**"]}
BOOT = {"name": "boot", "command": RED, "when": "always"}


class LaneCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        for args in (["init", "-q"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@t"],
                     ["commit", "-qm", "init", "--allow-empty"]):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        self.state = st.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})

    def loop(self, *lanes, **config):
        return lp.Loop(self.state, {"gate_command": GREEN,
                                    "gate_lanes": list(lanes), **config},
                       None, ui=lambda *a: None)

    def rows(self):
        lines = self.state.metrics_path.read_text().splitlines()
        return [m for m in map(json.loads, lines) if m.get("phase") == "gate"]

    def ran(self):
        return [m["lane"] for m in self.rows()]


class TestChain(LaneCase):
    def test_red_lane_fails_green_gate_command(self):
        ok, tail = self.loop(BOOT).gate({"id": "t"})
        self.assertFalse(ok)
        self.assertEqual(tail.splitlines(), [
            "[lane boot]", "a", "b", "boom",
            "полный лог: .swarm/log/t-gate-1.log"])
        self.assertEqual([(m["lane"], m["ok"]) for m in self.rows()],
                         [("main", True), ("boot", False)])
        self.assertTrue(all("dur_s" in m for m in self.rows()))

    def test_first_red_lane_stops_the_chain(self):
        self.loop(BOOT, {**API, "when": "always"}).gate({"id": "t"})
        self.assertEqual(self.ran(), ["main", "boot"])

    def test_red_gate_command_skips_lanes(self):
        ok, tail = self.loop(BOOT, gate_command=RED).gate({"id": "t"})
        self.assertFalse(ok)
        self.assertNotIn("[lane", tail)
        self.assertEqual(self.ran(), ["main"])

    def test_green_chain_returns_main_tail(self):
        quiet = {**API, "command": [sys.executable, "-c", "print('lane')"]}
        task = {"id": "t", "paths": ["src/api/x.py"]}
        loop = self.loop(quiet)
        self.assertEqual(loop.gate(task), (True, "suite ok"))
        self.assertEqual(loop.gate(task), (True, "suite ok"))
        self.assertEqual(self.ran(), ["main", "api", "main"])

    def test_lane_timeout_defaults_to_gate_timeout(self):
        loop = self.loop({**API, "when": "always"},
                         {**API, "name": "slow", "when": "always", "timeout": 5},
                         gate_timeout=77)
        seen, orig = [], loop.sh

        def spy(cmd, timeout=900):
            if cmd == GREEN:
                seen.append(timeout)
            return orig(cmd, timeout)

        loop.sh = spy
        loop.gate({"id": "t"})
        self.assertEqual(seen, [77, 77, 5])


class TestSelection(LaneCase):
    def selected(self, task_paths, lane_glob="src/api/**"):
        self.loop({**API, "paths": [lane_glob]},
                  gate_reuse=False).gate({"id": "t", "paths": task_paths})
        return "api" in self.ran()

    def test_task_path_matches(self):
        self.assertTrue(self.selected(["src/api/x.py"]))

    def test_unrelated_task_path(self):
        self.assertFalse(self.selected(["docs/**"]))

    def test_narrower_lane_glob(self):
        self.assertTrue(self.selected(["src/**"], "src/api/v1/**"))

    def test_wider_lane_glob(self):
        self.assertTrue(self.selected(["src/api/v1/*.py"], "src/**"))

    def test_disjoint_lane_glob(self):
        self.assertFalse(self.selected(["src/web/**"], "src/api/**"))

    def test_changed_file_selects_lane(self):
        (self.root / "src" / "api").mkdir(parents=True)
        (self.root / "src" / "api" / "y.py").write_text("y = 1\n")
        self.assertTrue(self.selected(["docs/**"]))

    def test_renamed_file_selects_lane_by_old_path(self):
        (self.root / "src" / "api").mkdir(parents=True)
        (self.root / "src" / "api" / "y.py").write_text("y = 1\n")
        for args in (["add", "-A"], ["commit", "-qm", "api"],
                     ["mv", "src/api/y.py", "moved.py"]):
            subprocess.run(["git", *args], cwd=self.root, check=True)
        self.assertTrue(self.selected(["docs/**"]))


class TestReuse(LaneCase):
    def test_green_without_lane_is_not_reused_where_lane_selected(self):
        loop = self.loop({**API, "command": RED})
        self.assertTrue(loop.gate({"id": "a", "paths": ["docs/**"]})[0])
        self.assertFalse(loop.gate({"id": "b", "paths": ["src/api/x.py"]})[0])


class TestConfig(LaneCase):
    def load(self, toml):
        (self.root / "swarm.toml").write_text(toml, encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            return cli.load_config(self.root)

    def test_valid_lanes_load(self):
        cfg = self.load('[[gate_lanes]]\nname = "boot"\n'
                        'command = ["true"]\nwhen = "always"\n')
        self.assertEqual(cfg["gate_lanes"][0]["name"], "boot")

    def test_bad_lanes_are_refused_with_the_reason(self):
        lane = '[[gate_lanes]]\nname = "a"\ncommand = ["true"]\n'
        ok = lane + 'when = "always"\n'
        cases = {
            "дубликат": ok + ok,
            "незнакомые ключи (cmd)": ok + "cmd = 1\n",
            "paths": lane,
            "name": '[[gate_lanes]]\ncommand = ["true"]\n',
            "command": '[[gate_lanes]]\nname = "a"\nwhen = "always"\n',
            "when": lane + 'when = "never"\n',
            "timeout": ok + "timeout = 0\n",
            "main": ok.replace('"a"', '"main"'),
            "массив": 'gate_lanes = "boot"\n',
        }
        for word, toml in cases.items():
            with self.subTest(word):
                with self.assertRaises(cli.state_mod.StateError) as caught:
                    self.load(toml)
                self.assertIn(word, str(caught.exception))

    def doctor(self, toml):
        (self.root / "swarm.toml").write_text(toml, encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            cli.main(["--root", str(self.root), "doctor"])
        return out.getvalue()

    def test_doctor_lists_lanes_and_warns_without_always(self):
        out = self.doctor('[[gate_lanes]]\nname = "api"\n'
                          'command = ["true"]\npaths = ["src/**"]\n')
        self.assertIn("лейн api (src/**): true", out)
        self.assertIn("гейт не запускает приложение", out)
        out = self.doctor('[[gate_lanes]]\nname = "boot"\n'
                          'command = ["true"]\nwhen = "always"\n')
        self.assertNotIn("гейт не запускает приложение", out)


class TestSurfaces(LaneCase):
    def test_report_names_the_lane(self):
        _ok, tail = self.loop(BOOT).gate({"id": "t"})
        field = vocab.lane_field(tail)
        self.assertEqual(field, {"lane": "boot", "excerpt": tail,
                                 "log": ".swarm/log/t-gate-1.log"})
        for kind in ("gate_failed", "baseline_red"):
            self.assertIn("лейн boot", vocab.narrate({"kind": kind, **field}))

    def test_board_names_the_lane_and_counts_gate_runs(self):
        self.loop(BOOT).gate({"id": "t"})
        rows = self.rows()
        self.assertEqual([s["note"] for s in board._timeline(rows)],
                         ["", "лейн boot"])
        self.assertEqual(board._totals(rows, [])["gate"],
                         {"ok": 0, "fail": 1, "reused": 0})


if __name__ == "__main__":
    unittest.main()
