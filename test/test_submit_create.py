"""The first submission of a paper: the path no test had ever walked.

Everything here is stubbed at the two boundaries that leave the process -- the Zenodo
client and the renderer -- so the *order* can be asserted without depositing anything:
the concept DOI cannot be printed on a PDF before the draft that reserves it exists, and
the paper must be filed before the version that belongs to it.

The one thing this cannot prove is that Zenodo accepts the calls; it proves we make the
right ones, in the right order, with the right arguments.
"""
import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from xiv_publish import __main__ as cli
from xiv_publish.store import Store

PAPER = """---
title: 'A paper nobody has deposited before'
date: 28 November 2026
authors:
  - name: Ada Lovelace
    affiliation: 1
  - name: Alan Turing
    affiliation: 1
affiliations:
  - name: Somewhere
    index: 1
git_url: https://github.com/example/first-paper
---

# Abstract

First time: no record, no concept DOI, no history.
"""


class FakeZenodo:
    """Records what it was asked, so the order and the arguments can be checked."""

    def __init__(self):
        self.calls = []

    def create_deposition(self, metadata, *, prereserve_doi=True):
        self.calls.append(("create_deposition", metadata))
        return {"id": 100, "conceptrecid": 99, "links": {"bucket": "bucket-url"}}

    def new_version(self, deposition_id):
        raise AssertionError("a first submission must not open a version draft")

    def clear_draft_files(self, deposition_id):
        self.calls.append(("clear_draft_files", deposition_id))

    def upload_files(self, deposition_id, files):
        self.calls.append(("upload_files", deposition_id, [(str(p), name) for p, name in files]))

    def publish_deposition(self, deposition_id):
        self.calls.append(("publish_deposition", deposition_id))
        return {"id": 100, "conceptrecid": 99, "doi": "10.5281/zenodo.100",
                "links": {"html": "https://zenodo.org/records/100"}}


class FirstSubmissionTest(unittest.TestCase):
    def setUp(self):
        self.workdir = tempfile.mkdtemp()
        self.paper_dir = Path(self.workdir) / "paper"
        self.paper_dir.mkdir()
        (self.paper_dir / "paper.md").write_text(PAPER)
        self.store_path = os.path.join(self.workdir, "submissions.sqlite")
        self.fake = FakeZenodo()
        self.rendered = []

        # The renderer writes a file and says which DOI it printed.
        def render(paper, doi, gen_pdf):
            path = Path(tempfile.mkdtemp()) / "paper.pdf"
            path.write_bytes(b"%PDF-1.7 rendered with " + doi.encode())
            self.rendered.append(doi)
            return path

        self._real_client, self._real_render = cli._client, cli._render_with_doi
        cli._client = lambda args: self.fake
        cli._render_with_doi = render

    def tearDown(self):
        cli._client, cli._render_with_doi = self._real_client, self._real_render

    def run_submit(self):
        args = argparse.Namespace(
            paper_dir=str(self.paper_dir), pdf=None, name="paper.pdf", no_source=True,
            repo_url="https://github.com/example/first-paper", source=None,
            store=self.store_path, sandbox=False, json=True, dry_run=False,
            gen_pdf="gen-pdf", render=True,
        )
        return json.loads(self._captured(lambda: cli.cmd_submit(args)))

    @staticmethod
    def _captured(fn):
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = fn()
        assert code == 0, f"cmd_submit returned {code}"
        return buffer.getvalue()

    def test_a_first_submission_creates_a_record_and_files_two_rows(self):
        result = self.run_submit()
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["record"], "https://zenodo.org/records/100")
        self.assertEqual(result["concept_doi"], "10.5281/zenodo.99")
        self.assertEqual(result["doi"], "10.5281/zenodo.100")

        store = Store(self.store_path)
        paper = store.db.execute("SELECT * FROM papers").fetchone()
        self.assertIsNotNone(paper, "the paper must be filed before its version")
        self.assertEqual(paper["concept_doi"], "10.5281/zenodo.99")
        version = store.latest_version(paper["id"], live_only=False)
        self.assertEqual(version["recid"], 100)
        self.assertEqual([a["name"] for a in json.loads(version["authors"])],
                         ["Lovelace, Ada", "Turing, Alan"],
                         "the review mail names the authors, so they are stored with the version")
        self.assertEqual([a["orcid"] for a in json.loads(version["authors"])], [None, None],
                         "and their ORCIDs, so a reviewer can see which are missing")
        self.assertIn("First time", version["abstract"])

    def test_the_concept_doi_is_printed_only_after_the_draft_reserved_it(self):
        self.run_submit()
        kinds = [call[0] for call in self.fake.calls]
        self.assertEqual(kinds[0], "create_deposition", kinds)
        self.assertNotIn("clear_draft_files", kinds,
                         "there are no inherited files in a new draft")
        self.assertEqual(self.rendered, ["10.5281/zenodo.99"],
                         "the PDF carries the concept DOI, and only after it exists")
        # the metadata sent to Zenodo cannot name the DOI: it did not exist yet
        self.assertNotIn("doi", self.fake.calls[0][1])

    def test_the_record_gets_the_pdf_and_publishing_happens_last(self):
        self.run_submit()
        kinds = [call[0] for call in self.fake.calls]
        self.assertEqual(kinds, ["create_deposition", "upload_files", "publish_deposition"])
        uploaded = self.fake.calls[1][2]
        self.assertEqual([name for _, name in uploaded], ["paper.pdf"])

    def test_the_paper_is_recognised_after_the_first_submission(self):
        self.run_submit()
        store = Store(self.store_path)
        from xiv_publish.paper import read_paper
        from xiv_publish.store import candidate_keys
        keys = candidate_keys(read_paper(str(self.paper_dir)),
                              "https://github.com/example/first-paper")
        self.assertIsNotNone(store.find(keys), "the same paper must be found again")


if __name__ == "__main__":
    unittest.main()
