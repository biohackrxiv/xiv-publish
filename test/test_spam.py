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


class OrcidRuleTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_an_author_without_an_orcid_is_a_maybe(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"],
            "authors_without_orcid": ["Mungall, Chris"]})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual([r["code"] for r in reasons], [spam.REASON_ORCID])
        self.assertIn("Mungall, Chris", reasons[0]["text"])

    def test_a_complete_author_list_raises_nothing(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"], "authors_without_orcid": []})
        self.assertEqual(verdict, spam.NO)
        self.assertEqual(reasons, [])

    def test_each_missing_orcid_and_each_rule_is_its_own_reason(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Nobody Atall"], "authors_without_orcid": ["Nobody Atall"],
            "event": "Fukuoka2019", "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertEqual(sorted(r["code"] for r in reasons),
                         sorted([spam.REASON_AUTHORS, spam.REASON_ORCID, spam.REASON_EVENT]))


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


class AliasTest(unittest.TestCase):
    """The list is truth: its tag, its title and any aliases it names are the spellings
    that resolve.  Anything else is a proposal for the list, not a private truth."""

    def setUp(self):
        self.store = make_store()
        self.store.replace_meeting_aliases([
            (name_key("BH26JP"), "BH26JP", "BH26JP", "tag", "2026-12-01T00:00:00+00:00"),
            (name_key("DBCLS BioHackathon, Matsuyama, Japan, 2026"), "BH26JP",
             "DBCLS BioHackathon, Matsuyama, Japan, 2026", "title", "2026-12-01T00:00:00+00:00"),
            (name_key("Matsuyama2026"), "BH26JP", "Matsuyama2026", "list-alias",
             "2026-12-01T00:00:00+00:00"),
        ])

    def test_the_short_the_long_and_a_named_alias_all_resolve(self):
        for written in ("BH26JP", "DBCLS BioHackathon, Matsuyama, Japan, 2026",
                        "Matsuyama2026"):
            self.assertEqual(self.store.meeting_for_alias(written)["tag"], "BH26JP", written)

    def test_two_spellings_of_one_meeting_are_not_a_disagreement(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"],
            "event": "DBCLS BioHackathon, Matsuyama, Japan, 2026", "meeting": "BH26JP"})
        self.assertEqual(verdict, spam.NO, reasons)

    def test_a_resolved_tag_that_differs_is_a_disagreement(self):
        verdict, reasons = spam.assess(self.store, {
            "authors": ["Mungall, Chris"], "event": "Matsuyama2026",
            "meeting": "BioHackEU26"})
        self.assertEqual(verdict, spam.MAYBE)
        self.assertIn("the manuscript names BH26JP", reasons[0]["text"])

    def test_a_spelling_the_list_lacks_is_proposed_to_it_not_stored_as_truth(self):
        self.store.propose_meeting_alias("Fukuoka2019", "Japan2019")
        proposed = self.store.meeting_alias_proposals()
        self.assertEqual([p["alias"] for p in proposed], ["Fukuoka2019"])
        self.assertIsNone(self.store.meeting_for_alias("Fukuoka2019"),
                          "a proposal must not resolve until the list carries it")

    def test_a_spelling_the_list_carries_is_not_proposed(self):
        self.store.propose_meeting_alias("BH26JP", "BH26JP")
        self.assertEqual(self.store.meeting_alias_proposals(), [])
