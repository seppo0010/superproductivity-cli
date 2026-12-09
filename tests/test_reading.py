import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from sp_telegram import reading

vk = reading.vk

HEADER = ("P", "len", "Título", "Autor/a", "Recomendación", "Link contenido", "Leído", "Abandonado", "Extra")
FILES = [
    "Fontanarrosa - Puro Fútbol.epub",
    "Hansen - Econometrics.pdf",
    "ABA - Econometrics_ legal, practical, and technical issues.pdf",
    "Gatti et al - Agent-based models in economics _ a toolkit.pdf",
    "Pearl, Judea_ Mackenzie, Dana - The Book of Why_ The New Science of Cause and Effect-Basic Books (2018).epub",
    "Pistor - The Code of Capital_ How the Law Creates Wealth and.pdf.pdf",
    "Cunningham - Causal Inference The Remix (web) v2.epub",
    "Mundell-TheoryOptimumCurrency-1961.pdf",
]


def _row(p, pages, title, author, read=None, abandoned=None):
    return (p, pages, title, author, None, None, read, abandoned, None)


SHEET = [
    HEADER,
    _row(1.0, 128.0, "Ya leído", "Alguien", read="2024-11-15"),
    _row(0.0, 55.0, "Abandonado", "Otro", abandoned="2025-07-06"),
    _row(2.0, None, "De los delitos y de las penas", "Beccaria"),
    _row(1.0, 203.0, "Puro Fútbol", "Roberto Fontanarrossa"),
    _row(1.0, 1026.0, "Econometrics ", "Bruce Hansen"),
    _row(3.0, 432.0, "the Book of Why", "Pearl, Mackenzie "),
    _row(1.0, 258.0, "Agent-based models in economics _ a toolkit", "Gatti et al"),
    _row(None, None, None, None),
]


class FakeVikunja:
    """In-memory stand-in for the bits of the Vikunja API reading.py uses."""

    def __init__(self):
        self.tasks = {}
        self.projects = [{"id": 1, "title": "Inbox"}]
        self.next_id = 100

    def get(self, path, params=None):
        if path == "/projects":
            return list(self.projects)
        if path == "/tasks":
            return [dict(t) for t in self.tasks.values() if not t["done"]]
        raise AssertionError(path)

    def put(self, path, body):
        self.next_id += 1
        if path == "/projects":
            p = {"id": self.next_id, **body}
            self.projects.append(p)
            return p
        pid = int(path.split("/")[2])
        t = {"id": self.next_id, "project_id": pid, "done": False, **body}
        self.tasks[t["id"]] = t
        return dict(t)

    def update(self, task_id, changes):
        self.tasks[task_id].update(changes)
        return dict(self.tasks[task_id])

    def delete(self, path):
        self.tasks.pop(int(path.rsplit("/", 1)[1]))
        return {}

    def find(self, task_id):
        t = self.tasks.get(task_id)
        return dict(t) if t else None

    def open_titles(self):
        return sorted(t["title"] for t in self.tasks.values() if not t["done"])


class _ReadingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        cfg = reading.config
        self.fake = FakeVikunja()
        reading._sheet_cache.update(rows=None, closed={}, fetched_at=0.0, failed_at=0.0, error=None)
        self._patches = [
            patch.object(cfg, "STATE_DIR", tmp),
            patch.object(cfg, "READING_STATE_FILE", tmp / "reading.json"),
            patch.object(cfg, "UNDO_STATE_FILE", tmp / "undo.json"),
            patch.object(cfg, "STATS_STATE_FILE", tmp / "stats.json"),
            patch.object(cfg, "READING_INITIAL_ACTIVE", 3),
            patch.object(reading, "_fetch_sheet_rows", return_value=SHEET),
            patch.object(reading, "_reading_files", return_value=FILES),
            patch.object(vk, "_vk_get", side_effect=self.fake.get),
            patch.object(vk, "_vk_put", side_effect=self.fake.put),
            patch.object(vk, "_vk_task_update", side_effect=self.fake.update),
            patch.object(vk, "_vk_delete", side_effect=self.fake.delete),
            patch.object(vk, "_find_task", side_effect=self.fake.find),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def state(self):
        return reading._load_state()


class ParseSheet(unittest.TestCase):
    def test_skips_read_abandoned_and_blank(self):
        rows = reading.parse_sheet(SHEET)
        self.assertEqual([r["title"] for r in rows], [
            "De los delitos y de las penas", "Puro Fútbol", "Econometrics", "the Book of Why",
            "Agent-based models in economics _ a toolkit",
        ])
        self.assertEqual(rows[0]["row"], 4)
        self.assertIsNone(rows[0]["pages"])
        self.assertEqual(rows[1]["pages"], 203)

    def test_missing_priority_sorts_last(self):
        rows = reading.parse_sheet([HEADER, _row(None, 10, "Sin P", "X")])
        self.assertEqual(rows[0]["p"], 99.0)


class MatchFile(unittest.TestCase):
    def match(self, title, author):
        return reading.match_file({"title": title, "author": author}, FILES)

    def test_title_words_in_file_name(self):
        self.assertEqual(self.match("Puro Fútbol", "Roberto Fontanarrossa"), "Fontanarrosa - Puro Fútbol.epub")

    def test_one_word_title_needs_author(self):
        self.assertEqual(self.match("Econometrics ", "Bruce Hansen"), "Hansen - Econometrics.pdf")
        self.assertIsNone(self.match("Econometrics", "Otro Autor"))

    def test_subtitle_ignored_and_author_rescues_short_title(self):
        self.assertTrue(self.match("the Book of Why", "Pearl, Mackenzie").startswith("Pearl, Judea"))
        self.assertTrue(self.match("The Code of Capital", "Katharina Pistor").startswith("Pistor"))

    def test_partial_overlap_without_author_is_not_a_match(self):
        self.assertIsNone(self.match("Agent-Based Computational Economics: A Constructive Approach", "Tesfatsion"))

    def test_two_word_title_needs_author(self):
        self.assertIsNone(self.match("Causal Inference: What If", "Miguel Angel Hernán"))
        self.assertEqual(self.match("Causal Inference", "Scott Cunningham"),
                         "Cunningham - Causal Inference The Remix (web) v2.epub")

    def test_glued_words_count_when_author_matches(self):
        self.assertEqual(self.match("A Theory of Optimum Currency Areas", "Robert A. Mundell"),
                         "Mundell-TheoryOptimumCurrency-1961.pdf")

    def test_no_file(self):
        self.assertIsNone(self.match("De los delitos y de las penas", "Beccaria"))


class Queue(unittest.TestCase):
    def test_files_first_then_priority(self):
        state = reading._default_state()
        state["active"] = []
        queue = reading.build_queue(reading.parse_sheet(SHEET), state, FILES)
        self.assertEqual([i["title"] for i in queue], [
            "Puro Fútbol", "Econometrics", "Agent-based models in economics _ a toolkit",
            "the Book of Why", "De los delitos y de las penas",
        ])

    def test_excludes_active_and_closed(self):
        rows = reading.parse_sheet(SHEET)
        state = reading._default_state()
        state["active"] = [{"key": reading.text_key("Roberto Fontanarrossa", "Puro Fútbol")}]
        state["closed"] = {reading.text_key("Bruce Hansen", "Econometrics"): {"status": "abandoned"}}
        titles = [i["title"] for i in reading.build_queue(rows, state, FILES)]
        self.assertNotIn("Puro Fútbol", titles)
        self.assertNotIn("Econometrics", titles)


class PickTexts(unittest.TestCase):
    def test_longest_ago_first_never_assigned_before_all(self):
        active = [
            {"key": "a", "last_assigned": "2026-12-07"},
            {"key": "b", "last_assigned": "2026-12-05"},
            {"key": "c", "last_assigned": None},
        ]
        self.assertEqual([a["key"] for a in reading.pick_texts(active, 2, set())], ["c", "b"])
        self.assertEqual([a["key"] for a in reading.pick_texts(active, 2, {"c"})], ["b", "a"])
        self.assertEqual(reading.pick_texts(active, 0, set()), [])


class DailyCycle(_ReadingTest):
    def test_first_day_seeds_and_creates_two_different_readings(self):
        self.assertTrue(reading.ensure_today_readings(date(2026, 12, 8)))
        state = self.state()
        self.assertEqual([a["name"] for a in state["active"]], [
            "Roberto Fontanarrossa - Puro Fútbol", "Bruce Hansen - Econometrics",
            "Gatti et al - Agent-based models in economics _ a toolkit",
        ])
        self.assertEqual(self.fake.open_titles(), [
            "[30m] 📖 Bruce Hansen - Econometrics", "[30m] 📖 Roberto Fontanarrossa - Puro Fútbol",
        ])
        self.assertEqual(self.fake.projects[-1]["title"], reading.config.READING_PROJECT_TITLE)
        # second call the same day is a no-op
        self.assertFalse(reading.ensure_today_readings(date(2026, 12, 8)))
        self.assertEqual(len(self.fake.tasks), 2)

    def test_next_day_continues_texts_and_carries_undone(self):
        reading.ensure_today_readings(date(2026, 12, 8))
        fontanarrosa = next(t for t in self.fake.tasks.values() if "Fútbol" in t["title"])
        fontanarrosa["done"] = True  # read it; Hansen stays pending

        with patch.object(vk, "_task_local_date", side_effect=self._local_date):
            reading.ensure_today_readings(date(2026, 12, 9))

        open_tasks = [t for t in self.fake.tasks.values() if not t["done"]]
        self.assertEqual(len(open_tasks), 2)
        titles = sorted(t["title"] for t in open_tasks)
        # Fontanarrosa was read yesterday: it continues, it doesn't rotate out
        self.assertEqual(titles, [
            "[30m] 📖 Bruce Hansen - Econometrics",
            "[30m] 📖 Roberto Fontanarrossa - Puro Fútbol",
        ])
        self.assertTrue(all(t["due_date"] == vk._day_to_due_iso(date(2026, 12, 9)) for t in open_tasks))

    def test_text_marked_in_sheet_leaves_next_morning(self):
        reading.ensure_today_readings(date(2026, 12, 8))
        for t in self.fake.tasks.values():
            t["done"] = True
        sheet = [r if r[2] != "Puro Fútbol" else _row(1.0, 203.0, "Puro Fútbol", "Roberto Fontanarrossa",
                                                       abandoned="2026-12-08") for r in SHEET]
        with patch.object(reading, "_fetch_sheet_rows", return_value=sheet), \
                patch.object(vk, "_task_local_date", side_effect=self._local_date):
            reading.ensure_today_readings(date(2026, 12, 9))

        state = self.state()
        self.assertEqual(state["closed"]["roberto fontanarrossa puro futbol"]["status"], "abandoned")
        self.assertNotIn("Roberto Fontanarrossa - Puro Fútbol", [a["name"] for a in state["active"]])
        self.assertEqual(self.fake.open_titles(), [
            "[30m] 📖 Bruce Hansen - Econometrics",
            "[30m] 📖 Gatti et al - Agent-based models in economics _ a toolkit",
        ])

    @staticmethod
    def _local_date(task):
        for d in (date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)):
            if task.get("due_date") == vk._day_to_due_iso(d):
                return d
        return None

    def test_sheet_failure_creates_nothing_and_retries(self):
        with patch.object(reading, "_fetch_sheet_rows", side_effect=OSError("rclone")):
            self.assertFalse(reading.ensure_today_readings(date(2026, 12, 8)))
        self.assertEqual(self.fake.tasks, {})
        self.assertIsNone(self.state()["active"])


class Actions(_ReadingTest):
    def setUp(self):
        super().setUp()
        self.today = date(2026, 12, 8)
        self._date_patch = patch.object(vk, "_task_local_date", side_effect=DailyCycle._local_date)
        self._date_patch.start()
        reading.ensure_today_readings(self.today)

    def tearDown(self):
        self._date_patch.stop()
        super().tearDown()

    def test_skip_deletes_today_silences_nudge_and_undo_restores(self):
        text, entry = reading.skip_today(self.today)
        self.assertIn("Hoy libre", text)
        self.assertEqual(self.fake.open_titles(), [])
        self.assertTrue(self.state()["today"]["skipped"])

        with patch.object(reading, "_telegram_call") as tg:
            reading.check_reading_nudge(reading.datetime(2026, 12, 8, 21, 0))
        tg.assert_not_called()

        with patch.object(reading, "date") as fake_date:
            fake_date.today.return_value = self.today
            fake_date.fromisoformat = date.fromisoformat
            reading.undo(entry)
        self.assertEqual(len(self.fake.open_titles()), 2)
        self.assertFalse(self.state()["today"]["skipped"])
        self.assertEqual(len(self.state()["tasks"]), 2)

    def test_nudge_lists_pending_once(self):
        with patch.object(reading, "_telegram_call") as tg:
            reading.check_reading_nudge(reading.datetime(2026, 12, 8, 19, 0))
            tg.assert_not_called()
            reading.check_reading_nudge(reading.datetime(2026, 12, 8, 20, 5))
            reading.check_reading_nudge(reading.datetime(2026, 12, 8, 22, 0))
        self.assertEqual(tg.call_count, 1)
        self.assertIn("Econometrics", tg.call_args.kwargs["text"])

    def test_abandon_refills_from_queue_and_replaces_today_slot(self):
        hansen = next(a for a in self.state()["active"] if "Hansen" in a["name"])
        text, entry = reading.close_text(hansen["id"], "abandoned", self.today)
        self.assertIn("Abandonado", text)
        state = self.state()
        names = [a["name"] for a in state["active"]]
        self.assertNotIn("Bruce Hansen - Econometrics", names)
        self.assertIn("Pearl, Mackenzie - the Book of Why", names)  # next in queue
        self.assertIn(hansen["key"], state["closed"])
        titles = self.fake.open_titles()
        self.assertEqual(len(titles), 2)
        self.assertFalse(any("Hansen" in t for t in titles))

        reading.undo(entry)
        state = self.state()
        self.assertEqual([a["name"] for a in state["active"]][1], "Bruce Hansen - Econometrics")
        self.assertNotIn("Pearl, Mackenzie - the Book of Why", [a["name"] for a in state["active"]])
        self.assertNotIn(hansen["key"], state["closed"])
        self.assertTrue(any("Hansen" in t for t in self.fake.open_titles()))
        self.assertEqual(len(self.fake.open_titles()), 2)

    def test_finish_marks_reading_done(self):
        fontanarrosa = next(a for a in self.state()["active"] if "Fútbol" in a["name"])
        text, entry = reading.close_text(fontanarrosa["id"], "finished", self.today)
        self.assertIn("«Leído»", text)
        self.assertEqual(len(self.fake.open_titles()), 1)
        self.assertTrue(any(t["done"] and "Fútbol" in t["title"] for t in self.fake.tasks.values()))

    def test_swap_uses_a_text_not_already_today(self):
        task_id = next(i for i, t in self.fake.tasks.items() if "Hansen" in t["title"])
        text, entry = reading.swap_task(task_id, self.today)
        self.assertIn("Gatti", self.fake.tasks[task_id]["title"])
        reading.undo(entry)
        self.assertIn("Hansen", self.fake.tasks[task_id]["title"])
        self.assertEqual(self.state()["tasks"][str(task_id)]["key"], reading.text_key("Bruce Hansen", "Econometrics"))

    def test_extra_reading_then_none_left(self):
        self.assertIn("Gatti", reading.add_extra(self.today))
        self.assertIn("No hay otro texto", reading.add_extra(self.today))

    def test_add_from_queue(self):
        msg = reading.add_from_queue(4)  # Beccaria's sheet row
        self.assertIn("Beccaria", msg)
        self.assertEqual(len(self.state()["active"]), 4)
        self.assertIn("ya no está", reading.add_from_queue(4))


if __name__ == "__main__":
    unittest.main()
