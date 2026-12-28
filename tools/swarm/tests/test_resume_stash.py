#!/usr/bin/env python3
"""Продолжение работы задачи из стэша (`--from-stash`, RSF-017)."""
import contextlib
import io
import pathlib
import subprocess
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from test_ladder import CHANGES, DONE, FakeAgents, RepoCase, cli, lp

RED_WHEN_BAD = ["sh", "-c", "! grep -q bad mod.py"]
NOTE = "прошлая работа по этой задаче"


class Agents(FakeAgents):
    """Запоминает дерево, каким его увидел исполнитель каждого раунда."""

    def implement(self, task, feedback, iteration):
        self.seen.append({p.name: p.read_text()
                          for p in self.root.glob("*.py")})
        return super().implement(task, feedback, iteration)


class StashCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.state.save_tasks({"goal": "цель", "tasks": [
            {"id": "t1", "title": "t1", "spec": "s", "acceptance": ["ок"],
             "paths": ["mod.py", "new.py"], "status": "pending"}]})

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout

    def task(self):
        return self.state.load_tasks()["tasks"][0]

    def write(self, **files):
        for name, body in files.items():
            (self.root / f"{name}.py").write_text(body)

    def stash(self, **files):
        """Стэш тем же cleanup, что и у терминального исхода."""
        self.write(**files)
        with contextlib.redirect_stdout(io.StringIO()):
            label = lp.Loop(self.state, {}, None).cleanup(self.task(), "stuck")
        self.state.set_status("t1", "blocked", reason="max_iterations",
                              stash=label)
        return self.git("rev-parse", "stash@{0}").strip()

    def cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["--root", str(self.root), *args])
        self.out = out.getvalue()
        return code

    def go(self, reports=(), verdicts=(), **config):
        cfg = {"gate_command": ["true"], "confirmations": 1,
               "max_iterations": 1, "executor_model": "kimi:base", **config}
        self.agents = Agents(self.root, cfg, reports, verdicts)
        self.agents.seen = []
        self.loop = lp.Loop(self.state, cfg, self.agents)
        with contextlib.redirect_stdout(io.StringIO()):
            return self.loop.run_task(self.task())

    def stashes(self):
        return self.git("stash", "list", "--format=%H").split()


class TestResume(StashCase):
    def test_red_work_is_continued_and_committed(self):
        sha = self.stash(mod="bad\n", new="n = 1\n")
        self.assertEqual(self.cli("retry", "t1", "--from-stash"), 0, self.out)
        self.assertEqual(self.task()["resume_stash"], sha)
        got = self.go(reports=[{**DONE, "body": "x = 2\n"}],
                      gate_command=RED_WHEN_BAD)
        self.assertEqual(got, "done")
        self.assertEqual(self.agents.seen[0],
                         {"mod.py": "bad\n", "new.py": "n = 1\n"})
        self.assertIn(NOTE, self.agents.feedback[0]["note"])
        self.assertEqual(self.git("show", "HEAD:mod.py"), "x = 2\n")
        self.assertEqual(self.git("show", "HEAD:new.py"), "n = 1\n")
        self.assertIsNone(self.task().get("resume_stash"))
        row = self.events("stash_resumed")[0]
        self.assertEqual((row["task"], row["sha"], sorted(row["files"])),
                         ("t1", sha, ["mod.py", "new.py"]))
        self.assertEqual(self.stashes(), [sha])

    def test_answer_keeps_the_decision_and_opens_the_added_path(self):
        self.stash(mod="x = 1\n", extra="e = 1\n")
        data = self.state.load_tasks()
        data["tasks"][0]["paths"] = ["mod.py"]
        self.state.save_tasks(data)
        qid = self.state.ask("t1", "ask_user", "как?", stash="swarm:t1-stuck")
        self.assertEqual(self.cli("inbox"), 0)
        self.assertIn(f'answer {qid} "…" --from-stash', self.out)
        self.assertEqual(self.cli("why", "t1"), 0)
        self.assertIn("--from-stash", self.out)
        self.assertEqual(self.cli("answer", qid, "так", "--add-path",
                                  "extra.py", "--from-stash"), 0, self.out)
        self.assertEqual(self.go(reports=[{**DONE, "body": "x = 2\n"}]), "done")
        fed = self.agents.feedback[0]
        self.assertIn(NOTE, fed["note"])
        self.assertIn("решение человека", fed["note"])
        self.assertEqual(fed["human_answer"], self.task()["human_answer"])
        self.assertEqual(self.git("show", "HEAD:extra.py"), "e = 1\n")

    def test_stashed_file_outside_paths_is_still_caught(self):
        self.stash(stray="s = 1\n")
        self.cli("retry", "t1", "--from-stash")
        self.go(max_iterations=1, max_futile_rounds=1)
        self.assertEqual(self.events("scope_violation")[0]["unexpected"],
                         ["stray.py"])

    def test_untouched_operator_edit_stays_in_the_tree(self):
        """Прогон с --force поверх правок человека (FAC-017)."""
        (self.root / "notes.txt").write_text("моё\n")
        self.assertEqual(self.go(verdicts=[CHANGES]), "blocked")
        self.assertEqual((self.root / "notes.txt").read_text(), "моё\n")
        sha = self.stashes()[0]
        self.assertEqual(self.git("stash", "show", "--name-only",
                                  "--include-untracked", sha).split(), ["mod.py"])
        self.assertEqual(self.events("stash_mixed"), [])

    def test_operator_file_changed_by_the_task_is_stashed_and_named(self):
        self.write(mod="моё\n")
        self.assertEqual(self.go(verdicts=[CHANGES]), "blocked")
        self.assertEqual(self.events("stash_mixed")[0]["files"], ["mod.py"])
        self.assertEqual(self.git("show", "stash@{0}:mod.py"), "x = 1\n")

    def test_plain_retry_starts_clean(self):
        sha = self.stash(new="n = 1\n")
        self.cli("retry", "t1", "--from-stash")
        self.assertEqual(self.go(verdicts=[CHANGES]), "blocked")
        self.assertIn(sha, self.stashes())
        self.assertEqual(self.cli("retry", "t1"), 0, self.out)
        self.assertEqual(self.go(), "done")
        self.assertNotIn("new.py", self.agents.seen[0])
        self.assertIsNone(self.agents.feedback[0])

    def test_plain_retry_drops_an_unused_resume(self):
        self.stash(new="n = 1\n")
        self.cli("retry", "t1", "--from-stash")
        self.assertEqual(self.go(gate_command=["false"]), "blocked")
        self.assertEqual(self.cli("retry", "t1"), 0, self.out)
        self.assertNotIn("resume_stash", self.task())

    def test_budget_stop_is_resumable(self):
        """Задача после стопа pending, работа в стэше (FAC-018)."""
        self.write(new="n = 1\n")
        said = []
        lp.Loop(self.state, {}, None, ui=said.append)._budget_stop(
            self.task(), 1.0, 1.0)
        self.assertEqual(self.task()["status"], "pending")
        self.assertIn("swarm retry t1 --from-stash", said[0])
        self.assertEqual(self.cli("why", "t1"), 0)
        self.assertIn("retry t1 --from-stash", self.out)
        self.assertEqual(self.cli("retry", "t1"), 2)
        self.assertEqual(self.cli("retry", "t1", "--from-stash"), 0, self.out)
        self.assertEqual(self.go(), "done")
        self.assertEqual(self.git("show", "HEAD:new.py"), "n = 1\n")

    def test_newest_stash_with_the_label_wins(self):
        self.stash(new="old\n")
        newer = self.stash(new="new\n")
        self.cli("retry", "t1", "--from-stash")
        self.assertEqual(self.task()["resume_stash"], newer)

    def test_duel_is_not_played(self):
        self.stash(new="n = 1\n")
        self.cli("retry", "t1", "--from-stash")
        duel = sys.modules["loop"].duel
        real, asked = duel.plan, []
        duel.plan = lambda *a: asked.append(a)
        self.addCleanup(setattr, duel, "plan", real)
        self.assertEqual(self.go(), "done")
        self.assertEqual(asked, [])


class TestResumeFailure(StashCase):
    def check_blocked(self, got, stashes):
        self.assertEqual(got, "blocked")
        task = self.task()
        self.assertEqual((task["status"], task["reason"], task["stash"]),
                         ("blocked", "stash_conflict", "swarm:t1-stuck"))
        self.assertIsNone(task.get("resume_stash"))
        self.assertEqual(self.agents.calls, [])
        self.assertLessEqual(
            len(self.events("stash_resume_failed")[-1]["stderr"]), 300)
        self.assertEqual(self.state.questions()[-1]["qid"], task["question_id"])
        self.assertEqual(self.stashes(), stashes)

    def test_conflict_restores_the_tree(self):
        sha = self.stash(mod="x = 1\n", new="n = 1\n")
        self.write(mod="x = 9\n")
        self.git("commit", "-qam", "other")
        self.write(foreign="f = 1\n")
        self.cli("retry", "t1", "--from-stash")
        self.check_blocked(self.go(), [sha])
        self.assertEqual(self.git("status", "--porcelain").strip(),
                         "?? foreign.py")
        self.assertEqual((self.root / "foreign.py").read_text(), "f = 1\n")
        self.assertEqual((self.root / "mod.py").read_text(), "x = 9\n")

    def test_stash_over_foreign_dirt_is_not_applied(self):
        # Застейдженную чужую правку git слил бы со стэшем молча.
        (self.root / "mod.py").write_text("a = 0\n\n\n\n\nb = 0\n")
        self.git("commit", "-qam", "base")
        sha = self.stash(mod="a = 1\n\n\n\n\nb = 0\n")
        self.write(mod="a = 0\n\n\n\n\nb = 1\n")
        self.git("add", "mod.py")
        self.cli("retry", "t1", "--from-stash")
        self.check_blocked(self.go(), [sha])
        self.assertEqual((self.root / "mod.py").read_text(),
                         "a = 0\n\n\n\n\nb = 1\n")

    def test_forged_sha_is_refused(self):
        sha = self.stash(new="n = 1\n")
        self.git("stash", "drop", "-q")  # объект жив, в списке его нет
        for forged in (sha, "stash@{0}", "--index", 5):
            with self.subTest(forged=forged):
                self.state.set_status("t1", "pending", resume_stash=forged)
                self.check_blocked(self.go(), [])
                self.assertFalse((self.root / "new.py").exists())

    def test_cli_refuses_without_a_stash(self):
        qid = self.state.ask("t1", "ask_user", "как?")
        for label in (None, "swarm:t1-gone", 7):
            with self.subTest(label=label):
                self.state.set_status("t1", "blocked", stash=label)
                before = self.state.tasks_path.read_text()
                for args in (("retry", "t1"), ("answer", qid, "так")):
                    self.assertEqual(self.cli(*args, "--from-stash"), 2)
                    self.assertIn("стэш", self.out)
                self.assertEqual(self.state.tasks_path.read_text(), before)
                self.assertEqual(self.state.questions()[0]["status"], "open")


if __name__ == "__main__":
    unittest.main()
