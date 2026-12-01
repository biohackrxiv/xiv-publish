"""Is this submission spam?  A judgement to show a reviewer, not a gate.

Three answers, because a filter that says yes or no has to guess where a human would
not: `yes`, `no`, `maybe`.  Each is accompanied by its reasons, in words a reviewer can
act on, and the reviewer sees both before deciding.

Two rules so far.

  authors   none of the manuscript's authors has published with the journal before.  That
            is not evidence of spam by itself -- every author was new once -- but it is
            the single most useful signal the journal has, and it is a `maybe` rather
            than a `yes` for exactly that reason.

  orcid     one or more authors have no ORCID.  Not evidence of spam either, but an
            ORCID is how this journal knows who a person is -- it is the key the author
            list matches on -- so a paper whose authors cannot be identified is worth a
            reviewer's glance before it is published.

  event     the manuscript's own `event:' and the BioHackathon the submitter chose
            disagree.  This is the rule that catches a paper filed against the wrong
            meeting, deliberately or not.

Comparing events is the hard part, because the two sides speak different languages: a
manuscript says `event: Fukuoka2019` (or `BioHackathon Europe 2022`), while the list
carries tags like `BH19JP` and titles like "DBCLS BioHackathon, Matsuyama, Japan, 2026".
A string comparison would call every submission a mismatch, which would make the signal
worthless.  So the comparison is on what both sides actually carry:

  * the YEAR -- taken from the manuscript's `event:' or its `date:', and from the list
    entry -- must agree;
  * a PLACE or series word -- `fukuoka`, `barcelona`, `dbccls`, `europe` -- must appear on
    both sides, when the manuscript names one.  Generic words that appear in every title
    ("biohackathon", "hackathon", "report") are not evidence of anything and are ignored.

Within one year, `BH26JP` and "BioHackathon Europe 2026" disagree because no place word is
shared; `BH26JP` and "DBCLS BioHackathon, Matsuyama, Japan, 2026" agree so long as the
manuscript says Matsuyama or DBCLS or Japan.
"""
from __future__ import annotations

import re

YES, NO, MAYBE = "yes", "no", "maybe"

REASON_AUTHORS = "authors"
REASON_ORCID = "orcid"
REASON_EVENT = "event"

# Words that appear in nearly every meeting title, so sharing one proves nothing.
# "europe" and "japan" are deliberately NOT noise: they are what tells BH26JP from
# BioHackEU26 within one year, which is the case the year alone cannot settle.
NOISE = {
    "biohackathon", "hackathon", "hackathons", "report", "reports", "meeting",
    "the", "and", "for", "with", "from", "international", "annual", "project",
    "group", "working", "series",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
}

YEAR = re.compile(r"(19|20)\d{2}")
WORD = re.compile(r"[a-z]{4,}")


def years_in(text):
    return {int(match.group(0)) for match in YEAR.finditer(str(text or ""))}


def words_in(text):
    lowered = str(text or "").lower()
    return {word for word in WORD.findall(lowered) if word not in NOISE}


def manuscript_year(manuscript):
    """The year the manuscript claims: its `event:' first, then its `date:'."""
    for field in ("event", "date", "publication_date"):
        found = years_in(manuscript.get(field))
        if found:
            return found.pop() if len(found) == 1 else max(found)
    return None


def resolve_event(store, manuscript):
    """The meeting tag a manuscript's own words name, through the list's aliases.

    The list is the truth: `tag`, `title` and (when it carries them) `aliases`.  A
    manuscript that says "DBCLS BioHackathon, Matsuyama, Japan, 2026" or `BH26JP` resolves
    to `BH26JP`; one that says something the list has never heard of does not, and then
    the comparison falls back to the year and the place.
    """
    for field in ("event", "biohackathon_name", "biohackathon_title"):
        text = str(manuscript.get(field) or "").strip()
        if not text:
            continue
        found = store.meeting_alias(text)
        if found:
            return found["tag"], f"{text!r} is {found['tag']} ({found['source']})"
    return None, None


def events_agree(manuscript, meeting, *, store=None):
    """Does the manuscript's own event name the meeting the submitter chose?

    Returns (agree, explanation).  `agree` is None when the manuscript says nothing about
    an event, in which case there is nothing to disagree with and no reason to raise one.
    """
    said = " ".join(str(manuscript.get(field) or "") for field in
                    ("event", "biohackathon_name", "biohackathon_location", "date"))
    if not said.strip():
        return None, "the manuscript names no event"

    # An alias from the list settles it outright: two spellings of one meeting are not a
    # disagreement, and a resolved tag that differs from the chosen one certainly is.
    if store is not None:
        resolved, how = resolve_event(store, manuscript)
        if resolved:
            if meeting.get("tag") and resolved != meeting["tag"]:
                return False, (f"the manuscript names {resolved} ({how}), the submission "
                               f"selected {meeting['tag']}")
            return True, f"the manuscript names {resolved}, the same meeting"

    meeting_year = meeting.get("year")
    claimed = manuscript_year(manuscript)
    if meeting_year and claimed and int(meeting_year) != int(claimed):
        return False, (f"the manuscript says {claimed}, the selected meeting is "
                       f"{meeting_year}")

    meeting_words = words_in(meeting.get("title")) | words_in(meeting.get("tag"))
    claimed_words = words_in(said)
    if claimed_words and meeting_words:
        shared = claimed_words & meeting_words
        if not shared:
            return False, (f"the manuscript says {sorted(claimed_words)[:4]}, the selected "
                           f"meeting is {meeting.get('title') or meeting.get('tag')}")
    return True, "the years and the place agree"


def assess(store, review, *, manuscript=None):
    """The verdict and its reasons for one submission.

    `review` is what Store.to_json returns (authors, event, meeting); `manuscript` may add
    fields the store does not keep (biohackathon_name, biohackathon_location, date).
    """
    from . import authors as author_list

    reasons = []
    entries = review.get("authors_detail") or review.get("authors") or []
    known = author_list.known_count(store, entries)
    if entries and not known:
        names = [author_list.normalise(entry)[0] for entry in entries][:3]
        reasons.append({"code": REASON_AUTHORS,
                        "text": "all authors unknown to the journal"
                                + (f" ({', '.join(names)}…)" if names else "")})

    without_orcid = [str(name) for name in (review.get("authors_without_orcid") or [])]
    if entries and without_orcid:
        shown = ", ".join(without_orcid[:4]) + ("…" if len(without_orcid) > 4 else "")
        reasons.append({"code": REASON_ORCID,
                        "text": f"author(s) without an ORCID: {shown}"})

    meeting = store.meeting(review.get("meeting") or "") if review.get("meeting") else None
    if meeting:
        manuscript_fields = {"event": review.get("event")}
        manuscript_fields.update(manuscript or {})
        agree, explanation = events_agree(manuscript_fields, meeting, store=store)
        if agree is False:
            reasons.append({"code": REASON_EVENT,
                            "text": f"manuscript and submission selection disagree: "
                                    f"{explanation}"})

    if not reasons:
        return NO, []
    return MAYBE, reasons
