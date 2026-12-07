"""Command line for the publishing transport.

  python -m xiv_publish submit PAPER_DIR [--json] [--pdf FILE] [--dry-run]
  python -m xiv_publish draft PAPER_DIR [--pdf FILE | --render] [--sandbox]
                                     [--dry-run]
  python -m xiv_publish show DEPOSITION_ID
  python -m xiv_publish publish DEPOSITION_ID
  python -m xiv_publish delete DEPOSITION_ID

`draft` reads PAPER_DIR/paper.md, creates a Zenodo draft and puts the PDF in it.
With --render the draft is created first, its reserved DOI is rendered into the
PDF by gen-pdf (--doi), and that PDF is uploaded -- so the record's DOI is
printed on the paper it belongs to.
It does not publish unless asked to: `publish` is a command of its own, and
`draft --publish` says so in so many words.  Publishing registers the DOI with
DataCite and makes the record public; Zenodo allows deleting it again for 30
days, but only through its web interface.

The token comes from $ZENODO_TOKEN; see xiv_publish/zenodo.py for why it is not
a command line option.
"""

import argparse
import http.client
import datetime
import json
import os
import secrets
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
from pathlib import Path

from .paper import (PaperError, abstract_excerpt, contribution_key, excerpt_from_text,
                    read_paper, source_files,
                    zenodo_metadata)
from .store import Store, candidate_keys, file_sha256, paper_key
from . import mail as mail_transport
from . import audit, authors as author_list, ledger, meetings, notices, spam
from .zenodo import PRODUCTION, SANDBOX, Zenodo, ZenodoError, record_status


def _client(args):
    return Zenodo(base_url=SANDBOX if args.sandbox else PRODUCTION)


def _render_with_doi(paper, doi, gen_pdf):
    """Render the paper with its DOI in it and return the PDF path.

    The DOI is what makes a preprint citable from the moment it appears, and it
    only exists after the draft does, so rendering comes after the deposition is
    created.  gen-pdf is bhxiv-gen-pdf's command: this program orchestrates the
    deposit, it does not render (see the README).
    """
    out = Path(tempfile.mkdtemp(prefix="xiv-publish-")) / "paper.pdf"
    command = [gen_pdf, "--doi", doi, str(paper.directory), str(out)]
    # stdout belongs to --json: a caller parses it.  Progress goes to stderr.
    print("rendering:", " ".join(command), file=sys.stderr)
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-5:]
        raise PaperError(
            f"{gen_pdf} failed with status {result.returncode}: " + " | ".join(tail)
        )
    if not out.exists():
        raise PaperError(f"{gen_pdf} reported success but wrote no {out}")
    return out


def _pdf_path(paper, given):
    if given:
        return Path(given)
    for candidate in (paper.directory / "paper.pdf", paper.directory / "output.pdf"):
        if candidate.exists():
            return candidate
    raise PaperError(
        f"no PDF given and neither paper.pdf nor output.pdf is in {paper.directory}"
    )


def cmd_draft(args):
    paper = read_paper(args.paper_dir)
    pdf = None
    if not args.render:
        try:
            pdf = _pdf_path(paper, args.pdf)
        except PaperError:
            if not args.dry_run:
                raise
            # A dry run is about the metadata, so a missing PDF is not fatal.
            pdf = None
    metadata = zenodo_metadata(paper)
    sources = [] if args.no_source else source_files(paper)
    if args.dry_run:
        json.dump(
            {
                "metadata": metadata,
                "file": str(pdf) if pdf else "(to be rendered)",
                "sources": [str(path) for path in sources],
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
        return 0

    zenodo = _client(args)
    for stale in args.delete or []:
        # Removing a draft has to happen before the new one is created, which is
        # what makes this the 'start again' path rather than an extra command.
        zenodo.delete_deposition(stale)
        print(f"deleted draft {stale}")
    if args.deposition:
        # Retrying after a failed upload should not leave one draft per attempt,
        # and a re-render must keep the DOI, which is tied to the draft.
        deposition = zenodo.get_deposition(args.deposition)
        deposition_id = deposition["id"]
        print(f"using existing draft {deposition_id}: {zenodo.draft_url(deposition)}")
        zenodo.update_metadata(deposition_id, metadata)
    else:
        deposition = zenodo.create_deposition(metadata)
        deposition_id = deposition["id"]
        print(f"created draft {deposition_id}: {zenodo.draft_url(deposition)}")
    doi = zenodo.reserved_doi(deposition)
    if doi:
        print(f"reserved DOI (not registered until published): {doi}")
    elif args.render:
        raise PaperError(
            "this draft has no reserved DOI, so there is nothing to render into "
            "the PDF"
        )

    if args.render:
        pdf = _render_with_doi(paper, doi, args.gen_pdf or "gen-pdf")
    else:
        pdf = _pdf_path(paper, args.pdf)
    name = args.name or "paper.pdf"
    # The PDF first, at the top level, then the sources under contrib/.
    files = [(pdf, name)] + [(path, contribution_key(paper, path)) for path in sources]
    try:
        for collected in zenodo.upload_files(deposition_id, files):
            key = collected.get("key") or "?"
            size = (collected.get("size") or 0) or next(
                (path.stat().st_size for path, k in files if k == key), 0)
            print(f"uploaded {key}: {size} bytes")
    except ZenodoError:
        print(
            f"upload failed; the empty draft {deposition_id} is still there and can "
            f"be deleted with: python -m xiv_publish delete {deposition_id}",
            file=sys.stderr,
        )
        raise
    print(f"draft: {zenodo.draft_url(deposition)}")
    if args.publish:
        published = zenodo.publish_deposition(deposition_id)
        doi = published.get("doi") or doi
        print(f"published: {published.get('links', {}).get('html')}")
        print(f"DOI {doi} -> https://doi.org/{doi}  (deletable for 30 days via "
              f"the Zenodo web interface)")
    return 0


def cmd_submit(args):
    """Deposit this paper: a new record, a new version, or nothing at all.

    This is the command the preview service runs.  The PDF's SHA-256 decides:
    the store already holds every submitted PDF of a paper, so an unchanged one
    is answered from the database without a single call to Zenodo.  Otherwise a
    new record is created, or -- when the paper is known -- a version of the same
    record, which keeps the concept DOI that is printed on the paper.
    """
    paper = read_paper(args.paper_dir)
    metadata = zenodo_metadata(paper)
    store = Store(args.store, sandbox=args.sandbox)
    keys = candidate_keys(paper, args.repo_url)
    known = store.find(keys)
    if known and store.latest_version(known["id"]) is None:
        # Every version of this paper has been retired: the record a new version
        # would be built on does not exist, so this is a fresh deposit.  The paper
        # row is kept -- it is how we recognise the paper next time.
        print(f"every version of {paper.title!r} is gone on Zenodo; "
              "depositing as a new record", file=sys.stderr)
        known = None
    concept_doi = known["concept_doi"] if known else None
    # What this submission came from, recorded with the version: the URL the
    # submitter handed over, or a label saying it arrived some other way.
    submitted_from = args.repo_url or args.source or str(Path(args.paper_dir).parent)

    if args.dry_run:
        empty_history = {"version_count": 0, "first_submitted_at": None, "latest": None}
        json.dump(
            {
                "action": "version" if known else "create",
                "known": known,
                "keys": keys,
                "submitted_from": submitted_from,
                "concept_doi": concept_doi,
                "metadata": metadata,
                # The preview service asks the board to review a paper, and what
                # it needs for that is an excerpt of the abstract and whether this
                # is a resubmission -- both derived here, where the paper was
                # parsed anyway.
                "abstract": abstract_excerpt(paper.body),
                "history": store.history(known["id"]) if known else empty_history,
                "sources": [str(path) for path in ([] if args.no_source else source_files(paper))],
            },
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
        return 0

    zenodo = _client(args)
    rendered = None

    def render(doi):
        nonlocal rendered
        if args.pdf:
            return Path(args.pdf)
        rendered = _render_with_doi(paper, doi, args.gen_pdf or "gen-pdf")
        return rendered

    if known:
        # The concept DOI is in the database, so an unchanged PDF can be
        # recognised before anything is created in Zenodo.
        pdf = render(concept_doi)
        sha256 = file_sha256(pdf)
        duplicate = store.version_with_sha(known["id"], sha256)
        if duplicate:
            print(f"unchanged: this PDF is already {duplicate['doi']}", file=sys.stderr)
            json.dump(
                {
                    "action": "unchanged",
                    "record": f"https://zenodo.org/records/{duplicate['recid']}",
                    "recid": duplicate["recid"],
                    "doi": duplicate["doi"],
                    "concept_doi": concept_doi,
                    "concept_doi_url": f"https://doi.org/{concept_doi}",
                    # A resubmission of an unchanged PDF is still a resubmission:
                    # the record already holds this exact file.
                    "submitted_at": duplicate["submitted_at"],
                    # The hash is what recognised the duplicate, so it belongs in
                    # the answer: a caller that reports "unchanged" has to be able
                    # to say which exact PDF that was.
                    "sha256": sha256,
                },
                sys.stdout,
                indent=2,
            )
            sys.stdout.write("\n")
            return 0
        latest = store.latest_version(known["id"])
        if latest is None:
            raise PaperError(
                f"{paper.title!r} is in the store but has no deposited version, so "
                "there is nothing to make a new version of")
        draft = zenodo.new_version(latest["recid"])
        # A version draft inherits the *previous* version's metadata, so without this a
        # corrected title, a new author or the meeting keyword would never reach the
        # record: every version would carry what version one said.
        zenodo.update_metadata(draft["id"], metadata)
        print(f"opened a version draft of {concept_doi}: {draft['id']}", file=sys.stderr)
        action = "version"
    else:
        draft = zenodo.create_deposition(metadata)
        print(f"created draft {draft['id']}", file=sys.stderr)
        conceptrecid = draft.get("conceptrecid")
        if not conceptrecid:
            raise PaperError(f"Zenodo did not say which concept record {draft['id']} belongs to")
        concept_doi = f"10.5281/zenodo.{conceptrecid}"
        pdf = render(concept_doi)
        sha256 = file_sha256(pdf)
        action = "create"

    draft_id = draft["id"]
    sources = [] if args.no_source else source_files(paper)
    files = [(pdf, args.name or "paper.pdf")] + [
        (path, contribution_key(paper, path)) for path in sources
    ]
    if known:
        # The version draft inherited the previous files; the layout may differ.
        zenodo.clear_draft_files(draft_id)
    zenodo.upload_files(draft_id, files)
    published = zenodo.publish_deposition(draft_id)

    doi = published.get("doi") or f"10.5281/zenodo.{draft_id}"
    record = store.record_paper(
        paper,
        conceptrecid=published.get("conceptrecid") or int(concept_doi.rsplit(".", 1)[1]),
        concept_doi=concept_doi,
        submitted_url=args.repo_url,
        # An existing row keeps its key; a new one is filed under the
        # authoritative URL, which is the submitted one when there is one.
        key=known["key"] if known else None,
    )
    store_error = None
    try:
        # What the paper said at this version is recorded with it: the review mail
        # names the authors and quotes the abstract, and it has to be composable
        # later, when the directory this was parsed from is long gone.
        excerpt = abstract_excerpt(paper.body)
        store.record_version(record["id"], recid=draft_id, doi=doi, pdf_sha256=sha256,
                             pdf_bytes=pdf.stat().st_size,
                             files=[key for _, key in files],
                             submitted_from=submitted_from,
                             authors=[{"name": creator["name"],
                                       "orcid": creator.get("orcid")}
                                      for creator in metadata["creators"]],
                             abstract=excerpt["excerpt"],
                             abstract_lines=excerpt["lines"],
                             abstract_truncated=excerpt["truncated"],
                             # The paper's own word for the meeting: the spam check
                             # compares it against the one the submitter picks.
                             event=(str(paper.header.get("event") or "").strip() or None))
    except Exception as error:
        # The record is published by now and cannot be unpublished, but a deposit the
        # database does not know about is a paper nothing can happen to: no version,
        # no review, no ledger entry.  Say it in the result, loudly, instead of
        # carrying on and failing later with "no deposited version with recid N".
        store_error = f"{type(error).__name__}: {error}"
        print(f"error: the record was published but not recorded: {store_error}",
              file=sys.stderr)

    if rendered is not None:
        # The rendered PDF lives in a temporary directory and the record has it
        # now; leaving copies behind is how /tmp fills up.
        shutil.rmtree(rendered.parent, ignore_errors=True)

    result = {
        "action": action,
        "record": f"https://zenodo.org/records/{draft_id}",
        "recid": draft_id,
        "conceptrecid": record["conceptrecid"],
        "concept_doi": concept_doi,
        "concept_doi_url": f"https://doi.org/{concept_doi}",
        "doi": doi,
        "doi_url": f"https://doi.org/{doi}",
        "sha256": sha256,
        "files": [name for _, name in files],
    }
    if store_error:
        result["store_error"] = store_error
    if args.json:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        print(f"{action}d {result['record']}")
        print(f"concept DOI {concept_doi} -> https://doi.org/{concept_doi}")
        print(f"version DOI {doi} -> https://doi.org/{doi}")
    return 0


def cmd_show(args):
    zenodo = _client(args)
    deposition = zenodo.get_deposition(args.deposition_id)
    json.dump(deposition, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_publish(args):
    zenodo = _client(args)
    try:
        published = zenodo.publish_deposition(args.deposition_id)
    except ZenodoError as error:
        if error.status != 404:
            raise
        # 404 from the deposit endpoint means there is no draft to publish,
        # which is what happens when the record already is one.  Saying so is
        # more useful than an error, and makes publishing idempotent.
        deposition = zenodo.get_deposition(args.deposition_id)
        if not (deposition.get("submitted") or deposition.get("state") == "done"):
            raise
        print(f"already published: {deposition['links'].get('html')}")
        doi = deposition["metadata"].get("doi")
        if doi:
            print(f"DOI {doi} -> https://doi.org/{doi}")
        return 0
    doi = published.get("doi") or zenodo.reserved_doi(published)
    print(f"published {args.deposition_id}: {published.get('links', {}).get('html')}")
    print(f"DOI {doi} -> https://doi.org/{doi}")
    if concept := published.get("conceptdoi"):
        print(f"concept DOI {concept} -> https://doi.org/{concept}")
    return 0


def cmd_review_token(args):
    """Mint the token an editor receives by mail, or hand back the pending one."""
    store = Store(args.store, sandbox=args.sandbox)
    token = args.token or secrets.token_urlsafe(24)
    try:
        review = store.review_token(args.recid, token)
    except KeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    review = store.to_json(review)
    review["url_path"] = f"/editor/{review['token']}/{review['doi']}"
    json.dump(review, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_review_show(args):
    store = Store(args.store, sandbox=args.sandbox)
    review = store.to_json(store.review(args.token))
    if review is None:
        print("no such review", file=sys.stderr)
        return 2
    # Whether the submitter's address has been confirmed is a fact about the *address*, and
    # the page that accepts or rejects is where it belongs -- beside the spam statement, not
    # in another mail to the board.
    review["address_certified"] = store.email_certified(review.get("submitter_email"))
    review["last_decision"] = store.last_decision(review["id"])
    json.dump(review, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


# -- the two notices the review workflow sends ------------------------------

def _recipients(explicit):
    """Recipients for a message that has more than one legitimate audience.

    Used by `mail` alone: the notices the review flow sends are always addressed to one
    party -- the board's request, the submitter's receipt, the board's decision, the
    submitter's decision -- so nobody is ever copied to anybody.  SUBMITTER_EMAIL is
    still the fallback for a review that predates the submitter field.
    """
    if explicit:
        return list(dict.fromkeys(explicit))
    board = os.environ.get("EDITOR_EMAIL", "pat01@thebird.nl")
    submitter = os.environ.get("SUBMITTER_EMAIL", board)
    # A decision must not be announced twice to one address, and with no submitter on
    # record this falls back to the board's own mailbox.
    return list(dict.fromkeys([board, submitter]))


def _send(subject, body, recipients, dry_run=False):
    if dry_run:
        return {"skipped": "dry run"}
    try:
        return mail_transport.send(subject, body, to=recipients)
    except mail_transport.MailError as error:
        return {"error": str(error)}


def cmd_mail(args):
    """The transport on its own: compose nothing, send what you are given."""
    body = sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    result = _send(args.subject, body, _recipients(args.mail_to), dry_run=args.dry_run)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if "error" in result else 0


def cmd_authors(args):
    """The journal's author list: cached from bhxiv-index, refreshed weekly."""
    store = Store(args.store, sandbox=args.sandbox)
    result = author_list.refresh(store, force=args.refresh,
                                 source=args.source or author_list.SOURCE)
    json.dump({"cache": result, "count": store.authors_count(),
               "updated_at": store.authors_updated_at()}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if store.authors_count() else 1


def cmd_aliases(args):
    """Every written form of a meeting, and the proposals waiting to go upstream.

    `--resolved` is what the alias table holds, derived from bhxiv-index's meetings.yml.
    `--proposed` is what manuscripts have said and the list does not carry yet: those
    belong in a pull request against that file, not in this database.
    """
    store = Store(args.store, sandbox=args.sandbox)
    if args.proposed:
        json.dump({"proposed": store.meeting_alias_proposals()}, sys.stdout, indent=2)
    else:
        rows = [dict(row) for row in store.db.execute(
            "SELECT alias, tag, source FROM meeting_aliases ORDER BY tag, source, alias")]
        json.dump({"resolved": rows}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_meetings(args):
    """The BioHackathon list: cached from bhxiv-index, refreshed weekly.

    `--selectable` is what a submission form offers (this year and the two before it);
    `--all` is the whole list, which is what the index cares about.
    """
    store = Store(args.store, sandbox=args.sandbox)
    result = meetings.refresh(store, force=args.refresh,
                              source=args.source or meetings.SOURCE)
    rows = store.meetings() if args.all else meetings.selectable(store)
    json.dump({"cache": result, "meetings": rows}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0 if result.get("count") else 1


def cmd_review_request(args):
    """Mint the editor's link and ask the board to review this deposited version."""
    store = Store(args.store, sandbox=args.sandbox)
    token = args.token or ("dry-run-token" if args.dry_run else secrets.token_urlsafe(24))
    try:
        # A dry run composes without minting: the token is the capability to decide
        # the paper, and creating one to look at a mail message would be careless.
        review = (store.pending_review(args.recid, token) if args.dry_run
                  else store.review_token(args.recid, token))
    except KeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    # Every submission names a meeting: the one chosen, or the sentinel when the right
    # one is not in the list.  A free-text meeting would be a typo nobody could match
    # later, so anything other than the sentinel has to be in the cached list.
    chosen = (args.meeting or "").strip() or meetings.UNKNOWN
    chosen_title = None
    if chosen != meetings.UNKNOWN:
        meetings.refresh(store)                      # weekly, so this is usually free
        entry = store.meeting(chosen)
        if entry is None:
            print(f"unknown meeting {chosen!r}: run `xiv-publish meetings` for the "
                  f"list, or say {meetings.UNKNOWN!r}", file=sys.stderr)
            return 2
        # Kept as it is written now: the list is refreshed weekly and a meeting can be
        # renamed or dropped, but this submission chose this wording.
        chosen_title = entry.get("title")
    # A dry run composes; it does not write.  The submitter's address and the meeting
    # are part of the submission, so recording them is as much a change as the token.
    if (args.submitter or chosen) and not args.dry_run:
        review = store.set_review_contact(review["token"],
                                          submitter_email=args.submitter,
                                          meeting=chosen,
                                          meeting_title=chosen_title)
    data = store.to_json(review)
    data["deposit_action"] = args.deposit_action
    # The meeting *this request* is for, not whatever the row held before: a dry run
    # writes nothing, so the stored row may still name an earlier choice -- and the
    # assessment and the mail must speak about the request being made.
    data["meeting"] = chosen
    data["meeting_title"] = chosen_title
    # Assess it for spam: the author list (weekly), then the two rules.  A failure to
    # fetch the list is not a reason to refuse a submission -- it is a reason to say the
    # check could not be made, which is itself worth a reviewer's glance.
    author_list.refresh(store)
    verdict, reasons = spam.assess(store, data)
    if not store.authors_count():
        reasons = list(reasons) + [{"code": "authors",
                                    "text": "the author list is unavailable, so authors "
                                            "could not be checked"}]
        verdict = spam.MAYBE if verdict == spam.NO else verdict
    # The verdict travels with the message either way; a dry run simply does not keep it.
    data["spam"] = verdict
    data["spam_reasons"] = reasons
    if not args.dry_run:
        # A spelling the list does not carry is worth proposing to it, not storing as a
        # private truth: the list is what says which meeting is which.
        said = str(data.get("event") or "").strip()
        if said and chosen != meetings.UNKNOWN and not store.meeting_alias(said):
            store.propose_meeting_alias(said, chosen)
        review = store.set_review_spam(review["token"], verdict, reasons)
        data = store.to_json(review)
        data["deposit_action"] = args.deposit_action
    url_path = f"/editor/{data['token']}/{data['doi']}"
    # The receipt asks the submitter to confirm their address -- but only if nobody has.
    certify_token = store.certification_link(data.get("submitter_email"), days=args.certify_days) \
        if data.get("submitter_email") and not args.dry_run else None
    certify_url = f"{args.base_url}/certify/{certify_token}" if certify_token else None

    subject, body, editor_url = notices.review_request(data, args.base_url,
                                                       address_certified=store.email_certified(
                                                           data.get("submitter_email")))
    # The board is asked; the submitter is not, until there is a decision.
    recipients = list(args.mail_to) if args.mail_to else [
        os.environ.get("EDITOR_EMAIL", "pat01@thebird.nl")
    ]
    result = _send(subject, body, recipients, dry_run=args.dry_run)
    # The submitter hears that the paper is in review.  Separate message, separate
    # audience: the board's mail is a request, this is a receipt.
    receipt = None
    if data.get("submitter_email"):
        received_subject, received_body, to = notices.submission_received(
            data, args.base_url, certify_url=certify_url)
        receipt = _send(received_subject, received_body, [to], dry_run=args.dry_run)
    json.dump(
        {
            "token": data["token"],
            "doi": data["doi"],
            "url_path": url_path,
            "editor_url": editor_url,
            "certify_url": certify_url,
            "status": data["status"],
            "subject": subject,
            "body": body if args.show_body else None,
            "mail": result,
            "receipt": receipt,
        },
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")
    return 0


def cmd_review_mark_spam(args):
    """Close a submission as spam: no mail to the submitter, no mail to anybody.

    The reviewer is already looking at the mail they judged; a notification back to the
    board would be telling them what they just did.  It is recorded as a decision, so it
    can be undone within the window like any other.
    """
    store = Store(args.store, sandbox=args.sandbox)
    try:
        review = store.mark_spam(args.token, comment=args.comment)
    except KeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 3
    data = store.to_json(review)
    json.dump({"review": data, "status": data["status"], "decided_at": data["decided_at"],
               "comment": data["comment"], "mail": None}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_review_decide(args):
    """Record the decision, then say it -- to the board and to the submitter.

    The record is written first: a mail that says a paper was accepted must never
    arrive for a decision the database does not have.  A failed send is reported
    rather than raised, because the decision itself did happen.
    """
    store = Store(args.store, sandbox=args.sandbox)
    if args.dry_run:
        # A dry run that decided the paper would be the opposite of a dry run: the
        # decision is the state change, so show what would be written and sent and
        # touch neither the store nor the ledger.
        review = store.review(args.token)
        if review is None:
            print("no such review", file=sys.stderr)
            return 2
        if review["status"] != "pending" and not getattr(args, "replace", False):
            print(f"this paper was already {review['status']}", file=sys.stderr)
            return 3
        data = store.to_json(review)
        data.update(status="accepted" if args.decision == "accept" else "rejected",
                    decision=args.decision, comment=args.comment,
                    decided_at=datetime.datetime.now(datetime.timezone.utc)
                    .isoformat(timespec="seconds"))
        subject, body = notices.decision(data, comment=args.comment, base_url=args.base_url,
                                         reviewer=args.reviewer)
        json.dump({"dry_run": True, "would_record": {k: data[k] for k in
                   ("status", "decision", "decided_at", "comment", "doi")},
                   "subject": subject, "body": body,
                   "mail": {"skipped": "dry run"}}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    try:
        review = store.decide_review(args.token, args.decision, args.comment,
                                     replace=getattr(args, "replace", False),
                                     reviewer=args.reviewer)
    except KeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 3
    data = store.to_json(review)
    previous = [d for d in data.get("previous_decisions") or [] if d["status"] != data["status"]]
    if previous:
        data["changed_from"] = previous[-1]
    # An acceptance is a public fact, so the ledger is written BEFORE the mail that
    # announces it -- and the mail carries the record, because the people who have
    # to answer questions about this paper later should not have to go looking for
    # it.  A ledger that cannot be written is said so in the message rather than
    # failing the decision: the store already has it.
    ledger_result = None
    if getattr(args, "ledger", None) and data["status"] == "rejected" and previous:
        # An acceptance that has just been replaced by a rejection cannot stay in the
        # ledger: the entry is withdrawn, keeping the date it was accepted.
        ledger_result = _withdraw_from_ledger(
            store, data, args.ledger,
            f"the decision was changed to rejected on {data['decided_at']}",
            push=getattr(args, "push", False))
    elif getattr(args, "ledger", None) and data["status"] == "accepted":
        try:
            record = ledger.record_for(data)
            ledger_result = ledger.write(
                args.ledger, record,
                commit_message=None if args.dry_run else
                f"Accepted {data['doi']}: {data['title']}",
                push=getattr(args, "push", False) and not args.dry_run,
            )
        except (ledger.LedgerError, OSError) as error:
            ledger_result = {"error": str(error)}
    # `reviewer` goes to the board's copy and nowhere else: the submitter's mail is about
    # their paper, not about which board member answered.
    subject, body = notices.decision(data, comment=args.comment, base_url=args.base_url,
                                     ledger=ledger_result, reviewer=args.reviewer)
    # Two messages, never one with two recipients: the board hears what was decided, the
    # submitter hears what it means for their paper.  Nobody is copied to anybody.
    board = list(args.mail_to) if args.mail_to else [
        os.environ.get("EDITOR_EMAIL", "pat01@thebird.nl")]
    result = _send(subject, body, board, dry_run=args.dry_run)
    submitter = (data.get("submitter_email")
                 or os.environ.get("SUBMITTER_EMAIL", "")).strip()
    submitter_result = None
    if submitter and submitter not in board:
        said_subject, said_body = notices.decision_to_submitter(
            data, comment=args.comment, base_url=args.base_url)
        submitter_result = _send(said_subject, said_body, [submitter],
                                 dry_run=args.dry_run)
    json.dump(
        {
            # The whole review, not just the verdict: a caller that re-renders its page
            # from this needs the token and the DOI too, and a summary missing them
            # produced an iframe pointed at /editor//pdf.
            "review": data,
            "status": data["status"],
            "ledger": ledger_result,
            "decision": data["decision"],
            "decided_at": data["decided_at"],
            "comment": data["comment"],
            "subject": subject,
            "body": body if args.show_body else None,
            "mail": result,
            "submitter_mail": submitter_result,
        },
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")
    return 0


def cmd_adopt(args):
    """Record a deposit that is on Zenodo but not in the store.

    This is the repair for a deposit that was published while the database refused
    it -- a real thing that happened: the store's uniqueness spanned versions whose
    records had been deleted, so a re-deposit of a PDF failed after the publish and
    the failure was swallowed.  The record exists; the store has to learn about it,
    or the paper can be neither reviewed nor listed.
    """
    status, record = _zenodo_record(args.recid, sandbox=args.sandbox)
    if status != 200:
        print(f"Zenodo answers HTTP {status} for record {args.recid}", file=sys.stderr)
        return 2
    metadata = record.get("metadata") or {}
    title = (metadata.get("title") or "").strip()
    if not title:
        print("the record has no title, so there is nothing to file it under", file=sys.stderr)
        return 2
    doi = record.get("doi") or f"10.5281/zenodo.{args.recid}"
    conceptrecid = record.get("conceptrecid")

    pdf_path = Path(tempfile.mkdtemp()) / "paper.pdf"
    got = _download(f"https://zenodo.org/records/{args.recid}/files/paper.pdf", pdf_path,
                    sandbox=args.sandbox)
    if got != 200:
        print(f"could not fetch the deposited PDF (HTTP {got})", file=sys.stderr)
        return 2
    sha256 = file_sha256(pdf_path)

    # The record's own description is the abstract; both it and the creators are what a
    # review mail shows, and a record that was only adopted had neither in the store.
    excerpt = excerpt_from_text(metadata.get("description")) if metadata.get("description") else None
    store = Store(args.store, sandbox=args.sandbox)
    paper = _StorePaper(title, metadata.get("creators") or [], args.repo_url)
    row = store.record_paper(paper, conceptrecid=conceptrecid,
                             concept_doi=f"10.5281/zenodo.{conceptrecid}",
                             submitted_url=args.repo_url)
    try:
        store.record_version(row["id"], recid=args.recid, doi=doi, pdf_sha256=sha256,
                             pdf_bytes=pdf_path.stat().st_size,
                             submitted_from=args.repo_url or f"zenodo:{args.recid}",
                             authors=[{"name": c.get("name"), "orcid": c.get("orcid")}
                                      for c in (metadata.get("creators") or [])
                                      if c.get("name")],
                             abstract=(excerpt or {}).get("excerpt") or args.abstract,
                             abstract_lines=(excerpt or {}).get("lines"),
                             abstract_truncated=(excerpt or {}).get("truncated"))
    except sqlite3.IntegrityError as error:
        print(f"already recorded, or an identical PDF is: {error}", file=sys.stderr)
        return 3
    json.dump({"recid": args.recid, "doi": doi, "concept_doi": f"10.5281/zenodo.{conceptrecid}",
               "sha256": sha256, "paper": row["id"]}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _download(url, path, *, sandbox=False):
    """Follow redirects and write the body; returns the final HTTP status."""
    request = urllib.request.Request(url, headers={"User-Agent": "xiv-publish"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            Path(path).write_bytes(response.read())
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError) as error:
        print(f"{url}: {error}", file=sys.stderr)
        return 0


def _zenodo_record(recid, *, sandbox=False):
    base = SANDBOX if sandbox else PRODUCTION
    request = urllib.request.Request(f"{base}/records/{recid}",
                                     headers={"Accept": "application/json",
                                              "User-Agent": "xiv-publish"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, {}
    except (urllib.error.URLError, OSError):
        return 0, {}


class _StorePaper:
    """The little bit of a Paper that the store needs: a title and a header."""

    def __init__(self, title, creators, repo_url):
        self.title = title
        self.header = {"git_url": repo_url,
                       "authors": [{"name": c.get("name", "")} for c in creators]}


def cmd_audit(args):
    """Check every version against Zenodo and against the PDF's own text."""
    store = Store(args.store, sandbox=args.sandbox)
    if args.recid:
        rows = [row for row in store.all_versions() if row["recid"] == args.recid]
        if not rows:
            print(f"no version with recid {args.recid}", file=sys.stderr)
            return 2
    else:
        rows = [row for row in store.all_versions()
                if not row["retired_at"] or args.include_retired]
    findings = []
    for version in rows:
        paper = store.paper_by_id(version["paper_id"])
        finding = audit.audit_version(
            version, concept_doi=paper.get("concept_doi"), sandbox=args.sandbox)
        # Rows imported from the JSON index never had a digest.  The audit has just
        # measured the one the record serves, so record it if asked: it is how the
        # duplicate gate learns about versions deposited before it existed.
        if args.record_sha256 and finding.get("sha256") and finding["result"] in (audit.OK,):
            if not audit.SHA256_RE.match(version.get("pdf_sha256") or ""):
                store.record_sha256(version["id"], finding["sha256"])
                finding["recorded_sha256"] = finding["sha256"]
        findings.append(finding)
    problems = [f for f in findings if f["result"] != audit.OK]
    json.dump({"checked": len(findings), "ok": len(findings) - len(problems),
               "problems": len(problems), "findings": findings},
              sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if problems else 0


def cmd_retag(args):
    """Add the meeting to the keywords of deposits that were made without it.

    The event already goes into a *new* deposit's keywords, but a version draft
    inherits the previous version's metadata -- so everything deposited before that was
    fixed carries keywords that stopped being right when the concept started.

    Editing a published record means opening a draft of it, putting its own metadata
    back with one subject added, and publishing that draft: same record, same DOI, no
    new version.  It is additive on purpose -- the metadata is round-tripped from the
    record itself, so nothing but the keyword can change.
    """
    store = Store(args.store, sandbox=args.sandbox)
    meeting = (args.event or "").strip()
    if not meeting and args.from_paper:
        from .paper import read_paper
        meeting = str(read_paper(args.from_paper).header.get("event") or "").strip()
    if not meeting:
        print("no meeting to add: pass --event or --from-paper", file=sys.stderr)
        return 2

    if args.recid:
        versions = [v for v in store.all_versions() if v["recid"] == args.recid]
        if not versions:
            print(f"no version with recid {args.recid}", file=sys.stderr)
            return 2
    else:
        versions = [v for v in store.all_versions() if not v["retired_at"]]

    zenodo = _client(args)
    report = []
    for version in versions:
        recid = version["recid"]
        try:
            metadata = zenodo.record_metadata(recid)
        except ZenodoError as error:
            report.append({"recid": recid, "error": str(error)})
            continue
        subjects = list(metadata.get("subjects") or [])
        if any((s or {}).get("subject") == meeting for s in subjects):
            report.append({"recid": recid, "subjects": subjects, "changed": False})
            continue
        metadata["subjects"] = subjects + [{"subject": meeting}]
        entry = {"recid": recid,
                 "before": [s.get("subject") for s in subjects],
                 "after": [s.get("subject") for s in metadata["subjects"]]}
        if not args.dry_run:
            try:
                zenodo.edit_draft(recid)
                zenodo.update_record_draft(recid, metadata)
                zenodo.publish_edit(recid)
                entry["changed"] = True
            except ZenodoError as error:
                entry["error"] = str(error)
        report.append(entry)
    json.dump({"meeting": meeting, "dry_run": args.dry_run, "deposits": report},
              sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if any("error" in e for e in report) else 0


# -- records that stop existing --------------------------------------------

def _withdraw_from_ledger(store, data, ledger_path, reason, push=False):
    """A version whose record is gone cannot stay in the ledger as accepted.

    The acceptance did happen, so the record is not deleted: it is rewritten as a
    withdrawal that keeps dateAccepted and says why.  Anything else would leave a
    public claim about a DOI that answers 410.
    """
    try:
        record = ledger.record_for(data, event="withdrawn", note=reason)
        result = ledger.write(ledger_path, record,
                              commit_message=f"Withdrew {data['doi']}: {reason}",
                              push=push)
        return result
    except (ledger.LedgerError, OSError) as error:
        return {"error": str(error)}


def cmd_render(args):
    """Record a render the service performed, or ask what the last one took.

    The preview container has no database of its own and its work directory dies with
    it; this table is where "how long does a preview take" can be answered from, and
    the service calls it as it finishes (or as it gives up).
    """
    store = Store(args.store, sandbox=args.sandbox)
    if args.record:
        if not args.repository or args.seconds is None or not args.outcome:
            print("render --record needs --repository, --seconds and --outcome",
                  file=sys.stderr)
            return 2
        if args.outcome not in ("ok", "failed"):
            print("render --outcome is ok or failed", file=sys.stderr)
            return 2
        result = store.record_render(args.repository, args.seconds, args.outcome,
                                     started_at=args.started_at,
                                     paper_id=args.paper_id, pdf_bytes=args.pdf_bytes,
                                     pages=args.pages, error=args.error)
    else:
        result = store.last_render(args.repository)
        if result is None:
            print("no renders recorded", file=sys.stderr)
            return 3
    json.dump({"render": result}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_certify(args):
    """Addresses and their confirmation.

        certify --link ADDRESS     a single-use link for that address, or nothing if it is
                                   already certified (which is why a receipt has no link)
        certify --confirm TOKEN    confirm, answering whether this was the first time
        certify --status ADDRESS   what we know
    """
    store = Store(args.store, sandbox=args.sandbox)
    if args.reset:
        entry = store.reset_certification(args.address)
        if entry is None:
            print("no such address", file=sys.stderr)
            return 3
        json.dump({"address": entry["address"], "certified": False}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    if args.peek:
        result = store.peek_certification(args.peek)
        if result is None:
            print("no such link", file=sys.stderr)
            return 3
        json.dump({"peek": result}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    if args.confirm:
        result = store.confirm_certification(args.confirm)
        if result is None:
            print("that link is not valid any more", file=sys.stderr)
            return 3
        # No mail.  A confirmation is not news the board needs in an inbox: it is a fact
        # about the address, and it is shown where the board already is -- on the page where
        # they accept or reject, beside the spam statement.
        json.dump({"certification": result}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    if not args.address:
        print("certify needs --address (with --link/--status), --peek TOKEN or --confirm TOKEN",
              file=sys.stderr)
        return 2
    entry = store.email(args.address)
    if args.link:
        token = store.certification_link(args.address)
        json.dump({"address": entry["address"], "certified": bool(entry.get("certified_at")),
                   "token": token}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    json.dump({"address": entry["address"], "certified": bool(entry.get("certified_at")),
               "certified_at": entry.get("certified_at"),
               "links_sent": entry.get("links_sent", 0)}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_retire(args):
    """Mark a version as no longer existing, and withdraw it from the ledger."""
    store = Store(args.store, sandbox=args.sandbox)
    try:
        version = store.retire_version(args.recid, args.reason)
    except KeyError as error:
        print(str(error), file=sys.stderr)
        return 2
    review = store.db.execute(
        "SELECT token FROM reviews WHERE version_id = ?", (version["id"],)).fetchone()
    data = store.to_json(store.review(review["token"])) if review else None
    result = {"recid": args.recid, "retired_at": version["retired_at"],
              "reason": version["retired_reason"], "review": None, "ledger": None}
    if data:
        result["review"] = {"status": data["status"], "doi": data["doi"]}
        if getattr(args, "ledger", None) and data.get("status") == "accepted":
            result["ledger"] = _withdraw_from_ledger(
                store, data, args.ledger, args.reason or "record deleted on Zenodo",
                push=getattr(args, "push", False))
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_backfill(args):
    """Fill in authors and the abstract for versions recorded without them.

    Two holes are covered: versions deposited before the store kept these, and versions
    adopted from a record.  Zenodo has both -- `creators' and `description' -- so the
    store can learn what the deposit has been saying all along, without re-depositing.
    """
    store = Store(args.store, sandbox=args.sandbox)
    versions = ([v for v in store.all_versions() if v["recid"] == args.recid]
                if args.recid else store.all_versions())
    report = []
    for version in versions:
        if version["retired_at"]:
            continue
        stored = json.loads(version["authors"]) if version["authors"] else []
        wants_orcids = any(not (a.get("orcid") if isinstance(a, dict) else False)
                           for a in stored)
        wants_authors = not version["authors"]
        wants_abstract = not version["abstract"]
        wants_event = not version.get("event")
        if not (wants_authors or wants_abstract or wants_event or wants_orcids):
            continue
        status, record = _zenodo_record(version["recid"], sandbox=args.sandbox)
        if status != 200:
            report.append({"recid": version["recid"], "error": f"HTTP {status}"})
            continue
        metadata = record.get("metadata") or {}
        authors = [{"name": c.get("name"), "orcid": c.get("orcid")}
                   for c in (metadata.get("creators") or []) if c.get("name")]
        excerpt = excerpt_from_text(metadata.get("description") or "")
        entry = {"recid": version["recid"], "authors": wants_authors or wants_orcids,
                 "abstract": wants_abstract}
        if wants_event:
            keywords = [str(k) for k in (metadata.get("keywords") or [])]
            store.set_version_metadata(version["id"],
                                      event=keywords[-1] if keywords else None)
            entry["event"] = bool(keywords)
        if not args.dry_run:
            store.set_version_metadata(
                version["id"],
                authors=authors if (wants_authors or wants_orcids) and authors else None,
                abstract=(excerpt["excerpt"] or None) if wants_abstract else None,
                abstract_lines=excerpt["lines"] if wants_abstract else None,
                abstract_truncated=excerpt["truncated"] if wants_abstract else None)
            entry["filled"] = True
        report.append(entry)
    json.dump({"dry_run": args.dry_run, "versions": report}, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_reconcile(args):
    """Compare what the store believes with what Zenodo has, and retire the ghosts.

    The database and Zenodo are two facts and they must not be collapsed: a record
    deleted on the website leaves the store believing in a version that can neither
    be duplicated against, built on, nor reviewed.
    """
    store = Store(args.store, sandbox=args.sandbox)
    report = {"checked": 0, "alive": [], "gone": [], "unknown": [], "retired": []}
    for version in store.all_versions():
        recid = version["recid"]
        report["checked"] += 1
        if version["retired_at"]:
            report["retired"].append({"recid": recid, "at": version["retired_at"],
                                      "reason": version["retired_reason"]})
            continue
        status = record_status(recid, base_url=SANDBOX if args.sandbox else PRODUCTION)
        if status == 200:
            report["alive"].append({"recid": recid, "doi": version["doi"]})
            continue
        if status in (404, 410):
            reason = f"Zenodo answers HTTP {status} for record {recid}"
            retired = store.retire_version(recid, reason)
            entry = {"recid": recid, "doi": version["doi"], "status": status,
                     "reason": reason}
            if args.ledger:
                review_row = store.db.execute(
                    "SELECT token FROM reviews WHERE version_id = ?",
                    (version["id"],)).fetchone()
                data = store.to_json(store.review(review_row["token"])) if review_row else None
                if data and data.get("status") == "accepted":
                    entry["ledger"] = _withdraw_from_ledger(
                        store, data, args.ledger, reason, push=args.push)
                else:
                    entry["ledger"] = None
            report["gone"].append(entry)
            continue
        report["unknown"].append({"recid": recid, "status": status})
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


# -- the ledger of accepted papers -----------------------------------------

def cmd_ledger_append(args):
    """Record an acceptance (or a withdrawal) in the ledger, and commit it."""
    store = Store(args.store, sandbox=args.sandbox)
    review = store.review(args.token)
    if review is None:
        print("no such review", file=sys.stderr)
        return 2
    data = store.to_json(review)
    if args.event == "accepted" and data["status"] != "accepted":
        print(f"this review is {data['status']}, so it cannot be recorded as accepted",
              file=sys.stderr)
        return 3
    try:
        record = ledger.record_for(data, event=args.event, note=args.note,
                                  context_url=args.context_url)
        if args.dry_run:
            json.dump(record, sys.stdout, indent=2)
            sys.stdout.write("\n")
            return 0
        message = (f"Accepted {data['doi']}: {data['title']}"
                   if args.event == "accepted"
                   else f"Withdrew {data['doi']}: {data['title']}")
        result = ledger.write(args.ledger, record,
                              commit_message=None if args.no_commit else message,
                              push=args.push)
    except ledger.LedgerError as error:
        print(str(error), file=sys.stderr)
        return 1
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_ledger_import(args):
    """Write a record from JSON that somebody else gathered.

    The migration of the OSF-era publications needs to create a hundred and seventy
    records whose metadata comes from bhxiv-index and whose bytes come from OSF.  It
    does not need, and must not have, its own idea of what a record looks like: it
    builds the fields, and this writes them with the same naming, lint and commit as
    everything else.  `--dry-run` prints the record it would write.
    """
    try:
        given = json.loads(Path(args.from_json).read_text() if args.from_json != "-"
                           else sys.stdin.read())
    except (OSError, json.JSONDecodeError) as error:
        print(f"cannot read the record: {error}", file=sys.stderr)
        return 2
    if isinstance(given, list):
        print("expected one record, not a list", file=sys.stderr)
        return 2

    review = dict(given)
    review.setdefault("status", "accepted")
    # `identifier' is what a record calls its DOI; record_for speaks of a review's doi.
    review.setdefault("doi", given.get("identifier"))
    # The record's field names and a review's differ; map the ones a caller supplies.
    if given.get("pdfSha256") and not review.get("pdf_sha256"):
        review["pdf_sha256"] = given["pdfSha256"]
    if given.get("source") and not review.get("submitted_url"):
        review["submitted_url"] = given["source"]
    # A migrated publication has a date, not a time.  Midday UTC of that date is the
    # honest reading; a record without a timezone is refused by the lint, and rightly.
    accepted = str(given.get("dateAccepted") or review.get("accepted_at") or "")
    if len(accepted) == 10:
        review["accepted_at"] = accepted + "T00:00:00+00:00"
    try:
        record = ledger.record_for(
            review,
            event=given.pop("ledgerEvent", "accepted"),
            note=given.get("description") if args.note_from_description else None,
            accepted_at=review.get("accepted_at") or given.get("dateAccepted"),
            context_url=args.context_url)
    except ledger.LedgerError as error:
        print(str(error), file=sys.stderr)
        return 1
    # Fields the caller may set that record_for does not build: the meeting, and the
    # concept DOI when the record is a version.
    if given.get("event"):
        record["event"] = given["event"]
    if given.get("isVersionOf"):
        record["isVersionOf"] = given["isVersionOf"]
    # A withdrawal that is imported must keep the date it actually happened: record_for
    # stamps "now" for a fresh withdrawal, which is right when it *is* now.
    if given.get("dateWithdrawn") and record.get("ledgerEvent") == "withdrawn":
        record["dateWithdrawn"] = given["dateWithdrawn"]

    if args.dry_run:
        json.dump(record, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    try:
        message = args.message or (
            f"Import {record['identifier']}: {record['title']}")
        result = ledger.write(args.ledger, record, commit_message=message, push=args.push)
    except ledger.LedgerError as error:
        print(str(error), file=sys.stderr)
        return 1
    result["record"] = record
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_ledger_verify(args):
    failures = ledger.verify(args.ledger)
    files, strangers = ledger.record_files(args.ledger)
    json.dump({"ledger": args.ledger, "records": len(files), "strangers": len(strangers),
               "failures": [{"path": path, "problems": problems} for path, problems in failures]},
              sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if failures else 0


def cmd_ledger_index(args):
    document = ledger.index_document(args.ledger, context_url=args.context_url)
    path = Path(args.ledger) / "index.json"
    path.write_text(json.dumps(document, indent=2) + "\n")
    print(f"wrote {path} with {len(document['hasPart'])} accepted papers")
    return 0


def cmd_delete(args):
    zenodo = _client(args)
    for deposition_id in args.deposition_id:
        zenodo.delete_deposition(deposition_id)
        print(f"deleted {deposition_id}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m xiv_publish", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sandbox", action="store_true",
                        help="talk to sandbox.zenodo.org instead of zenodo.org")
    commands = parser.add_subparsers(dest="command", required=True)

    draft = commands.add_parser("draft", help="create a draft and upload the PDF")
    draft.add_argument("paper_dir")
    draft.add_argument("--pdf", help="the PDF to upload (default: PAPER_DIR/paper.pdf)")
    draft.add_argument("--dry-run", action="store_true",
                       help="print the metadata instead of calling Zenodo")
    draft.add_argument("--deposition", help="put the file in this existing draft "
                                            "instead of creating a new one")
    draft.add_argument("--name", help="name of the file in the record "
                                      "(default: the PDF's own name)")
    draft.add_argument("--render", action="store_true",
                       help="render the PDF with the draft's reserved DOI in it, "
                            "instead of uploading an existing PDF")
    draft.add_argument("--gen-pdf", help="the gen-pdf command to render with "
                                         "(default: gen-pdf from PATH)")
    draft.add_argument("--delete", type=int, action="append", metavar="ID",
                       help="delete this draft before creating the new one "
                            "(repeatable)")
    draft.add_argument("--publish", action="store_true",
                       help="publish the record once the files are in: the DOI "
                            "is registered and the record becomes public")
    draft.add_argument("--no-source", action="store_true",
                       help="upload only the PDF, without paper.md, the "
                            "bibliography and the figures")
    draft.set_defaults(func=cmd_draft)

    show = commands.add_parser("show", help="print a deposition as JSON")
    show.add_argument("deposition_id")
    show.set_defaults(func=cmd_show)

    submit = commands.add_parser(
        "submit", help="create a record, or a version of the one this paper has")
    submit.add_argument("paper_dir")
    submit.add_argument("--render", action="store_true", default=True,
                        help="render the paper with its concept DOI (the default)")  # noqa: E501
    submit.add_argument("--pdf", help="upload this PDF instead of rendering")
    submit.add_argument("--gen-pdf", help="the gen-pdf command (default: gen-pdf from PATH)")
    submit.add_argument("--name", default="paper.pdf", help="file name in the record")
    submit.add_argument("--no-source", action="store_true", help="upload only the PDF")
    submit.add_argument("--repo-url", help="the repository URL this submission "
                                          "came from; it is the authoritative address "
                                          "of the paper and is recorded with the "
                                          "version")
    submit.add_argument("--source", help="a label for where the submission came "
                                        "from, when it was not a repository URL "
                                        "(e.g. 'zip:paper.zip')")
    submit.add_argument("--store", help="the submissions database "
                                        "(default: $XDG_STATE_HOME/xiv-publish/submissions.sqlite)")
    submit.add_argument("--json", action="store_true", help="print the result as JSON")
    submit.add_argument("--dry-run", action="store_true", help="say what would happen")
    submit.set_defaults(func=cmd_submit)

    review_token_cmd = commands.add_parser(
        "review-token", help="mint the token an editor gets by mail, for a deposited version")
    review_token_cmd.add_argument("recid", type=int, help="the record id that was deposited")
    review_token_cmd.add_argument("--token", help="use this token instead of a random one")
    review_token_cmd.add_argument("--store", help="the submissions database")
    review_token_cmd.set_defaults(func=cmd_review_token)

    review_show_cmd = commands.add_parser("review-show", help="print a review as JSON")
    review_show_cmd.add_argument("token")
    review_show_cmd.add_argument("--store", help="the submissions database")
    review_show_cmd.set_defaults(func=cmd_review_show)

    mail_cmd = commands.add_parser("mail", help="send one message: the transport on its own")
    mail_cmd.add_argument("--to", dest="mail_to", action="append", metavar="ADDR")
    mail_cmd.add_argument("--subject", required=True)
    mail_cmd.add_argument("--body-file", required=True, help="a file, or - for stdin")
    mail_cmd.add_argument("--dry-run", action="store_true", help="say what would be sent")
    mail_cmd.set_defaults(func=cmd_mail)

    certify_cmd = commands.add_parser(
        "certify", help="a single-use link that confirms a submitter's address")
    certify_cmd.add_argument("--address", help="the address to make a link for, or to ask about")
    certify_cmd.add_argument("--link", action="store_true",
                             help="mint a link (nothing if the address is already certified)")
    certify_cmd.add_argument("--reset", action="store_true",
                             help="forget a confirmation (a test, a forwarded link, a "
                                  "mailbox that changed hands)")
    certify_cmd.add_argument("--peek", metavar="TOKEN",
                             help="what a link would do, without spending it")
    certify_cmd.add_argument("--status", action="store_true",
                             help="what we know about the address (the default)")
    certify_cmd.add_argument("--confirm", help="confirm with a token from such a link")

    certify_cmd.add_argument("--store", help="the submissions database")
    certify_cmd.add_argument("--dry-run", action="store_true",
                             help="say what would be sent, and send nothing")
    certify_cmd.set_defaults(func=cmd_certify)

    render_cmd = commands.add_parser(
        "render", help="record what a preview took, or print the last one")
    render_cmd.add_argument("--record", action="store_true",
                            help="record a render instead of printing the last one")
    render_cmd.add_argument("--repository", help="the repository that was rendered")
    render_cmd.add_argument("--seconds", type=float, help="how long it took")
    render_cmd.add_argument("--outcome", help="ok or failed")
    render_cmd.add_argument("--started-at", help="ISO timestamp, default now")
    render_cmd.add_argument("--paper-id", help="the staged id")
    render_cmd.add_argument("--pdf-bytes", type=int)
    render_cmd.add_argument("--pages", type=int)
    render_cmd.add_argument("--error", help="the refusal, first line")
    render_cmd.add_argument("--store", help="the submissions database")
    render_cmd.set_defaults(func=cmd_render)

    request_cmd = commands.add_parser(
        "review-request", help="mint the editor's link and mail the review request")
    request_cmd.add_argument("recid", type=int)
    request_cmd.add_argument("--base-url", required=True,
                             help="the address the editor's link should point at "
                                  "(e.g. http://bosa:9292)")
    request_cmd.add_argument("--token", help="use this token instead of a random one")
    request_cmd.add_argument("--deposit-action", choices=("create", "version", "unchanged"),
                             help="what the submission did; 'unchanged' says the PDF was "
                                  "already deposited, which changes the wording")
    request_cmd.add_argument("--submitter", metavar="ADDR",
                             help="the submitter's address: it goes into the board's "
                                  "mail and gets a receipt, and is stored nowhere else")
    request_cmd.add_argument("--meeting", metavar="TAG",
                             help=f"the BioHackathon this paper belongs to "
                                  f"(default: {meetings.UNKNOWN})")
    request_cmd.add_argument("--to", dest="mail_to", action="append", metavar="ADDR")
    request_cmd.add_argument("--show-body", action="store_true", help="include the message text")
    request_cmd.add_argument("--certify-days", type=int, default=30,
                             help="how long a confirmation link stays usable (default 30)")
    request_cmd.add_argument("--dry-run", action="store_true", help="do not send")
    request_cmd.add_argument("--store")
    request_cmd.set_defaults(func=cmd_review_request)

    spam_cmd = commands.add_parser(
        "review-mark-spam", help="close a submission as spam, quietly")
    spam_cmd.add_argument("token")
    spam_cmd.add_argument("--comment", default="rejected as spam")
    spam_cmd.add_argument("--store")
    spam_cmd.set_defaults(func=cmd_review_mark_spam)

    decide_cmd = commands.add_parser(
        "review-decide", help="accept or reject a paper and mail the decision")
    decide_cmd.add_argument("token")
    decide_cmd.add_argument("decision", choices=("accept", "reject"))
    decide_cmd.add_argument("--reviewer", metavar="NAME",
                            help="who on the board decided (recorded, and shown to the board)")
    decide_cmd.add_argument("--comment")
    decide_cmd.add_argument("--base-url", default="")
    decide_cmd.add_argument("--to", dest="mail_to", action="append", metavar="ADDR")
    decide_cmd.add_argument("--show-body", action="store_true")
    decide_cmd.add_argument("--dry-run", action="store_true", help="do not send")
    decide_cmd.add_argument("--replace", action="store_true",
                            help="change an earlier decision, within the window")
    decide_cmd.add_argument("--ledger", help="where to record an acceptance "
                                             "(the ledger repository)")
    decide_cmd.add_argument("--push", action="store_true", help="push the ledger commit")
    decide_cmd.add_argument("--store")
    decide_cmd.set_defaults(func=cmd_review_decide)

    ledger_cmd = commands.add_parser("ledger", help="the ledger of accepted papers")
    ledger_sub = ledger_cmd.add_subparsers(dest="ledger_command", required=True)

    append_cmd = ledger_sub.add_parser("append", help="record a decision in the ledger")
    append_cmd.add_argument("token", help="the review token")
    append_cmd.add_argument("--ledger", required=True, help="the ledger repository")
    append_cmd.add_argument("--event", default="accepted", choices=("accepted", "withdrawn"))
    append_cmd.add_argument("--note", help="why it was withdrawn")
    append_cmd.add_argument("--no-commit", action="store_true", help="write the file, do not commit")
    append_cmd.add_argument("--push", action="store_true", help="push after committing")
    append_cmd.add_argument("--context-url", help="the @context address to write into the record")
    append_cmd.add_argument("--dry-run", action="store_true", help="print the record, write nothing")
    append_cmd.add_argument("--store")
    append_cmd.set_defaults(func=cmd_ledger_append)

    import_cmd = ledger_sub.add_parser(
        "import", help="write one record from JSON gathered elsewhere")
    import_cmd.add_argument("--from-json", required=True, metavar="FILE|-",
                            help="the record's fields; - for stdin")
    import_cmd.add_argument("--ledger", required=True)
    import_cmd.add_argument("--message", help="commit message (default: Import <doi>: <title>)")
    import_cmd.add_argument("--note-from-description", action="store_true",
                            help="use `description' as the withdrawal note, when the "
                                 "record is a withdrawal")
    import_cmd.add_argument("--context-url")
    import_cmd.add_argument("--push", action="store_true")
    import_cmd.add_argument("--dry-run", action="store_true")
    import_cmd.set_defaults(func=cmd_ledger_import)

    verify_cmd = ledger_sub.add_parser("verify", help="read every record back and check it")
    verify_cmd.add_argument("ledger")
    verify_cmd.set_defaults(func=cmd_ledger_verify)

    index_cmd = ledger_sub.add_parser("index", help="generate index.json from the records")
    index_cmd.add_argument("ledger")
    index_cmd.add_argument("--context-url")
    index_cmd.set_defaults(func=cmd_ledger_index)

    retire_cmd = commands.add_parser(
        "retire", help="mark a version as gone on Zenodo, and withdraw it from the ledger")
    retire_cmd.add_argument("recid", type=int)
    retire_cmd.add_argument("--reason", help="why (recorded in the store and in the ledger)")
    retire_cmd.add_argument("--ledger", help="withdraw the ledger entry too")
    retire_cmd.add_argument("--push", action="store_true")
    retire_cmd.add_argument("--store")
    retire_cmd.set_defaults(func=cmd_retire)

    backfill_cmd = commands.add_parser(
        "backfill", help="fill in authors and the abstract from the record itself")
    backfill_cmd.add_argument("--recid", type=int, help="only this record")
    backfill_cmd.add_argument("--dry-run", action="store_true")
    backfill_cmd.add_argument("--store")
    backfill_cmd.set_defaults(func=cmd_backfill)

    reconcile_cmd = commands.add_parser(
        "reconcile", help="retire versions whose Zenodo records no longer exist")
    reconcile_cmd.add_argument("--ledger", help="withdraw accepted ones from the ledger")
    reconcile_cmd.add_argument("--push", action="store_true")
    reconcile_cmd.add_argument("--store")
    reconcile_cmd.set_defaults(func=cmd_reconcile)

    authors_cmd = commands.add_parser(
        "authors", help="the journal's author list, cached from bhxiv-index")
    authors_cmd.add_argument("--refresh", action="store_true",
                             help="refresh even if the cache is young")
    authors_cmd.add_argument("--source", help="fetch the list from here instead")
    authors_cmd.add_argument("--store")
    authors_cmd.set_defaults(func=cmd_authors)

    aliases_cmd = commands.add_parser(
        "aliases", help="the written forms of a meeting, and proposals for the list")
    aliases_cmd.add_argument("--proposed", action="store_true",
                             help="spellings the list does not carry yet")
    aliases_cmd.add_argument("--store")
    aliases_cmd.set_defaults(func=cmd_aliases)

    meetings_cmd = commands.add_parser(
        "meetings", help="the BioHackathon list, cached from bhxiv-index")
    meetings_cmd.add_argument("--selectable", action="store_true",
                              help="only those a new submission may choose (the default)")
    meetings_cmd.add_argument("--all", action="store_true", help="the whole list")
    meetings_cmd.add_argument("--refresh", action="store_true",
                              help="refresh even if the cache is young")
    meetings_cmd.add_argument("--source", help="fetch the list from here instead")
    meetings_cmd.add_argument("--store")
    meetings_cmd.set_defaults(func=cmd_meetings)

    retag_cmd = commands.add_parser(
        "retag", help="add the meeting to the keywords of deposits made without it")
    retag_cmd.add_argument("--recid", type=int, help="only this record")
    retag_cmd.add_argument("--event", help="the meeting to add (e.g. Fukuoka2019)")
    retag_cmd.add_argument("--from-paper", help="take the meeting from this paper's header")
    retag_cmd.add_argument("--dry-run", action="store_true", help="say what would change")
    retag_cmd.add_argument("--store")
    retag_cmd.set_defaults(func=cmd_retag)

    audit_cmd = commands.add_parser(
        "audit", help="check each version: record exists, bytes match, the PDF prints "
                      "the DOI we recorded")
    audit_cmd.add_argument("--recid", type=int, help="only this record")
    audit_cmd.add_argument("--include-retired", action="store_true",
                           help="also the versions known to be gone")
    audit_cmd.add_argument("--record-sha256", action="store_true",
                           help="record the digest each record actually serves, for "
                                "versions that were imported without one")
    audit_cmd.add_argument("--store")
    audit_cmd.set_defaults(func=cmd_audit)

    adopt_cmd = commands.add_parser(
        "adopt", help="record a deposit that is on Zenodo but not in the store")
    adopt_cmd.add_argument("recid", type=int)
    adopt_cmd.add_argument("--repo-url", help="the repository URL this deposit came from")
    adopt_cmd.add_argument("--abstract", help="the excerpt, if it is known")
    adopt_cmd.add_argument("--store")
    adopt_cmd.set_defaults(func=cmd_adopt)

    publish = commands.add_parser("publish", help="publish a draft (registers the DOI)")
    publish.add_argument("deposition_id", type=int)
    publish.set_defaults(func=cmd_publish)

    delete = commands.add_parser("delete", help="delete one or more drafts")
    delete.add_argument("deposition_id", nargs="+")
    delete.set_defaults(func=cmd_delete)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ZenodoError, PaperError) as error:
        print(f"error: {error}", file=sys.stderr)
        if getattr(error, "body", None):
            print(error.body, file=sys.stderr)
        return 1
    except (OSError, http.client.HTTPException) as error:
        # A dropped connection is not a crash of this program; say so plainly.
        print(f"error: talking to Zenodo failed: {error!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
