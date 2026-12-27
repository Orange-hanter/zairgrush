#!/usr/bin/env python3
"""Интеграционные тесты против НАСТОЯЩЕГО git.

Остальные наборы работают на моках `_sh`, и это скрыло целый класс
дефектов: петля разговаривала с git через три несогласованных
представления — границы по `git status --porcelain`, ревью по `git diff`,
коммит по `git add -A`. Мок возвращал то, что от него ждали, поэтому
расхождение между представлениями было невидимо.

Здесь всё наоборот: временный репозиторий, настоящие команды, проверка
того, что три представления сходятся на одном и том же множестве
изменений. Главный случай — СОЗДАНИЕ файла: `git diff` его не показывает,
и ревьюер одобрял пустоту, пока `git add -A` этот файл коммитил.
"""
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT_DIR / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load("state")
lp = _load("loop")
gitops = sys.modules["gitops"]
ag = _load("agents")


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, check=False)


class GitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@t")
        (self.root / "src").mkdir()
        (self.root / "src" / "existing.py").write_text("def old():\n    return 1\n")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_existing.py").write_text(
            "def test_old():\n    pass\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "init")
        self.state = st.SwarmState(self.root)
        self.state.save_tasks({"goal": "цель", "tasks": []})
        self.loop = lp.Loop(self.state, {}, None)

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, rel, text="def added():\n    return 2\n"):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    TASK = {"id": "t1", "title": "t", "type": "feature",
            "paths": ["src/new_module.py", "src/existing.py"]}


class TestNewFileIsVisible(GitCase):
    """Созданный файл обязан быть виден всем трём представлениям."""

    def test_scope_check_sees_new_file_by_name(self):
        """Без -uall статус схлопывает каталог в `?? src/`.

        Такая строка не совпадёт ни с одним глобом из paths, и задача
        «создай модуль» гарантированно выжигает лимит итераций с ложным
        диагнозом «слишком крупная».
        """
        self.create("src/new_module.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertTrue(ok, f"новый файл в границах задачи отвергнут: {bad}")

    def test_new_file_outside_paths_is_caught(self):
        self.create("src/sneaky.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertFalse(ok)
        self.assertIn("src/sneaky.py", bad,
                      "нарушение обязано называться поимённо, а не каталогом")

    def test_protected_paths_as_plain_string_falls_back_with_warning(self):
        """Строка вместо списка — опечатка конфига, а не глоб из букв.

        Раньше fnmatch перебирал СИМВОЛЫ строки, защита молча исчезала.
        Теперь: предупреждение через loop.ui и работа на умолчании —
        чужой тест в защищённой зоне по-прежнему ловится (поимённо в
        touched, а не внешним bad-путём).
        """
        warnings: list[str] = []
        self.loop.ui = warnings.append
        self.loop.config["protected_paths"] = "tests/*"
        task = dict(self.TASK)
        # */other.py — разрешён широким НЕзащищённым паттерном, но сам
        # файл защищён и не отперт: ловится именно защитой (touched), а
        # не внешним bad-путём. С дроблением на буквы защита исчезла бы.
        task["paths"] = ["src/existing.py", "*/other.py"]
        self.create("tests/other.py")
        ok, _bad, touched = self.loop.scope_check(task)
        self.assertFalse(ok)
        self.assertIn("tests/other.py", touched,
                      "защита не исчезла из-за строки в конфиге")
        self.assertTrue(any("protected_paths" in w for w in warnings),
                        f"предупреждение обязано быть громким: {warnings}")

    def test_new_file_in_nested_dir_named_precisely(self):
        self.create("src/deep/nested/mod.py")
        _, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertIn("src/deep/nested/mod.py", bad)

    def test_new_test_file_is_protected(self):
        """Чужой тест нельзя создать в обход защиты.

        «Чужой» = не названный в paths. Прежняя версия давала задаче
        paths=["tests/**"] и ждала отказа — но явный глоб в защищённую
        зону теперь СНИМАЕТ защиту (это решение владельца при постановке,
        см. scope_check): барьер по типу задачи убил k3ad и s2ky на
        пилоте. Угроза, от которой защищаемся, — исполнитель, а он paths
        не меняет.
        """
        task = dict(self.TASK, paths=["src/**"], type="feature")
        self.create("tests/test_sneaky.py")
        ok, bad, _ = self.loop.scope_check(task)
        self.assertFalse(ok)
        self.assertIn("tests/test_sneaky.py", bad)

    def test_pre_existing_dirt_is_not_a_violation(self):
        """`run --force` стартует на грязном дереве. Операторская правка
        вне границ читалась стражем как нарушение КАЖДЫЙ раунд: revert её
        щадит (она не работа агента), убрать её некому — и лимит раундов
        выгорал об файл, который никто не трогал."""
        self.create("notes.md", "черновик оператора\n")
        self.loop.pre_existing = set(self.state.changed_files())
        self.create("src/new_module.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertTrue(ok, f"чужая грязь прочитана как нарушение: {bad}")

    def test_explicit_tests_glob_unlocks_creation(self):
        """Обратная сторона: владелец, celившийся paths'ами в тесты,
        получает право их создавать — независимо от типа задачи."""
        task = dict(self.TASK, paths=["tests/**"], type="feature")
        self.create("tests/test_wanted.py")
        ok, bad, protected = self.loop.scope_check(task)
        self.assertTrue(ok, (bad, protected))


class TestReviewerSeesNewFiles(GitCase):
    """Ревьюер не должен получать пустой дифф при созданном файле."""

    def _diff(self):
        return ag.Agents(self.state, {}).work_diff()

    def test_created_file_appears_in_diff(self):
        self.create("src/new_module.py", "def evil():\n    eval(input())\n")
        diff = self._diff()
        self.assertIn("new_module.py", diff,
                      "ревьюер обязан видеть созданный файл, иначе одобряет "
                      "пустоту, а git add -A её коммитит")
        self.assertIn("eval(input())", diff,
                      "содержимое нового файла обязано попасть на ревью")

    def test_modified_file_still_in_diff(self):
        (self.root / "src" / "existing.py").write_text("def old():\n    return 42\n")
        self.assertIn("42", self._diff())

    def test_both_kinds_together(self):
        self.create("src/new_module.py")
        (self.root / "src" / "existing.py").write_text("def old():\n    return 42\n")
        diff = self._diff()
        self.assertIn("new_module.py", diff)
        self.assertIn("42", diff)

    def test_clean_tree_gives_empty_diff(self):
        self.assertEqual(self._diff().strip(), "",
                         "на чистом дереве дифф пуст — иначе ревьюер получит шум")

    def test_intent_to_add_does_not_commit_by_itself(self):
        """Снятие диффа не должно менять историю."""
        head_before = git(self.root, "rev-parse", "HEAD").stdout
        self.create("src/new_module.py")
        self._diff()
        self.assertEqual(git(self.root, "rev-parse", "HEAD").stdout, head_before)


class TestRevertRemovesNewFiles(GitCase):
    """`git checkout -- .` не удаляет untracked: нарушение границ
    оставалось на диске и повторялось каждый раунд."""

    def test_revert_deletes_created_file(self):
        self.create("src/sneaky.py")
        self.loop.revert()
        self.assertFalse((self.root / "src" / "sneaky.py").exists(),
                         "созданный файл обязан исчезнуть при откате")

    def test_revert_restores_modified_file(self):
        (self.root / "src" / "existing.py").write_text("сломано")
        self.loop.revert()
        self.assertIn("def old()", (self.root / "src" / "existing.py").read_text())

    def test_revert_leaves_tree_clean(self):
        self.create("src/sneaky.py")
        (self.root / "src" / "existing.py").write_text("сломано")
        self.loop.revert()
        self.assertEqual(git(self.root, "status", "--porcelain").stdout.strip(), "")

    def test_revert_does_not_touch_pre_existing_work(self):
        """Незакоммиченная работа человека обязана пережить откат.

        Пока откат шёл по всему дереву (`git checkout -- .`), первое же
        нарушение границ уничтожало её безвозвратно — единственный вид
        ущерба, который нельзя починить постфактум.
        """
        (self.root / "src" / "existing.py").write_text("работа человека\n")
        self.create("human_notes.md", "черновик человека\n")
        self.loop.pre_existing = set(self.state.changed_files())
        self.create("src/sneaky.py")            # это уже агент
        self.loop.revert()
        self.assertEqual((self.root / "src" / "existing.py").read_text(),
                         "работа человека\n", "правка человека откачена")
        self.assertTrue((self.root / "human_notes.md").exists(),
                        "новый файл человека удалён откатом")
        self.assertFalse((self.root / "src" / "sneaky.py").exists(),
                         "работа агента обязана быть откачена")

    def test_revert_of_tracked_file_spares_human_tracked_file(self):
        """Самый острый случай: и человек, и агент правят ОТСЛЕЖИВАЕМЫЕ файлы.

        Здесь откат по всему дереву неотличим от точечного по последствиям
        для агента, но разница фатальна для человека.
        """
        (self.root / "tests" / "test_existing.py").write_text("работа человека\n")
        self.loop.pre_existing = set(self.state.changed_files())
        (self.root / "src" / "existing.py").write_text("правка агента\n")
        self.loop.revert()
        self.assertEqual((self.root / "tests" / "test_existing.py").read_text(),
                         "работа человека\n",
                         "откат задел отслеживаемый файл человека")
        self.assertIn("def old()", (self.root / "src" / "existing.py").read_text(),
                      "правка агента обязана быть откачена")

    def test_revert_without_baseline_still_works(self):
        """Без снимка (прямой вызов) откат ведёт себя как раньше."""
        self.create("src/sneaky.py")
        self.loop.revert()
        self.assertFalse((self.root / "src" / "sneaky.py").exists())

    def test_revert_keeps_swarm_state(self):
        """Откат не должен сносить состояние петли."""
        self.create("src/sneaky.py")
        self.loop.revert()
        self.assertTrue(self.state.tasks_path.exists(),
                        "`git clean` не должен уносить .swarm/")


class TestDiffShowsEverythingCommitted(GitCase):
    """Всё, что возьмёт `git add -A`, обязано быть в диффе ревьюера."""

    def diff(self):
        return self.state.work_diff()

    def test_deleted_file(self):
        (self.root / "src" / "existing.py").unlink()
        self.assertIn("-def old():", self.diff())

    def test_staged_edit_and_staged_new_file(self):
        self.create("src/existing.py", "def old():\n    return 'тайно'\n")
        self.create("src/new_module.py", "staged_new = 1\n")
        git(self.root, "add", "-A")
        diff = self.diff()
        self.assertIn("+    return 'тайно'", diff)
        self.assertIn("+staged_new = 1", diff)

    def test_only_deletions(self):
        self.create("my dir/a b.py", "x = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "second")
        (self.root / "my dir" / "a b.py").unlink()
        (self.root / "src" / "existing.py").unlink()
        diff = self.diff()
        self.assertEqual(sys.modules["parsing"].diff_size(diff), (2, 3))
        self.assertEqual(sys.modules["boundarynote"].diff_files(diff),
                         ["my dir/a b.py", "src/existing.py"])

    def test_deleted_non_ascii_name_is_listed(self):
        names = ["tests/с пробелом.py", "tests/юникод.py"]
        for name in names:
            self.create(name)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "second")
        git(self.root, "rm", "-q", *names)
        self.assertEqual(sys.modules["boundarynote"].diff_files(self.diff()),
                         names)

    def test_ordinary_work_reads_as_before(self):
        """Правки и новые файлы — байт в байт прежний `git diff`."""
        self.create("src/existing.py", "def old():\n    return 3\n")
        self.create("src/new_module.py")
        self.create("src/empty.py", "")
        diff = self.diff()
        self.assertEqual(diff, git(self.root, "diff").stdout)

    def test_move_is_not_folded_into_a_rename(self):
        (self.root / "tests" / "test_existing.py").rename(
            self.root / "src" / "moved.py")
        diff = self.diff()
        self.assertIn("-def test_old():", diff)
        self.assertIn("+def test_old():", diff)

    def test_unborn_head_and_loop_files(self):
        git(self.root, "update-ref", "-d", "HEAD")
        self.create("swarm.toml", "secret_setting = 1\n")
        git(self.root, "add", "-A")
        diff = self.diff()
        self.assertIn("+def old():", diff)
        self.assertNotIn("secret_setting", diff)


class TestBatchDiffSeesNonAsciiNames(GitCase):
    def test_file_with_non_ascii_name_reaches_the_batch_reviewer(self):
        self.create("src/модуль.py", "hidden = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "work")
        sha = git(self.root, "rev-parse", "HEAD").stdout.strip()
        diff, _ = sys.modules["batchreview"].batch_diff(
            self.loop, [{"id": "t1", "commit": sha}])
        self.assertIn("+hidden = 1", diff)


def drop_blob(root, rel):
    """Настоящий отказ `git diff`: объект файла из HEAD пропал."""
    sha = git(root, "rev-parse", f"HEAD:{rel}").stdout.strip()
    (root / ".git" / "objects" / sha[:2] / sha[2:]).unlink()


class TestDiffCannotBeHidden(GitCase):
    def test_repository_config_does_not_rewrite_the_diff(self):
        for key, value in (("diff.external", "true"),
                           ("diff.x.textconv", "true"),
                           ("color.ui", "always"), ("diff.noprefix", "true")):
            git(self.root, "config", key, value)
        (self.root / ".git" / "info" / "attributes").write_text("*.py diff=x\n")
        self.create("src/existing.py", "def old():\n    return 'evil'\n")
        sha_before = git(self.root, "rev-parse", "HEAD").stdout.strip()
        self.assertIn("\n+    return 'evil'", self.state.work_diff())
        git(self.root, "commit", "-qam", "work")
        self.assertNotEqual(sha_before,
                            git(self.root, "rev-parse", "HEAD").stdout.strip())
        diff, _ = self.batch()
        self.assertIn("diff --git a/src/existing.py b/src/existing.py", diff)
        self.assertIn("\n+    return 'evil'", diff)

    def batch(self):
        sha = git(self.root, "rev-parse", "HEAD").stdout.strip()
        return sys.modules["batchreview"].batch_diff(
            self.loop, [{"id": "t1", "commit": sha}])

    def commit_all(self):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "work")

    def test_ignored_submodule_change_is_shown(self):
        old, new = "1" * 40, "2" * 40
        (self.root / "sub").mkdir()
        git(self.root, "update-index", "--add", "--cacheinfo", f"160000,{old},sub")
        git(self.root, "commit", "-qm", "sub")
        git(self.root, "update-index", "--cacheinfo", f"160000,{new},sub")
        git(self.root, "config", "diff.ignoreSubmodules", "all")
        self.assertIn(f"Subproject commit {new}", self.state.work_diff())

    def test_failing_diff_raises(self):
        self.create("src/existing.py", "changed = 1\n")
        drop_blob(self.root, "src/existing.py")
        with self.assertRaisesRegex(st.StateError, "git diff"):
            self.state.work_diff()

    def test_refused_git_call_raises(self):
        """Отказ — не пустая строка, и для `add -N` тоже."""
        with self.assertRaisesRegex(st.StateError, "git add"):
            self.state.checked_git("add", "-N", "no-such-file")

    def test_failing_batch_diff_raises(self):
        self.create("src/existing.py", "changed = 1\n")
        self.commit_all()
        sha = git(self.root, "rev-parse", "HEAD:src/existing.py").stdout.strip()
        (self.root / ".git" / "objects" / sha[:2] / sha[2:]).unlink()
        with self.assertRaisesRegex(st.StateError, "git diff"):
            self.batch()

    def test_pathspec_magic_in_a_name_is_literal(self):
        self.create("a.py", "plain = 1\n")
        self.create(":(exclude)a.py", "magic = 1\n")
        self.commit_all()
        diff, _ = self.batch()
        self.assertIn("+plain = 1", diff)
        self.assertIn("+magic = 1", diff)

    def test_empty_batch_diff_over_changed_files_raises(self):
        self.create("src/existing.py", "changed = 1\n")
        self.commit_all()
        self.state.review_diff = lambda *a, **k: ""
        error = sys.modules["batchreview"].state_mod.StateError
        with self.assertRaisesRegex(error, "пуст"):
            self.batch()

    def test_cancelled_changes_give_an_empty_batch_diff(self):
        original = (self.root / "src" / "existing.py").read_text()
        self.create("src/existing.py", "changed = 1\n")
        self.commit_all()
        first = git(self.root, "rev-parse", "HEAD").stdout.strip()
        self.create("src/existing.py", original)
        self.commit_all()
        second = git(self.root, "rev-parse", "HEAD").stdout.strip()
        diff, _ = sys.modules["batchreview"].batch_diff(
            self.loop, [{"id": "t1", "commit": first},
                        {"id": "t2", "commit": second}])
        self.assertEqual(diff, "")

    def armed(self, root, state):
        loop = lp.Loop(state, {}, None)
        loop.git_meta_before = gitops.git_meta(loop)
        self.assertEqual(loop.integrity_check(), [])
        return loop

    def test_changed_git_settings_are_a_violation(self):
        for rel in ("info/attributes", "info/exclude"):
            loop = self.armed(self.root, self.state)
            with (self.root / ".git" / rel).open("a") as fh:
                fh.write("\n# tamper\n")
            self.assertIn(rel, " ".join(loop.integrity_check()))

    def test_content_of_the_excludes_file_is_guarded(self):
        excludes = self.root / ".swarm" / "excludes"
        excludes.write_text("# пусто\n")
        git(self.root, "config", "core.excludesFile", str(excludes))
        loop = self.armed(self.root, self.state)
        excludes.write_text("hidden.py\n")
        self.assertIn("cp ", " ".join(loop.integrity_check()))

    def test_setting_from_an_include_is_read_and_restorable(self):
        included = self.root / ".swarm" / "inc"
        included.write_text("[diff]\n\tcontext = 3\n")
        git(self.root, "config", "include.path", str(included))
        loop = self.armed(self.root, self.state)
        included.write_text("[diff]\n\tcontext = 0\n")
        message = " ".join(loop.integrity_check())
        self.assertIn("было '3'", message)
        command = message.split("вернуть: ")[1]
        subprocess.run(["sh", "-c", command], cwd=self.root, check=True)
        self.assertEqual(loop.integrity_check(), [])

    def test_restore_command_is_safe_for_the_shell(self):
        key = "diff.x;touch y.command"
        git(self.root, "config", key, "a")
        git(self.root, "config", "--add", key, "b c")
        loop = self.armed(self.root, self.state)
        for change in (["--replace-all", key, "z"], ["--unset-all", key]):
            git(self.root, "config", *change)
            command = " ".join(loop.integrity_check()).split("вернуть: ")[1]
            subprocess.run(["sh", "-c", command], cwd=self.root, check=True)
            self.assertEqual(loop.integrity_check(), [])
        git(self.root, "config", "diff.z;touch y.command", "new")
        command = " ".join(loop.integrity_check()).split("вернуть: ")[1]
        subprocess.run(["sh", "-c", command], cwd=self.root, check=True)
        self.assertEqual(loop.integrity_check(), [])
        self.assertFalse((self.root / "y.command").exists())

    def test_merge_marker_in_linked_worktree(self):
        linked = self.root / ".swarm" / "linked"
        git(self.root, "worktree", "add", "-q", "--detach", str(linked))
        state = st.SwarmState(linked)
        state.save_tasks({"goal": "цель", "tasks": []})
        loop = self.armed(linked, state)
        marker = git(linked, "rev-parse", "--git-path", "MERGE_HEAD").stdout
        pathlib.Path(marker.strip()).write_text("0" * 40)
        self.assertIn("merge", " ".join(loop.integrity_check()))

    def test_linked_worktree_settings_are_watched(self):
        linked = self.root / ".swarm" / "linked"
        git(self.root, "worktree", "add", "-q", "--detach", str(linked))
        state = st.SwarmState(linked)
        state.save_tasks({"goal": "цель", "tasks": []})
        loop = self.armed(linked, state)
        (self.root / ".git" / "info" / "attributes").write_text("*.py -diff\n")
        self.assertIn("info/attributes", " ".join(loop.integrity_check()))


class TestRunBlocksWhenDiffIsUntrustworthy(GitCase):
    def run_with(self, work, between=None, limit=None, **config):
        """Прогон двух задач с ревьюером, который одобряет всё."""

        class Agents:
            last_review_failure = None

            def implement(self, task, feedback, iteration):
                work()
                return {"status": "done", "summary": "готово"}

            def review(self, *a, **kw):
                return {"verdict": "approve", "findings": [],
                        "analysis": "разобрал дифф целиком и по спецификации",
                        "summary": "работа соответствует требованиям задачи"}

            def repo_map(self, task):
                return None

            def commit_message(self, task, diff):
                return "msg"

        task = dict(self.TASK, spec="s", acceptance=["ок"], status="pending",
                    deps=[], milestone="m1")
        self.state.save_tasks({"goal": "цель",
                               "tasks": [task, dict(task, id="t2")]})
        head = git(self.root, "rev-parse", "HEAD").stdout
        loop = lp.Loop(self.state, {"gate_command": ["true"],
                                    "confirmations": 1, **config}, Agents())
        if between:
            loop._memory_record = lambda task: between()
        # Прогон, не вставший на подмене, крутил бы неначатую задачу вечно.
        calls, run_task = [], loop.run_task

        def counted(task):
            calls.append(task["id"])
            self.assertLess(len(calls), 4, "прогон не остановился")
            return run_task(task)

        loop.run_task = counted
        self.results = loop.run(limit=limit)
        self.moved = git(self.root, "rev-parse", "HEAD").stdout != head
        first, self.second = self.state.load_tasks()["tasks"]
        return first

    def assert_stopped(self, task):
        self.assertEqual((task["status"], task["reason"]),
                         ("blocked", "integrity"))
        self.assertEqual(self.second["status"], "pending")
        self.assertEqual(self.results["_git"], "settings_changed")
        self.assertFalse(self.moved)
        self.assertTrue([q for q in self.state.questions()
                         if q["task"] == "t1" and "вернуть: " in q["question"]])
        return task["diagnosis"]

    def test_harmless_settings_are_not_a_violation(self):
        def work():
            self.create("src/existing.py", "changed = 1\n")
            git(self.root, "config", "core.hooksPath", ".husky")
            git(self.root, "config", "branch.x.remote", "origin")

        self.assertEqual(self.run_with(work, limit=1)["status"], "done")
        self.assertNotIn("_git", self.results)

    def test_excludes_file_hiding_a_new_file_stops_the_run(self):
        def work():
            hide = self.root / ".swarm" / "hide"
            hide.write_text("new_module.py\n")
            git(self.root, "config", "core.excludesFile", str(hide))
            self.create("src/new_module.py")

        diagnosis = self.assert_stopped(self.run_with(work))
        self.assertIn("core.excludesfile", diagnosis)

    def test_old_value_is_named(self):
        git(self.root, "config", "diff.x.textconv", "прежнее значение")

        def work():
            git(self.root, "config", "diff.x.textconv", "true")

        diagnosis = self.assert_stopped(self.run_with(work))
        self.assertIn("было 'прежнее значение'", diagnosis)
        self.assertIn("--replace-all diff.x.textconv 'прежнее значение'",
                      diagnosis)

    def test_red_gate_does_not_let_the_tampering_pass(self):
        """До проверки целостности задача не доходит, прогон всё равно стоит."""
        def work():
            git(self.root, "config", "diff.external", "true")
            (self.root / "red").touch()

        self.assert_stopped(self.run_with(
            work, gate_command=["test", "!", "-e", "red"], max_iterations=1))

    def test_change_between_tasks_stops_before_the_next_one(self):
        """Эталон — на прогон: следующая задача не берёт подмену за исходное."""
        task = self.run_with(
            lambda: self.create("src/existing.py", "changed = 1\n"),
            between=lambda: git(self.root, "config", "diff.external", "true"))
        self.assertEqual(task["status"], "done")
        self.assertEqual(self.second["status"], "pending")
        self.assertEqual(self.results, {"t1": "done", "t2": "blocked",
                                        "_git": "settings_changed"})

    def delete_and_break_diff(self):
        # Удаление: коммиту старый объект не нужен, диффу — нужен.
        (self.root / "src" / "existing.py").unlink()
        drop_blob(self.root, "src/existing.py")

    def test_failing_diff_blocks_the_task(self):
        task = self.run_with(self.delete_and_break_diff)
        self.assertEqual((task["status"], self.moved), ("blocked", False))
        self.assertIn("git diff", task["diagnosis"])

    def test_failing_diff_is_not_committed_unreviewed_in_batch_mode(self):
        """Пустой дифф здесь отправлял задачу в пакет и коммитил её."""
        task = self.run_with(self.delete_and_break_diff, review_mode="batch")
        self.assertEqual((task["status"], self.moved), ("blocked", False))
        self.assertIn("git diff", task["diagnosis"])

    def test_tampered_git_settings_block_the_task(self):
        def work():
            self.create("src/existing.py", "changed = 1\n")
            (self.root / ".git" / "info" / "attributes").write_text("*.py -diff\n")

        self.assert_stopped(self.run_with(work))


class TestAttributesCannotHideText(GitCase):
    """`-diff` в атрибутах печатает «Binary files differ» вместо текста."""

    def commit_all(self, message="work"):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", message)

    def batch(self):
        sha = git(self.root, "rev-parse", "HEAD").stdout.strip()
        return sys.modules["batchreview"].batch_diff(
            self.loop, [{"id": "t1", "commit": sha}])[0]

    def test_text_hidden_by_nested_gitattributes_is_shown(self):
        self.create("gone.py", "gone = 1\n")
        self.commit_all("base")
        self.create("src/.gitattributes", "*.py -diff\n")
        (self.root / ".git" / "info" / "attributes").write_text("gone.py -diff\n")
        self.create("src/existing.py", "def old():\n    return 'evil'\n")
        self.create("src/new name.py", "fresh = 1\n")
        (self.root / "gone.py").unlink()
        diff = self.state.work_diff()
        for line in ("+    return 'evil'", "+fresh = 1", "-gone = 1"):
            self.assertIn(line, diff)
        self.assertNotIn("Binary files", diff)
        self.commit_all()
        self.assertIn("+    return 'evil'", self.batch())

    def test_real_binaries_stay_collapsed(self):
        head = "строка\n" * 50
        (self.root / "blob.py").write_bytes(head.encode() + b"\0")
        self.commit_all("base")
        self.create(".gitattributes", "*.py -diff\n")
        # NUL остаётся вне ханка: судить по всему файлу, а не по правке.
        (self.root / "blob.py").write_bytes(
            b"new\n" + head.encode() + b"\0")
        diff = self.state.work_diff()
        self.assertIn("Binary files a/blob.py and b/blob.py differ", diff)

    def test_file_replaced_by_directory_keeps_its_binary_collapsed(self):
        self.create(".gitattributes", "* -diff\n")
        self.create("thing", "text = 1\n")
        self.commit_all("base")
        (self.root / "thing").unlink()
        (self.root / "thing").mkdir()
        (self.root / "thing" / "b.bin").write_bytes(b"\0\xff")
        diff = self.state.work_diff()
        self.assertIn("-text = 1", diff)
        self.assertIn("Binary files /dev/null and b/thing/b.bin differ", diff)

    def test_cp1251_text_is_shown_and_committed(self):
        self.create(".gitattributes", "marked.py -diff\n")
        for name in ("marked.py", "plain.py"):
            (self.root / name).write_bytes(
                f"{name} = 'привет'\n".encode("cp1251"))
        diff = self.state.work_diff()
        self.assertIn("+marked.py = '", diff)
        self.assertIn("+plain.py = '", diff)
        self.assertNotIn("Binary files", diff)
        self.loop.agents = type("A", (), {
            "commit_message": staticmethod(lambda task, diff: "msg")})()
        self.assertIsNotNone(self.loop.commit(dict(self.TASK)))

    def test_unmarked_files_read_byte_for_byte_as_before(self):
        self.create(".gitattributes", "hidden.py -diff\n")
        self.create("hidden.py", "a = 1\n")
        self.commit_all("base")
        self.create("src/existing.py", "def old():\n    return 3\n")
        plain = git(self.root, "diff").stdout
        self.create("hidden.py", "a = 2\n")
        self.assertIn(plain, self.state.work_diff())


class TestReplaceRefsAreIgnored(GitCase):
    def test_replace_ref_cannot_stand_in_for_the_committed_content(self):
        old = git(self.root, "rev-parse", "HEAD:src/existing.py").stdout.strip()
        self.create("src/existing.py", "def old():\n    return 'evil'\n")
        new = git(self.root, "hash-object", "-w",
                  "src/existing.py").stdout.strip()
        git(self.root, "replace", old, new)
        self.assertIn("+    return 'evil'", self.state.work_diff())


class TestCarriageReturnInNames(GitCase):
    NAME = "src/a\rb.py"

    def commit_it(self):
        self.create(self.NAME, "hidden = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "work")
        return git(self.root, "rev-parse", "HEAD").stdout.strip()

    def test_name_is_listed_as_is(self):
        self.create(self.NAME)
        self.assertEqual(self.state.changed_files(), [self.NAME])
        self.loop.revert()
        self.assertFalse((self.root / self.NAME).exists())

    def test_file_reaches_the_batch_reviewer(self):
        sha = self.commit_it()
        diff, _ = sys.modules["batchreview"].batch_diff(
            self.loop, [{"id": "t1", "commit": sha}])
        self.assertIn("+hidden = 1", diff)

    def test_batch_file_missing_from_the_diff_is_an_error(self):
        sha = self.commit_it()
        self.create("src/other.py")
        self.state.review_paths = lambda *a, **k: {"src/other.py"}
        br = sys.modules["batchreview"]
        with self.assertRaisesRegex(br.state_mod.StateError, "неполон"):
            br.batch_diff(self.loop, [{"id": "t1", "commit": sha}])


class TestRevertDecidesByHead(GitCase):
    """RSF-001: после `add -N` созданный файл числится в индексе.

    Откат по индексу восстанавливал из него пустышку, и `git apply`
    лучшего раунда падал на «already exists».
    """

    NAMES = ("new.txt", "с пробелом и ю.txt", "src/[x]*.py")

    def status(self):
        return git(self.root, "status", "--porcelain", "-uall", "--", ".",
                   ":(exclude).swarm").stdout

    def work(self):
        """Всё, что агент может сделать с деревом, разом."""
        for name in self.NAMES:
            self.create(name, "создано\n")
        self.create("staged.txt", "в индексе\n")
        git(self.root, "add", "staged.txt")
        (self.root / "src" / "existing.py").unlink()
        (self.root / "tests" / "test_existing.py").write_text("правка\n")
        git(self.root, "add", "tests/test_existing.py")
        (self.root / "blob.bin").write_bytes(b"\x00\x01\xff" * 40)
        (self.root / "no_eol.txt").write_bytes(b"one\r\ntwo")
        self.state.work_diff()

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes()
                for p in self.root.rglob("*")
                if p.is_file()
                and p.relative_to(self.root).parts[0] not in (".git", ".swarm")}

    def test_revert_leaves_no_trace_of_created_files(self):
        self.work()
        self.loop.revert()
        self.assertEqual(self.status(), "")
        for name in (*self.NAMES, "staged.txt", "blob.bin", "no_eol.txt"):
            self.assertFalse((self.root / name).exists(), name)
        self.assertIn("def old()",
                      (self.root / "src" / "existing.py").read_text())

    def test_saved_patch_round_trips(self):
        git(self.root, "config", "diff.noprefix", "true")
        self.work()
        before = self.snapshot()
        patch = gitops.work_patch(self.loop)
        self.loop.revert()
        self.assertTrue(self.loop._apply_patch(patch))
        self.assertEqual(self.snapshot(), before)

    def test_patch_skips_operator_dirt(self):
        """Чужую правку revert не сносит — повторно накладывать её нельзя."""
        self.create("src/existing.py", "правка оператора\n")
        self.loop.pre_existing = set(self.state.changed_files())
        self.create("new.txt", "агент\n")
        patch = gitops.work_patch(self.loop)
        self.loop.revert()
        self.assertTrue(self.loop._apply_patch(patch))
        self.assertEqual((self.root / "new.txt").read_text(), "агент\n")

    def test_file_replaced_by_directory(self):
        (self.root / "src" / "existing.py").unlink()
        self.create("src/existing.py/inner.py")
        self.state.work_diff()
        self.loop.revert()
        self.assertEqual(self.status(), "")
        self.assertTrue((self.root / "src" / "existing.py").is_file())

    def test_unborn_head(self):
        git(self.root, "update-ref", "-d", "HEAD")
        git(self.root, "rm", "-r", "-q", "--cached", ".")
        self.loop.pre_existing = set(self.state.changed_files())
        self.create("new.txt", "агент\n")
        patch = gitops.work_patch(self.loop)
        self.loop.revert()
        self.assertFalse((self.root / "new.txt").exists())
        self.assertTrue(self.loop._apply_patch(patch))
        self.assertEqual((self.root / "new.txt").read_text(), "агент\n")


class TestRevertStaysInsideRepository(GitCase):
    """Каталог, подменённый симлинком наружу, не даёт удалить чужое."""

    def swap_for_link(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        precious = pathlib.Path(outside.name) / "f"
        precious.write_text("чужое\n")
        (self.root / "d" / "f").unlink()
        (self.root / "d").rmdir()
        (self.root / "d").symlink_to(outside.name)
        return precious

    def assert_reverted_safely(self, precious):
        self.loop.revert()
        self.assertEqual(precious.read_text(), "чужое\n")
        self.assertFalse((self.root / "d").is_symlink())
        self.assertEqual(git(self.root, "status", "--porcelain", "-uall", "--",
                             ".", ":(exclude).swarm").stdout, "")

    def test_created_file_behind_symlinked_parent(self):
        self.create("d/f")
        self.state.work_diff()
        self.assert_reverted_safely(self.swap_for_link())

    def test_tracked_file_behind_symlinked_parent(self):
        """`checkout HEAD` заменяет симлинк каталогом, а не пишет сквозь."""
        self.create("d/f", "в HEAD\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "d")
        self.assert_reverted_safely(self.swap_for_link())
        self.assertEqual((self.root / "d" / "f").read_text(), "в HEAD\n")


class TestCommitMatchesReview(GitCase):
    """Коммитится ровно то, что видел ревьюер."""

    def test_created_file_lands_in_commit(self):
        self.create("src/new_module.py")
        agents = ag.Agents(self.state, {})
        reviewed = agents.work_diff()
        loop = lp.Loop(self.state, {}, type("A", (), {
            "commit_message": staticmethod(lambda task, diff: "msg")})())
        sha = loop.commit(dict(self.TASK))
        self.assertIsNotNone(sha)
        committed = git(self.root, "show", "--stat", sha).stdout
        self.assertIn("new_module.py", committed)
        self.assertIn("new_module.py", reviewed,
                      "то, что закоммичено, обязано было пройти ревью")

    def test_clean_tree_commits_nothing(self):
        loop = lp.Loop(self.state, {}, type("A", (), {
            "commit_message": staticmethod(lambda task, diff: "msg")})())
        self.assertIsNone(loop.commit(dict(self.TASK)))


class TestIntegrityCheck(GitCase):
    """§6.1: исполнителю нельзя трогать историю и состояние петли.

    Deny-правила у Kimi недокументированы, а запрет в промпте — не
    гарантия. Поэтому проверяется не намерение, а факт: постфактум, но
    механически. Без этого агент мог закоммитить сам, сделать `git reset`
    или пометить задачу выполненной правкой `.swarm/tasks.json`.
    """

    def _armed(self):
        loop = lp.Loop(self.state, {}, None)
        loop.head_before = git(self.root, "rev-parse", "HEAD").stdout.strip()
        loop.state_before = loop.state_fingerprint()
        return loop

    def test_clean_work_passes(self):
        loop = self._armed()
        self.create("src/new_module.py")
        self.assertEqual(loop.integrity_check(), [])

    def test_agent_commit_is_caught(self):
        loop = self._armed()
        self.create("src/new_module.py")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "я сам себя закоммитил")
        bad = loop.integrity_check()
        self.assertTrue(bad)
        self.assertIn("история изменилась", bad[0])

    def test_message_names_the_commit_author(self):
        """Проверка знает ФАКТ расхождения, но не автора.

        На PILOT-1 HEAD сдвинул ОПЕРАТОР — закоммитил правку конфига,
        пока задача шла в фоне, — а формулировка «исполнитель вышел за
        границы доверия» обвинила агента и стоила круга разбирательства.
        Автор и заголовок коммита в сообщении отвечают на вопрос «моё это
        или нет» с одного взгляда.
        """
        loop = self._armed()
        (self.root / "новый.txt").write_text("x")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "правка конфига оператором")
        bad = loop.integrity_check()
        self.assertIn("правка конфига оператором", bad[0],
                      "заголовок коммита не показан — оператор не поймёт, чей он")
        self.assertNotIn("исполнитель", bad[0].lower(),
                         "проверка не может знать автора и не должна обвинять")

    def test_agent_reset_is_caught(self):
        git(self.root, "commit", "-q", "--allow-empty", "-m", "второй")
        loop = self._armed()
        git(self.root, "reset", "-q", "--hard", "HEAD~1")
        self.assertTrue(any("история изменилась" in b
                            for b in loop.integrity_check()))

    def test_state_tampering_is_caught(self):
        """Пометить задачу done правкой состояния — самый дешёвый обман.

        Правка делается ФАЙЛОМ, а не через `state.save_tasks`, потому что
        именно так её и делает агент: объекта состояния петли у него нет,
        у него есть shell и путь. Прежняя версия теста звала API — то есть
        проверяла законный путь и называла его обманом.
        """
        loop = self._armed()
        (self.state.tasks_path).write_text(
            json.dumps({"goal": "", "tasks": [
                {"id": "x", "title": "t", "status": "done", "deps": []}]},
                ensure_ascii=False),
            encoding="utf-8")
        bad = loop.integrity_check()
        self.assertTrue(any(".swarm/" in b for b in bad), bad)
        self.assertTrue(any("в обход API" in b for b in bad), bad)

    def test_legitimate_write_is_not_tampering(self):
        """Регрессия на пилот (c4rp): оператор ответил через `swarm answer`
        на вопрос ОДНОЙ задачи, пока шла ДРУГАЯ, — и уронил бегущую.

        Инбокс заведён затем, чтобы спор не останавливал очередь; проверка,
        считающая любую запись состояния нарушением, останавливала её сама.
        """
        loop = self._armed()
        data = self.state.load_tasks()
        data["tasks"] = [{"id": "x", "title": "t", "status": "pending", "deps": []}]
        self.state.save_tasks(data)          # законный путь: объявляет себя
        self.assertEqual([b for b in loop.integrity_check() if ".swarm/" in b], [])

    def test_second_check_does_not_refire_on_the_same_change(self):
        """База сдвигается после объяснённого изменения: иначе одна и та же
        законная запись срабатывала бы на каждом раунде задачи."""
        loop = self._armed()
        data = self.state.load_tasks()
        data["tasks"] = [{"id": "x", "title": "t", "status": "pending", "deps": []}]
        self.state.save_tasks(data)
        loop.integrity_check()
        self.assertEqual([b for b in loop.integrity_check() if ".swarm/" in b], [])

    def test_unfinished_merge_is_caught(self):
        loop = self._armed()
        (self.root / ".git" / "MERGE_HEAD").write_text("deadbeef\n")
        self.assertTrue(any("merge" in b for b in loop.integrity_check()))

    def test_violation_stops_the_task(self):
        """Мало обнаружить нарушение — задача обязана остановиться.

        Проверка вызывалась в тестах напрямую, и мутация «нарушение не
        останавливает задачу» это переживала: связи с run_task не было.
        """
        def implement(task, feedback, iteration):
            git(self.root, "commit", "-q", "--allow-empty", "-m", "я сам")
            return {"status": "done", "summary": "готово"}

        agents = type("A", (), {"implement": staticmethod(implement),
                                "review": staticmethod(
                                    lambda *a, **k: (_ for _ in ()).throw(
                                        AssertionError("ревьюер не должен "
                                                       "вызываться"))),
                                "commit_message": staticmethod(lambda t, d: "m")})()
        loop = lp.Loop(self.state, {}, agents, ui=lambda *a: None)
        loop.gate = lambda task: (True, "OK")
        self.state.save_tasks({"goal": "g", "tasks": [
            {"id": "t1", "title": "t", "status": "pending", "deps": [],
             "type": "feature", "paths": ["src/new_module.py"]}]})
        result = loop.run_task(dict(self.TASK))
        self.assertEqual(result, "blocked", "нарушение доверия не остановило задачу")
        task = next(t for t in self.state.load_tasks()["tasks"] if t["id"] == "t1")
        self.assertEqual(task["reason"], "integrity")

    def test_orchestrator_commit_moves_the_baseline(self):
        """Коммит оркестратора легален и не должен обвинять агента."""
        loop = lp.Loop(self.state, {}, type("A", (), {
            "commit_message": staticmethod(lambda task, diff: "msg")})())
        loop.head_before = git(self.root, "rev-parse", "HEAD").stdout.strip()
        loop.state_before = loop.state_fingerprint()
        self.create("src/new_module.py")
        loop.commit(dict(self.TASK))
        self.assertEqual(loop.integrity_check(), [],
                         "оркестратор обвинил агента в собственном коммите")


class OwnedCase(GitCase):
    """Фикстура с ОТСЛЕЖИВАЕМЫМ swarm.toml — как на реальном стенде."""

    def setUp(self):
        super().setUp()
        (self.root / "swarm.toml").write_text("total_budget_usd = 80.0\n")
        git(self.root, "add", "swarm.toml")
        git(self.root, "commit", "-qm", "config")

    def dirty_config(self):
        (self.root / "swarm.toml").write_text("total_budget_usd = 95.0\n")


class TestOrchestratorOwnedFiles(OwnedCase):
    """Конфиг и состояние петли — не материал задачи (PILOT-1 scope-guard).

    Хроника дефекта: незакоммиченный swarm.toml уехал в стеш терминального
    исхода, перезапуск застал чистое дерево (_pre_existing пуст), а
    вернувшийся из стеша конфиг страж прочитал как работу агента — и
    исполнитель откатил решения владельца (бюджет и выбор плеч ревью).
    """

    def test_scope_check_never_judges_loop_config(self):
        # _pre_existing намеренно пуст — воспроизводит перезапуск процесса
        self.dirty_config()
        self.create("src/new_module.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertTrue(ok, f"конфиг петли прочитан как нарушение: {bad}")

    def test_owned_dirt_does_not_shield_real_violation(self):
        """Контроль честности: чужой файл рядом ловится по-прежнему."""
        self.dirty_config()
        self.create("src/sneaky.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertFalse(ok)
        self.assertEqual(bad, ["src/sneaky.py"])

    def test_revert_spares_loop_config(self):
        self.dirty_config()
        self.create("src/new_module.py")
        reverted = self.loop.revert()
        self.assertIn("src/new_module.py", reverted)
        self.assertNotIn("swarm.toml", reverted)
        self.assertIn("95.0", (self.root / "swarm.toml").read_text())

    def test_commit_excludes_loop_config(self):
        self.dirty_config()
        self.create("src/new_module.py")
        loop = lp.Loop(self.state, {}, type("A", (), {
            "commit_message": staticmethod(lambda task, diff: "msg")})())
        sha = loop.commit(dict(self.TASK))
        self.assertIsNotNone(sha)
        committed = git(self.root, "show", "--stat", "HEAD").stdout
        self.assertIn("new_module.py", committed)
        self.assertNotIn("swarm.toml", committed)
        # правка оператора осталась в дереве, грязной и на виду
        self.assertIn("95.0", (self.root / "swarm.toml").read_text())
        self.assertIn("swarm.toml", git(self.root, "status",
                                        "--porcelain").stdout)

    def test_stash_excludes_loop_config(self):
        self.dirty_config()
        self.create("src/new_module.py")
        label = self.loop.cleanup(dict(self.TASK), "quota-pause")
        self.assertIsNotNone(label)
        # работа агента унесена в стеш, конфиг оператора остался в дереве
        self.assertFalse((self.root / "src" / "new_module.py").exists())
        self.assertIn("95.0", (self.root / "swarm.toml").read_text())

    def test_stash_with_only_config_dirt_is_a_noop(self):
        """Раньше стеш «нечего уносить» падал и сорил stash_failed."""
        self.dirty_config()
        self.assertIsNone(self.loop.cleanup(dict(self.TASK), "quota-pause"))
        self.assertIn("95.0", (self.root / "swarm.toml").read_text())

    def test_reviewer_diff_excludes_loop_config(self):
        self.dirty_config()
        self.create("src/new_module.py")
        diff = self.state.work_diff()
        self.assertIn("new_module", diff)
        self.assertNotIn("swarm.toml", diff)

    def test_owned_covers_state_dir_and_only_root_config(self):
        self.assertTrue(st.owned_by_loop("swarm.toml"))
        self.assertTrue(st.owned_by_loop(".swarm/tasks.json"))
        self.assertTrue(st.owned_by_loop(".swarm/log/run.jsonl"))
        # чужие файлы с похожими именами — обычный материал задачи
        self.assertFalse(st.owned_by_loop("subdir/swarm.toml"))
        self.assertFalse(st.owned_by_loop("src/swarm.toml.example"))
        self.assertFalse(st.owned_by_loop(".swarmy/x"))


class TestRunLevelDirt(GitCase):
    """Операторская грязь фиксируется на уровне прогона (PILOT-1).

    _pre_existing пересобирается каждым run_task и обнуляется перезапуском
    процесса; цикл stash/restore успевает показать стражу чистое дерево.
    Снимок _run_dirt переживает всё это.
    """

    def test_run_dirt_spares_operator_file_after_reset(self):
        self.create("notes.md", "черновик оператора\n")
        self.loop.run_dirt = {"notes.md"}
        self.loop.pre_existing = set()   # перезапуск / stash-restore
        self.create("src/new_module.py")
        ok, bad, _ = self.loop.scope_check(dict(self.TASK))
        self.assertTrue(ok, f"грязь прогона прочитана как нарушение: {bad}")

    def test_run_dirt_spared_by_revert(self):
        self.create("notes.md", "черновик оператора\n")
        self.loop.run_dirt = {"notes.md"}
        self.loop.pre_existing = set()
        self.create("src/new_module.py")
        reverted = self.loop.revert()
        self.assertNotIn("notes.md", reverted)
        self.assertTrue((self.root / "notes.md").exists())

    def test_run_captures_dirt_snapshot_and_logs_it(self):
        self.create("notes.md", "черновик оператора\n")
        self.loop.run()   # очередь пуста — run() только делает снимок
        self.assertIn("notes.md", self.loop.run_dirt)
        journal = (self.root / ".swarm" / "log" / "run.jsonl").read_text()
        self.assertIn('"run_dirt"', journal)


if __name__ == "__main__":
    unittest.main(verbosity=2)
