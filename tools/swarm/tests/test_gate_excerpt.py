"""Красный гейт: полный лог в файле, выдержка исполнителю и в разбор (RSF-017).

На Restate три строки хвоста были концом дампа исключения без самого
сообщения, и задача три раунда правилась наугад.
"""
import contextlib
import io
import json
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "swarm"))

import cli
import vocab
from tests.test_gate_lanes import GREEN, LaneCase

MESSAGE = "Error: Nest can't resolve dependencies of the OrderService"
DUMP = f"""
import sys
for i in range(30): print('boot line', i)
print({MESSAGE!r})
for i in range(30): print('    at frame', i)
for i in range(12): print('  }}')
sys.exit(1)
"""


def py(code):
    return [sys.executable, "-c", code]


NEST = {"name": "nest", "command": py(DUMP), "when": "always"}
AFTER = {"name": "after", "command": GREEN, "when": "always"}
BEFORE = {"name": "before", "command": GREEN, "when": "always"}


class TestExcerpt(LaneCase):
    def red(self, *lanes, **config):
        ok, tail = self.loop(*lanes, **config).gate({"id": "t"})
        self.assertFalse(ok)
        return tail

    def log(self, n=1):
        return (self.state.dir / "log" / f"t-gate-{n}.log").read_bytes()

    def test_message_above_the_dump_reaches_the_excerpt(self):
        tail = self.red(BEFORE, NEST, AFTER)
        lines = tail.splitlines()
        self.assertEqual(lines[0], "[lane nest]")
        self.assertIn(MESSAGE, lines)
        self.assertIn("boot line 29", lines)
        self.assertEqual(lines[-11:-1], ["  }"] * 10)
        self.assertEqual(lines[-1], "полный лог: .swarm/log/t-gate-1.log")
        row = self.rows()[-1]
        self.assertEqual((row["tail"], row["log"], row["truncated"]),
                         (tail[:300], ".swarm/log/t-gate-1.log", False))

    def test_excerpt_is_capped_and_keeps_the_end(self):
        tail = self.red(gate_command=py(
            "for i in range(500): print('Error', i, 'x' * 1000)\n"
            "raise SystemExit(1)"))
        self.assertLessEqual(len(tail), 4000)
        self.assertIn("Error 0 ", tail)
        self.assertIn("Error 499 ", tail)
        self.assertTrue(tail.endswith("t-gate-1.log"))

    def test_secrets_and_ansi_reach_neither_the_excerpt_nor_the_log(self):
        # Путь к логу стоит в выдержке: исполнитель волен его прочитать.
        key = "sk-" + "abcdefghijklmnopqrstuvwx1234"
        tail = self.red(gate_command=py(
            "import sys\n"
            f"sys.stdout.buffer.write(b'\\x1b[31mError\\x1b[0m \\xff {key}\\n')\n"
            "raise SystemExit(1)"))
        for text in (tail, self.log().decode()):
            self.assertIn("Error \ufffd", text)
            self.assertNotIn(key, text)
            self.assertNotIn("\x1b", text)

    def test_second_red_run_keeps_the_first_log(self):
        self.red(gate_command=py("print('first'); raise SystemExit(1)"))
        self.red(gate_command=py("print('second'); raise SystemExit(1)"))
        self.assertEqual(self.log(1), b"first\n")
        self.assertEqual(self.log(2), b"second\n")

    def test_huge_output_is_cut_in_the_middle_and_marked(self):
        tail = self.red(gate_command=py(
            "print('HEAD'); print(('y' * 99 + '\\n') * 52000); print('END')\n"
            "raise SystemExit(1)"))
        data = self.log()
        self.assertLess(len(data), 2 * 1024 * 1024 + 200)
        self.assertGreater(len(data), 2 * 1024 * 1024)
        self.assertTrue(data.startswith(b"HEAD"))
        self.assertTrue(data.endswith(b"END\n"))
        self.assertIn("обрезано".encode(), data)
        self.assertTrue(self.rows()[-1]["truncated"])
        self.assertTrue(vocab.lane_field(tail)["truncated"])

    def test_timeout_leaves_log_and_excerpt_and_still_raises(self):
        slow = py("import time\nprint('Error: stuck', flush=True)\ntime.sleep(30)")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.loop(gate_command=slow, gate_timeout=2).gate({"id": "t"})
        row = self.rows()[-1]
        self.assertFalse(row["ok"])
        self.assertIn("таймаут", row["excerpt"])
        self.assertIn("Error: stuck", row["excerpt"])
        self.assertIn(b"Error: stuck", self.log())

    def test_green_tail_is_three_lines_and_writes_no_log(self):
        loop = self.loop(gate_command=py("for i in range(9): print(i)"))
        self.assertEqual(loop.gate({"id": "t"}), (True, "6\n7\n8"))
        self.assertEqual(list((self.state.dir / "log").glob("*gate*")), [])


class TestLoopSurfaces(LaneCase):
    def setUp(self):
        super().setUp()
        self.state.save_tasks({"goal": "цель", "tasks": [{
            "id": "t", "title": "задача", "status": "pending",
            "paths": ["src/**"], "deps": []}]})

    def journal(self, kind):
        lines = self.state.journal_path.read_text().splitlines()
        return [r for r in map(json.loads, lines) if r.get("kind") == kind]

    def why(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["--root", str(self.root), "why", "t"])
        return out.getvalue()

    def test_baseline_red_carries_lane_log_excerpt_and_why_shows_them(self):
        self.loop(NEST).run_task(self.state.load_tasks()["tasks"][0])
        (event,) = self.journal("baseline_red")
        self.assertEqual(event["lane"], "nest")
        self.assertEqual(event["log"], ".swarm/log/t-gate-1.log")
        self.assertIn(MESSAGE, event["excerpt"])
        self.assertIn(event["log"], vocab.narrate(event))
        out = self.why()
        self.assertIn(MESSAGE, out)
        self.assertIn("полный лог: .swarm/log/t-gate-1.log", out)

    def test_three_red_rounds_are_diagnosed_by_the_gate(self):
        marker = self.root / ".swarm" / "broken"
        lane = {**NEST, "command": py(
            f"import os, sys\nif os.path.exists({str(marker)!r}):\n"
            f"    print({MESSAGE!r})\n    sys.exit(1)")}

        class Agents:
            def implement(self, task, feedback, iteration):
                marker.write_text("x")
                return {"status": "completed", "summary": "s"}

        loop = self.loop(lane, max_iterations=3, gate_reuse=False)
        loop.agents = Agents()
        loop.run_task(self.state.load_tasks()["tasks"][0])
        events = self.journal("gate_failed")
        self.assertEqual([e["lane"] for e in events], ["nest"] * 3)
        self.assertIn(MESSAGE, events[0]["excerpt"])
        diagnosis = self.state.load_tasks()["tasks"][0]["diagnosis"]
        self.assertIn("3 раунд(ов) подряд красный гейт на лейне nest", diagnosis)
        self.assertIn(MESSAGE, diagnosis)
        self.assertIn("полный лог: .swarm/log/t-gate-3.log", diagnosis)
        self.assertNotIn("механической причины", diagnosis)
        self.assertIn(MESSAGE, self.why())


if __name__ == "__main__":
    unittest.main()
