"""The spam check: a judgement to show a reviewer, with reasons they can act on.

Three answers rather than two, because a filter that says yes or no must guess where a
person would not.  The rules are about the journal's own memory: has any of these authors
published here before, and does the manuscript's event name the meeting the submitter
chose.
"""
import os
import tempfile
import unittest

from xiv_publish import spam
from xiv_publish.store import Store, name_key

MEETINGS = [
    {"tag": "BH26JP", "title": "DBCLS BioHackathon, Matsuyama, Japan, 2026", "year": 2026},
    {"tag": "BH19JP", "title": "DBCLS BioHackathon, Fukuoka, Japan, 2019", "year": 2019},
    {"tag": "BioHackEU26", "title": "BioHackathon Europe, Barcelona, Spain, 2026", "year": 2026},
]


def make_store():
    store = Store(os.path.join(tempfile.mkdtemp(), "submissions.sqlite"))
    store.replace_meetings(MEETINGS)
    store.replace_authors([
        {"orcid": "0000-0002-8021-9162", "name": "Pjotr Prins", "preprints": 7},
        {"orcid": "0000-0002-6601-2165", "name": "Chris Mungall", "preprints": 3},
        {"orcid": "0000-0003-3986-0510", "name": "Núria Queralt-Rosinach", "preprints": 2},
    ])
    return store


class NameTest(unittest.TestCase):
    def test_word_order_and_accents_do_not_matter(self):
        self.assertEqual(name_key("Chris Mungall"), name_key("Mungall, Chris"))
        self.assertEqual(name_key("Núria Queralt-Rosinach"),
                         name_key("Nuria Queralt Rosinach"))

    def test_different_people_stay_different(self):
        self.assertNotEqual(name_key("Chris Mungall"), name_key("Chris Mungall Jr"))


class AuthorsRuleTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_no_author_known_is_a_maybe_with_that_reason(self):
        verdict, reasons = spam.assess(self.store, {"authors": ["Nobody Atall", "A Stranger"]})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual([r["code"] for r in reasons], [spam.REASON_AUTHORS])
        self.assertIn("all authors unknown", reasons[0]["text"])

    def test_one_known_author_is_enough_to_clear_it(self):
        verdict, reasons = spam.assess(
            self.store, {"authors": ["Nobody Atall", "Mungall, Chris"]})
        self.assertEqual(verdict, spam.NO)
        self.assertEqual(reasons, [])

    def test_an_orcid_matches_even_when_the_name_is_written_differently(self):
        verdict, _ = spam.assess(self.store, {"authors": [
            {"name": "C. Mungall", "orcid": "0000-0002-6601-2165"}]})
        self.assertEqual(verdict, spam.NO)


class EventRuleTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_a_different_year_disagrees(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"], "event": "Fukuoka2019", "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual([r["code"] for r in reasons], [spam.REASON_EVENT])
        self.assertIn("manuscript and submission selection disagree", reasons[0]["text"])

    def test_the_same_year_but_a_different_place_disagrees(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"], "event": "BioHackathon Europe 2026",
            "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual([r["code"] for r in reasons], [spam.REASON_EVENT])

    def test_the_same_year_and_place_agrees(self):
        for meeting in ("BioHackEU26", "BH26JP"):
            event = ("BioHackathon Europe 2026" if meeting == "BioHackEU26"
                     else "DBCLS BioHackathon Matsuyama 2026")
            verdict, reasons = spam.assess(self.store, {
                "authors": ["Mungall, Chris"], "event": event, "meeting": meeting})
            self.assertEqual(verdict, spam.NO, f"{event} vs {meeting}: {reasons}")

    def test_a_manuscript_that_names_no_event_raises_nothing(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"], "event": None, "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.NO)
        self.assertEqual(reasons, [])


class BothRulesTest(unittest.TestCase):
    def test_two_faults_are_two_reasons(self):
        store = make_store()
        verdict, reasons = spam.assess(store, {
            "authors": ["Nobody Atall"], "event": "Fukuoka2019", "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual(sorted(r["code"] for r in reasons),
                         sorted([spam.REASON_AUTHORS, spam.REASON_EVENT]))


if __name__ == "__main__":
    unittest.main()
