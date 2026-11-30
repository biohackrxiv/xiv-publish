"""The two mails the review workflow sends, composed from the store.

Wording lives here rather than in the service because everything the wording needs
-- title, authors, the excerpt of the abstract, how many versions came before this
one -- is already here, derived by the same code that deposits the paper.  Keeping
the text next to the data is what stops them drifting apart.

Three things are said deliberately:

  * the authors are the first three and the last two, because a twenty-author paper
    should not push the record off the first screen of a mail message, and an
    ellipsis is honest where a full list is not needed;
  * the abstract is the first ten *wrapped* lines, at the bottom, and it says when
    it stops short, so nobody mistakes an excerpt for the whole thing;
  * a resubmission says so in the subject as well as the body: a reviewer watching
    a mailbox decides from the subject line whether this is news.
"""
from __future__ import annotations

import datetime
import json
import textwrap

SIGNATURE = "BioHackrXiv preview service"


def authors_line(names):
    """First three and last two; five or fewer in full."""
    cleaned = [str(name).strip() for name in (names or []) if str(name).strip()]
    if not cleaned:
        return ""
    if len(cleaned) <= 5:
        return ", ".join(cleaned)
    return f"{', '.join(cleaned[:3])}, … , {', '.join(cleaned[-2:])}"


def subtitle(review):
    """How this deposit is described in a subject line and a Status line."""
    number = review.get("version_number") or 1
    count = review.get("version_count") or 0
    bump = review.get("deposit_action")
    if bump == "unchanged":
        detail = [f"RESUBMISSION — unchanged PDF, already deposited as version {number}"]
        if review.get("submitted_at"):
            detail.append(f"on {review['submitted_at']}")
        if review.get("doi"):
            detail.append(f"as {review['doi']}")
        return True, " ".join(detail)
    if number > 1 or bump == "version":
        detail = [f"RESUBMISSION — version {number} of this record"]
        if review.get("first_submitted_at"):
            detail.append(f"first deposited {review['first_submitted_at']}")
        if review.get("previous_doi"):
            detail.append(f"previous version {review['previous_doi']}")
        return True, "; ".join(detail)
    return False, None


def abstract_section(review):
    excerpt = (review.get("abstract") or "").strip()
    if not excerpt:
        return ""
    lines = ["", "Abstract (opening of the paper)", "-" * 60, excerpt]
    total = review.get("abstract_lines") or 0
    if review.get("abstract_truncated") and total:
        lines.append(f"[excerpt ends here; the abstract is {total} lines, see the record]")
    return "\n".join(lines)


def meeting_line(review):
    """The BioHackathon, as the tag and title a submitter chose."""
    tag = review.get("meeting")
    if not tag:
        return None
    return f"{tag}"


def identifiers(review):
    # Rows imported from the JSON index that predates the store carry a placeholder
    # in pdf_sha256 ("unknown:<recid>") because the file was never hashed then.
    # A reviewer should not be shown a placeholder as if it were a digest.
    sha = review.get("pdf_sha256") or ""
    if sha.startswith("unknown"):
        sha = None
    rows = [
        ("Title", review.get("title")),
        ("Authors", authors_line(review.get("authors"))),
        ("Repository", review.get("submitted_url") or review.get("git_url")),
        ("PDF sha256", sha),
        ("Zenodo", review.get("record")),
        ("Concept DOI", review.get("concept_doi")),
        ("This PDF", review.get("doi")),
        ("Submitted", review.get("submitted_at")),
    ]
    return [f"  {name + ':':<12} {value}" for name, value in rows if value]


def review_request(review, base_url):
    """The message that asks the editorial board to look at a deposited paper."""
    resubmission, status = subtitle(review)
    editor_url = base_url.rstrip("/") + f"/editor/{review['token']}/{review['doi']}"
    kind = "Resubmission for review" if resubmission else "Review requested"
    subject = f"[BioHackrXiv] {kind}: {review.get('title') or review.get('doi')}"

    rows = identifiers(review)
    if status:
        insert_at = 2 if len(rows) > 2 else len(rows)
        rows.insert(insert_at, f"  {'Status:':<12} {status}")
    # Who submitted it, and for which meeting: the board needs both to act, and neither
    # is on Zenodo.
    if review.get("submitter_email"):
        rows.append(f"  {'Submitter:':<12} {review['submitter_email']}")
    if meeting_line(review):
        rows.append(f"  {'Meeting:':<12} {meeting_line(review)}")

    body = "\n".join(
        [
            "A paper has been deposited and asks the editorial board for review.",
            "",
            *rows,
            "",
            "The PDF is held by the record above, so what is reviewed is that record.",
            "The repository is where the source lives and where the paper would be",
            "corrected; the sha256 above identifies the exact file that was deposited,",
            "so an unchanged re-submission is recognisable as one.",
            "",
            "The editorial board decides here, and only here:",
            f"  {editor_url}",
            abstract_section(review),
            "",
            "-- ",
            SIGNATURE,
        ]
    )
    return subject, body + "\n", editor_url


def submission_received(review, base_url=""):
    """The note a submitter gets: it is in review, and what happens next.

    Deliberately plain.  It confirms receipt, names the record, and says the decision
    will come by mail -- it does not repeat the review request, which is the board's.
    """
    title = review.get("title") or review.get("doi")
    subject = f"[BioHackrXiv] Submission received: {title}"
    rows = [
        f"  {'Title:':<12} {title}",
        (f"  {'DOI:':<12} {review['doi']}" if review.get("doi") else None),
        (f"  {'Record:':<12} {review['record']}" if review.get("record") else None),
        (f"  {'Meeting:':<12} {meeting_line(review)}" if meeting_line(review) else None),
        (f"  {'Submitted:':<12} {review['submitted_at']}" if review.get("submitted_at") else None),
        f"  {'Received:':<12} " + datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds"),
    ]
    body = "\n".join(
        [f"Your submission to BioHackrXiv has been received and is in review.",
         "",
         *[row for row in rows if row],
         "",
         "The editorial board will decide, and you will be told by mail. Nothing else is",
         "needed from you now; if the paper changes, submit a new version from the same",
         "repository and it is reviewed as its own version.",
         "",
         "-- ",
         SIGNATURE]
    )
    return subject, body + "\n", (review.get("submitter_email") or None)


def ledger_section(ledger):
    """The record as it was written, for the people who will be asked about it later.

    A decision is announced with the thing that makes it checkable: the file it went
    into, the commit, and the record itself.  Anyone who later wonders what exactly
    was accepted has it in the message rather than in a repository they must find.
    """
    if not ledger:
        return []
    if ledger.get("error"):
        return ["", "Ledger record", "-" * 60,
                "  NOT written: " + str(ledger["error"])]
    record = ledger.get("record") or {}
    where = [f"  File:   {ledger.get('path')}"]
    if ledger.get("commit"):
        where.append(f"  Commit: {ledger['commit']}")
    if ledger.get("committed") is False:
        where.append("  (written to disk, not committed: "
                     + (ledger.get("git_output") or "git did not run") + ")")
    body = json.dumps(record, indent=2)
    return ["", "Ledger record", "-" * 60, *where, "",
            *["  " + line for line in body.splitlines()], ""]


def decision(review, *, comment=None, base_url="", decided_at=None, ledger=None):
    """The message that says what the board decided.

    When it says something different from last time, it says that too: a reader who
    saw the earlier mail must be able to tell that this is a change of mind and not a
    second, contradictory paper.
    """
    verb = "ACCEPTED" if review.get("status") == "accepted" else "REJECTED"
    changed = review.get("changed_from") or {}
    was = (changed.get("status") or "").upper()
    subject = (f"[BioHackrXiv] {verb} (was {was}): {review.get('title') or review.get('doi')} "
               f"({review.get('doi')})" if was else
               f"[BioHackrXiv] {verb}: {review.get('title') or review.get('doi')} ({review.get('doi')})")
    editor_url = ""
    if base_url:
        editor_url = base_url.rstrip("/") + f"/editor/{review['token']}/{review['doi']}"
    rows = identifiers(review) + [
        f"  {'Decision:':<12} {verb}"
        + (f" (changed from {was} on {changed.get('decided_at')})" if was else ""),
        f"  {'Decided:':<12} "
        + (review.get("decided_at") or decided_at or
           datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")),
    ]
    comment_lines = [
        "  " + line for line in (comment or "").strip().splitlines()
    ] or ["  (none)"]
    body = "\n".join(
        [
            (f"The editorial decision on this paper has changed: it was {was.lower()}, "
             f"it is now {verb.lower()}." if was else
             f"The editorial decision on a deposited paper is {verb.lower()}."),
            "",
            *rows,
            "",
            "Editor comment:",
            *comment_lines,
            "",
            *(["The decision as recorded: " + editor_url] if editor_url else []),
            *ledger_section(ledger),
            "-- ",
            SIGNATURE,
        ]
    )
    return subject, body + "\n"
