"""The ledger of accepted papers: what a record says, and what it refuses to say.

Run with the tool's own interpreter:

    . ~/.local/share/preview/profile/etc/profile
    python3 -m unittest discover -s test -v
"""
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from xiv_publish import ledger


def review(**overrides):
    base = {
        "doi": "10.5281/zenodo.24497647",
        "concept_doi": "10.5281/zenodo.24466632",
        "title": "A paper",
        "status": "accepted",
        "decided_at": "2026-11-28T09:00:24+00:00",
        "pdf_sha256": "c9169ada1a5e53aeb839dda6907977269b35442a2b1500c4c9f205dcc635106c",
    }
    base.update(overrides)
    return base


class RecordTest(unittest.TestCase):
    def test_record_says_the_acceptance_and_points_at_zenodo(self):
        record = ledger.record_for(review())
        self.assertEqual(record["identifier"], "10.5281/zenodo.24497647")
        self.assertEqual(record["@id"], "https://doi.org/10.5281/zenodo.24497647")
        self.assertEqual(record["isVersionOf"], "https://doi.org/10.5281/zenodo.24466632")
        self.assertEqual(record["ledgerEvent"], "accepted")
        self.assertEqual(record["publisher"], "BioHackrXiv")
        self.assertEqual(record["dateAccepted"], "2026-11-28T09:00:24+00:00")

    def test_the_record_names_the_repository_it_was_built_from(self):
        # The only piece of the store's paper identity that would otherwise be lost
        # with the database: the URL the submission named.
        record = ledger.record_for(review(submitted_url="https://github.com/x/y"))
        self.assertEqual(record["source"], "https://github.com/x/y")
        self.assertEqual(ledger.lint(record), [])

    def test_the_header_url_is_used_when_no_url_was_submitted(self):
        record = ledger.record_for(review(git_url="https://github.com/x/from-header"))
        self.assertEqual(record["source"], "https://github.com/x/from-header")

    def test_descriptive_metadata_is_not_copied(self):
        # Zenodo is the source of truth for these; a copy here would go stale.
        record = ledger.record_for(review())
        for absent in ("authors", "abstract", "license", "files", "publication_date"):
            self.assertNotIn(absent, record)

    def test_the_meeting_is_carried_when_it_is_known(self):
        # event is the BioHackathon, ledgerEvent is the state: two different things.
        record = ledger.record_for(review(event="Fukuoka2019"))
        self.assertEqual(record["event"], "Fukuoka2019")
        self.assertEqual(record["ledgerEvent"], "accepted")
        self.assertEqual(ledger.lint(record), [])

    def test_a_rejected_review_is_not_accepted_into_the_ledger(self):
        with self.assertRaises(ledger.LedgerError):
            ledger.record_for(review(status="rejected"))

    def test_withdrawal_keeps_the_acceptance_and_adds_the_date(self):
        record = ledger.record_for(review(), event="withdrawn",
                                   note="Accepted in error.", accepted_at="2026-11-20T10:00:00+00:00")
        self.assertEqual(record["ledgerEvent"], "withdrawn")
        self.assertEqual(record["dateAccepted"], "2026-11-20T10:00:00+00:00")
        self.assertTrue(record["dateWithdrawn"].startswith("20"))
        self.assertEqual(record["description"], "Accepted in error.")


class PathTest(unittest.TestCase):
    def test_the_name_leads_with_the_acceptance_date(self):
        path = ledger.path_for("10.5281/zenodo.24629504",
                               "2026-11-29T15:02:15+00:00", "/ledger")
        self.assertEqual(
            path,
            Path("/ledger/papers/bhxiv-20261129-doi_10.5281_zenodo.24629504.jsonld"))

    def test_the_name_is_a_function_of_the_record_and_reads_back(self):
        # verify derives the DOI and the date from the name; if the name were not a
        # function of the record there would be nothing to check.
        doi, accepted = "10.5281/zenodo.24629504", "2026-11-29T15:02:15+00:00"
        name = ledger.record_filename(doi, accepted)
        self.assertEqual(ledger.doi_and_date_from_filename(name), (doi, "20261129"))

    def test_two_versions_of_one_paper_are_two_files(self):
        first = ledger.path_for("10.5281/zenodo.1", "2026-11-29T00:00:00+00:00", "/l")
        second = ledger.path_for("10.5281/zenodo.2", "2026-11-29T00:00:00+00:00", "/l")
        self.assertNotEqual(first, second, "a new version needs its own acceptance")

    def test_a_record_without_a_date_cannot_be_named(self):
        with self.assertRaises(ledger.LedgerError):
            ledger.record_filename("10.5281/zenodo.1", None)

    def test_something_that_is_not_a_doi_is_refused(self):
        with self.assertRaises(ledger.LedgerError):
            ledger.path_for("not-a-doi", "2026-11-29T00:00:00+00:00", "/ledger")


class LintTest(unittest.TestCase):
    """JSON-LD fails quietly, which is why these checks exist at all."""

    def test_a_good_record_passes(self):
        self.assertEqual(ledger.lint(ledger.record_for(review())), [])

    def test_a_misspelled_key_is_caught(self):
        record = ledger.record_for(review())
        record["pdf_sha_256"] = record.pop("pdfSha256")
        problems = ledger.lint(record)
        self.assertTrue(any("not defined in the ledger context" in p for p in problems), problems)
        self.assertTrue(any("pdfSha256" in p for p in problems), problems)

    def test_dates_must_be_iso_with_a_timezone(self):
        record = ledger.record_for(review())
        record["dateAccepted"] = "28 November 2026"
        self.assertTrue(any("ISO 8601" in p for p in ledger.lint(record)))

        record["dateAccepted"] = "2026-11-28T09:00:24"
        self.assertTrue(any("no timezone" in p for p in ledger.lint(record)))

    def test_a_placeholder_hash_is_not_a_digest(self):
        # The JSON index this replaced carried "unknown:<recid>" for unhashed files.
        record = ledger.record_for(review(pdf_sha256="unknown:24497647"))
        self.assertTrue(any("sha256" in p for p in ledger.lint(record)))

    def test_the_file_name_and_the_identifier_have_to_agree(self):
        record = ledger.record_for(review())
        problems = ledger.lint(record, expect_doi="10.5281/zenodo.999")
        self.assertTrue(any("does not match the file name" in p for p in problems), problems)

    def test_an_unknown_event_is_refused(self):
        record = ledger.record_for(review())
        record["ledgerEvent"] = "maybe"
        self.assertTrue(any("ledgerEvent" in p for p in ledger.lint(record)))


class WriteAndVerifyTest(unittest.TestCase):
    def test_write_also_installs_the_context(self):
        # A record points at a URL; without a copy in the repo the ledger would be
        # unreadable the day that URL changed.
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            context = json.loads((Path(root) / "ledger-context.jsonld").read_text())
            self.assertIn("title", context["@context"])
            self.assertEqual(context["@context"]["title"], "dcterms:title")

    def test_write_refreshes_a_context_that_has_fallen_behind(self):
        # A term added to the tool and not to the repository's copy makes the record
        # fail its own check against that copy -- which is what happened when source
        # was added.
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            stale = Path(root) / "ledger-context.jsonld"
            stale.write_text(json.dumps({"@context": {"title": "dcterms:title"}}))
            self.assertTrue(ledger.verify(root), "the stale copy should fail the check")
            ledger.write(root, ledger.record_for(review()))
            self.assertEqual(ledger.verify(root), [], "writing refreshes it")

    def test_write_refuses_an_invalid_record_and_writes_nothing(self):
        record = ledger.record_for(review())
        record["title"] = ""
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ledger.LedgerError):
                ledger.write(root, record)
            self.assertEqual(list((Path(root) / "papers").glob("*.json")), [],
                             "a rejected record must leave no file behind")

    def test_verify_reads_every_record_back(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            ledger.write(root, ledger.record_for(
                review(doi="10.5281/zenodo.24492518", pdf_sha256="3fe31cb00664a6ae7c24ed7f" + "0" * 40)
            ))
            self.assertEqual(ledger.verify(root), [])

            # A file whose name and identifier disagree is what a hand-edited ledger
            # looks like.
            # a different DOI, so this tests the name rule rather than the duplicate one
            bad = Path(root) / "papers" / "bhxiv-20261129-doi_10.5281_zenodo.111.jsonld"
            bad.write_text(json.dumps(ledger.record_for(
                review(doi="10.5281/zenodo.111"))))
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("should be called", " ".join(failures[0][1]))

    def test_a_withdrawal_rewrites_the_one_file_for_that_paper(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            result = ledger.write(root, ledger.record_for(review(), event="withdrawn", note="mistake"))
            files = list((Path(root) / "papers").glob("*.jsonld"))
            self.assertEqual(len(files), 1, "a withdrawal is a new state, not a second file")
            record = json.loads(Path(result["path"]).read_text())
            self.assertEqual(record["ledgerEvent"], "withdrawn")


class DuplicateDoiTest(unittest.TestCase):
    def test_two_records_for_one_doi_are_a_failure(self):
        # This happened: a decision was reversed and the withdrawal was dated with the
        # new decision, so it landed in a second file and the old one still said
        # "accepted" -- and the index believed the old one.
        with tempfile.TemporaryDirectory() as root:
            accepted = ledger.record_for(review(), accepted_at="2026-11-28T15:02:15+00:00")
            ledger.write(root, accepted)
            withdrawn = ledger.record_for(review(), event="withdrawn", note="reversed",
                                          accepted_at="2026-11-30T12:40:27+00:00")
            ledger.write(root, withdrawn)
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("has 2 records", " ".join(failures[0][1]))

    def test_the_first_acceptance_is_what_dates_the_record(self):
        # record_for prefers first_accepted_at, so a reversal rewrites the same file.
        first = ledger.record_for(review(first_accepted_at="2026-11-28T15:02:15+00:00",
                                         decided_at="2026-11-30T12:40:27+00:00"),
                                  event="withdrawn", note="reversed")
        self.assertEqual(first["dateAccepted"], "2026-11-28T15:02:15+00:00")
        self.assertEqual(
            ledger.record_filename(first["identifier"], first["dateAccepted"]),
            "bhxiv-20261128-doi_10.5281_zenodo.24497647.jsonld")


class IndexLintTest(unittest.TestCase):
    """The index is JSON-LD too, and it had the quiet failure mode for real: it
    declared the ledger context and then used schema.org keys that context does not
    define, so a processor dropped every one of them."""

    def test_every_key_the_index_uses_is_defined_in_its_own_context(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            index = ledger.index_document(root)
        self.assertEqual(ledger.lint_index(index), [])

    def test_a_term_the_context_does_not_define_is_caught(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            index = ledger.index_document(root)
        index["publicationCount"] = len(index["hasPart"])
        problems = ledger.lint_index(index)
        self.assertTrue(any("not defined in the index context" in p for p in problems), problems)

    def test_an_entry_must_carry_what_the_context_promises(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            index = ledger.index_document(root)
        del index["hasPart"][0]["dateAccepted"]
        self.assertTrue(any("missing 'dateAccepted'" in p for p in ledger.lint_index(index)))

    def test_an_index_from_an_older_version_is_caught(self):
        # This is the real one, as it was first generated: it declared the ledger
        # context and used name/description/hasPart, none of which that context
        # defines.  A processor drops them; this test is why the code no longer
        # gets to bless it.
        stale = {
            "@context": "https://biohackrxiv.org/ns/ledger-context.jsonld",
            "@type": "schema:Dataset",
            "@id": "https://index.biohackrxiv.org/ledger.json",
            "name": "BioHackrXiv accepted preprints",
            "hasPart": [],
        }
        problems = ledger.lint_index(stale)
        self.assertTrue(any("inline" in p for p in problems), problems)

    def test_verify_checks_the_index_alongside_the_records(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            (Path(root) / "index.json").write_text(json.dumps(ledger.index_document(root)))
            self.assertEqual(ledger.verify(root), [])

            index = ledger.index_document(root)
            index["hasPart"][0]["@id"] = "https://doi.org/10.5281/zenodo.999"
            (Path(root) / "index.json").write_text(json.dumps(index))
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertTrue(failures[0][0].endswith("index.json"))


class FilenameAgreementTest(unittest.TestCase):
    def test_a_name_whose_date_disagrees_with_the_record_is_caught(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            (path,) = (Path(root) / "papers").glob("*.jsonld")
            path.rename(path.with_name(path.name.replace("2026", "2025")))
            problems = ledger.verify(root)
            self.assertEqual(len(problems), 1)
            self.assertIn("should be called", " ".join(problems[0][1]))

    def test_a_name_that_is_not_the_convention_is_caught(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            (path,) = (Path(root) / "papers").glob("*.jsonld")
            path.rename(path.with_name("10.5281_zenodo.24497647.jsonld"))
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("should be called", " ".join(failures[0][1]))

    def test_an_osf_doi_with_two_slashes_names_and_verifies(self):
        # 10.37044/osf.io/ghzcx flattens to 10.37044_osf.io_ghzcx, which no parsing can
        # turn back into a DOI; the name is derived from the record instead.
        osf = review(doi="10.37044/osf.io/ghzcx", concept_doi=None,
                     pdf_sha256="b" * 64)
        with tempfile.TemporaryDirectory() as root:
            result = ledger.write(root, ledger.record_for(osf))
            self.assertTrue(result["path"].endswith(
                "bhxiv-20261128-doi_10.37044_osf.io_ghzcx.jsonld"), result["path"])
            self.assertEqual(ledger.verify(root), [])


class ExtensionTest(unittest.TestCase):
    def test_a_record_with_the_wrong_extension_is_reported_not_skipped(self):
        # A silently ignored file is how a renamed extension becomes an empty index.
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            stray = Path(root) / "papers" / "10.5281_zenodo.2.yml"
            stray.write_text("nonsense: true\n")
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("not a record file", " ".join(failures[0][1]))

    def test_a_record_still_written_as_json_is_read_and_told_to_rename(self):
        # Reading both extensions keeps an old repository legible; the name check then
        # says the file should be .jsonld, which is a migration nudge rather than a
        # silent acceptance of two conventions in one directory.
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            new = next((Path(root) / "papers").glob("*.jsonld"))
            new.rename(new.with_suffix(".json"))
            failures = ledger.verify(root)
            self.assertEqual(len(failures), 1)
            self.assertIn("should be called", " ".join(failures[0][1]))


class PushTest(unittest.TestCase):
    """A record is written into a clone that CI has moved under.

    The branch moves on every acceptance, because the workflow regenerates index.json
    and commits it.  A clone that is even one commit behind would commit the record
    against a stale tree and be rejected on push, so the write path pulls first and
    then pushes a fast-forward.
    """

    def setUp(self):
        self.env = dict(os.environ,
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org")
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            self.env.pop(name, None)

    def git(self, *args, cwd=None):
        return subprocess.run(("git",) + args, cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True)

    def test_the_pull_happens_before_the_record_is_written(self):
        # The record is a modified tracked file the second time it is written, and
        # `git pull --rebase` refuses to run next to unstaged changes -- so a pull after
        # the write is a pull that never happens.
        with tempfile.TemporaryDirectory() as tmp:
            origin, clone, other = (Path(tmp) / "origin.git", Path(tmp) / "clone",
                                    Path(tmp) / "other")
            self.git("init", "--quiet", "--bare", "--initial-branch=main", str(origin))
            self.git("clone", "--quiet", str(origin), str(clone))
            self.git("-C", str(clone), "config", "branch.main.remote", "origin")
            self.git("-C", str(clone), "config", "branch.main.merge", "refs/heads/main")

            record = ledger.record_for(review())
            first = ledger.write(clone, record, push=True,
                                 commit_message=f"Accepted {record['identifier']}")
            self.assertTrue(first["pushed"], first.get("git_output"))

            # CI lands a commit; our clone is behind and the record file is now tracked,
            # so rewriting it makes the tree dirty.
            self.git("clone", "--quiet", str(origin), str(other))
            (other / "index.json").write_text("{}\n")
            self.git("-C", str(other), "add", "index.json")
            self.git("-C", str(other), "commit", "--quiet", "-m", "Regenerate index.json")
            self.git("-C", str(other), "push", "--quiet", "origin", "main")

            withdrawn = ledger.record_for(review(), event="withdrawn", note="test")
            again = ledger.write(clone, withdrawn, push=True,
                                 commit_message=f"Withdrew {record['identifier']}: test")
            self.assertTrue(again["pulled"], again.get("git_output"))
            self.assertTrue(again["pushed"], again.get("git_output"))

    def test_every_dash_c_carries_a_key_and_a_value(self):
        # git reads a bare `-c` as a config pair and dies with "key does not contain a
        # section", which is how the pull that should precede a push silently never ran.
        for token in (None, "a-token"):
            with mock.patch.dict(os.environ, {}, clear=False):
                for name in ("GH_TOKEN", "GITHUB_TOKEN"):
                    os.environ.pop(name, None)
                if token:
                    os.environ["GH_TOKEN"] = token
                for args in (ledger._push_arguments(), ledger._pull_arguments()):
                    for index, argument in enumerate(args):
                        if argument == "-c":
                            self.assertIn("=", args[index + 1], args)

    def test_the_clone_is_pulled_before_the_record_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            clone = Path(tmp) / "clone"
            other = Path(tmp) / "other"
            self.git("init", "--quiet", "--bare", "--initial-branch=main", str(origin))
            self.git("clone", "--quiet", str(origin), str(clone))
            self.git("-C", str(clone), "config", "branch.main.remote", "origin")
            self.git("-C", str(clone), "config", "branch.main.merge", "refs/heads/main")

            # CI lands a commit while our clone sits still.
            self.git("clone", "--quiet", str(origin), str(other))
            (other / "index.json").write_text("{}\n")
            self.git("-C", str(other), "add", "index.json")
            self.git("-C", str(other), "commit", "--quiet", "-m", "Regenerate index.json")
            self.git("-C", str(other), "push", "--quiet", "origin", "main")

            record = ledger.record_for(review())
            result = ledger.write(clone, record, push=True,
                                  commit_message=f"Accepted {record['identifier']}")

            self.assertTrue(result["pulled"], result.get("git_output"))
            self.assertTrue(result["committed"], result.get("git_output"))
            self.assertTrue(result["pushed"], result.get("git_output"))
            log = self.git("-C", str(origin), "log", "--oneline", "main").stdout
            self.assertIn("Regenerate index.json", log)
            self.assertIn("Accepted", log)


class IndexTest(unittest.TestCase):
    def test_the_index_lists_accepted_papers_and_skips_withdrawn_ones(self):
        with tempfile.TemporaryDirectory() as root:
            ledger.write(root, ledger.record_for(review()))
            ledger.write(root, ledger.record_for(review(doi="10.5281/zenodo.2"), event="withdrawn"))
            index = ledger.index_document(root)
            self.assertEqual(len(index["hasPart"]), 1)
            entry = index["hasPart"][0]
            self.assertEqual(entry["identifier"], "10.5281/zenodo.24497647")
            self.assertEqual(entry["isVersionOf"], "https://doi.org/10.5281/zenodo.24466632")
            # The aggregate is for harvesters: it must not carry the whole record.
            self.assertNotIn("pdfSha256", entry)


if __name__ == "__main__":
    unittest.main()
