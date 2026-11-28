"""A version whose Zenodo record is gone must stop being a fact in the store.

The failure this guards against is the one that happened: three records were deleted
on the website, and the store went on answering "nothing to deposit" for a PDF whose
record no longer existed, would have built a new version on a dead recid, and left an
accepted DOI in the public ledger that answers 410.
"""
import os
import tempfile
import unittest

from xiv_publish.store import Store


def make_store():
    directory = tempfile.mkdtemp()
    return Store(os.path.join(directory, "submissions.sqlite"))


class FakePaper:
    def __init__(self, title, header):
        self.title = title
        self.header = header


class RetireTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.paper = self.store.record_paper(
            FakePaper("A paper", {"git_url": "https://example.org/x"}),
            conceptrecid=1, concept_doi="10.5281/zenodo.1")
        for recid, sha in ((10, "a" * 64), (11, "b" * 64)):
            self.store.record_version(self.paper["id"], recid=recid,
                                      doi=f"10.5281/zenodo.{recid}", pdf_sha256=sha,
                                      authors=["Author One"], abstract="An excerpt",
                                      abstract_lines=12, abstract_truncated=True)

    def test_a_retired_version_no_longer_answers_a_duplicate(self):
        self.assertIsNotNone(self.store.version_with_sha(self.paper["id"], "b" * 64))
        self.store.retire_version(11, "gone")
        self.assertIsNone(self.store.version_with_sha(self.paper["id"], "b" * 64),
                          "an identical PDF must be depositable again once its record is gone")

    def test_a_retired_version_is_not_the_base_of_a_new_one(self):
        self.assertEqual(self.store.latest_version(self.paper["id"])["recid"], 11)
        self.store.retire_version(11, "gone")
        self.assertEqual(self.store.latest_version(self.paper["id"])["recid"], 10)

    def test_retiring_every_version_leaves_nothing_to_build_on(self):
        for recid in (10, 11):
            self.store.retire_version(recid, "gone")
        self.assertIsNone(self.store.latest_version(self.paper["id"]),
                          "with no live version the deposit has to be a new record")

    def test_history_counts_what_exists(self):
        self.assertEqual(self.store.history(self.paper["id"])["version_count"], 2)
        self.store.retire_version(11, "gone")
        self.assertEqual(self.store.history(self.paper["id"])["version_count"], 1)

    def test_retiring_twice_keeps_the_first_reason(self):
        first = self.store.retire_version(11, "record deleted on Zenodo")
        again = self.store.retire_version(11, "something else")
        self.assertEqual(first["retired_at"], again["retired_at"])
        self.assertEqual(again["retired_reason"], "record deleted on Zenodo")

    def test_what_the_paper_said_is_stored_with_its_version(self):
        # It was not: record_version's column list grew and its values did not, so
        # every mail since the move had no Authors line and no abstract from the store.
        row = self.store.db.execute(
            "SELECT authors, abstract, abstract_lines, abstract_truncated"
            " FROM versions WHERE recid = 11").fetchone()
        self.assertEqual(row["authors"], '["Author One"]')
        self.assertEqual(row["abstract"], "An excerpt")
        self.assertEqual(row["abstract_lines"], 12)
        self.assertEqual(row["abstract_truncated"], 1)

    def test_the_version_number_ignores_retired_versions(self):
        # The mail said "version 7 of this record" while the history said 4: three of
        # the seven had been deleted, and a reader cannot reconcile that with Zenodo.
        self.assertEqual(self.store.version_number(
            self.store.latest_version(self.paper["id"])["id"]), 2)
        self.store.retire_version(10, "gone")
        self.assertEqual(self.store.version_number(
            self.store.latest_version(self.paper["id"])["id"]), 1)

    def test_retiring_an_unknown_recid_is_an_error(self):
        with self.assertRaises(KeyError):
            self.store.retire_version(999, "gone")


if __name__ == "__main__":
    unittest.main()
