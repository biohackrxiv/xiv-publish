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
    """The BioHackathon as a person would name it: the title, not the key.

    A reader of the mail has no use for `BH26JP`; the index does, and it keys on the tag
    in the ledger record.  So the tag is carried in the record and the title is said in
    the mail.
    """
    tag = (review.get("meeting") or "").strip()
    if not tag:
        return None
    if tag == "unknown":
        return "unknown (not in the list of BioHackathons)"
    title = (review.get("meeting_title") or "").strip()
    year = review.get("meeting_year")
    if title and year and str(year) not in title:
        return f"{title} ({year})"
    return title or str(tag)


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


def review_request(review, base_url, address_certified=None):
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
        # A claim or a confirmation: the difference matters when a submission looks like spam,
        # and it is a fact about the address, not about the paper.
        rows.append(f"  {'Address:':<12} "
                    + ("confirmed by its owner" if address_certified
                       else "claimed only (a confirmation link was sent)"))
    if meeting_line(review):
        rows.append(f"  {'Meeting:':<12} {meeting_line(review)}")
    missing_orcid = review.get("authors_without_orcid") or []
    if missing_orcid:
        shown = ", ".join(missing_orcid[:6]) + ("…" if len(missing_orcid) > 6 else "")
        rows.append(f"  {'No ORCID:':<12} {shown}")
    if review.get("spam"):
        rows.extend(spam_lines(review))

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
            "",
            "If this is not a paper but spam, reject it silently with one click -- no",
            "mail goes to the submitter and the review closes as spam:",
            f"  {base_url.rstrip('/')}/editor/{review['token']}/spam",
            abstract_section(review),
            "",
            "-- ",
            SIGNATURE,
        ]
    )
    return subject, body + "\n", editor_url


def certification_section(certify_url):
    """The paragraph asking the submitter to confirm their address, or nothing at all.

    Nothing is the normal case for a second paper: a certified address is never asked again,
    and a paragraph saying "we already know" would be noise in every receipt.
    """
    if not certify_url:
        return []
    return [
        "",
        "If you would like the editorial board to know that this address works, confirm it",
        "once here:",
        "",
        f"  {certify_url}",
        "",
        "It is optional and nothing waits for it. We keep your e-mail address only while this",
        "submission is being handled: it is never shown on a page, never published, and never",
        "part of the record.",
    ]


def submission_received(review, base_url="", certify_url=None):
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
         *certification_section(certify_url),
         "The editorial board will decide. If the manuscript is approved you will be told",
         "the decision by mail; manuscript submissions that are not approved for",
         "biohackathons are closed without a reply. Nothing else is needed from you now: if",
         "the paper changes, submit a new version from the same repository and it is",
         "reviewed as its own version.",
         "",
         "-- ",
         SIGNATURE]
    )
    return subject, body + "\n", (review.get("submitter_email") or None)


def decision_to_submitter(review, *, comment=None, base_url=""):
    """The same verdict, said to the author instead of to the board.

    A separate message, addressed to one person: the reviewer is told what the board
    decided, the submitter is told what it means for their paper.  Neither is ever
    copied to the other -- two people who have not met should not learn each other's
    address from us -- so this is a message with one recipient, and the board's copy
    names the submitter only because the board needs to reply.

    It carries no editor link and no ledger record: those are the board's tools, and a
    submitter reading the JSON-LD would learn nothing they can act on.
    """
    status = review.get("status")
    accepted = status == "accepted"
    verb = "accepted" if accepted else "rejected"
    subject = f"[BioHackrXiv] Your submission was {verb}: {review.get('title') or review.get('doi')}"
    rows = [
        f"  {'Decision:':<12} {verb.upper()}",
        (f"  {'Title:':<12} {review['title']}" if review.get("title") else None),
        (f"  {'DOI:':<12} {review['doi']}" if review.get("doi") else None),
        (f"  {'Record:':<12} {review['record']}" if review.get("record") else None),
        (f"  {'Meeting:':<12} {meeting_line(review)}" if meeting_line(review) else None),
        (f"  {'Decided:':<12} {review['decided_at']}" if review.get("decided_at") else None),
    ]
    comment_lines = ["  " + line for line in (comment or "").strip().splitlines()] or ["  (none)"]
    closing = ("Your paper is accepted for BioHackrXiv and is in the list of accepted "
               "publications." if accepted else
               "Revise the paper and submit a new version from the same repository and it "
               "is reviewed as its own version; a decision covers the version it was made on.")
    body = "\n".join(
        [f"The editorial board has decided on your submission: it is {verb}.",
         "",
         *[row for row in rows if row],
         "",
         "Editor comment:",
         *comment_lines,
         "",
         closing,
         "",
         "-- ",
         SIGNATURE]
    )
    return subject, body + "\n"


def spam_lines(review):
    """The spam assessment, for the reviewer only: it is a judgement to help a person
    decide, and telling a submitter they were scored 'maybe' invites them to game it."""
    verdict = review.get("spam")
    rows = [f"  {'Spam check:':<12} {verdict}"]
    for reason in review.get("spam_reasons") or []:
        rows.append(f"  {'':<12} - {reason.get('text')}")
    return rows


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
    elif ledger.get("pushed") is False:
        # Committed here, not in the public repository.  Yesterday's failure looked exactly
        # like a success in the mail: the commit existed, the push had been refused, and
        # nothing said so -- the record was a claim nobody could find.
        where.append("  NOT in the public repository: the push failed ("
                     + (ledger.get("git_output") or "git push did not run")
                     + "). The commit is local to the service until it is pushed.")
    body = json.dumps(record, indent=2)
    return ["", "Ledger record", "-" * 60, *where, "",
            *["  " + line for line in body.splitlines()], ""]


def address_certified(review, certified_at=None):
    """Tell the board that a submitter's address has been confirmed.

    One line, and no address in it: the board already knows who submitted what from the
    request mail, and this adds only the fact that the address reached a human.
    """
    title = review.get("title") or "(untitled)"
    subject = f"[BioHackrXiv] submitter address confirmed: {title}"
    rows = [
        f"  Title:       {title}",
        f"  Zenodo:      {review.get('record') or review.get('doi') or '(no record)'}",
        f"  This PDF:    {review.get('doi') or '(no DOI yet)'}",
        f"  Confirmed:   {certified_at or 'just now'}",
    ]
    if review.get("meeting_title"):
        rows.append(f"  Meeting:     {review['meeting_title']}")
    body = "\n".join(
        ["The submitter of this paper has confirmed that their e-mail address works.",
         "",
         *rows,
         "",
         "Nothing was waiting for this: the submission is where it was. It is a signal, not a",
         "decision -- an address that never confirms is worth weighing, and one that does has",
         "reached a person.",
         "",
         "-- ",
         SIGNATURE])
    return subject, body + "\n"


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
