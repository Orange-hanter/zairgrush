#!/usr/bin/env python3
"""Тесты доски прогона (board.py).

Доска — единственное окно человека в прогон, и читает она файлы, которые
пишутся аварийно, по кусочкам и разными версиями оркестратора. Поэтому
главное требование — не красота, а живучесть: любое усечённое или
устаревшее состояние `.swarm/` должно давать страницу, а не traceback.
"""

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent / "swarm"
spec = importlib.util.spec_from_file_location("board", ROOT_DIR / "board.py")
bd = importlib.util.module_from_spec(spec)
sys.modules["board"] = bd
spec.loader.exec_module(bd)


def make_root(tmp, tasks=None, goal="цель", metrics=(), journal=()):
    """Минимальный `.swarm/`: задачи, метрики, журнал."""
    root = pathlib.Path(tmp)
    swarm = root / ".swarm"
    (swarm / "log").mkdir(parents=True)
    (swarm / "tasks.json").write_text(
        json.dumps({"goal": goal, "tasks": tasks or []}, ensure_ascii=False),
        encoding="utf-8",
    )
    (swarm / "metrics.jsonl").write_text(
        "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in metrics),
        encoding="utf-8",
    )
    (swarm / "log" / "run.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in journal),
        encoding="utf-8",
    )
    return root


class TestCollectSurvives(unittest.TestCase):
    """Состояние .swarm бывает любым — доска обязана собраться."""

    def test_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = bd.collect(tmp)
        self.assertEqual(board["tasks"], [])
        self.assertEqual(board["total"], 0)

    def test_broken_tasks_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            (root / ".swarm" / "tasks.json").write_text("{не json", encoding="utf-8")
            board = bd.collect(root)
        self.assertEqual(board["tasks"], [])

    def test_broken_lines_in_jsonl_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, metrics=[{"task": "t1", "cost_usd": 1.0}])
            with open(root / ".swarm" / "metrics.jsonl", "a", encoding="utf-8") as fh:
                fh.write("{обрезано на аварии\n")
            board = bd.collect(root)
        self.assertEqual(board["total"], 1.0)

    def test_question_without_qid_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, journal=[{"kind": "question", "text": "как?"}])
            board = bd.collect(root)
        self.assertEqual(board["questions"], [])

    def test_verdict_file_with_garbage_marked_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, tasks=[{"id": "t1", "status": "in_progress"}])
            (root / ".swarm" / "log" / "t1-i1-a1-review.json").write_text(
                "не json", encoding="utf-8"
            )
            board = bd.collect(root)
        verdicts = board["tasks"][0]["_verdicts"]
        self.assertEqual(len(verdicts), 1)
        self.assertTrue(verdicts[0]["failed"])

    def test_verdict_without_structured_output_shows_why(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, tasks=[{"id": "t1", "status": "blocked"}])
            (root / ".swarm" / "log" / "t1-i1-v1-review.json").write_text(
                json.dumps({"is_error": True, "subtype": "error_max_budget_usd"}),
                encoding="utf-8",
            )
            board = bd.collect(root)
        verdicts = board["tasks"][0]["_verdicts"]
        self.assertTrue(verdicts[0]["failed"])
        self.assertEqual(verdicts[0]["why"], "error_max_budget_usd")
        self.assertEqual(verdicts[0]["round"], "i1-v1")


class TestCollectFacts(unittest.TestCase):
    """Доска ничего не додумывает: факты из файлов попадают как есть."""

    def test_spend_summed_per_task_and_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                tasks=[{"id": "t1", "status": "done"}, {"id": "t2", "status": "done"}],
                metrics=[
                    {"task": "t1", "cost_usd": 1.22},
                    {"task": "t1", "cost_usd": 1.71},
                    {"task": "t2", "cost_usd": 0.30},
                ],
            )
            board = bd.collect(root)
        self.assertEqual(board["spend"], {"t1": 2.93, "t2": 0.30})
        self.assertEqual(board["total"], 3.23)

    def test_cost_without_task_counts_in_total_only(self):
        # Вызовы вне задачи (планировщик, хелперы) — в общий итог, но не в
        # карточки: потерять их значит соврать человеку о цене прогона.
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                tasks=[{"id": "t1", "status": "done"}],
                metrics=[{"task": "t1", "cost_usd": 1.0}, {"cost_usd": 0.5}],
            )
            board = bd.collect(root)
        self.assertEqual(board["total"], 1.5)
        self.assertEqual(board["tasks"][0]["_cost"], 1.0)

    def test_answer_closes_question(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {
                        "kind": "question",
                        "qid": "q1",
                        "task": "t1",
                        "question": "принять?",
                    },
                    {"kind": "answer", "qid": "q1", "text": "да"},
                ],
            )
            board = bd.collect(root)
        (q,) = board["questions"]
        self.assertEqual(q["status"], "answered")
        self.assertEqual(q["answer"], "да")

    def test_run_level_events_not_attributed_to_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "budget_exhausted", "total_usd": 50.0},
                    {"kind": "round", "task": "t1", "round": 1},
                ],
            )
            board = bd.collect(root)
        self.assertEqual([r["kind"] for r in board["run_level"]], ["budget_exhausted"])

    def test_unfinished_step_intent_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "step_intent", "step_id": "s1"},
                    {"kind": "step_intent", "step_id": "s2"},
                    {"kind": "step_done", "step_id": "s1"},
                ],
            )
            board = bd.collect(root)
        self.assertEqual([r["step_id"] for r in board["unfinished"]], ["s2"])

    def test_suppressed_grouped_by_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                tasks=[{"id": "t1", "status": "in_review"}],
                journal=[
                    {
                        "kind": "policy_suppressed",
                        "task": "t1",
                        "items": [{"policy": "шум", "issue": "мелочь"}],
                    }
                ],
            )
            board = bd.collect(root)
        self.assertEqual(
            board["tasks"][0]["_suppressed"], [{"policy": "шум", "issue": "мелочь"}]
        )


class TestRunLevelIsVisible(unittest.TestCase):
    """Остановка по бюджету и шаги без исхода жили только в свёрнутой
    хронике: прогон, встав по деньгам или упав посреди коммита, выглядел
    на доске спокойным. То, что объясняет тишину очереди, обязано быть
    видно без раскопок."""

    def test_budget_stop_and_unfinished_step_are_on_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {
                        "kind": "budget_exhausted",
                        "spent": 80.0,
                        "budget": 80.0,
                        "ts": "2026-08-17T10:00:00+00:00",
                    },
                    {
                        "kind": "step_intent",
                        "step_id": "x:commit:1",
                        "task": "aaaa",
                        "action": "commit",
                    },
                ],
            )
            page = bd.render(bd.collect(root))
        self.assertIn("События прогона", page)
        self.assertIn(bd.vocab.KIND_RU["budget_exhausted"], page)
        self.assertIn("Шаги без исхода", page)

    def test_routine_goes_below_tasks_alarm_stays_above(self):
        # 98 из 98 событий прогона на стенде cod-doc были рутиной (версии
        # агентов, память, план) и занимали экран над задачами.
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, journal=[
                {"kind": "agent_versions", "ts": "2026-09-24T10:00:00+00:00"},
                {"kind": "plan_failed", "why": "x", "ts": "2026-09-25T10:00:00+00:00"},
                {"kind": "memory_reflect", "ts": "2026-09-26T10:00:00+00:00"},
            ])
            page = bd.render(bd.collect(root))
        tasks_at = page.index("<h2>Задачи")
        self.assertLess(page.index(bd.vocab.KIND_RU["plan_failed"]), tasks_at)
        self.assertGreater(page.index("Служебные события прогонов"), tasks_at)
        routine = bd.vocab.ru(bd.KIND_RU, "agent_versions")
        self.assertGreater(page.index(routine), tasks_at)
        # свежие сверху и с датой: история тянется днями
        self.assertLess(page.index("26.09 10:00"), page.index("24.09 10:00"))

    def test_reconciled_step_failed_is_not_unfinished(self):
        """Копия формулы незавершённости закрывала шаг только по
        step_done — разобранный step_failed висел на доске вечно."""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {
                        "kind": "step_intent",
                        "step_id": "x:commit:1",
                        "task": "aaaa",
                        "action": "commit",
                    },
                    {
                        "kind": "step_failed",
                        "step_id": "x:commit:1",
                        "task": "aaaa",
                        "action": "commit",
                        "reconciled": True,
                    },
                ],
            )
            board = bd.collect(root)
        self.assertEqual(board["unfinished"], [])

    def test_plan_failed_reaches_run_level(self):
        """Закрытый перечень видов терял plan_failed — событие, ради
        которого блок и существует. Фильтр — по признаку «без задачи»,
        наружу не идёт только бухгалтерия."""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "plan_failed", "mode": "plan", "reason": "timeout"},
                    {"kind": "state_written", "sha": "abc"},
                ],
            )
            board = bd.collect(root)
        kinds = [r.get("kind") for r in board["run_level"]]
        self.assertIn("plan_failed", kinds)
        self.assertNotIn(
            "state_written", kinds, "бухгалтерия хоронит под собой редкие события"
        )


class TestSpendOneFormula(unittest.TestCase):
    """Сумма округлённых — не округлённая сумма: доска расходилась с
    total_spend на центы, и cmd_go печатал два «итога» одного прогона."""

    def test_total_is_rounded_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                metrics=[
                    {"task": "a", "phase": "review", "cost_usd": 0.004},
                    {"task": "b", "phase": "review", "cost_usd": 0.004},
                ],
            )
            board = bd.collect(root)
        self.assertEqual(board["total"], 0.01)

    def test_string_cost_is_data_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                metrics=[
                    {"task": "a", "cost_usd": "дорого"},
                    {"task": "a", "cost_usd": 1.0},
                ],
            )
            board = bd.collect(root)
        self.assertEqual(board["total"], 1.0)


class TestVerdictOrderIsNumeric(unittest.TestCase):
    """Лексикографика ставила i10 раньше i2: «последний вердикт» на доске
    и в why с десятого раунда оказывался не последним."""

    def test_round_ten_sorts_after_round_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            log = root / ".swarm" / "log"
            for stem in ("i2-a1", "i10-a1"):
                (log / f"aaaa-{stem}-review.json").write_text(
                    json.dumps(
                        {"structured_output": {"verdict": "approve", "findings": []}}
                    ),
                    encoding="utf-8",
                )
            rounds = [v["round"] for v in bd._verdicts(root / ".swarm", "aaaa")]
        self.assertEqual(rounds, ["i2-a1", "i10-a1"])


class TestRenderSafety(unittest.TestCase):
    """Страница встраивает данные из файлов — эскейпинг это граница."""

    def render_one(self, **task):
        board = {
            "goal": "цель",
            "tasks": [task],
            "questions": [],
            "events": [],
            "run_level": [],
            "unfinished": [],
            "spend": {},
            "total": 0,
            "root": "/r",
            "swarm_dir": "/r/.swarm",
            "built": "2026-08-10 00:00:00",
        }
        return bd.render(board)

    def test_title_does_not_break_out_of_json_payload(self):
        page = self.render_one(
            id="t1", status="done", title="x</script><script>alert(1)</script>"
        )
        self.assertNotIn("x</script>", page)
        self.assertIn("x<\\/script>", page)

    def test_goal_html_escaped(self):
        board = {
            "goal": "цель <b>жирная</b>",
            "tasks": [],
            "questions": [],
            "events": [],
            "run_level": [],
            "unfinished": [],
            "spend": {},
            "total": 0,
            "root": "/r",
            "swarm_dir": "/r/.swarm",
            "built": "сейчас",
        }
        page = bd.render(board)
        self.assertIn("цель &lt;b&gt;жирная&lt;/b&gt;", page)

    def test_page_is_self_contained(self):
        page = self.render_one(id="t1", status="done")
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertIn('id="data"', page)


class TestPageUpdatesLiveWithoutReload(unittest.TestCase):
    """Доска обещала сначала «обновляется по F5», потом — «перезагружается
    сама каждые 15 с» (`location.reload()` + костыль sessionStorage ради
    прокрутки). Оба приёма схлопывали открытую карточку и сбрасывали
    поиск ровно тогда, когда человек читал находку. Теперь свежие данные
    приходят с живого сервера (`boardserve.BoardServer`) и подменяют DOM
    на месте — сама страница никогда не перезагружается, и прокрутке
    ничего не грозит: беречь её в sessionStorage больше не от чего.
    """

    def render_empty(self):
        board = {
            "goal": "цель",
            "tasks": [],
            "questions": [],
            "events": [],
            "run_level": [],
            "unfinished": [],
            "spend": {},
            "total": 0,
            "root": "/r",
            "swarm_dir": "/r/.swarm",
            "built": "2026-08-19 00:00:00",
        }
        return bd.render(board)

    def test_no_self_reload_left(self):
        page = self.render_empty()
        self.assertNotIn("location.reload()", page)
        self.assertNotIn("sessionStorage", page)

    def test_polling_fetches_with_etag_and_parses_with_dom_parser(self):
        page = self.render_empty()
        self.assertIn("DOMParser", page)
        self.assertIn("fetch(location.href", page)
        self.assertIn("If-None-Match", page)
        self.assertIn("cache: 'no-store'", page)

    def test_card_template_carries_its_id(self):
        # data-id — зацепка, по которой живое обновление находит карточку
        # заново и возвращает ей класс `open` после подмены DOM.
        page = self.render_empty()
        self.assertIn('data-id="${esc(t.id)}"', page)

    def test_footer_names_the_live_reality_not_a_reload(self):
        page = self.render_empty()
        self.assertIn("живая", page)
        self.assertIn('id="live"', page)
        self.assertNotIn("перезагружается сама", page)


class TestBuild(unittest.TestCase):
    def test_writes_board_html_next_to_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp, tasks=[{"id": "t1", "status": "done"}], goal="проверка"
            )
            out, board = bd.build(root)
            page = out.read_text(encoding="utf-8")
        self.assertEqual(out.name, "board.html")
        self.assertIn("проверка", page)
        self.assertEqual(board["tasks"][0]["id"], "t1")


class TestChronicleIsProse(unittest.TestCase):
    """Хроника переводится тем же словарём, что и `swarm report`."""

    def test_event_detail_is_a_sentence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {
                        "kind": "round",
                        "task": "t1",
                        "round": 2,
                        "verdict": "approve",
                        "findings": 0,
                        "outcome": "done",
                    }
                ],
            )
            board = bd.collect(root)
        detail = board["events"][0]["detail"]
        self.assertIn("раунд 2 → approve", detail)
        self.assertIn("задача закрыта", detail)
        self.assertNotIn('{"round"', detail)

    def test_unexpected_field_is_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {
                        "kind": "round",
                        "task": "t1",
                        "round": 1,
                        "verdict": "approve",
                        "поле_из_будущего": "важное",
                    }
                ],
            )
            board = bd.collect(root)
        self.assertIn("поле_из_будущего=важное", board["events"][0]["detail"])


class TestLiveBoard(unittest.TestCase):
    """Страница обещает в подвале, что переписывается по ходу прогона.

    Пока это обещание не выполнялось, F5 перечитывал тот же снимок
    прошлого, а руководство оператора велело держать доску открытой во
    время прогона — то есть смотреть на устаревшие данные и не иметь
    способа об этом узнать.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        s = importlib.util.spec_from_file_location("loop", ROOT_DIR / "loop.py")
        self.lp = importlib.util.module_from_spec(s)
        sys.modules["loop"] = self.lp
        s.loader.exec_module(self.lp)
        s2 = importlib.util.spec_from_file_location("state", ROOT_DIR / "state.py")
        st_mod = importlib.util.module_from_spec(s2)
        sys.modules["state"] = st_mod
        s2.loader.exec_module(st_mod)
        self.state = st_mod.SwarmState(self.root)
        self.state.save_tasks(
            {
                "goal": "живая цель",
                "tasks": [
                    {
                        "id": "t1",
                        "title": "первая",
                        "status": "pending",
                        "deps": [],
                        "paths": ["a.py"],
                    }
                ],
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_loop_rewrites_the_page(self):
        self.lp.Loop(self.state, {"live_board": True}, None).refresh_board()
        page = (self.root / ".swarm" / "board.html").read_text(encoding="utf-8")
        self.assertIn("живая цель", page)

    def test_off_by_default(self):
        self.lp.Loop(self.state, {}, None).refresh_board()
        self.assertFalse((self.root / ".swarm" / "board.html").exists())

    def test_can_be_switched_off(self):
        self.lp.Loop(self.state, {"live_board": False}, None).refresh_board()
        self.assertFalse((self.root / ".swarm" / "board.html").exists())

    def test_failure_to_build_does_not_stop_the_loop(self):
        """Наблюдение — не работа: сбой доски не имеет права ронять прогон."""
        loop = self.lp.Loop(self.state, {"live_board": True}, None)
        broken = pathlib.Path(self.tmp.name) / "нет-такого-каталога" / "x"
        loop.state = type("S", (), {"root": broken})()
        loop.refresh_board()  # исключения быть не должно


class TestNowPanel(unittest.TestCase):
    """Настоящее на странице: одна и та же отметка значит разное у живой
    и мёртвой петли, и доска не имеет права называть фазу, не назвав
    состояния петли."""

    def board(self, live, now):
        return {
            "goal": "цель",
            "tasks": [],
            "questions": [],
            "events": [],
            "run_level": [],
            "unfinished": [],
            "spend": {},
            "total": 0,
            "root": "/r",
            "swarm_dir": "/r/.swarm",
            "built": "сейчас",
            "run": {
                "live": live,
                "now": now if live else None,
                "broke_at": None if live else now,
            },
        }

    NOW = {
        "phase": "implement",
        "task": "t1",
        "iter": 2,
        "since": "2026-08-24T09:00:00+00:00",
    }

    def test_live_loop_shows_what_is_happening(self):
        page = bd.render(self.board(True, self.NOW))
        self.assertIn("сейчас: исполнитель", page)
        self.assertIn("задача t1", page)
        self.assertNotIn("оборвался", page)

    def test_dead_loop_with_a_mark_calls_it_a_break_not_a_phase(self):
        page = bd.render(self.board(False, self.NOW))
        self.assertIn("оборвался на фазе", page)
        self.assertNotIn("сейчас: исполнитель", page)
        self.assertIn("resume", page)

    def test_no_mark_no_panel(self):
        page = bd.render(self.board(True, None))
        self.assertNotIn("Настоящее", page)


class TestRunFacts(unittest.TestCase):
    """Паспорт прогона собирается из тех же файлов, что и всё остальное."""

    def test_dead_run_is_not_reported_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, tasks=[{"id": "t1", "status": "done"}])
            (root / ".swarm" / "now.json").write_text(
                json.dumps(
                    {
                        "phase": "review",
                        "task": "t1",
                        "since": "2026-08-24T09:00:00+00:00",
                    }
                ),
                encoding="utf-8",
            )
            board = bd.collect(root)
        self.assertFalse(board["run"]["live"])
        self.assertIsNone(board["run"]["now"])
        self.assertEqual(board["run"]["broke_at"]["phase"], "review")

    def test_money_is_split_by_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                tasks=[{"id": "t1", "status": "done"}],
                metrics=[
                    {
                        "task": "t1",
                        "phase": "implement",
                        "cost_usd": 0.5,
                        "ts": "2026-08-24T09:00:00+00:00",
                    },
                    {
                        "task": "t1",
                        "phase": "review",
                        "cost_usd": 1.5,
                        "ts": "2026-08-24T09:10:00+00:00",
                    },
                ],
            )
            board = bd.collect(root)
        phases = board["totals"]["phases"]
        self.assertEqual(phases["implement"]["cost"], 0.5)
        self.assertEqual(phases["review"]["cost"], 1.5)
        # Раскладка и общая сумма считаются из одних метрик: разойтись
        # они не могут — на пилоте два авторитета на одну цифру дали
        # $38.43 на доске против $40.12 у стража бюджета.
        self.assertEqual(
            round(sum(p["cost"] for p in phases.values()), 2), board["total"]
        )

    def test_timeline_keeps_journal_order_within_a_second(self):
        ts = "2026-12-27T10:00:00+00:00"
        rows = [{"task": "t", "phase": "gate", "dur_s": 0.0, "ts": ts},
                {"task": "t", "phase": "review", "dur_s": 0.3, "ts": ts}]
        self.assertEqual([s["phase"] for s in bd._timeline(rows)],
                         ["gate", "review"])

    def test_timeline_places_a_phase_by_its_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                tasks=[{"id": "t1", "status": "done"}],
                metrics=[
                    {
                        "task": "t1",
                        "phase": "implement",
                        "wall_s": 60,
                        "ts": "2026-08-24T09:01:00+00:00",
                    }
                ],
            )
            board = bd.collect(root)
        seg = board["timeline"][0]
        self.assertEqual(seg["t1"] - seg["t0"], 60)

    def test_page_declares_its_encoding(self):
        """Файл открывают и напрямую (file://), где заголовка сервера нет
        вовсе — без объявления весь русский текст превращался в мусор."""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp, goal="кодировка")
            page = bd.render(bd.collect(root))
        self.assertIn('<meta charset="utf-8">', page)


class TestEscalations(unittest.TestCase):
    """WAV-011: маркер «исполнитель сдался» читается доской и выводится
    отдельным блоком — вместе с тем, ждёт связанный вопрос ответа или
    оператор его уже закрыл."""

    def test_gave_up_marker_is_collected_with_open_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "question", "qid": "q1", "task": "t1",
                     "qkind": "dispute", "question": "принять?"},
                    {"kind": "agent_gave_up", "task": "t1", "round": 2,
                     "qid": "q1", "summary": "требования противоречат"},
                ],
            )
            board = bd.collect(root)
        (esc,) = board["escalations"]
        self.assertEqual(esc["task"], "t1")
        self.assertEqual(esc["round"], 2)
        self.assertEqual(esc["summary"], "требования противоречат")
        self.assertEqual(esc["status"], "open")

    def test_answered_question_marks_escalation_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "question", "qid": "q1", "task": "t1",
                     "qkind": "dispute", "question": "принять?"},
                    {"kind": "agent_gave_up", "task": "t1", "round": 1,
                     "qid": "q1", "summary": "не могу"},
                    {"kind": "answer", "qid": "q1", "text": "принято"},
                ],
            )
            board = bd.collect(root)
        self.assertEqual(board["escalations"][0]["status"], "answered")

    def test_marker_without_question_is_still_shown(self):
        """Журнал читается как данные: запись без связанного вопроса
        (отвечен вручную, усечённый журнал) не исчезает и не роняет доску."""
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "agent_gave_up", "task": "t1", "round": 3,
                     "summary": "сдался"},
                ],
            )
            board = bd.collect(root)
        self.assertEqual(len(board["escalations"]), 1)
        self.assertEqual(board["escalations"][0]["status"], "")

    def test_escalations_render_as_section_with_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "question", "qid": "q1", "task": "t1",
                     "qkind": "dispute", "question": "принять?"},
                    {"kind": "agent_gave_up", "task": "t1", "round": 2,
                     "qid": "q1", "summary": "требования противоречат"},
                ],
            )
            board = bd.collect(root)
        page = bd.render(board)
        self.assertIn("Эскалации", page)
        self.assertIn("требования противоречат", page)
        self.assertIn("вопрос q1", page)
        self.assertIn("ждёт ответа", page)

    def test_answered_escalation_says_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(
                tmp,
                journal=[
                    {"kind": "question", "qid": "q1", "task": "t1",
                     "qkind": "dispute", "question": "принять?"},
                    {"kind": "agent_gave_up", "task": "t1", "round": 1,
                     "qid": "q1", "summary": "не могу"},
                    {"kind": "answer", "qid": "q1", "text": "принято"},
                ],
            )
            board = bd.collect(root)
        page = bd.render(board)
        self.assertIn("вопрос закрыт", page)

    def test_no_escalations_no_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            board = bd.collect(root)
        page = bd.render(board)
        self.assertNotIn("Эскалации", page)


class TestDecisionQueue(unittest.TestCase):
    """Очередь человека: вопрос и блокировка ждут его одинаково, и обе
    обязаны называть команду, которой их снимают."""

    def test_blocked_task_names_the_command(self):
        board = {
            "goal": "цель",
            "tasks": [
                {
                    "id": "t9",
                    "status": "blocked",
                    "title": "встала",
                    "reason": "invalid_verdict",
                }
            ],
            "questions": [],
            "events": [],
            "run_level": [],
            "unfinished": [],
            "spend": {},
            "total": 0,
            "root": "/r",
            "swarm_dir": "/r/.swarm",
            "built": "сейчас",
        }
        page = bd.render(board)
        self.assertIn("Ждут вас", page)
        self.assertIn("retry t9", page)
        self.assertIn("why t9", page)

    def test_commands_copy_by_click_without_a_button(self):
        # Отдельная кнопка «скопировать» была лишней, а разбор причины не
        # копировался вовсе: обе команды — щелчком по самому тексту.
        board = {"goal": "цель", "questions": [], "root": "/r",
                 "tasks": [{"id": "t9", "status": "blocked", "title": "x"}]}
        page = bd.render(board)
        self.assertIn('<code class="copy big">swarm --root /r why t9</code>', page)
        self.assertIn('<code class="copy big">swarm --root /r retry t9</code>', page)
        self.assertNotIn('<button class="copy"', page)


def _commit(root, name, text):
    def run(*a):
        return subprocess.run(["git", *a], cwd=root, check=True,
                              capture_output=True, text=True).stdout.strip()

    run("init", "-q")
    (root / name).write_text(text, encoding="utf-8")
    run("add", name)
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "тема коммита")
    return run("rev-parse", "--short", "HEAD")


def _one_task(root, sha):
    (root / ".swarm" / "tasks.json").write_text(json.dumps(
        {"goal": "g", "tasks": [{"id": "t1", "status": "done", "commit": sha}]}))


class TestDiffIsWhole(unittest.TestCase):
    """Дифф задачи: целиком до потолка, а обрезка — по границе строки."""

    def test_patch_and_subject_are_collected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            _one_task(root, _commit(root, "a.py", "x = 1\n"))
            t = bd.collect(root)["tasks"][0]
        self.assertEqual(t["_subject"], "тема коммита")
        self.assertIn("+x = 1", t["_patch"])
        self.assertEqual(t["_patch_cut"], 0)

    def test_long_patch_is_cut_on_a_line_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            line = "y = '" + "z" * 70 + "'\n"
            text = line * (bd.MAX_DIFF_CHARS // len(line) + 50)
            _one_task(root, _commit(root, "b.py", text))
            t = bd.collect(root)["tasks"][0]
        self.assertGreater(t["_patch_cut"], bd.MAX_DIFF_CHARS)
        self.assertLessEqual(len(t["_patch"]), bd.MAX_DIFF_CHARS)
        self.assertTrue(t["_patch"].endswith("'\n"))


class TestCoddocBase(unittest.TestCase):
    """Куда ведут ID задач: ключ стенда сильнее реестра cod-doc."""

    def _home(self, tmp, root):
        home = pathlib.Path(tmp) / "home"
        (home / ".cod-doc").mkdir(parents=True)
        (home / ".cod-doc" / "config.yaml").write_text(
            "api_host: 127.0.0.1\napi_port: 8766\nprojects:\n"
            "- enabled: true\n  name: other\n  path: /nowhere\n"
            f"- enabled: true\n  name: mine\n  path: {root}\n", encoding="utf-8")
        return home

    def test_registry_project_matched_by_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp).resolve()
            home = self._home(tmp, root)
            with mock.patch.object(pathlib.Path, "home", return_value=home):
                self.assertEqual(bd._coddoc_base(root), "http://127.0.0.1:8766/p/mine")

    def test_stand_key_wins_and_unknown_root_has_no_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp).resolve()
            home = self._home(tmp, "/elsewhere")
            with mock.patch.object(pathlib.Path, "home", return_value=home):
                self.assertIsNone(bd._coddoc_base(root))
                (root / "swarm.toml").write_text(
                    'cod_doc_url = "http://h:1/p/cod-doc/"\n', encoding="utf-8")
                self.assertEqual(bd._coddoc_base(root), "http://h:1/p/cod-doc")


if __name__ == "__main__":
    unittest.main()
