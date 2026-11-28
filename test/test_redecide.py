"""A decision can be changed, briefly, and the change is recorded as a change.

A rejection is not a tombstone: a board that looked again may accept, with or without
a revision.  But a decision is also a fact the authors acted on, so changing one is a
separate act that has to be asked for, is kept in the history rather than replacing it,
and is refused once the window closes -- after which a revised paper has to be a new
version, which is what the ledger's per-version records are for.
"""
import datetime
import os
import tempfile
import unittest

from xiv_publish import store as store_module
from xiv_publish.store import Store


class FakePaper:
    def __init__(self, title, header):
        self.title = title
        self.header = header


def make_store(recid=100):
    directory = tempfile.mkdtemp()
    store = Store(os.path.join(directory, "submissions.sqlite"))
    paper = store.record_paper(FakePaper("A paper", {"git_url": "https://example.org/x"}),
                               conceptrecid=1, concept_doi="10.5281/zenodo.1")
    store.record_version(paper["id"], recid=recid, doi=f"10.5281/zenodo.{recid}",
                         pdf_sha256="a" * 64)
    return store, recid


class RedecideTest(unittest.TestCase):
    def setUp(self):
        self.store, self.recid = make_store()
        self.review = self.store.review_token(self.recid, "tok")

    def test_a_rejection_can_be_turned_into_an_acceptance(self):
        self.store.decide_review("tok", "reject", "not this time")
        again = self.store.decide_review("tok", "accept", "looked again", replace=True)
        self.assertEqual(again["status"], "accepted")
        history = self.store.decisions_for(self.review["id"])
        self.assertEqual([row["status"] for row in history], ["rejected", "accepted"],
                         "the first decision must stay in the history")

    def test_changing_a_decision_has_to_be_asked_for(self):
        self.store.decide_review("tok", "reject", "no")
        with self.assertRaises(ValueError):
            self.store.decide_review("tok", "accept", "yes")
        self.assertEqual(self.store.review("tok")["status"], "rejected")

    def test_the_window_closes(self):
        self.store.decide_review("tok", "reject", "no")
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(days=store_module.REDECIDE_DAYS + 1))
        self.store.db.execute("UPDATE reviews SET decided_at = ? WHERE token = 'tok'",
                              (old.isoformat(timespec="seconds"),))
        self.store.db.commit()
        may, why = self.store.can_redecide(self.store.review("tok"))
        self.assertFalse(may)
        self.assertIn("new version", why)
        with self.assertRaises(ValueError) as caught:
            self.store.decide_review("tok", "accept", "late", replace=True)
        self.assertIn("days old", str(caught.exception))

    def test_inside_the_window_it_is_allowed_and_the_deadline_is_reported(self):
        self.store.decide_review("tok", "reject", "no")
        may, why = self.store.can_redecide(self.store.review("tok"))
        self.assertTrue(may, why)
        data = self.store.to_json(self.store.review("tok"))
        self.assertTrue(data["can_redecide"])
        self.assertEqual(data["redecide_days"], store_module.REDECIDE_DAYS)

    def test_the_history_is_reported_so_a_mail_can_say_what_changed(self):
        self.store.decide_review("tok", "reject", "no")
        self.store.decide_review("tok", "accept", "yes", replace=True)
        data = self.store.to_json(self.store.review("tok"))
        statuses = [row["status"] for row in data["previous_decisions"]]
        self.assertEqual(statuses, ["rejected"])

    def test_an_open_review_offers_no_change(self):
        may, why = self.store.can_redecide(self.store.review("tok"))
        self.assertFalse(may)
        self.assertIn("still open", why)


if __name__ == "__main__":
    unittest.main()
