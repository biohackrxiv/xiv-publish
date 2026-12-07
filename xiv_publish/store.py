"""Which paper is which record, and which PDF has already been deposited.

SQLite, one file under the state directory -- never in the repository, which is
also where no secret ever lives.  Two tables:

    papers     one row per paper, carrying the concept record, the concept DOI
               that never changes, the git_url from the paper's header and the
               URL the paper was actually submitted from
    versions   one row per submitted PDF: its recid, its version DOI, the
               SHA-256 of the file, where that submission came from and when

The SHA column is the gate: UNIQUE(paper_id, pdf_sha256) is what makes "only
deposit a PDF that changed" a property of the database rather than a check
somebody remembers to run.  Two processes that submit the same PDF at the same
time cannot both win, and one that loses gets an IntegrityError instead of a
second Zenodo version.

There is no locking here on purpose.  SQLite serialises its own writers, WAL
lets the reader in the web application look while a submission is in flight, and
the constraints above are what actually prevents duplicates -- an advisory lock
around a network call would only make the wait longer.
"""

import datetime
import hashlib
import json
import os
import re
import sqlite3
import secrets
import sys
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS papers (
    id            INTEGER PRIMARY KEY,
    key           TEXT    NOT NULL UNIQUE,
    git_url       TEXT,
    submitted_url TEXT,
    title         TEXT    NOT NULL,
    conceptrecid  INTEGER,
    concept_doi   TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    id            INTEGER PRIMARY KEY,
    paper_id      INTEGER NOT NULL REFERENCES papers(id),
    recid         INTEGER NOT NULL UNIQUE,
    doi           TEXT    NOT NULL,
    pdf_sha256    TEXT    NOT NULL,
    pdf_bytes     INTEGER,
    files         TEXT,
    submitted_from TEXT,
    -- The paper's own `event:` (Fukuoka2019, BioHackathon Europe 2022, …), kept so a
    -- submission can be checked against the meeting the submitter chose.
    event         TEXT,
    -- What the paper said at this version.  The editorial board's mail names the
    -- authors and quotes the abstract, and a mail has to be composable later --
    -- when a link is re-sent, or when the deposit's staging directory is long
    -- gone -- so these live with the version rather than in a form.
    authors       TEXT,
    abstract      TEXT,
    abstract_lines INTEGER,
    abstract_truncated INTEGER,
    -- A record can be deleted on Zenodo (30 days), and then everything we believe
    -- about that version is a claim about something that no longer exists: it must
    -- not answer a duplicate check, must not be the base of a new version, and must
    -- not be reviewable.
    retired_at    TEXT,
    retired_reason TEXT,
    submitted_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS versions_by_paper ON versions(paper_id, id);

-- "one live version per PDF", not "one version per PDF, ever": a PDF whose record
-- was deleted on Zenodo can be deposited again, and must be, so the constraint has
-- to skip the retired rows.  A table-level UNIQUE cannot say that, so it lives here.
-- A review can be decided again -- a rejection is not a tombstone, and the board may
-- change its mind after a revision or without one.  So the decisions are their own
-- rows: the reviews row holds the current state, and this holds how it got there.
-- Addresses the service has been given, and whether their owner has confirmed that they
-- exist.  Certification is parallel to the submission: nothing waits for it, the board is
-- told when it happens, and a certified address is never asked again.  The address is here
-- because a submission needs it; it is never rendered on a page.
CREATE TABLE IF NOT EXISTS emails (
    id            INTEGER PRIMARY KEY,
    address       TEXT NOT NULL UNIQUE,   -- normalised: lower case, trimmed
    created_at    TEXT NOT NULL,
    certified_at  TEXT,
    last_link_sent_at TEXT,
    links_sent    INTEGER NOT NULL DEFAULT 0
);

-- A certification link is a bearer token: single use, with its own expiry, stored as a hash
-- so that the database never holds a working link.
CREATE TABLE IF NOT EXISTS email_certifications (
    id          INTEGER PRIMARY KEY,
    email_id    INTEGER NOT NULL REFERENCES emails(id),
    review_id   INTEGER REFERENCES reviews(id),
    token_hash  TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);

-- Every render the preview service performs.  "How long does a preview take" should be
-- a question with an answer rather than an impression, and the answer has to survive a
-- restart of the container: the work directory does not.
CREATE TABLE IF NOT EXISTS renders (
    id            INTEGER PRIMARY KEY,
    repository    TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    seconds       REAL NOT NULL,
    outcome       TEXT NOT NULL,      -- ok | failed
    paper_id      TEXT,               -- the staged id, when it rendered
    pdf_bytes     INTEGER,
    pages         INTEGER,
    error         TEXT                -- the refusal, first line, when it did not
);

CREATE INDEX IF NOT EXISTS renders_started_at ON renders(started_at);

CREATE TABLE IF NOT EXISTS decisions (
    id         INTEGER PRIMARY KEY,
    review_id  INTEGER NOT NULL REFERENCES reviews(id),
    decision   TEXT    NOT NULL,
    status     TEXT    NOT NULL,
    comment    TEXT,
    decided_at TEXT    NOT NULL,
    -- Which member of the board decided.  A decision is somebody's, and the board's own copy
    -- of the mail should say whose; the submitter's copy never does.
    reviewer   TEXT
);

CREATE INDEX IF NOT EXISTS decisions_by_review ON decisions(review_id, id);

CREATE UNIQUE INDEX IF NOT EXISTS versions_live_pdf
    ON versions(paper_id, pdf_sha256) WHERE retired_at IS NULL;

-- The list of BioHackathons a paper can be submitted to, cached from bhxiv-index's
-- _data/meetings.yml (the truth list lives there).  `org_date' is the date of the
-- meeting and `updated_at' when this row was last fetched: the source gives a year
-- only, so org_date is that year's first of January and `year' is kept as the fact.
CREATE TABLE IF NOT EXISTS meetings (
    tag        TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    year       INTEGER,
    org_date   TEXT,
    url        TEXT,
    updated_at TEXT NOT NULL
);

-- Every author the journal has published, from bhxiv-index's listAuthors.json: the
-- truth list, cached so a submission does not wait on it.  Matched by ORCID when the
-- manuscript gives one, by normalised name otherwise.
CREATE TABLE IF NOT EXISTS authors (
    orcid      TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    name_key   TEXT NOT NULL,
    preprints  INTEGER,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS authors_by_name ON authors(name_key);

-- Every written form of a meeting, resolved to its tag.  The truth is
-- bhxiv-index's _data/meetings.yml, which carries the tag and the long title (and, when
-- it grows one, an `aliases:' list of the forms authors write).  This table is rebuilt
-- from it on every refresh: it holds no knowledge of its own.
CREATE TABLE IF NOT EXISTS meeting_aliases (
    alias_key  TEXT PRIMARY KEY,   -- normalised: lowercased, alphanumerics only
    tag        TEXT NOT NULL,
    alias      TEXT NOT NULL,
    source     TEXT NOT NULL,      -- 'tag' | 'title' | 'list-alias'
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS meeting_aliases_by_tag ON meeting_aliases(tag);

-- Spellings the journal has seen in manuscripts but the list does not carry yet: a
-- proposal for meetings.yml, never a substitute for it.
CREATE TABLE IF NOT EXISTS meeting_alias_proposals (
    alias_key  TEXT PRIMARY KEY,
    tag        TEXT NOT NULL,
    alias      TEXT NOT NULL,
    first_seen TEXT NOT NULL
);

-- One row per review request.  The token is what an editor receives by mail, so
-- it lives here and nowhere else: the mail is the only copy, and a token that
-- named nothing in a database would be a link that cannot be honoured.
CREATE TABLE IF NOT EXISTS reviews (
    id           INTEGER PRIMARY KEY,
    token        TEXT    NOT NULL UNIQUE,
    version_id   INTEGER NOT NULL REFERENCES versions(id),
    paper_id     INTEGER NOT NULL REFERENCES papers(id),
    recid        INTEGER NOT NULL,
    doi          TEXT    NOT NULL,
    concept_doi  TEXT,
    status       TEXT    NOT NULL DEFAULT 'pending',
    created_at   TEXT    NOT NULL,
    decided_at   TEXT,
    decision     TEXT,
    comment      TEXT,
    -- The submitter's address, so a decision has somebody to go to.  It is kept here
    -- and nowhere else: not in the ledger, not on Zenodo.
    submitter_email TEXT,
    -- A spam assessment, made when the paper was submitted to the journal: yes, no or
    -- maybe, with the reasons as a JSON list of {code, text}.
    spam         TEXT,
    spam_reasons TEXT,
    -- The BioHackathon the paper belongs to, as chosen at submission: the tag the
    -- index keys on, and the title as the list spelled it that day.  The list is
    -- refreshed weekly, so a title looked up later could differ or be gone.
    meeting      TEXT,
    meeting_title TEXT,
    UNIQUE (version_id)
);
"""


# How long a decision may be changed before it is simply what happened.  A rejection
# is not a tombstone -- a board that looked again may accept -- but an acceptance or
# a rejection is also a fact the authors have acted on, so changing it needs to be
# recent, and after this long a revision has to be a new version, which is what the
# ledger and the version numbering are built for.
REDECIDE_DAYS = int(os.environ.get("BHXIV_REDECIDE_DAYS", "7"))


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


import unicodedata


def name_key(name):
    """A name reduced to its sorted words: "Chris Mungall" and "Mungall, Chris" agree.

    Sorting is the point.  Zenodo writes creators as "Family, Given" and the journal's
    author list writes them as "Given Family", so a key that keeps the order matches
    nothing across the two.  Accents and case go too, because the same person appears as
    "Núria" and "Nuria" in different records.
    """
    import unicodedata
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    words = re.findall(r"[a-z0-9]+", text.lower())
    return " ".join(sorted(words))


def paper_key(url, title):
    """A paper's identity: where it lives and what it is called.

    Both survive a re-render and neither is a position in a file.  A retitled
    paper is a different key, which is honest -- it is a different paper as far
    as anything downstream can tell -- and the reason a title change creates a
    record instead of a version.
    """
    return hashlib.sha256(f"{url or ''}\n{title}".encode()).hexdigest()[:16]


def candidate_keys(paper, submitted_url=None):
    """The keys a paper may already be filed under, most authoritative first.

    The URL a paper was *submitted* from is the authoritative one -- it is what
    the submitter actually handed over, where the header's git_url is a claim by
    the author that may be stale or point somewhere else entirely (the bundled
    example points at the generator, not at any paper repository).  The header's
    value is still a candidate, so a paper first deposited by zip upload and
    later by repository URL is recognised as the same paper rather than becoming
    a second record.
    """
    keys = []
    if submitted_url:
        keys.append(paper_key(submitted_url, paper.title))
    keys.append(paper_key(paper.header.get("git_url"), paper.title))
    return list(dict.fromkeys(keys))


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# Tokens end up on a command line -- `review-show <token>` -- and a token starting with "-"
# is read as an option by every parser, including ours: a review whose token was minted that
# way could not be opened at all.  So the first character is always a letter that no option
# starts with.  Tokens already issued keep working: the callers pass "--" before them.
TOKEN_PREFIX = "r"


def new_token(nbytes=24):
    return TOKEN_PREFIX + secrets.token_urlsafe(nbytes)


def _normalise_address(address):
    """One mailbox, one row: "Pat@Example.org " and "pat@example.org" are the same person,
    and certifying one certifies the other."""
    return (address or "").strip().lower()


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Store:
    @staticmethod
    def default_path(sandbox=False):
        """Where the database lives; sandbox.zenodo.org gets its own.

        Record ids are per deployment, so one file for both would let a sandbox
        submission answer a production one (and vice versa) from a recid that
        means something else there.
        """
        state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        name = "submissions-sandbox.sqlite" if sandbox else "submissions.sqlite"
        return Path(state) / "xiv-publish" / name

    def __init__(self, path=None, sandbox=False):
        if path is None:
            path = self.default_path(sandbox=sandbox)
        self.path = Path(path)
        # Creating a database from nothing is indistinguishable from using one, and
        # after a loss that difference is the whole story: every paper becomes new, the
        # duplicate gate is empty, and every editor link is a 404.  Say it out loud.
        if not self.path.exists():
            print(f"note: creating a new submissions database at {self.path} "
                  "(nothing is known about earlier deposits)", file=sys.stderr)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._add_missing_columns()
        self._relax_pdf_uniqueness()
        self._backfill_decisions()
        self._import_json_index()

    def _add_missing_columns(self):
        """Columns added after a database was made; CREATE TABLE IF NOT EXISTS
        leaves an older file alone."""
        for table, column, kind in (
            ("papers", "submitted_url", "TEXT"),
            ("versions", "submitted_from", "TEXT"),
            ("versions", "authors", "TEXT"),
            ("versions", "abstract", "TEXT"),
            ("versions", "abstract_lines", "INTEGER"),
            ("versions", "abstract_truncated", "INTEGER"),
            ("versions", "retired_at", "TEXT"),
            ("versions", "retired_reason", "TEXT"),
            ("reviews", "submitter_email", "TEXT"),
            ("reviews", "meeting", "TEXT"),
            ("versions", "event", "TEXT"),
            ("reviews", "spam", "TEXT"),
            ("reviews", "spam_reasons", "TEXT"),
            ("reviews", "meeting_title", "TEXT"),
            ("email_certifications", "review_id", "INTEGER"),
            ("decisions", "reviewer", "TEXT"),
        ):
            present = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in present:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self.db.commit()

    def _backfill_decisions(self):
        """Give decisions taken before this table existed their history row.

        Without it, the first change of a decision made last week would look like the
        first decision ever taken, and the mail would not say what changed.
        """
        rows = self.db.execute(
            "SELECT r.id, r.decision, r.status, r.comment, r.decided_at FROM reviews r"
            " WHERE r.decided_at IS NOT NULL AND NOT EXISTS"
            " (SELECT 1 FROM decisions d WHERE d.review_id = r.id)").fetchall()
        for row in rows:
            self.db.execute(
                "INSERT INTO decisions (review_id, decision, status, comment, decided_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["decision"] or ("accept" if row["status"] == "accepted" else "reject"),
                 row["status"], row["comment"], row["decided_at"]))
        if rows:
            self.db.commit()

    def _relax_pdf_uniqueness(self):
        """Replace the table-level UNIQUE(paper_id, pdf_sha256) with a partial index.

        SQLite cannot drop a table constraint, so the table is rebuilt once.  Until
        this existed a re-deposit of a PDF whose record had been deleted failed with
        an IntegrityError that `submit` reported as a warning and carried on without:
        the record existed on Zenodo and nowhere else.
        """
        columns = [row["name"] for row in self.db.execute("PRAGMA table_info(versions)")]
        if "retired_at" not in columns:
            return
        ddl = (self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'versions'").fetchone()["sql"] or "")
        if "UNIQUE (paper_id, pdf_sha256)" not in " ".join(ddl.split()):
            # Already relaxed: just make sure the partial index is there.
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS versions_live_pdf"
                " ON versions(paper_id, pdf_sha256) WHERE retired_at IS NULL")
            self.db.commit()
            return
        self.db.executescript("""
            PRAGMA foreign_keys = OFF;
            BEGIN;
            CREATE TABLE versions_rebuilt (
                id            INTEGER PRIMARY KEY,
                paper_id      INTEGER NOT NULL REFERENCES papers(id),
                recid         INTEGER NOT NULL UNIQUE,
                doi           TEXT    NOT NULL,
                pdf_sha256    TEXT    NOT NULL,
                pdf_bytes     INTEGER,
                files         TEXT,
                submitted_from TEXT,
                authors       TEXT,
                abstract      TEXT,
                abstract_lines INTEGER,
                abstract_truncated INTEGER,
                retired_at    TEXT,
                retired_reason TEXT,
                submitted_at  TEXT    NOT NULL
            );
            INSERT INTO versions_rebuilt SELECT id, paper_id, recid, doi, pdf_sha256,
                pdf_bytes, files, submitted_from, authors, abstract, abstract_lines,
                abstract_truncated, retired_at, retired_reason, submitted_at
                FROM versions;
            DROP TABLE versions;
            ALTER TABLE versions_rebuilt RENAME TO versions;
            CREATE INDEX IF NOT EXISTS versions_by_paper ON versions(paper_id, id);
            CREATE UNIQUE INDEX IF NOT EXISTS versions_live_pdf
                ON versions(paper_id, pdf_sha256) WHERE retired_at IS NULL;
            COMMIT;
            PRAGMA foreign_keys = ON;
        """)
        self.db.commit()

    def close(self):
        self.db.close()

    # -- migration from the JSON index this replaced ------------------------

    def _import_json_index(self):
        legacy = self.path.with_name("deposits.json")
        if not legacy.exists():
            return
        with open(legacy, encoding="utf-8") as source:
            entries = json.load(source)
        imported = 0
        for key, entry in entries.items():
            if self.paper(key):
                continue
            cursor = self.db.execute(
                "INSERT INTO papers (key, git_url, title, conceptrecid, concept_doi,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (key, entry.get("git_url"), entry.get("title"),
                 entry.get("conceptrecid"), entry.get("concept_doi"), now()),
            )
            paper_id = cursor.lastrowid
            for version in entry.get("versions") or []:
                try:
                    self.db.execute(
                        "INSERT INTO versions (paper_id, recid, doi, pdf_sha256,"
                        " submitted_at) VALUES (?, ?, ?, ?, ?)",
                        (paper_id, version.get("recid"), version.get("doi"),
                         "unknown:" + str(version.get("recid")),
                         version.get("deposited") or now()),
                    )
                except sqlite3.IntegrityError:
                    continue
            imported += 1
        if imported:
            self.db.commit()

    # -- reading -----------------------------------------------------------

    def paper(self, key):
        row = self.db.execute("SELECT * FROM papers WHERE key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def find(self, keys):
        """The first paper filed under any of these keys, or None."""
        for key in keys:
            found = self.paper(key)
            if found:
                return found
        return None

    def version_with_sha(self, paper_id, sha256):
        """The deposited PDF with this hash, if its record still exists.

        A retired version must not answer this: the file may be identical, but the
        record that held it is gone, so "nothing to deposit" would be a lie.
        """
        row = self.db.execute(
            "SELECT * FROM versions WHERE paper_id = ? AND pdf_sha256 = ?"
            " AND retired_at IS NULL",
            (paper_id, sha256),
        ).fetchone()
        return dict(row) if row else None

    def versions(self, paper_id):
        rows = self.db.execute(
            "SELECT * FROM versions WHERE paper_id = ? ORDER BY id", (paper_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def latest_version(self, paper_id, *, live_only=True):
        """The newest version, by default only counting ones that still exist."""
        query = "SELECT * FROM versions WHERE paper_id = ?"
        if live_only:
            query += " AND retired_at IS NULL"
        row = self.db.execute(query + " ORDER BY id DESC LIMIT 1", (paper_id,)).fetchone()
        return dict(row) if row else None

    def history(self, paper_id):
        """What this paper has already been, in the terms a reviewer asks about.

        A resubmission is a fact about the store, not about the deposit that just
        happened: the caller needs to know how many versions existed *before* this
        one, when the paper was first deposited, and which DOI the previous PDF
        carries.
        """
        versions = [row for row in self.versions(paper_id) if not row["retired_at"]]
        latest = versions[-1] if versions else None
        return {
            "version_count": len(versions),
            "first_submitted_at": versions[0]["submitted_at"] if versions else None,
            "latest": (
                {
                    "recid": latest["recid"],
                    "doi": latest["doi"],
                    "submitted_at": latest["submitted_at"],
                    "pdf_sha256": latest["pdf_sha256"],
                }
                if latest
                else None
            ),
        }

    def version_count(self, paper_id, *, live_only=False):
        query = "SELECT count(*) AS n FROM versions WHERE paper_id = ?"
        if live_only:
            query += " AND retired_at IS NULL"
        return self.db.execute(query, (paper_id,)).fetchone()["n"]

    # -- a record that no longer exists ------------------------------------

    def retire_version(self, recid, reason=None):
        """Mark a version as gone on Zenodo.  Idempotent, and says what it did."""
        version = self.db.execute(
            "SELECT * FROM versions WHERE recid = ?", (recid,)
        ).fetchone()
        if version is None:
            raise KeyError(f"no deposited version with recid {recid}")
        if version["retired_at"]:
            return dict(version)
        self.db.execute(
            "UPDATE versions SET retired_at = ?, retired_reason = ? WHERE recid = ?",
            (now(), reason or "retired", recid),
        )
        self.db.commit()
        return dict(self.db.execute(
            "SELECT * FROM versions WHERE recid = ?", (recid,)).fetchone())

    def set_version_metadata(self, version_id, *, authors=None, abstract=None,
                             abstract_lines=None, abstract_truncated=None, event=None):
        """Fill in what a version should have said, when it was recorded without it.

        Covers two holes: versions deposited before the store kept authors and the
        abstract excerpt, and versions adopted from a record (which never had them).
        """
        self.db.execute(
            "UPDATE versions SET authors = coalesce(?, authors),"
            " abstract = coalesce(?, abstract),"
            " abstract_lines = coalesce(?, abstract_lines),"
            " abstract_truncated = coalesce(?, abstract_truncated),"
            " event = coalesce(?, event) WHERE id = ?",
            (json.dumps(authors) if authors is not None else None, abstract,
             abstract_lines,
             None if abstract_truncated is None else int(bool(abstract_truncated)),
             event, version_id))
        self.db.commit()
        row = self.db.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        return dict(row) if row else None

    def record_sha256(self, version_id, sha256):
        """Fill in a digest that was never recorded, measured from the record itself.

        Only for rows imported from the JSON index, which carry "unknown:<recid>":
        a version deposited since has had its digest from the start.
        """
        self.db.execute("UPDATE versions SET pdf_sha256 = ? WHERE id = ?", (sha256, version_id))
        self.db.commit()
        row = self.db.execute("SELECT * FROM versions WHERE id = ?", (version_id,)).fetchone()
        return dict(row) if row else None

    def all_versions(self):
        """Every version, retired ones included: what `reconcile` walks."""
        rows = self.db.execute("SELECT * FROM versions ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    # -- the journal's authors ----------------------------------------------

    def replace_authors(self, rows, updated_at=None):
        """Replace the cached author list.  It is somebody else's truth, so it is
        replaced rather than merged: an author who leaves the list should leave here."""
        stamp = updated_at or now()
        self.db.execute("DELETE FROM authors")
        self.db.executemany(
            "INSERT OR REPLACE INTO authors (orcid, name, name_key, preprints, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            [(row.get("orcid"), row["name"], name_key(row["name"]),
              row.get("preprints"), stamp) for row in rows])
        self.db.commit()
        return len(rows)

    def authors_count(self):
        return self.db.execute("SELECT count(*) AS n FROM authors").fetchone()["n"]

    def authors_updated_at(self):
        row = self.db.execute("SELECT max(updated_at) AS at FROM authors").fetchone()
        return row["at"] if row and row["at"] else None

    def known_author(self, name=None, orcid=None):
        """The journal's record for this person, or None.

        ORCID first: two people can share a name, and the same person can write their
        name three ways.  A name is matched after normalisation (case and punctuation
        removed) because "Núria Queralt-Rosinach" and "Nuria Queralt Rosinach" are one
        person.
        """
        if orcid:
            clean = str(orcid).strip().replace("https://orcid.org/", "")
            row = self.db.execute("SELECT * FROM authors WHERE orcid = ?", (clean,)).fetchone()
            if row:
                return dict(row)
        if name:
            row = self.db.execute(
                "SELECT * FROM authors WHERE name_key = ?", (name_key(name),)).fetchone()
            if row:
                return dict(row)
        return None

    # -- meetings -----------------------------------------------------------

    def replace_meetings(self, rows, updated_at=None):
        """Replace the cached list.  It is a copy of somebody else's file, so the whole
        table is replaced rather than merged: a meeting that disappears from the truth
        list should disappear from here too."""
        stamp = updated_at or now()
        self.db.execute("DELETE FROM meetings")
        self.db.executemany(
            "INSERT INTO meetings (tag, title, year, org_date, url, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [(row["tag"], row["title"], row.get("year"), row.get("org_date"),
              row.get("url"), stamp) for row in rows],
        )
        self.db.commit()
        return len(rows)

    def replace_meeting_aliases(self, rows, updated_at=None):
        """Rebuild the alias table from the list.  It is derived, so it is replaced
        wholesale: a spelling the list stops carrying stops resolving."""
        stamp = updated_at or now()
        self.db.execute("DELETE FROM meeting_aliases")
        self.db.executemany(
            "INSERT OR REPLACE INTO meeting_aliases (alias_key, tag, alias, source,"
            " updated_at) VALUES (?, ?, ?, ?, ?)", rows)
        self.db.commit()
        return len(rows)

    def meeting_for_alias(self, text):
        """The tag a written form names, or None.  Long form, short form, alias."""
        return self.meeting_alias(text)

    def meeting_alias(self, text):
        row = self.db.execute(
            "SELECT * FROM meeting_aliases WHERE alias_key = ?",
            (name_key(text),)).fetchone()
        return dict(row) if row else None

    def propose_meeting_alias(self, alias, tag):
        """Remember a spelling the list does not carry, as a proposal for it."""
        if not alias or not tag or self.meeting_alias(alias):
            return
        self.db.execute(
            "INSERT OR IGNORE INTO meeting_alias_proposals (alias_key, tag, alias,"
            " first_seen) VALUES (?, ?, ?, ?)", (name_key(alias), tag, alias, now()))
        self.db.commit()

    def meeting_alias_proposals(self):
        rows = self.db.execute(
            "SELECT * FROM meeting_alias_proposals ORDER BY tag, alias").fetchall()
        return [dict(row) for row in rows]

    def meetings(self):
        rows = self.db.execute(
            "SELECT * FROM meetings ORDER BY year DESC, tag").fetchall()
        return [dict(row) for row in rows]

    def meetings_updated_at(self):
        """When the cache was last refreshed, or None if it never was."""
        row = self.db.execute("SELECT max(updated_at) AS at FROM meetings").fetchone()
        return row["at"] if row and row["at"] else None

    def meeting(self, tag):
        row = self.db.execute("SELECT * FROM meetings WHERE tag = ?", (tag,)).fetchone()
        return dict(row) if row else None

    # -- reviews ------------------------------------------------------------

    def review_token(self, recid, token):
        """Create the review for a deposited version, or return the pending one.

        Re-asking must not mint a second token: the editorial board's mail is the
        only holder of the first, and two links to the same paper would let two
        editors decide it twice.  A decided review is returned as it is, so the
        caller can say so rather than pretending it started a new round.
        """
        version = self.db.execute(
            "SELECT * FROM versions WHERE recid = ?", (recid,)
        ).fetchone()
        if version is None:
            raise KeyError(f"no deposited version with recid {recid}")
        existing = self.db.execute(
            "SELECT * FROM reviews WHERE version_id = ?", (version["id"],)
        ).fetchone()
        if existing is not None:
            return dict(existing)
        self.db.execute(
            "INSERT INTO reviews (token, version_id, paper_id, recid, doi,"
            " concept_doi, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (token, version["id"], version["paper_id"], version["recid"],
             version["doi"], self.paper_by_id(version["paper_id"]).get("concept_doi"),
             now()),
        )
        self.db.commit()
        row = self.db.execute("SELECT * FROM reviews WHERE token = ?", (token,)).fetchone()
        return dict(row)

    def paper_by_id(self, paper_id):
        row = self.db.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        return dict(row) if row else {}

    def pending_review(self, recid, token="dry-run-token"):
        """What `review_token` would return, without writing anything.

        A dry run has to compose a message that names a token, and minting one to
        look at a message would create the very capability the message grants.
        """
        version = self.db.execute(
            "SELECT * FROM versions WHERE recid = ?", (recid,)
        ).fetchone()
        if version is None:
            raise KeyError(f"no deposited version with recid {recid}")
        existing = self.db.execute(
            "SELECT * FROM reviews WHERE version_id = ?", (version["id"],)
        ).fetchone()
        if existing is not None:
            return dict(existing)
        return {
            "id": None, "token": token, "version_id": version["id"],
            "paper_id": version["paper_id"], "recid": version["recid"],
            "doi": version["doi"], "concept_doi": None, "status": "pending",
            "created_at": None, "decided_at": None, "decision": None, "comment": None,
        }

    def review_by_id(self, review_id):
        row = self.db.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return dict(row) if row else None

    def review(self, token):
        row = self.db.execute("SELECT * FROM reviews WHERE token = ?", (token,)).fetchone()
        return dict(row) if row else None

    # -- addresses and their certification ------------------------------------
    #
    # Normalised, because "Pat@Example.org " and "pat@example.org" are one mailbox and a
    # certification of one is a certification of the other.

    def email(self, address):
        normalised = _normalise_address(address)
        if not normalised:
            return None
        row = self.db.execute("SELECT * FROM emails WHERE address = ?", (normalised,)).fetchone()
        if row:
            return dict(row)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        self.db.execute("INSERT INTO emails (address, created_at) VALUES (?, ?)",
                        (normalised, now))
        self.db.commit()
        return self.email(normalised)

    def email_certified(self, address):
        entry = self.email(address)
        return bool(entry and entry.get("certified_at"))

    def certification_link(self, address, *, days=30, review_id=None):
        """A fresh single-use token for this address, or None if it is already certified.

        None is the whole point: a certified address is never asked again, and the caller
        uses that to leave the paragraph out of the receipt.
        """
        entry = self.email(address)
        if entry is None or entry.get("certified_at"):
            return None
        token = new_token(32)
        now = datetime.datetime.now(datetime.timezone.utc)
        self.db.execute(
            """INSERT INTO email_certifications
                   (email_id, review_id, token_hash, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?)""",
            (entry["id"], review_id, _hash_token(token),
             now.isoformat(timespec="seconds"),
             (now + datetime.timedelta(days=days)).isoformat(timespec="seconds")))
        self.db.execute("UPDATE emails SET links_sent = links_sent + 1, last_link_sent_at = ? "
                        "WHERE id = ?", (now.isoformat(timespec="seconds"), entry["id"]))
        self.db.commit()
        return token

    def confirm_certification(self, token):
        """Answer {address, first_time, doi?} for a used token, or None.

        `first_time` is what keeps the board's mailbox quiet: a second click on a link that
        already worked certifies nothing new and mails nobody.
        """
        if not token:
            return None
        row = self.db.execute("SELECT * FROM email_certifications WHERE token_hash = ?",
                              (_hash_token(token),)).fetchone()
        if row is None:
            return None
        entry = self.db.execute("SELECT * FROM emails WHERE id = ?", (row["email_id"],)).fetchone()
        if entry is None:
            return None
        now = datetime.datetime.now(datetime.timezone.utc)
        if row["expires_at"] and datetime.datetime.fromisoformat(row["expires_at"]) < now:
            return None
        first_time = not entry["certified_at"]
        if first_time:
            self.db.execute("UPDATE emails SET certified_at = ? WHERE id = ?",
                            (now.isoformat(timespec="seconds"), entry["id"]))
        self.db.execute("UPDATE email_certifications SET used_at = ? WHERE id = ?",
                        (now.isoformat(timespec="seconds"), row["id"]))
        self.db.commit()
        return {"address": entry["address"], "first_time": first_time,
                "review_id": row["review_id"],
                "certified_at": (entry["certified_at"] or
                                 now.isoformat(timespec="seconds"))}

    def peek_certification(self, token):
        """What a link would do, without doing it: a page must be safe to open.

        Mail filters fetch every link in a message; if looking at a link certified an address,
        the certification would mean nothing.
        """
        if not token:
            return None
        row = self.db.execute("SELECT * FROM email_certifications WHERE token_hash = ?",
                              (_hash_token(token),)).fetchone()
        if row is None:
            return None
        # A used link is spent: the page may say so, but it certifies nothing new.
        if row["used_at"]:
            return {"valid": False, "used": True, "certified": True, "first_time": False}
        now = datetime.datetime.now(datetime.timezone.utc)
        try:
            expired = datetime.datetime.fromisoformat(row["expires_at"]) < now
        except (TypeError, ValueError):
            expired = False
        entry = self.db.execute("SELECT * FROM emails WHERE id = ?",
                                (row["email_id"],)).fetchone()
        return {"valid": not expired, "used": False,
                "certified": bool(entry and entry["certified_at"]),
                "first_time": not (entry and entry["certified_at"])}

    def reset_certification(self, address):
        """Forget that an address was confirmed.

        Needed more often than it sounds: a certification made in a test, a link forwarded to
        the wrong person, a mailbox that changed hands.  The address stays, the claim goes.
        """
        entry = self.email(address)
        if entry is None:
            return None
        self.db.execute("UPDATE emails SET certified_at = NULL WHERE id = ?", (entry["id"],))
        self.db.execute("UPDATE email_certifications SET used_at = COALESCE(used_at, ?) "
                        "WHERE email_id = ?", (now(), entry["id"]))
        self.db.commit()
        return self.email(address)

    def record_render(self, repository, seconds, outcome, *, started_at=None,
                      paper_id=None, pdf_bytes=None, pages=None, error=None):
        """Remember one render, so the next question about speed has evidence."""
        started_at = started_at or datetime.datetime.now(datetime.timezone.utc) \
            .isoformat(timespec="seconds")
        self.db.execute(
            """INSERT INTO renders (repository, started_at, seconds, outcome, paper_id,
                                    pdf_bytes, pages, error)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (repository, started_at, round(float(seconds), 1), outcome, paper_id,
             pdf_bytes, pages, error))
        self.db.commit()
        return self.last_render()

    def last_render(self, repository=None):
        """The most recent render, optionally only for one repository."""
        if repository:
            row = self.db.execute(
                "SELECT * FROM renders WHERE repository = ? ORDER BY id DESC LIMIT 1",
                (repository,)).fetchone()
        else:
            row = self.db.execute(
                "SELECT * FROM renders ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def review_for_doi(self, doi):
        row = self.db.execute("SELECT * FROM reviews WHERE doi = ?", (doi,)).fetchone()
        return dict(row) if row else None

    def set_review_contact(self, token, *, submitter_email=None, meeting=None,
                           meeting_title=None):
        """Record who submitted the paper, and which BioHackathon it belongs to.

        The title is stored beside the tag rather than looked up when a mail is built:
        the list it came from is somebody else's file, refreshed weekly, and a meeting
        can be renamed or dropped from it.  What the submitter chose is a fact about
        the submission, and it keeps its wording.
        """
        current = self.review(token)
        if current is None:
            raise KeyError("no review with that token")
        self.db.execute(
            "UPDATE reviews SET submitter_email = coalesce(?, submitter_email),"
            " meeting = coalesce(?, meeting),"
            " meeting_title = coalesce(?, meeting_title) WHERE token = ?",
            (submitter_email, meeting, meeting_title, token))
        self.db.commit()
        return self.review(token)

    def set_review_spam(self, token, verdict, reasons=None):
        """Record a spam assessment: 'yes', 'no' or 'maybe', and why."""
        current = self.review(token)
        if current is None:
            raise KeyError("no review with that token")
        self.db.execute(
            "UPDATE reviews SET spam = ?, spam_reasons = ? WHERE token = ?",
            (verdict, json.dumps(reasons or []), token))
        self.db.commit()
        return self.review(token)

    def decide_review(self, token, decision, comment=None, *, replace=False, reviewer=None):
        """Record an editorial decision, or replace the current one.

        The first decision is granted by the UPDATE ... WHERE status = 'pending', so
        two editors opening the same link at the same time cannot both write.  A later
        one needs `replace`, because changing a verdict is a different act from taking
        one: it is allowed -- a rejection is not permanent, and the board may accept
        after a revision or, having looked again, without one -- but it has to be
        asked for, and the earlier decision stays in `decisions` and in the mails.
        """
        if decision not in ("accept", "reject"):
            raise ValueError("decision must be 'accept' or 'reject'")
        status = "accepted" if decision == "accept" else "rejected"
        current = self.review(token)
        if current is None:
            raise KeyError("no review with that token")
        if current["status"] != "pending" and not replace:
            raise ValueError(f"this paper was already {current['status']}")
        if current["status"] != "pending":
            age = self.decision_age(current)
            if age is not None and age > datetime.timedelta(days=REDECIDE_DAYS):
                raise ValueError(
                    f"this decision is {age.days} days old, and a decision can only be "
                    f"changed within {REDECIDE_DAYS} days; a revised paper has to be "
                    "submitted as a new version, which is reviewed on its own")
        stamp = now()
        cursor = self.db.execute(
            "UPDATE reviews SET status = ?, decision = ?, comment = ?, decided_at = ?"
            " WHERE token = ? AND (status = 'pending' OR ?)",
            (status, decision, comment, stamp, token, int(bool(replace))),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"this paper was already {current['status']}")
        self.db.execute(
            "INSERT INTO decisions (review_id, decision, status, comment, decided_at, reviewer)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (current["id"], decision, status, comment, stamp,
             (reviewer or "").strip() or None),
        )
        self.db.commit()
        return self.review(token)

    def decision_age(self, review):
        """How long ago this review was decided, or None if it is still open."""
        if not review.get("decided_at"):
            return None
        try:
            decided = datetime.datetime.fromisoformat(
                str(review["decided_at"]).replace("Z", "+00:00"))
        except ValueError:
            return None
        if decided.tzinfo is None:
            decided = decided.replace(tzinfo=datetime.timezone.utc)
        return datetime.datetime.now(datetime.timezone.utc) - decided

    def can_redecide(self, review):
        """Whether the decision may still be changed, and why not if it may not."""
        if review["status"] == "pending":
            return False, "the review is still open"
        age = self.decision_age(review)
        if age is None:
            return True, None
        if age > datetime.timedelta(days=REDECIDE_DAYS):
            return False, (f"decided {age.days} days ago; a decision can be changed "
                           f"within {REDECIDE_DAYS} days, after which a revised paper "
                           "has to be a new version")
        return True, None

    def mark_spam(self, token, *, comment=None):
        """Reject a submission as spam, without a mail to anybody.

        A separate state from `rejected` because it means something different: no
        review happened, nobody is written to, and the record of it is for the board's
        own eyes.  It is still a *decision*, so the seven-day window applies and a
        misclick can be undone by accepting afterwards.
        """
        current = self.review(token)
        if current is None:
            raise KeyError("no review with that token")
        if current["status"] != "pending":
            raise ValueError(f"this paper was already {current['status']}")
        stamp = now()
        note = comment or "rejected as spam"
        self.db.execute(
            "UPDATE reviews SET status = 'spam', decision = 'reject', comment = ?,"
            " decided_at = ? WHERE token = ? AND status = 'pending'",
            (note, stamp, token))
        self.db.execute(
            "INSERT INTO decisions (review_id, decision, status, comment, decided_at)"
            " VALUES (?, 'reject', 'spam', ?, ?)", (current["id"], note, stamp))
        self.db.commit()
        return self.review(token)

    def last_decision(self, review_id):
        """The most recent decision and who made it, or None while the review is open."""
        row = self.db.execute(
            "SELECT decision, status, comment, decided_at, reviewer FROM decisions"
            " WHERE review_id = ? ORDER BY id DESC LIMIT 1", (review_id,)).fetchone()
        return dict(row) if row else None

    def decisions_for(self, review_id):
        rows = self.db.execute(
            "SELECT decision, status, comment, decided_at, reviewer FROM decisions"
            " WHERE review_id = ? ORDER BY id", (review_id,)).fetchall()
        return [dict(row) for row in rows]

    def to_json(self, review):
        """A review as the service and a mail both need it: no raw ids."""
        if review is None:
            return None
        paper = self.paper_by_id(review["paper_id"])
        out = dict(review)
        out["title"] = paper.get("title")
        out["submitter_email"] = review.get("submitter_email")
        out["meeting"] = review.get("meeting")
        out["spam"] = review.get("spam")
        out["spam_reasons"] = json.loads(review["spam_reasons"]) if review.get("spam_reasons") else []
        # The long form, as it was when the paper was submitted.  The cache is only a
        # fallback, for a review recorded before the title was stored.
        title = review.get("meeting_title")
        fallback = {} if title else (self.meeting(review.get("meeting") or "") or {})
        out["meeting_title"] = title or fallback.get("title")
        out["meeting_year"] = fallback.get("year")
        out["submitted_url"] = paper.get("submitted_url")
        out["git_url"] = paper.get("git_url")
        out["record"] = f"https://zenodo.org/records/{review['recid']}"
        out["record_pdf"] = f"https://zenodo.org/records/{review['recid']}/files/paper.pdf"
        out["doi_url"] = f"https://doi.org/{review['doi']}"
        version = self.db.execute(
            "SELECT * FROM versions WHERE id = ?", (review["version_id"],)
        ).fetchone()
        if version:
            out["submitted_at"] = version["submitted_at"]
            out["pdf_sha256"] = version["pdf_sha256"]
            stored_authors = json.loads(version["authors"]) if version["authors"] else []
            # Names for the prose of a mail, the detail for everything else: a stored
            # author may be a plain name (rows written before ORCIDs were kept) or a
            # mapping with one.
            out["authors_detail"] = stored_authors
            out["authors"] = [
                a.get("name") if isinstance(a, dict) else str(a) for a in stored_authors]
            # The ones with no ORCID: a reviewer can ask for them, and they can be added
            # to the record before publication.
            out["authors_without_orcid"] = [
                (a.get("name") if isinstance(a, dict) else str(a))
                for a in stored_authors
                if not (isinstance(a, dict) and (a.get("orcid") or "").strip())]
            out["event"] = version["event"] if "event" in version.keys() else None
            out["abstract"] = version["abstract"]
            out["abstract_lines"] = version["abstract_lines"]
            out["abstract_truncated"] = bool(version["abstract_truncated"])
            out["retired_at"] = version["retired_at"]
            out["retired_reason"] = version["retired_reason"]
            history = self.history(review["paper_id"])
            # Which version this is, counted from one, and what came before: the
            # wording "resubmission, version 4" is arithmetic on the store, not a
            # claim from whoever submitted.
            out["redecide_days"] = REDECIDE_DAYS
            may, why_not = self.can_redecide(review)
            out["can_redecide"] = may
            out["redecide_reason"] = why_not
            # Everything except the current decision: the last row is what the review
            # now says.  Comparing timestamps instead was a trap -- two decisions in the
            # same second looked like one.
            decisions = self.decisions_for(review["id"])
            out["previous_decisions"] = decisions[:-1]
            # When an acceptance is later reversed, the acceptance did not move: the
            # ledger file must keep the date it was accepted, or a withdrawal creates a
            # second file for one DOI.
            accepted_on = [row for row in decisions if row["status"] == "accepted"]
            out["first_accepted_at"] = accepted_on[0]["decided_at"] if accepted_on else None
            out["version_number"] = self.version_number(review["version_id"])
            out["version_count"] = history["version_count"]
            out["first_submitted_at"] = history["first_submitted_at"]
            previous = [
                row for row in self.versions(review["paper_id"])
                if row["id"] < review["version_id"]
            ]
            out["previous_doi"] = previous[-1]["doi"] if previous else None
        return out

    def version_number(self, version_id):
        """This version's position among the paper's *live* versions, from one.

        Retired versions are not counted: "version 7 of this record" when three of
        those seven have been deleted is a number no reader can reconcile with what
        they see on Zenodo, and it disagreed with the history for the same reason.
        """
        row = self.db.execute(
            "SELECT paper_id FROM versions WHERE id = ?", (version_id,)
        ).fetchone()
        if row is None:
            return None
        live = [v for v in self.versions(row["paper_id"]) if not v["retired_at"]]
        ids = [v["id"] for v in live]
        try:
            return ids.index(version_id) + 1
        except ValueError:
            # A retired version has no number among the living: fall back to its
            # place in the full history rather than claiming to be the first.
            everything = [v["id"] for v in self.versions(row["paper_id"])]
            return everything.index(version_id) + 1 if version_id in everything else None

    # -- writing -----------------------------------------------------------

    def record_paper(self, paper, *, conceptrecid, concept_doi, submitted_url=None, key=None):
        key = key or paper_key(submitted_url or paper.header.get("git_url"), paper.title)
        self.db.execute(
            "INSERT INTO papers (key, git_url, submitted_url, title, conceptrecid,"
            " concept_doi, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET conceptrecid = excluded.conceptrecid,"
            " concept_doi = excluded.concept_doi, title = excluded.title,"
            " submitted_url = coalesce(excluded.submitted_url, papers.submitted_url)",
            (key, paper.header.get("git_url"), submitted_url, paper.title,
             conceptrecid, concept_doi, now()),
        )
        self.db.commit()
        return self.paper(key)

    def record_version(self, paper_id, *, recid, doi, pdf_sha256, pdf_bytes=None,
                       files=None, submitted_from=None, authors=None, abstract=None,
                       abstract_lines=None, abstract_truncated=None, event=None):
        """Add a submitted PDF.  Raises sqlite3.IntegrityError if it is a repeat."""
        self.db.execute(
            "INSERT INTO versions (paper_id, recid, doi, pdf_sha256, pdf_bytes, files,"
            " submitted_from, authors, abstract, abstract_lines, abstract_truncated,"
            " submitted_at, event) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (paper_id, recid, doi, pdf_sha256, pdf_bytes,
             json.dumps(files) if files is not None else None, submitted_from,
             json.dumps(authors) if authors is not None else None,
             abstract, abstract_lines,
             None if abstract_truncated is None else int(bool(abstract_truncated)),
             now(), event),
        )
        self.db.commit()
        return self.version_with_sha(paper_id, pdf_sha256)
