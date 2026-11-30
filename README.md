# xiv-publish

A next generation publishing system for [BioHackrXiv](https://biohackrxiv.org/)
publications. It is written for biohackrxiv.org; the same machinery is meant to
be generalisable to other publishing systems, so the BioHackrXiv-specific parts
should stay in configuration and templates rather than in the core.

**Status: the deposit path, the review flow, the OSF migration and the ledger work; the
index and the OAI feed do not exist yet.**  Implemented in `xiv_publish/`: read a paper, decide
from a local database whether it is new, render its concept DOI into the PDF, upload
the PDF and its sources, publish, and refuse to deposit a PDF that has not changed;
mint an editor's token, ask the board to review it and tell the submitter it is in
review; record a decision once or change it within seven days, with the verdict going to
each party in its own words and never to both at once; close junk in one click without
telling anybody; cache the BioHackathon list weekly so a form can offer it; write one
JSON-LD record per acceptance into the ledger repository and push it; migrate the
OSF-era publications with their PDFs checked against their posts; and repair the
versions whose Zenodo records have been deleted, or whose authors and abstract the
store never learned.  Not implemented: the `/oai` feed for Europe PMC, the index update as a
transactional outbox, and the Europe PMC application.  The rest of this file records what
the system is for and what the existing pieces already do, so that the design
starts from the code we have rather than from a blank page.

![the workflow](doc/UML/workflow.svg)

`doc/UML/` holds the Graphviz sources (`workflow.dot` for the whole path,
`review.dot` for the review's states), the generated `.svg` and `.png`, and a
`Makefile` that regenerates them.

## Background

A BioHackrXiv publication is a git repository containing `paper.md` with a YAML
header, plus `paper.bib` and any images. The header is the single source of truth
for the paper: title, authors with ORCIDs, affiliations with ROR ids and indices,
tags, event, date and the CiTO bibliography. The current stack is four
repositories:

| repository                                           | role                                  |
|:----------------------------------------------------|:--------------------------------------|
| `preview.biohackrxiv.org`                            | the preview service (Sinatra + nginx) |
| `bhxiv-gen-pdf`                                      | the renderer (pandoc + LaTeX)         |
| `bhxiv-metadata`                                     | the catalogue (JSON-LD, RDF)          |
| `bhxiv-publication-template`, `submission-templates` | the skeletons authors copy            |

* `preview.biohackrxiv.org` — `POST /gen-pdf` takes an uploaded zip or a
  repository URL, stages it under `/tmp/<uuid>`, finds `**/paper.md`, renders it
  and redirects to the PDF, which nginx serves from `public/papers`.  It also
  renders one example at boot as a self-test.
* `bhxiv-gen-pdf` — `bin/gen-pdf [--debug] [--doi DOI] DIR [OUT.pdf]` parses the
  YAML header through `lib/bhxiv/markdown`, turns a malformed header into a
  readable error, and renders with pandoc, the LaTeX template, the CSL style and
  the CiTO Lua filters in `resources/biohackrxiv/`.
* `bhxiv-metadata` — `bin/biohackr2json-ld.rb` turns headers into JSON-LD,
  `bin/biohackr2rdf.rb` into RDF/TTL, `etc/{events,papers}.yaml` are the
  catalogues, `papers/` caches every `paper.md`, and `web/` serves a small JSON
  API.
* the two template repositories are what an author starts from; the publication
  template ships a GitHub workflow that builds the PDF in CI.

Three properties of that stack are what a next generation system has to keep:

- **The paper repository is the unit of submission.** There is no upload form
  with fields; the header of `paper.md` carries everything, and one repository
  holds at most one paper.
- **Every output derives from that one header.** The PDF, the JSON-LD and the
  RDF are three views of the same metadata, and a header that is valid for one
  is valid for all — which is why the validation lives in one place
  (`bhxiv-gen-pdf/lib/bhxiv/markdown`) and must not be duplicated.
- **Rendering is expensive.** A pandoc + LaTeX + citeproc run per request, in an
  environment carrying a TeX distribution, is the main limit of the present
  design: workdirs leak under `/tmp`, output is never garbage-collected out of
  `public/papers`, and the request waits for the whole run.

## What this repository is for

To be a publishing system rather than a preview service: to render and validate
publications, to keep a stable record of what was published and when, to expose
the metadata in machine-readable form, and to do so for BioHackrXiv in a way
that a second venue could adopt without forking.

It also carries the **transport**: the part that takes a finished publication and
deposits it somewhere permanent — Zenodo first, other archives after that. That
is the piece the current stack does not have at all: today a PDF is generated and
served, and nothing is deposited, versioned or cited.

It does **not** replace the repositories above; they stay in use.
`bhxiv-gen-pdf` remains the renderer and the owner of header validation,
`bhxiv-metadata` remains the catalogue and the source of JSON-LD and RDF,
`preview.biohackrxiv.org` remains the service authors know, and the template
repositories remain the skeletons they copy. What is new here is the layer that
ties them together — one entry point for a submission, a record of what was
published that survives a re-render, and enough separation that a second
BioHackrXiv-like venue is configuration rather than a fork. Anything that would
only work by rewriting the generators belongs in one of those repositories, not
in this one.

## Decisions taken

- **Python** for the implementation.
- **AGPL-3.0-or-later** as the licence; the stack it ties together is a network
  service, which is what the AGPL covers and the GPL does not.
- **The `bhxiv-*` and `preview.biohackrxiv.org` repositories stay in use** — this
  repository composes them, it does not absorb them.

## Open questions

Recorded here because they decide the shape of the code, and none of them is
settled yet:

- **One service or a library plus a worker?** The synchronous request that
  renders a PDF is the thing that does not scale; a queue changes the API, the
  storage of results and the feedback to the author.
- **What is venue-specific?** Event names, templates, CSL styles, logos and
  header requirements differ per venue; the boundary between "configuration and
  templates" and "core" is the whole generalisation question.
- **How are records kept?** Partly answered: the transport keeps a SQLite
  database of papers and submitted versions, keyed by the paper's `git_url` and
  title, with the PDF checksum as the gate. What is still open is whether that
  belongs to the service rather than to the transport, how a record that was
  deposited outside BioHackrXiv is adopted, and what a *retitled* paper is — a
  different key, so a different record, which is honest but not always what an
  author means.
- **Does RDF stay?** JSON-LD is what the web front end consumes; the RDF/TTL
  output is only as used as its consumers.
- **How does Python reach the renderer?** Settled for now in favour of the
  process boundary: the transport calls `gen-pdf` (see `--render`), which keeps
  one implementation of the header checks and the LaTeX/CiTO pipeline. It also
  keeps a Ruby-and-texlive runtime next to the Python one, which is the price.
  A rewrite in Python remains possible but would have to reproduce the header
  quality checks and the filters before it is worth discussing.

## The transport, so far

`xiv-publish` is a command, the way `bhxiv-gen-pdf`'s `gen-pdf` is one.  The
preview service runs it and reads the JSON it prints, so the web application
needs to know nothing about Python, this package or the Zenodo API.

```
$ export ZENODO_TOKEN=...                   # personal access token, deposit:write
$ xiv-publish submit PAPER_DIR --repo-url https://github.com/me/my-paper --json
```

`submit` decides everything: a first submission creates a record, a later one
publishes a new version of the same record, and an identical PDF is answered
without touching the network.  It prints a JSON object on stdout and its
progress on stderr, because a caller parses stdout:

```json
{
  "action": "version",
  "record": "https://zenodo.org/records/24492518",
  "recid": 24492518,
  "conceptrecid": 24466632,
  "concept_doi": "10.5281/zenodo.24466632",
  "doi": "10.5281/zenodo.24492518",
  "sha256": "3fe31cb0…",
  "files": ["paper.pdf", "~contrib/paper.md", "…"]
}
```

`action` is `create`, `version`, or `unchanged` — the last one when this exact
PDF is already deposited, which is the answer a second click gets.

`--repo-url` is the address the paper was **submitted** from, and it is the
authoritative one: it is what the submitter actually handed over, where the
`git_url` in the paper's own header is a claim the author can leave stale (the
bundled example points at the generator, not at any paper repository).  It is
recorded with the version, so the database can always say where a deposit came
from, and it is the first key a later submission is looked up by.  The header's
`git_url` remains a fallback key, so a paper that arrives by another route is
still recognised instead of becoming a second record.  `--source` labels a
submission that is not from a repository at all (a zip, a working directory).

The verbs for working by hand are the ones that came first, and they still exist
because a draft is the place to look at a record before it is public:

```
$ xiv-publish draft PAPER_DIR --dry-run                  # the metadata, no API calls
$ xiv-publish draft PAPER_DIR --render                   # draft + PDF with its DOI
$ xiv-publish draft PAPER_DIR --render --delete 24463126  # start again, drop the old draft
$ xiv-publish publish DEPOSITION_ID                      # publish that draft
$ xiv-publish show DEPOSITION_ID                         # the deposition as JSON
$ xiv-publish delete DEPOSITION_ID …                     # drafts only
$ xiv-publish --sandbox submit PAPER_DIR                 # sandbox.zenodo.org
```

And the review half, which the service calls:

```
$ xiv-publish review-request RECID --base-url URL \
      --submitter ADDR --meeting TAG                     # the link, the address, the meeting
$ xiv-publish review-decide TOKEN accept --comment "…"   # record it; both parties are told
$ xiv-publish review-decide TOKEN accept --replace …     # change an earlier verdict (7 days)
$ xiv-publish review-mark-spam TOKEN                     # close it, write to nobody
$ xiv-publish meetings [--all|--refresh]                  # the BioHackathon list, cached weekly
$ xiv-publish ledger append TOKEN --ledger REPO --push   # (re)write the ledger record
$ xiv-publish ledger import --from-json FILE --ledger REPO  # write one gathered elsewhere
$ xiv-publish audit [--record-sha256]                    # does the record say what we think?
$ xiv-publish reconcile --ledger REPO --push             # retire records Zenodo has deleted
$ xiv-publish backfill [--recid N]                       # authors + abstract from the record
$ xiv-publish adopt RECID --repo-url URL                 # repair a deposit the store missed
$ xiv-publish retag --from-paper DIR                     # the meeting into the deposit keywords
```

### What a deposit contains

`paper.pdf` at the top level and everything else under `~contrib/`:

```
paper.pdf                      316162 bytes
~contrib/paper.md               12222 bytes
~contrib/paper.bib               6165 bytes
~contrib/logic-programming.png  36396 bytes
~contrib/test.svg               80555 bytes
```

A record that holds only a PDF cannot be checked or rebuilt, so the sources go
in too: `paper.md`, the bibliography the header names, the images the markdown
uses, and image files sitting next to `paper.md`.  `--no-source` uploads the PDF
alone.

The odd directory name is mechanical.  The landing page a DOI resolves to lists
the files as sorted strings and **previews the first one**, so the sources
directory has to sort after `paper.pdf` or the preview becomes whichever image
the paper happens to contain.  Sorting is by code point and the first character
decides: `.` is 46, `+` 43, `@` 64, `_` 95, `c` 99 — all before `p` (112) —
while `~` is 126.  Of the characters after `p` only `{`, `|`, `}` and `~` are not
letters, and `~` is the only one that needs no percent-encoding in a URL
(RFC 3986 leaves it unreserved), so `~contrib/` it is.  `contrib/`, `_contrib/`
and `.contrib/` all sort first and all left the PNG on the landing page.
Zenodo's `files.default_preview` is the field meant to settle this, but this
deployment accepts it without validating it (a filename that does not exist is
taken without complaint) and then ignores it.

Files are declared in one call through the InvenioRDM files API
(`/api/records/<id>/draft/files`), because the older bucket endpoint cannot take
a key with a directory in it at all — `PUT <bucket>/contrib/paper.md` answers
404 — and because the declaration order is what the listing keeps.

### State: one SQLite file, and a checksum for a gate

`$XDG_STATE_HOME/xiv-publish/submissions.sqlite` — and a separate
`submissions-sandbox.sqlite` when talking to sandbox.zenodo.org, because record
ids are per deployment — never in a repository, with two tables:

```
papers     key (sha256 of the authoritative URL + title | UNIQUE), the git_url
           from the header, the URL it was submitted from, the title, the
           concept recid, the concept DOI that never changes, created_at
versions   paper_id, recid | UNIQUE, version DOI, pdf_sha256 | UNIQUE with
           paper_id, byte size, the file keys, submitted_from, submitted_at
```

Identity is the URL plus the title, so a paper's record follows it as long as one
of them holds: `submit` looks the paper up under the submitted URL first and the
header's `git_url` second, and a retitled paper is a different key — honest, since
nothing downstream can tell that it is the same paper.

Zenodo cannot answer "does this paper already have a record" — the deposit API
knows records, not papers, and searching by title would be a guess about
somebody else's metadata — so this file is the only thing that knows.

**Only a changed PDF is deposited.**  `submit` renders the paper, hashes the PDF
and asks the store first; an unchanged one is answered from the database without
a single call to Zenodo.  The guarantee is `UNIQUE(paper_id, pdf_sha256)`: two
processes racing on the same file cannot both insert, and the loser sees an
`IntegrityError` instead of a duplicate version.

**There are no locks.**  SQLite serialises its own writers, WAL lets the web
application read while a submission is in flight, and the constraint above is
what prevents duplicates — an advisory lock around a network call would only
make the wait longer.

For that gate to mean anything the PDF has to be reproducible, which it was not:
pdfTeX stamps `/CreationDate`, `/ModDate` and a trailer `/ID` from the clock, and
records the temporary file name of every included image.  `bhxiv-gen-pdf` now
takes the date from the paper's own header, sets `SOURCE_DATE_EPOCH`, suppresses
the `/PTEX.*` entries and lets pdfTeX derive the `/ID` from the content, so the
same paper and DOI give byte-identical PDFs on any day, in any directory, from
any build.  A different paper or DOI gives a different checksum; so does a
change to the renderer, which reads as a new version and is the honest answer.

### Where this state belongs

Recorded because it is a decision rather than an accident: the database sits in
the *transport* today, so the tool remembers something and a command-line run
shares the service's history (with `--store` as the only way to separate two
callers).  The intended split is the other way round — the preview service owns
the database and tells the tool what it needs to know (which concept record,
which recids, which checksums), leaving `xiv-publish` a function of its
arguments with no state of its own.

What keeps part of the gate in the tool even then is that only the tool renders
the PDF that will actually be deposited (the preview the service holds has no DOI
in it), so only the tool can say what its checksum is.  The comparison can still
live with the caller: it passes the checksums already deposited and the tool
answers "unchanged" without touching Zenodo.

### Publishing, versions and the DOI

**Publishing** is the one call that leaves a mark: it registers the DOI with
DataCite and makes the record public, so `doi.org` starts resolving.  Zenodo
allows deleting the record again for 30 days, but only through its web
interface — the API has no delete for a published record, and the edit window it
does offer locks the files rather than unlocking them.  After that, removing a
record takes a support request.

**A re-deposit is a version, and a version renames the identifier.**  A
published record's files cannot be changed, so `submit` opens
`POST /api/records/<recid>/versions`, which keeps the concept record and mints a
new version DOI on publish.  Which is why the DOI printed in the PDF is the
**concept** one, `10.5281/zenodo.<conceptrecid>`: it is known as soon as the
draft exists and never changes, so a re-deposit cannot leave a PDF citing a
superseded identifier.  The version DOI belongs in the record, not on the paper.

The order matters: for a new paper the draft comes first (its `conceptrecid` is
what the DOI is made of), then `gen-pdf --doi <concept DOI>` renders it, then the
files go up, then it is published.  For a known paper the concept DOI is in the
store, so the PDF can be rendered and hashed before anything is sent to Zenodo —
which is what makes the unchanged case free.  A reserved DOI is not registered
until the record is published, so `doi.org` answers 404 for it and a draft can
still be deleted: do not print a DOI into a PDF you may throw away.

`publish` of an already published record answers 404 from the deposit endpoint,
which is reported as "already published" rather than as an error.  The endpoint
also drops the connection now and then while the publish it accepted goes ahead,
so `publish_deposition()` retries and re-reads the deposition before trying
again.

### Modules

* `xiv_publish/paper.py` reads `PAPER_DIR/paper.md`, the same YAML header
  `bhxiv-gen-pdf` renders from, and maps it to deposit metadata: title, creators
  (with ORCIDs and affiliations), keywords from the tags, publication date, the
  opening prose as the description, the event as notes and `git_url` as a
  related identifier.  Fields the header does not carry are left out rather than
  guessed.  It also names the source files and their `~contrib/` keys.
* `xiv_publish/zenodo.py` is the deposit API: create a draft, upload files,
  edit metadata, open a version, publish, delete, and reserve DOIs.  The token
  comes from `$ZENODO_TOKEN` and never from an argument — a command line is
  visible in `ps` to every user on the box.
* `xiv_publish/store.py` is the submissions database described above: papers,
  versions, reviews (token, submitter, meeting), every decision ever taken on a
  review, and the cached BioHackathon list.
* `xiv_publish/meetings.py` fetches bhxiv-index's `_data/meetings.yml` and keeps it
  in the database, refreshed weekly, with the meeting's date and the time each entry
  was fetched.  A submission may only name one from the last three years, or the
  sentinel `unknown` — never free text, which would be a typo nobody could match.
* `xiv_publish/notices.py` is the wording of the four mails: the request to the
  board (with a one-click spam link), the submitter's receipt, and the decision as
  each party reads it.  Different audiences, different messages, never one message
  with both on it.
* `xiv_publish/ledger.py` writes the JSON-LD record of an acceptance and verifies a
  ledger repository: one file per accepted version, named for its acceptance date and
  DOI, with the vocabulary in a context the repository carries a copy of.
* `xiv_publish/audit.py` reads a deposit back: does the record exist, are the bytes
  the ones whose digest we hold, and does the PDF print the concept DOI we recorded.
* `xiv_publish/mail.py` is the SMTP client — submission to the mail server on 587,
  STARTTLS against a pinned certificate, and the relay that signs the message.
* `xiv_publish/__main__.py` is the command line, and `bin/xiv-publish` is what a
  caller runs.

### Not done yet

* **The OAI-PMH feed and the index update**: the ledger's `index.json` is generated by
  CI, and `bhxiv-index` does not read it yet.  The order is ledger → index → `/oai` →
  Europe PMC, and only the first two exist.
* **A queue for the decision mails**: a decision is recorded and then mailed in the same
  request, so a mail server that is down means a decision that nobody was told about
  until someone notices.  The outbox `doc/zenodo-git-flow.md` describes is not built.
* **Authors with their own token.**  Today whoever can reach the preview service
  deposits into the account whose token the service runs with.  Letting authors
  deposit into their own account is an authentication problem (their token, or
  OAuth), not a deposit one.
* **Versions of a record that was published elsewhere**, a retention policy for
  the store and for the preview service's staging directories, a queue, and the
  service the open questions below describe.

The design this is converging on — the Zenodo record, the accepted-list
repository, the index that consumes it, Europe PMC, recovery — is written down in
[doc/zenodo-git-flow.md](doc/zenodo-git-flow.md), including what exists and what
does not.

## Development

The development environment is GNU Guix. The shared profile at
`~/tmp/ai-root/.guix-profile` already provides python 3.12, pandoc, texlive,
typst, unzip and universal-ctags:

```sh
export PATH=$PATH:$HOME/tmp/ai-root/.guix-profile/bin
```

Run it from a checkout without installing anything:

```sh
./bin/xiv-publish submit PAPER_DIR --dry-run     # needs python3 + pyyaml on PATH
```

`submit` and `draft --render` call `gen-pdf` from `PATH`, so a working renderer
is needed for those; `--pdf` skips rendering.  The previewer's Guix profile
installs this package next to `gen-pdf`, `pandoc` and `pdflatex`:

```sh
guix package -p ~/.local/share/preview/profile -f ../preview.biohackrxiv.org/guix.scm
export PATH=$HOME/.local/share/preview/profile/bin:$PATH
```

While this repository has no remote, that profile is built with
`--with-source=xiv-publish=$PWD` — otherwise the pinned `xiv-publish` package
(from wherever it is published) would be the one that runs.  `--gen-pdf PATH`
points the transport at a different renderer build, which is how a change to
`bhxiv-gen-pdf` is tried before it is released.

Reasoning and history for this repository are kept in `ai-memory.sqlite`
(gitignored, local) — see `ai-memory -C . list`, `ai-memory -C . why SYMBOL`.
That store is the record of why the design looks the way it does; the commits
and this README only say what it is.

## Licence

GNU Affero General Public License, version 3 or later; see [LICENSE](LICENSE).
