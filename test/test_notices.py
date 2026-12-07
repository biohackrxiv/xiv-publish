"""What the two notices say.

Run with the tool's own interpreter:

    . ~/.local/share/preview/profile/etc/profile
    python3 -m unittest discover -s test -v
"""
import unittest

from xiv_publish import notices


def review(**overrides):
    base = {
        "token": "abc123",
        "doi": "10.5281/zenodo.2",
        "concept_doi": "10.5281/zenodo.1",
        "title": "A paper",
        "authors": ["Author One", "Author Two", "Author Three",
                    "Author Four", "Author Five", "Author Six"],
        "repository": "https://github.com/example/paper",
        "submitted_url": "https://github.com/example/paper",
        "git_url": "https://github.com/example/paper",
        "record": "https://zenodo.org/records/2",
        "pdf_sha256": "deadbeef",
        "submitted_at": "2026-11-24T10:00:00+00:00",
        "version_number": 1,
        "version_count": 1,
        "first_submitted_at": "2026-11-24T10:00:00+00:00",
        "previous_doi": None,
        "abstract": "The first line of the abstract.\nThe second line.",
        "abstract_lines": 12,
        "abstract_truncated": True,
        "deposit_action": "create",
        "status": "pending",
    }
    base.update(overrides)
    return base


class AuthorsTest(unittest.TestCase):
    def test_first_three_and_last_two(self):
        self.assertEqual(
            "Author One, Author Two, Author Three, … , Author Five, Author Six",
            notices.authors_line(review()["authors"]),
        )

    def test_five_or_fewer_are_listed_in_full(self):
        # An ellipsis here would invent an omission that is not there.
        self.assertEqual("A, B, C, D, E", notices.authors_line(list("ABCDE")))

    def test_no_authors_is_not_a_dangling_label(self):
        self.assertEqual("", notices.authors_line([]))


class SubmissionStatusTest(unittest.TestCase):
    def test_first_submission_is_not_a_resubmission(self):
        resubmission, line = notices.subtitle(review())
        self.assertFalse(resubmission)
        self.assertIsNone(line)

    def test_a_second_version_is_a_resubmission_with_its_number(self):
        resubmission, line = notices.subtitle(
            review(version_number=4, version_count=4, previous_doi="10.5281/zenodo.9")
        )
        self.assertTrue(resubmission)
        self.assertIn("version 4", line)
        self.assertIn("previous version 10.5281/zenodo.9", line)

    def test_an_unchanged_pdf_is_still_a_resubmission(self):
        resubmission, line = notices.subtitle(
            review(version_number=2, deposit_action="unchanged")
        )
        self.assertTrue(resubmission)
        self.assertIn("unchanged PDF", line)
        self.assertIn("already deposited as version 2", line)


class ReviewRequestTest(unittest.TestCase):
    def test_subject_says_resubmission_when_the_store_knows_the_paper(self):
        subject, _, _ = notices.review_request(review(version_number=2, version_count=2),
                                               "http://bosa:9292")
        self.assertIn("Resubmission for review", subject)

        subject, _, _ = notices.review_request(review(), "http://bosa:9292")
        self.assertIn("Review requested", subject)

    def test_the_board_gets_a_one_click_spam_link(self):
        _, body, _ = notices.review_request(review(), "http://bosa:9292")
        self.assertIn("spam", body.lower())
        self.assertIn("http://bosa:9292/editor/abc123/spam", body,
                      "one click, no token in a query string, no confirmation")

    def test_the_editor_link_is_built_from_the_token_and_the_doi(self):
        _, body, url = notices.review_request(review(), "http://bosa:9292")
        self.assertEqual("http://bosa:9292/editor/abc123/10.5281/zenodo.2", url)
        self.assertIn(url, body, "the link the board is to use must be in the message")

    def test_a_trailing_slash_on_the_base_url_does_not_double(self):
        _, _, url = notices.review_request(review(), "http://bosa:9292/")
        self.assertEqual("http://bosa:9292/editor/abc123/10.5281/zenodo.2", url)

    def test_the_abstract_closes_the_message(self):
        _, body, _ = notices.review_request(review(), "http://bosa:9292")
        tail = body.rstrip()
        self.assertTrue(tail.endswith("BioHackrXiv preview service"), tail[-80:])
        self.assertIn("Abstract (opening of the paper)", body)
        self.assertIn("[excerpt ends here; the abstract is 12 lines", body)
        # The abstract must be the last block of content, after the link.
        self.assertLess(body.index("The editorial board decides here"),
                        body.index("Abstract (opening of the paper)"))


class SubmitterTest(unittest.TestCase):
    """The board needs to know who submitted, and for which meeting."""

    def test_the_request_names_the_submitter_and_the_meeting(self):
        _, body, _ = notices.review_request(
            review(submitter_email="someone@example.org", meeting="BH26JP",
                   meeting_title="DBCLS BioHackathon, Matsuyama, Japan, 2026",
                   meeting_year=2026),
            "http://bosa:9292")
        self.assertIn("Submitter:", body)
        self.assertIn("someone@example.org", body)
        self.assertIn("Meeting:", body)
        self.assertIn("DBCLS BioHackathon, Matsuyama, Japan, 2026", body)
        self.assertNotIn("BH26JP", body,
                         "the mail says the meeting, not the key the index uses")

    def test_a_meeting_without_a_title_falls_back_to_its_tag(self):
        _, body, _ = notices.review_request(review(meeting="XX99"), "http://bosa:9292")
        self.assertIn("XX99", body)

    def test_a_request_without_them_says_nothing_rather_than_a_blank_line(self):
        _, body, _ = notices.review_request(review(), "http://bosa:9292")
        self.assertNotIn("Submitter:", body)
        self.assertNotIn("Meeting:", body)

    def test_authors_without_an_orcid_are_named_for_the_reviewer(self):
        _, body, _ = notices.review_request(
            review(authors=["Mungall, Chris", "Nobody Atall"],
                   authors_without_orcid=["Nobody Atall"]), "http://bosa:9292")
        self.assertIn("No ORCID:", body)
        self.assertIn("Nobody Atall", body)

    def test_a_complete_author_list_says_nothing(self):
        _, body, _ = notices.review_request(review(authors_without_orcid=[]),
                                            "http://bosa:9292")
        self.assertNotIn("No ORCID:", body)

    def test_an_unknown_meeting_is_spelled_out_rather_than_looking_like_a_tag(self):
        _, body, _ = notices.review_request(review(meeting="unknown"), "http://bosa:9292")
        self.assertIn("unknown (not in the list of BioHackathons)", body)

    def test_the_receipt_is_plain_and_names_the_record(self):
        subject, body, to = notices.submission_received(
            review(submitter_email="someone@example.org", meeting="BH26JP",
                   meeting_title="DBCLS BioHackathon, Matsuyama, Japan, 2026",
                   meeting_year=2026))
        self.assertIn("Submission received", subject)
        self.assertEqual(to, "someone@example.org")
        self.assertIn("is in review", body)
        self.assertIn("not approved for", body)
        self.assertIn("biohackathons are closed without a reply", body)
        self.assertIn("closed without a reply. Nothing else is needed from you now:",
                      body.replace("\n", " "), "the sentence must follow its own full stop")
        self.assertIn("10.5281/zenodo.2", body)
        self.assertIn("DBCLS BioHackathon", body)
        self.assertNotIn("Accept", body, "a receipt does not ask the submitter to decide")


class SubmitterDecisionTest(unittest.TestCase):
    """The board and the submitter get the same verdict in their own words."""

    def test_the_submitter_is_told_what_it_means_for_their_paper(self):
        subject, body = notices.decision_to_submitter(
            review(status="rejected"), comment="Out of scope.")
        self.assertIn("Your submission was rejected", subject)
        self.assertIn("is rejected", body)
        self.assertIn("Out of scope.", body)
        self.assertIn("submit a new version", body)

    def test_an_acceptance_says_so_plainly(self):
        subject, body = notices.decision_to_submitter(review(status="accepted"))
        self.assertIn("accepted", subject)
        self.assertIn("list of accepted publications", body)

    def test_the_submitter_is_not_given_the_board_tools(self):
        _, body = notices.decision_to_submitter(review(status="accepted"),
                                                comment="fine",
                                                base_url="http://bosa:9292")
        self.assertNotIn("/editor/", body, "the editor link is the board's")
        self.assertNotIn("ledgerEvent", body, "the JSON-LD record is the board's")


class DecisionTest(unittest.TestCase):
    def test_subject_names_the_verdict_and_the_doi(self):
        subject, _ = notices.decision(review(status="accepted"), comment="fine",
                                      base_url="http://bosa:9292")
        self.assertTrue(subject.startswith("[BioHackrXiv] ACCEPTED: A paper"))
        self.assertIn("10.5281/zenodo.2", subject)

        subject, _ = notices.decision(review(status="rejected"), comment="no",
                                      base_url="http://bosa:9292")
        self.assertIn("REJECTED", subject)

    def test_comment_is_verbatim_including_its_lines(self):
        _, body = notices.decision(
            review(status="accepted"),
            comment="First line.\n\nSecond paragraph.",
            base_url="http://bosa:9292",
        )
        self.assertIn("First line.", body)
        self.assertIn("Second paragraph.", body)

    def test_the_ledger_record_travels_with_the_decision(self):
        record = {"@id": "https://doi.org/10.5281/zenodo.2", "identifier": "10.5281/zenodo.2",
                  "event": "accepted", "title": "A paper"}
        ledger = {"path": "/ledger/papers/10.5281_zenodo.2.json", "committed": True,
                  "commit": "abc1234", "record": record}
        _, body = notices.decision(review(status="accepted"), comment="fine",
                                   base_url="", ledger=ledger)
        self.assertIn("Ledger record", body)
        self.assertIn("/ledger/papers/10.5281_zenodo.2.json", body)
        self.assertIn("Commit: abc1234", body)
        self.assertIn('"identifier": "10.5281/zenodo.2"', body)

    def test_a_push_that_failed_is_said_so(self):
        # The failure that started this: the commit existed, the push was refused, and the
        # mail read like a success -- so the record was a claim nobody could go and find.
        record = {"@id": "https://doi.org/10.5281/zenodo.2", "identifier": "10.5281/zenodo.2"}
        ledger = {"path": "/ledger/papers/x.json", "committed": True, "commit": "abc1234",
                  "pushed": False, "record": record,
                  "git_output": "push failed: could not read Username for github.com"}
        _, body = notices.decision(review(status="accepted"), comment="fine",
                                   base_url="", ledger=ledger)
        self.assertIn("NOT in the public repository", body)
        self.assertIn("could not read Username", body)

    def test_no_cry_of_wolf_when_no_push_was_asked_for(self):
        # A deployment with LEDGER_PUSH unset never pushes; saying "NOT pushed" on every
        # decision there would train the board to ignore the line that matters.
        ledger = {"path": "/ledger/papers/x.json", "committed": True, "commit": "abc1234",
                  "pushed": None, "record": {"@id": "https://doi.org/10.5281/zenodo.2"}}
        _, body = notices.decision(review(status="accepted"), comment=None, base_url="",
                                   ledger=ledger)
        self.assertNotIn("NOT in the public repository", body)

    def test_a_ledger_that_could_not_be_written_is_said_so(self):
        _, body = notices.decision(review(status="accepted"), comment=None, base_url="",
                                   ledger={"error": "git push failed"})
        self.assertIn("NOT written: git push failed", body)

    def test_a_rejection_carries_no_ledger_section(self):
        _, body = notices.decision(review(status="rejected"), comment="no", base_url="")
        self.assertNotIn("Ledger record", body)

    def test_no_comment_is_said_rather_than_left_blank(self):
        _, body = notices.decision(review(status="rejected"), comment=None, base_url="")
        self.assertIn("(none)", body)


if __name__ == "__main__":
    unittest.main()


class CertificationTest(unittest.TestCase):
    """Confirming that a submitter's address reaches a person.

    Parallel to the submission: nothing waits for it, it is asked once per *address* rather
    than once per paper, and the board hears about a first confirmation only.
    """

    def test_the_receipt_asks_only_when_there_is_a_link_to_give(self):
        review = {"title": "A paper", "doi": "10.5281/zenodo.2",
                  "record": "https://zenodo.org/records/2",
                  "submitter_email": "you@example.org",
                  "submitted_at": "2026-12-07T06:00:00Z"}
        _, with_link, _ = notices.submission_received(
            review, "https://preview.example.org",
            certify_url="https://preview.example.org/certify/TOKEN")
        self.assertIn("/certify/TOKEN", with_link)
        self.assertIn("only while this", with_link.replace("\n", " "))
        _, without, _ = notices.submission_received(review, "https://preview.example.org")
        self.assertNotIn("confirm it", without)

    def test_the_request_mail_says_whether_the_address_is_confirmed(self):
        review = {"title": "A paper", "doi": "10.5281/zenodo.2", "token": "t",
                  "submitter_email": "you@example.org", "submitted_at": "2026-12-07T06:00:00Z"}
        _, claimed, _ = notices.review_request(review, "", address_certified=False)
        self.assertIn("claimed only", claimed)
        _, confirmed, _ = notices.review_request(review, "", address_certified=True)
        self.assertIn("confirmed by its owner", confirmed)


class ReviewerNameTest(unittest.TestCase):
    """A decision is somebody's.  The board's copy says whose; the submitter's does not."""

    REVIEW = {"title": "A paper", "doi": "10.5281/zenodo.2", "token": "t",
              "submitter_email": "you@example.org", "status": "accepted",
              "record": "https://zenodo.org/records/2", "pdf_sha256": "a" * 64,
              "submitted_at": "2026-12-07T06:00:00Z"}

    def test_the_board_is_told_who_decided(self):
        _, body = notices.decision(self.REVIEW, comment="fine", base_url="",
                                   reviewer="Pjotr Prins")
        self.assertIn("Decided by:", body)
        self.assertIn("Pjotr Prins", body)

    def test_the_submitter_is_not(self):
        _, body = notices.decision_to_submitter(self.REVIEW, comment="fine", base_url="")
        self.assertNotIn("Pjotr Prins", body)
        self.assertNotIn("Decided by", body)

    def test_a_decision_without_a_name_says_nothing_rather_than_nothing_at_all(self):
        _, body = notices.decision(self.REVIEW, comment="fine", base_url="", reviewer=None)
        self.assertNotIn("Decided by:", body)
        self.assertIn("Decision:", body)
