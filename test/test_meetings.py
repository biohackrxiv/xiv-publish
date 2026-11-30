"""The BioHackathon list: cached weekly, and only the recent ones offered.

The truth list is bhxiv-index's _data/meetings.yml, which gives a *year* per meeting --
no day, no month.  So the cache keeps the year as the fact and derives org_date from it,
and "the last three years" is a window on the year, not on an invented date.
"""
import datetime
import os
import tempfile
import unittest

from xiv_publish import meetings
from xiv_publish.store import Store

SAMPLE = """meetings:

- BH26JP:
  tag: BH26JP
  title: "DBCLS BioHackathon, Matsuyama, Japan, 2026"
  year: 2026

- BioHackEU22:
  tag: BioHackEU22
  title: "BioHackathon Europe 2022"
  year: 2022
  url: https://example.org/bh22

- NoYear:
  tag: NoYear
  title: "A meeting nobody dated"
"""


def make_store():
    return Store(os.path.join(tempfile.mkdtemp(), "submissions.sqlite"))


class FetchTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "meetings.yml")
        with open(self.path, "w") as handle:
            handle.write(SAMPLE)

    def test_it_reads_tags_titles_years_and_urls(self):
        rows = meetings.fetch(f"file://{self.path}")
        self.assertEqual([r["tag"] for r in rows], ["BH26JP", "BioHackEU22", "NoYear"])
        self.assertEqual(rows[0]["year"], 2026)
        self.assertEqual(rows[0]["org_date"], "2026-01-01",
                         "the source gives a year, so the date is derived from it")
        self.assertEqual(rows[1]["url"], "https://example.org/bh22")
        self.assertIsNone(rows[2]["year"])
        self.assertIsNone(rows[2]["org_date"])

    def test_a_list_without_meetings_is_an_error_not_an_empty_dropdown(self):
        empty = os.path.join(tempfile.mkdtemp(), "empty.yml")
        open(empty, "w").write("meetings:\n")
        with self.assertRaises(meetings.MeetingError):
            meetings.fetch(f"file://{empty}")


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "meetings.yml")
        with open(self.path, "w") as handle:
            handle.write(SAMPLE)
        self.store = make_store()

    def test_refresh_fills_the_cache_and_stamps_every_entry(self):
        result = meetings.refresh(self.store, source=f"file://{self.path}")
        self.assertTrue(result["refreshed"])
        self.assertEqual(result["count"], 3)
        stamped = {row["updated_at"] for row in self.store.meetings()}
        self.assertEqual(len(stamped), 1, "one fetch, one update date")
        self.assertEqual(self.store.meetings_updated_at(), result["updated_at"])

    def test_a_young_cache_is_not_refetched(self):
        meetings.refresh(self.store, source=f"file://{self.path}")
        again = meetings.refresh(self.store, source="file:///nonexistent")
        self.assertFalse(again["refreshed"])
        self.assertEqual(again["reason"], "fresh")

    def test_a_week_old_cache_is_refetched(self):
        meetings.refresh(self.store, source=f"file://{self.path}")
        later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            days=meetings.REFRESH_DAYS, minutes=1)
        self.assertTrue(meetings.stale(self.store, now=later))

    def test_a_failed_refresh_keeps_the_old_list_and_says_so(self):
        meetings.refresh(self.store, source=f"file://{self.path}")
        result = meetings.refresh(self.store, force=True, source="file:///nonexistent")
        self.assertFalse(result["refreshed"])
        self.assertEqual(result["reason"], "error")
        self.assertEqual(len(self.store.meetings()), 3,
                         "a stale dropdown beats no dropdown")


class SelectableTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "meetings.yml")
        with open(self.path, "w") as handle:
            handle.write(SAMPLE)
        self.store = make_store()
        meetings.refresh(self.store, source=f"file://{self.path}")

    def test_only_the_last_three_years_are_offered(self):
        offered = [row["tag"] for row in meetings.selectable(self.store, year=2026)]
        self.assertEqual(offered, ["BH26JP"],
                         "2026 is in the window, 2022 is not, an undated one cannot be placed")

    def test_the_window_moves_with_the_year(self):
        self.assertEqual(
            [row["tag"] for row in meetings.selectable(self.store, year=2024)],
            ["BH26JP", "BioHackEU22"],
            "2024 looks back to 2022 and forward to 2026")


if __name__ == "__main__":
    unittest.main()
