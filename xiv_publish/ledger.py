"""The ledger of accepted papers.

One file per accepted *version*, written as JSON-LD so that the record means
something to a consumer that has never heard of us: the subject is the DOI, so a
triples store, an OAI harvester or a funder registry merges the file with whatever
else it knows about that DOI instead of filing it in a separate silo.

The vocabulary is Dublin Core Terms, which is what actually has predicates for
this: ``dcterms:title``, ``dcterms:identifier``, ``dcterms:isVersionOf``,
``dcterms:dateAccepted``.  schema.org supplies only the type, because
``dcterms:type`` has no notion of a scholarly article.

What is deliberately absent: authors, abstract, licence, files, publication date,
the event a paper belongs to.  Those are Zenodo's facts and the DOI resolves to
them; copying them here would create a second version of the truth that goes stale
the moment somebody edits metadata on a published record.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from pathlib import Path

# Where an external consumer can fetch the context.  Until that address answers,
# the copy inside the ledger repository is the authority, and it is written by
# `write` on every append, so the two cannot drift.
CONTEXT_URL = os.environ.get(
    "BHXIV_LEDGER_CONTEXT",
    "https://biohackrxiv.org/ns/ledger-context.jsonld",
)

CONTEXT = {
    "@context": {
        "@version": 1.1,
        "@protected": True,
        "dcterms": "http://purl.org/dc/terms/",
        "dcmitype": "http://purl.org/dc/dcmitype/",
        "schema": "https://schema.org/",
        "bhxiv": "https://biohackrxiv.org/ns#",
        "xsd": "http://www.w3.org/2001/XMLSchema#",

        "title": "dcterms:title",
        "identifier": "dcterms:identifier",
        "isVersionOf": {"@id": "dcterms:isVersionOf", "@type": "@id"},
        "publisher": "dcterms:publisher",
        "type": {"@id": "dcterms:type", "@type": "@vocab"},
        "description": "dcterms:description",
        "source": {"@id": "dcterms:source", "@type": "@id"},
        "dateAccepted": {"@id": "dcterms:dateAccepted", "@type": "xsd:dateTime"},
        "dateWithdrawn": {"@id": "bhxiv:dateWithdrawn", "@type": "xsd:dateTime"},

        # The state of the record, and the BioHackathon the paper belongs to: two
        # different things that would both like to be called "event".  The state keeps
        # the LedgerEvent name, and "event" is left for the meeting, because that is
        # what a paper's header calls it ("event: Fukuoka2019").
        "ledgerEvent": {"@id": "bhxiv:ledgerEvent", "@type": "@vocab"},
        "accepted": "bhxiv:Accepted",
        "withdrawn": "bhxiv:Withdrawn",
        "event": "bhxiv:event",
        "pdfSha256": "bhxiv:pdfSha256",
        "Text": "dcmitype:Text",
    }
}

# The index is a Dataset of parts, not a record, so it needs its own context -- and
# an inline one, because a generated file that cannot be read without fetching two
# vocabularies is not an aggregate anybody will use.  The ledger context does not
# define name/description/hasPart, and declaring it while using those keys is how a
# JSON-LD document ends up semantically empty: an undefined term is dropped, not
# guessed.
INDEX_CONTEXT = {
    "@context": {
        "@version": 1.1,
        "schema": "https://schema.org/",
        "dcterms": "http://purl.org/dc/terms/",
        "xsd": "http://www.w3.org/2001/XMLSchema#",
        "name": "schema:name",
        "description": "schema:description",
        "license": {"@id": "schema:license", "@type": "@id"},
        "dateModified": {"@id": "schema:dateModified", "@type": "xsd:dateTime"},
        "hasPart": {"@id": "schema:hasPart", "@container": "@set"},
        "identifier": "dcterms:identifier",
        "title": "dcterms:title",
        "dateAccepted": {"@id": "dcterms:dateAccepted", "@type": "xsd:dateTime"},
        "isVersionOf": {"@id": "dcterms:isVersionOf", "@type": "@id"},
    }
}

# The keys a record may use, beyond the JSON-LD keywords.
TERMS = {key for key in CONTEXT["@context"] if not key.startswith("@")}
JSONLD_KEYWORDS = {"@context", "@type", "@id"}

# pdfSha256 is required rather than optional: an acceptance that does not name the
# bytes it accepted cannot notice the record's files being replaced.
REQUIRED = ("@context", "@type", "@id", "identifier", "title", "dateAccepted",
            "ledgerEvent", "pdfSha256")
EVENTS = {"accepted", "withdrawn"}

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class LedgerError(RuntimeError):
    """A record could not be written, or does not hold up when read back."""


def context_document():
    return dict(CONTEXT)


def record_filename(doi, accepted_at):
    """`bhxiv-20261129-doi_10.5281_zenodo.24629504.jsonld`.

    The acceptance date leads because that is the order a reader looks at a directory
    in, and because a ledger is a list of decisions rather than a list of DOIs.  The
    name stays a pure function of the record -- identifier and dateAccepted -- so
    verification can derive it back and check that the two agree.
    """
    if not DOI_RE.match(doi or ""):
        raise LedgerError(f"not a DOI: {doi!r}")
    if not accepted_at:
        raise LedgerError("a record needs dateAccepted: it is in the file name")
    try:
        day = datetime.datetime.fromisoformat(
            str(accepted_at).replace("Z", "+00:00")).strftime("%Y%m%d")
    except ValueError as error:
        raise LedgerError(f"dateAccepted is not a date: {accepted_at!r}") from error
    return f"bhxiv-{day}-doi_{doi.replace('/', '_')}.jsonld"


FILENAME_RE = re.compile(r"^bhxiv-(\d{8})-doi_(.+)$")


def expected_filename(record):
    """The name this record must have, or None if it cannot have one."""
    try:
        return record_filename(record.get("identifier"), record.get("dateAccepted"))
    except LedgerError:
        return None


def doi_and_date_from_filename(path):
    """What the name claims: (doi, YYYYMMDD), or None if it claims nothing.

    The extension is not part of the claim: `.json` records written before the rename
    still have the dated stem, and they should still be checkable.
    """
    path = Path(path)
    stem = path.name
    for suffix in RECORD_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    match = FILENAME_RE.match(stem)
    if not match:
        return None
    day, rest = match.groups()
    return rest.replace("_", "/", 1), day


def path_for(doi, accepted_at, root):
    """Where a DOI's record lives: the slash flattened, one file per version.

    One file per DOI and not one append-only list, because two acceptances landing at
    the same time must not conflict, and because a withdrawal then shows up as a diff
    to the one file that describes that paper.

    The extension is `.jsonld`, not `.json`: the contents are JSON-LD, and a reader
    who opens the directory should be told that rather than left to infer it from an
    `@context` they may not scroll to.
    """
    return Path(root) / "papers" / record_filename(doi, accepted_at)


def record_for(review, *, event="accepted", note=None, accepted_at=None,
               context_url=None):
    """The ledger record for a decided review, in the terms of the context.

    Everything here is a fact the store holds.  `review` is what
    Store.to_json returns, so a record cannot claim something the database does
    not also say.
    """
    doi = review.get("doi")
    if not doi:
        raise LedgerError("this review has no DOI, so there is nothing to record")
    status = review.get("status")
    if event == "accepted" and status not in (None, "accepted"):
        raise LedgerError(f"this review is {status}, not accepted")
    if event not in EVENTS:
        raise LedgerError(f"unknown ledger event: {event!r}")

    record = {
        "@context": context_url or CONTEXT_URL,
        "@type": "schema:ScholarlyArticle",
        "@id": f"https://doi.org/{doi}",
        "identifier": doi,
        "title": review.get("title") or "",
        "type": "Text",
        "publisher": "BioHackrXiv",
        "ledgerEvent": event,
        # The first acceptance, when the review knows one: a decision that was later
        # reversed must not move the date, and the file name is made of it.
        "dateAccepted": (accepted_at or review.get("first_accepted_at")
                         or review.get("decided_at") or review.get("accepted_at")),
        "pdfSha256": review.get("pdf_sha256"),
    }
    # Where the paper was built from.  Public anyway -- it is the repository the
    # submission named -- and it is the one piece of the store's paper identity that
    # would otherwise exist nowhere but in the database.
    origin = review.get("submitted_url") or review.get("git_url")
    if origin:
        record["source"] = origin
    # The BioHackathon, as the paper's own header names it.  Zenodo deposits do not
    # carry it yet (it would come from the keywords); migrated OSF records do, because
    # bhxiv-index has kept the meeting code all along.
    meeting = review.get("event") or review.get("meeting")
    if meeting:
        record["event"] = meeting
    concept = review.get("concept_doi")
    if concept:
        record["isVersionOf"] = f"https://doi.org/{concept}"
    if event == "withdrawn":
        record["dateWithdrawn"] = (
            review.get("withdrawn_at") or
            datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        )
        if note:
            record["description"] = note
    return record


def lint(record, *, expect_doi=None, context=None):
    """What a reader would trip over.  Returned as a list of sentences.

    JSON-LD fails quietly: a misspelled key is not an error, it is a new property
    nobody understands, so a record can look fine and say nothing.  This is the
    check that catches that, and it needs no JSON-LD library -- the context is
    right here, so whether a key is defined is a set membership question.
    """
    problems = []
    context = context or CONTEXT["@context"]
    defined = {key for key in context if not key.startswith("@")}

    for key in record:
        if key in JSONLD_KEYWORDS:
            continue
        if key not in defined:
            problems.append(f"key {key!r} is not defined in the ledger context "
                            f"(a typo here would be silently meaningless)")

    for key in REQUIRED:
        if key not in record or record[key] in (None, ""):
            problems.append(f"missing required field {key!r}")

    doi = record.get("identifier")
    if doi is not None and not DOI_RE.match(str(doi)):
        problems.append(f"identifier is not a DOI: {doi!r}")
    if doi and record.get("@id") != f"https://doi.org/{doi}":
        problems.append(f"@id {record.get('@id')!r} does not match identifier {doi!r}")
    if expect_doi and doi != expect_doi:
        problems.append(f"identifier {doi!r} does not match the file name's {expect_doi!r}")

    event = record.get("ledgerEvent")
    if event is not None and event not in EVENTS:
        problems.append(f"ledgerEvent {event!r} is not one of {sorted(EVENTS)}")

    for key in ("dateAccepted", "dateWithdrawn"):
        value = record.get(key)
        if value is None:
            if key == "dateWithdrawn" and event == "withdrawn":
                problems.append("a withdrawal needs dateWithdrawn")
            continue
        if not isinstance(value, str):
            problems.append(f"{key} must be a string in xsd:dateTime form")
            continue
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            problems.append(f"{key} is not an ISO 8601 date: {value!r}")
            continue
        if parsed.tzinfo is None:
            problems.append(f"{key} has no timezone: {value!r}")

    sha = record.get("pdfSha256")
    if sha is not None and not SHA256_RE.match(str(sha)):
        # The JSON index this replaced used "unknown:<recid>" where no file was
        # ever hashed; carrying that into the ledger would name no bytes at all.
        problems.append(f"pdfSha256 is not a sha256 digest: {sha!r}")

    concept = record.get("isVersionOf")
    if concept is not None and not str(concept).startswith("https://doi.org/"):
        problems.append(f"isVersionOf must be a DOI URL: {concept!r}")

    return problems


def write(root, record, *, commit_message=None, push=False):
    """Write one record (and the context, if it is missing) and optionally commit.

    Writing the context next to the records is not cosmetic: the records point at
    a URL, and a ledger whose only copy of its own vocabulary was a website would
    be unreadable the day the website changed.
    """
    root = Path(root)
    problems = lint(record)
    if problems:
        raise LedgerError("refusing to write an invalid record: " + "; ".join(problems))

    # Pull before touching the tree: see _pull for why the order matters.
    upstream = _pull(root) if (commit_message or push) else {}

    (root / "papers").mkdir(parents=True, exist_ok=True)
    # The copy in the repository is the authority until the context URL answers, so it
    # has to keep up with the vocabulary: a term added here and not there makes the
    # record fail its own check against the repository's copy.
    context_file = root / "ledger-context.jsonld"
    fresh = json.dumps(context_document(), indent=2) + "\n"
    if not context_file.exists() or context_file.read_text() != fresh:
        context_file.write_text(fresh)

    path = path_for(record["identifier"], record.get("dateAccepted"), root)
    path.write_text(json.dumps(record, indent=2) + "\n")

    # The record travels back with the result: a caller that announces the
    # acceptance (a mail, a page) needs the thing it just wrote, not a promise to
    # write it.
    # `pushed` is None, not False, when nobody asked for a push: the difference matters,
    # because a mail that says "NOT pushed" about a deployment that never pushes would be
    # crying wolf on every decision.
    result = {"path": str(path), "record": record, "committed": False, "pushed": None}
    # Asking for a push is asking for a commit: a record that is pushed has to be in
    # the history, and a caller that says "push this" should not have to invent a
    # message for it.
    if commit_message or push:
        message = commit_message or f"Record {record['identifier']}"
        result.update({k: v for k, v in upstream.items() if k == "pulled"})
        result.update(_git(root, record, message, push=push))
        if upstream.get("git_output"):
            result["git_output"] = " | ".join(
                part for part in (upstream["git_output"], result.get("git_output")) if part)
    return result


def _git(root, record, message, *, push=False):
    """Commit the record.  A git failure is reported, never raised: the acceptance
    itself is in the database already, and the file is on disk either way."""
    path = path_for(record["identifier"], record.get("dateAccepted"), root)

    # `safe.directory' because the repository is a bind mount: it is owned by the
    # host's user, and inside a system container we are a different uid entirely
    # (root here, 1000 there), which git treats as "detected dubious ownership" and
    # refuses to touch.  Declaring this one directory trusted is deployment
    # independent -- a global gitconfig would live in the container's overlay and be
    # thrown away by the next rebuild, which is exactly when it is needed again.
    trusted = ["-c", f"safe.directory={root}"]

    def run(*args):
        return subprocess.run(["git", *trusted, "-C", str(root), *args],
                              capture_output=True, text=True)

    try:
        if not (root / ".git").exists():
            run("init", "--quiet")
        out = {"committed": False}
        run("add", "ledger-context.jsonld", str(path))
        commit = run("commit", "--quiet", "-m", message)
        out["committed"] = commit.returncode == 0
        out["git_output"] = (commit.stdout + commit.stderr).strip()
        if out["committed"]:
            head = run("rev-parse", "--short", "HEAD")
            if head.returncode == 0:
                out["commit"] = head.stdout.strip()
        if push and out["committed"]:
            pushed = run(*_push_arguments())
            out["pushed"] = pushed.returncode == 0
            if not out["pushed"]:
                # CI regenerates index.json and commits it, so the branch moves under
                # us.  Rebase and try once more; anything else stays on disk for a
                # human, which is where it was already.
                rebased = run(*_pull_arguments())
                out["rebase"] = rebased.returncode == 0
                if out["rebase"]:
                    pushed = run(*_push_arguments())
                    out["pushed"] = pushed.returncode == 0
                if not out["pushed"]:
                    out["git_output"] += " | push failed: " + (pushed.stderr or "").strip()
        return out
    except (OSError, subprocess.SubprocessError) as error:
        return {"committed": False, "git_output": f"{type(error).__name__}: {error}"}


def _pull(root):
    """Bring the clone up to date, before anything is written into it.

    CI regenerates index.json on every push, so a clone that sat still for a day is a
    day behind, and a commit made on top of it is rejected.  The pull has to happen
    *first*: `git pull --rebase` refuses to run with unstaged changes, and the record
    this function is called for is exactly such a change once it is on disk.  That is
    how a withdrawal of ours was written, committed -- and rebased never.
    """
    root = Path(root)
    if not (root / ".git").exists():
        return {"pulled": None, "git_output": ""}
    trusted = ["-c", f"safe.directory={root}"]
    pulled = subprocess.run(["git", *trusted, "-C", str(root), *_pull_arguments()],
                            capture_output=True, text=True)
    out = {"pulled": pulled.returncode == 0}
    if pulled.returncode != 0:
        out["git_output"] = "pull failed: " + (pulled.stderr or pulled.stdout).strip()
    return out


def _push_arguments():
    """`git push`, with a token if the environment carries one.

    The token is read from GH_TOKEN (or GITHUB_TOKEN) inside a credential helper, so
    it never appears in argv, in .git/config or in the remote URL -- all three of
    which end up in places a secret should not be: process lists, the repository,
    and anybody's screenshot of `git remote -v`.
    """
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        return ["push", "--quiet"]
    helper = ('!f() { echo username=x-access-token; '
              'echo "password=$GH_TOKEN$GITHUB_TOKEN"; }; f')
    return ["-c", f"credential.helper={helper}", "push", "--quiet"]


def lint_index(document):
    """The aggregate gets the same treatment as the records: a key it does not
    define is a key that vanishes, not an error anybody sees."""
    problems = []
    # The declared context is the thing that decides what the keys mean, so read it
    # from the document and not from what this code happens to generate: an index
    # written by an older version declared the ledger context and used schema.org
    # keys, which a processor drops.  Checking against our own context would have
    # blessed exactly that.
    declared = document.get("@context")
    if not isinstance(declared, dict):
        problems.append(
            "the index must carry its own @context inline (found "
            f"{declared!r}), so its terms can be checked without fetching anything")
        context = INDEX_CONTEXT["@context"]
    else:
        context = declared
    defined = {key for key in context if not key.startswith("@")}
    for key in document:
        if key in JSONLD_KEYWORDS:
            continue
        if key not in defined:
            problems.append(f"index key {key!r} is not defined in the index context")
    if document.get("@type") != "schema:Dataset":
        problems.append("the index must be a schema:Dataset")
    parts = document.get("hasPart") or []
    if not isinstance(parts, list):
        problems.append("hasPart must be a list of parts")
        return problems
    for entry in parts:
        for key in ("@type", "@id", "identifier", "title", "dateAccepted"):
            if not entry.get(key):
                problems.append(f"an index entry is missing {key!r}: {entry.get('@id')!r}")
        if entry.get("@id") and entry.get("identifier") and \
                entry["@id"] != f"https://doi.org/{entry['identifier']}":
            problems.append(f"index entry @id {entry['@id']!r} does not match its identifier")
    modified = document.get("dateModified")
    if modified is not None:
        try:
            parsed = datetime.datetime.fromisoformat(str(modified).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                problems.append("index dateModified has no timezone")
        except ValueError:
            problems.append(f"index dateModified is not a date: {modified!r}")
    return problems


def _pull_arguments():
    """`git pull --rebase` with the same credentials as the push.

    The credentials are taken as "everything the push needs except the push itself":
    `_push_arguments()[:1]` looked like that and was not -- it kept the `-c` and threw
    away its key, so git answered "key does not contain a section: -c" and the fetch
    that was supposed to bring the clone up to date never happened."""
    if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
        return ["pull", "--rebase", "--quiet"]
    return [*_push_arguments()[:-2], "-c", "pull.rebase=true", "pull", "--quiet"]


RECORD_SUFFIXES = (".jsonld", ".json")


def record_files(root):
    """Every record in papers/, whatever extension it was written with.

    `.json` is still read so that a repository written by an older version verifies;
    anything else in there is reported rather than skipped, because a silently ignored
    file is how a renamed extension turns into an empty index.
    """
    papers = Path(root) / "papers"
    found, strangers = [], []
    if not papers.is_dir():
        return found, strangers
    for path in sorted(papers.iterdir()):
        if path.is_dir():
            continue
        if path.suffix in RECORD_SUFFIXES:
            found.append(path)
        else:
            strangers.append(path)
    return found, strangers


def verify(root):
    """Read every record back: the checks a CI job would run.

    Returns a list of (path, problems); empty means the ledger holds together.
    """
    root = Path(root)
    context_file = root / "ledger-context.jsonld"
    context = CONTEXT["@context"]
    if context_file.exists():
        try:
            context = json.loads(context_file.read_text()).get("@context", context)
        except json.JSONDecodeError as error:
            return [(str(context_file), [f"the context is not valid JSON: {error}"])]

    failures = []
    files, strangers = record_files(root)
    for path in strangers:
        failures.append((str(path), [
            f"not a record file: a record is {', '.join(RECORD_SUFFIXES)} "
            "and this is neither, so it would be invisible to a reader"]))
    for path in files:
        try:
            record = json.loads(path.read_text())
        except json.JSONDecodeError as error:
            failures.append((str(path), [f"not valid JSON: {error}"]))
            continue
        problems = lint(record, context=context)
        # Compare the name against the one this record *derives*, rather than parsing
        # the name back: a DOI may contain several slashes (10.37044/osf.io/ghzcx) and
        # flattening them is not reversible.
        expected = expected_filename(record)
        if expected is None:
            problems.append("the record cannot be named: identifier and dateAccepted "
                            "are what the file name is made of")
        elif path.name != expected:
            problems.append(f"the file should be called {expected!r}, not {path.name!r}")
        declared = record.get("@context")
        if not isinstance(declared, str) or not declared.endswith("ledger-context.jsonld"):
            problems.append(f"@context must name the ledger context, found {declared!r}")
        if problems:
            failures.append((str(path), problems))

    by_identifier = {}
    for path in files:
        try:
            identifier = json.loads(path.read_text()).get("identifier")
        except (json.JSONDecodeError, OSError):
            continue
        by_identifier.setdefault(identifier, []).append(path.name)
    for identifier, names in by_identifier.items():
        if identifier and len(names) > 1:
            failures.append((str(root / "papers"),
                             [f"{identifier} has {len(names)} records ({', '.join(sorted(names))}): "
                              "one DOI is one record, so one of these is wrong"]))

    index_file = root / "index.json"
    if index_file.exists():
        try:
            problems = lint_index(json.loads(index_file.read_text()))
        except json.JSONDecodeError as error:
            problems = [f"not valid JSON: {error}"]
        if problems:
            failures.append((str(index_file), problems))
    return failures


def index_document(root, *, context_url=None):
    """The generated aggregate: what a harvester reads instead of walking the files."""
    root = Path(root)
    entries = []
    files, _ = record_files(root)
    for path in files:
        try:
            record = json.loads(path.read_text())
        except json.JSONDecodeError:
            continue
        if record.get("ledgerEvent") != "accepted":
            continue
        entry = {
            "@type": "ScholarlyArticle",
            "@id": record.get("@id"),
            "identifier": record.get("identifier"),
            "title": record.get("title"),
            "dateAccepted": record.get("dateAccepted"),
        }
        if record.get("isVersionOf"):
            entry["isVersionOf"] = record["isVersionOf"]
        entries.append(entry)

    return {
        "@context": dict(INDEX_CONTEXT["@context"]),
        "@type": "schema:Dataset",
        "@id": "https://index.biohackrxiv.org/ledger.json",
        "license": "https://creativecommons.org/publicdomain/zero/1.0/",
        "name": "BioHackrXiv accepted preprints",
        "description": ("Every version of every paper this venue has accepted. "
                        "Descriptive metadata is not copied here: resolve the DOI "
                        "for authors, abstract, licence and files."),
        # The latest acceptance, not "now": an index regenerated by CI on every
        # push would otherwise differ every time and commit itself in a loop.  The
        # dataset's modification date is the last thing that changed it.
        "dateModified": max((e["dateAccepted"] for e in entries if e.get("dateAccepted")),
                            default=None),
        "hasPart": entries,
    }
