# xiv-publish

A next generation publishing system for [BioHackrXiv](https://biohackrxiv.org/)
publications. It is written for biohackrxiv.org; the same machinery is meant to
be generalisable to other publishing systems, so the BioHackrXiv-specific parts
should stay in configuration and templates rather than in the core.

**Status: the transport works; the publishing service does not exist yet.** What
is implemented (in Python, `xiv_publish/`) is the deposit path: read a paper,
create a Zenodo draft, render its DOI into the PDF, upload the PDF and the
sources, and publish. What is not implemented is the service the README's open
questions describe. The rest of this file records what the system is for and
what the existing pieces already do, so that the design starts from the code we
have rather than from a blank page.

## Background

A BioHackrXiv publication is a git repository containing `paper.md` with a YAML
header, plus `paper.bib` and any images. The header is the single source of truth
for the paper: title, authors with ORCIDs, affiliations with ROR ids and indices,
tags, event, date and the CiTO bibliography. The current stack is four
repositories:

| repository | what it does |
|---|---|
| [`preview.biohackrxiv.org`](../preview.biohackrxiv.org) | the preview service: `POST /gen-pdf` takes an uploaded zip or a repository URL, stages it under `/tmp/<uuid>`, finds `**/paper.md`, renders it and redirects to `/papers/<uuid>/paper.pdf`, which nginx serves from `public/papers`. Also runs one self-test at boot. |
| [`bhxiv-gen-pdf`](../bhxiv-gen-pdf) | the renderer: `bin/gen-pdf [--debug] DIR [OUT.pdf]` parses the YAML header through `lib/bhxiv/markdown`, applies the quality checks that turn a malformed header into a readable error, and renders with pandoc + LaTeX using `resources/biohackrxiv/` (LaTeX template, CSL styles, CiTO Lua filters). |
| [`bhxiv-metadata`](../bhxiv-metadata) | metadata: `bin/biohackr2json-ld.rb` turns `paper.md` headers into JSON-LD, `bin/biohackr2rdf.rb` into RDF/TTL, `etc/{events,papers}.yaml` are the catalogues, and `web/` serves a small JSON API. |
| [`bhxiv-publication-template`](../bhxiv-publication-template), [`submission-templates`](../submission-templates) | the skeleton repositories authors copy; the template ships a GitHub workflow that builds the PDF in CI. |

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
- **How are records kept?** Today `bhxiv-metadata` caches every `paper.md` and
  `preview.biohackrxiv.org` keeps every PDF it ever generated, neither with an
  identifier that is stable across a re-render. A publishing system needs that
  identifier, and needs to know what a re-render means.
- **Does RDF stay?** JSON-LD is what the web front end consumes; the RDF/TTL
  output is only as used as its consumers.
- **How does Python reach the renderer?** Settled for now in favour of the
  process boundary: the transport calls `gen-pdf` (see `--render`), which keeps
  one implementation of the header checks and the LaTeX/CiTO pipeline. It also
  keeps a Ruby-and-texlive runtime next to the Python one, which is the price.
  A rewrite in Python remains possible but would have to reproduce the header
  quality checks and the filters before it is worth discussing.

## The transport, so far

`xiv_publish/` holds the first piece: a paper goes into a Zenodo **draft**,
which can then be published. Publishing registers a DataCite DOI and nothing
removes it again except Zenodo's own 30-day window, so it never happens unless
it is asked for.

```
$ export ZENODO_TOKEN=...          # personal access token, deposit:write
$ python -m xiv_publish draft PAPER_DIR --pdf paper.pdf --dry-run   # see the metadata
$ python -m xiv_publish draft PAPER_DIR --pdf paper.pdf             # upload an existing PDF
$ python -m xiv_publish draft PAPER_DIR --render                    # render it with its DOI
$ python -m xiv_publish draft PAPER_DIR --render --delete 24463126  # drop the old draft, start again
created draft 24463126: https://zenodo.org/deposit/24463126
reserved DOI (not registered until published): 10.5281/zenodo.24463126
rendering: gen-pdf --doi 10.5281/zenodo.24463126 PAPER_DIR /tmp/xiv-publish-…/paper.pdf
uploaded paper.pdf: 316162 bytes
$ python -m xiv_publish publish 24466633                            # registers the DOI
published 24466633: https://zenodo.org/records/24466633
DOI 10.5281/zenodo.24466633 -> https://doi.org/10.5281/zenodo.24466633
concept DOI 10.5281/zenodo.24466632 -> https://doi.org/10.5281/zenodo.24466632
$ python -m xiv_publish show 24466633
$ python -m xiv_publish delete 24463126
$ python -m xiv_publish --sandbox draft ...                        # sandbox.zenodo.org
```

A deposit carries the paper's sources too, not only the PDF: `paper.md`, the
bibliography the header names, and the images the markdown uses (plus image
files sitting next to `paper.md`) — a record that holds only a PDF cannot be
checked or rebuilt.  `--no-source` uploads the PDF alone.

The layout is `paper.pdf` at the top level and everything else under `~contrib/`:

```
paper.pdf                       316162 bytes
~contrib/paper.md                12222 bytes
~contrib/paper.bib                6165 bytes
~contrib/logic-programming.png   36396 bytes
~contrib/test.svg                80555 bytes
```

The odd name is mechanical.  The landing page a DOI resolves to lists the files
as sorted strings and **previews the first one**, so the sources directory has to
sort after `paper.pdf` or the preview becomes whichever image the paper happens
to contain.  Sorting is by code point, and the first character decides:
`.` is 46, `+` 43, `@` 64, `_` 95, `c` 99 — all before `p` (112) — while `~`
is 126.  Of the characters after `p` only `{`, `|`, `}` and `~` are not
letters, and `~` is the only one that needs no percent-encoding in a URL
(RFC 3986 leaves it unreserved), so `~contrib/` it is.  `contrib/`, `_contrib/`
and `.contrib/` all sort first and all left the PNG on the landing page.

Zenodo's `files.default_preview` is the field meant to settle this, but this
deployment accepts it without validating it (a filename that does not exist is
taken without complaint) and then ignores it.

`submit` is the verb the preview service calls, and it is where the state lives:

* **One SQLite file** at `$XDG_STATE_HOME/xiv-publish/submissions.sqlite` (never
  in a repository) with two tables — `papers` (one row per `git_url` + title,
  carrying the concept record and the concept DOI) and `versions` (one row per
  submitted PDF: recid, version DOI, SHA-256, when).  Zenodo cannot answer "does
  this paper have a record", so this is the only thing that knows.
* **Only a changed PDF is deposited.** `UNIQUE(paper_id, pdf_sha256)` makes that
  a property of the database rather than a check somebody remembers: an
  unchanged PDF is answered from the store without a single call to Zenodo, and
  two processes submitting the same file cannot both win.
* **No locks.** SQLite serialises its own writers, WAL lets the web application
  read while a submission is in flight, and the constraints above are what
  prevents duplicates — an advisory lock around a network call would only make
  the wait longer.

For that gate to mean anything the PDF has to be reproducible, which it was not:
pdfTeX stamps `/CreationDate`, `/ModDate` and a trailer `/ID` from the clock and
records the temporary file name of every included image.  `bhxiv-gen-pdf` now
sets `SOURCE_DATE_EPOCH` from the paper's own `date:` header, suppresses the
`/PTEX.*` entries and lets pdfTeX derive the `/ID` from the content, so the same
paper and DOI give byte-identical PDFs on any day, in any directory — and a
different paper or DOI gives a different checksum.  A renderer change also
changes the checksum, so it reads as a new version, which is the honest answer.

Files are declared in one call through the InvenioRDM files API
(`/api/records/<id>/draft/files`), because the older bucket endpoint cannot take
a key with a directory in it at all — `PUT <bucket>/contrib/paper.md` answers
404.

`--delete ID` (repeatable) removes a draft in the same run, which is how you
start again after a first attempt; `python -m xiv_publish delete ID …` does it
on its own.

**Publishing** is the one call that leaves a mark: `publish ID` (or `draft
… --publish`) registers the DOI with DataCite and the record becomes public, so
`doi.org` starts resolving.  Zenodo allows deleting the record again for 30
days, but through its web interface — the API has no delete for a published
record.  After that, only metadata changes through the API, and removing a
record takes a support request.  `publish` is idempotent in the sense that
publishing an already published record says so instead of failing; it is not
idempotent in the sense of being safe to call blind, because a second *version*
is a different operation entirely.

`--render` is the order that matters: the DOI exists only once the draft does,
so the draft is created first, its reserved DOI is rendered into the PDF by
`gen-pdf --doi …` (bhxiv-gen-pdf), and that PDF is uploaded.  The record's DOI
is then printed on the paper it belongs to.  Re-running with `--deposition ID
--render` re-renders and replaces the file, keeping the DOI, which is tied to
the draft.  A reserved DOI is not registered with DataCite until the record is
published, so `doi.org` answers 404 for it and a draft can still be deleted —
do not print a DOI into a PDF you may throw away.

What it does:

* `xiv_publish/paper.py` reads `PAPER_DIR/paper.md`, the same YAML header
  `bhxiv-gen-pdf` renders from, and maps it to deposit metadata: title,
  creators (with ORCIDs and affiliations), keywords from the tags, publication
  date, the opening prose as the description, the event as notes and `git_url`
  as a related identifier.  Fields the header does not carry are left out
  rather than guessed.
* `xiv_publish/zenodo.py` is the deposit API: create a draft, upload files,
  edit metadata, publish, delete.  The token comes from `$ZENODO_TOKEN` and
  never from an argument — a command line is visible in `ps` to every user on
  the box.

Not done yet: versions (a re-render after publication must become one), a local
record of what was deposited and when, the queue and the service the open
questions describe, and any venue other than BioHackrXiv.

## Development

The development environment is GNU Guix. The shared profile at
`~/tmp/ai-root/.guix-profile` already provides python 3.12, pandoc, texlive,
typst, unzip and universal-ctags:

```sh
export PATH=$PATH:$HOME/tmp/ai-root/.guix-profile/bin
```

The Ruby side (`bhxiv-gen-pdf`, `preview.biohackrxiv.org`) is reached through
`gen-pdf` on `PATH`.  For a build that has the DOI support, the previewer's Guix
profile does:

```sh
guix package -p ~/.local/share/preview/profile \
     -f ../preview.biohackrxiv.org/guix.scm
export PATH=$HOME/.local/share/preview/profile/bin:$PATH   # gen-pdf, pandoc, pdflatex
```

`--gen-pdf PATH` points `draft` at a different build, which is how a renderer
change is tried before it is released.

Reasoning and history for this repository are kept in `ai-memory.sqlite`
(gitignored, local) — see `ai-memory -C . list`, `ai-memory -C . why SYMBOL`.
That store is the record of why the design looks the way it does; the commits
and this README only say what it is.

## Licence

GNU Affero General Public License, version 3 or later; see [LICENSE](LICENSE).
