#!/usr/bin/env python3
"""FAC-005: git-страж в окружении исполнителя. Git и подпроцессы настоящие."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "swarm"))

import agents as ag  # noqa: E402
import gitguard  # noqa: E402
import gitops  # noqa: E402
import loop as lp  # noqa: E402
import tester  # noqa: E402
import unclear  # noqa: E402
from tests.test_budget_guard import RepoCase  # noqa: E402

ENGINES = ("kimi", "claude", "zcode", "opencode")
OPENROUTER = {"code": "allow",
              "models": {"fake/model": {"order": ["x"], "price": [1, 1, 1]}}}


def git(root, *args, env=None):
    return subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, check=False, env=env)


def snapshot(root):
    return (git(root, "rev-parse", "HEAD").stdout,
            git(root, "symbolic-ref", "HEAD").stdout,
            git(root, "for-each-ref").stdout)


class TestHook(RepoCase):
    def setUp(self):
        super().setUp()
        (self.root / "a.py").write_text("x = 1\n")
        git(self.root, "commit", "-qam", "second")
        hooks = gitguard.install(self.state.dir)
        self.assertEqual(hooks, gitguard.install(self.state.dir))
        self.env = {**os.environ, **gitguard.env(self.root, hooks)}

    def test_history_is_read_only(self):
        for cmd in ("git commit -am x", "git -C . commit -am x",
                    'sh -c "git commit --no-verify -am x"', "git stash",
                    "git tag t", "git reset HEAD~1", "git branch b"):
            with self.subTest(cmd):
                (self.root / "a.py").write_text("x = 2\n")
                before = snapshot(self.root)
                done = subprocess.run(cmd, shell=True, cwd=self.root,  # noqa: S602
                                      env=self.env, capture_output=True,
                                      check=False)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(snapshot(self.root), before)

    def test_reading_and_foreign_repositories_work(self):
        (self.root / "a.py").write_text("x = 2\n")
        for args in (["diff"], ["status"], ["add", "-A"]):
            self.assertEqual(git(self.root, *args, env=self.env).returncode, 0,
                             args)
        with tempfile.TemporaryDirectory() as other:
            for args in (["init", "-q"], ["config", "user.name", "t"],
                         ["config", "user.email", "t@t"],
                         ["commit", "-q", "--allow-empty", "-m", "x"]):
                done = git(other, *args, env=self.env)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_worktree_is_guarded_by_its_own_gitdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = pathlib.Path(tmp, "wt")
            git(self.root, "worktree", "add", "-q", "--detach", str(wt))
            env = {**os.environ,
                   **gitguard.env(wt, gitguard.install(self.state.dir))}
            done = git(wt, "commit", "--allow-empty", "-m", "x", env=env)
            self.assertNotEqual(done.returncode, 0)

    def test_operator_git_config_from_env_survives(self):
        with mock.patch.dict(os.environ, {
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "op"}):
            env = gitguard.env(self.root, "/h")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "core.hooksPath")
        self.assertNotIn("GIT_CONFIG_KEY_0", env)


class FakeCli(RepoCase):
    """Все CLI в PATH — один скрипт: пишет своё окружение и пробует коммит."""

    def setUp(self):
        super().setUp()
        self.bin = pathlib.Path(tempfile.mkdtemp(prefix="fake-cli-"))
        self.addCleanup(shutil.rmtree, self.bin, ignore_errors=True)
        for name in ENGINES:
            script = self.bin / name
            script.write_text(
                "#!/bin/sh\n"
                '[ "$1" = --version ] && { echo 1.16.2; exit 0; }\n'
                f'env > "{self.bin}/env"\n'
                "git commit -q --allow-empty -m agent 2>/dev/null\n"
                f'echo $? > "{self.bin}/rc"\n')
            script.chmod(0o755)
        patch = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "OPENROUTER_API_KEY": "dummy"})
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("GIT_CONFIG_COUNT", "SWARM_GUARD_GITDIR"):
            os.environ.pop(name, None)

    def agents(self, engine, **extra):
        cfg = {"executor_engine": engine, "openrouter": OPENROUTER,
               "total_budget_usd": 100, "executor_budget_usd": 10,
               "executor_model": "fake/model" if engine == "opencode" else "",
               **extra}
        agents = ag.Agents(self.state, cfg)
        agents.loop_mod = lp
        return agents

    def task(self):
        return self.state.load_tasks()["tasks"][0]

    def seen(self):
        lines = (self.bin / "env").read_text().splitlines()
        return dict(x.split("=", 1) for x in lines if "=" in x)

    def assert_guarded(self):
        env = self.seen()
        self.assertEqual(env.get("GIT_CONFIG_COUNT"), "1")
        self.assertEqual(env.get("GIT_CONFIG_KEY_0"), "core.hooksPath")
        self.assertEqual(env.get("GIT_CONFIG_VALUE_0"),
                         str(self.state.dir.resolve() / "guard" / "hooks"))
        self.assertEqual(env.get("SWARM_GUARD_GITDIR"),
                         str(self.root.resolve() / ".git"))
        self.assertNotEqual((self.bin / "rc").read_text().strip(), "0")

    def kinds(self):
        return [json.loads(x)["kind"]
                for x in self.state.journal_path.read_text().splitlines()]

    def test_every_cli_engine_is_guarded_and_orchestrator_commits(self):
        head = git(self.root, "rev-parse", "HEAD").stdout
        for engine in ENGINES:
            with self.subTest(engine):
                (self.bin / "env").unlink(missing_ok=True)
                self.agents(engine).implement(self.task(), None, 1)
                self.assert_guarded()
        self.assertEqual(git(self.root, "rev-parse", "HEAD").stdout, head)
        self.assertEqual(self.kinds().count("guard_installed"), 1)

        agents = self.agents("kimi")
        agents.commit_message = lambda task, diff: "work"
        loop = lp.Loop(self.state, agents.config, agents, ui=lambda *a: None)
        (self.root / "a.py").write_text("x = 3\n")
        self.assertTrue(gitops.commit(loop, self.task()))
        self.assertNotEqual(git(self.root, "rev-parse", "HEAD").stdout, head)

    def test_tester_and_unclear_are_guarded(self):
        task = self.task()
        for name, call in (
                ("tester", lambda a: tester.write_tests(a, task, "g", "")),
                ("unclear", lambda a: unclear.find(a, task, "g"))):
            with self.subTest(name):
                (self.bin / "env").unlink(missing_ok=True)
                call(self.agents("kimi"))
                self.assert_guarded()

    def test_switched_off(self):
        self.agents("kimi", git_guard=False).implement(self.task(), None, 1)
        env = self.seen()
        self.assertNotIn("SWARM_GUARD_GITDIR", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)

    def test_failed_install_is_journalled_and_work_goes_on(self):
        with mock.patch.object(gitguard, "install", side_effect=OSError("ro")):
            self.agents("kimi").implement(self.task(), None, 1)
        self.assertNotIn("SWARM_GUARD_GITDIR", self.seen())
        self.assertIn("guard_failed", self.kinds())


if __name__ == "__main__":
    unittest.main()
