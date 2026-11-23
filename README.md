# xiv-publish

A next generation publishing system for [BioHackrXiv](https://biohackrxiv.org/)
publications. It is written for biohackrxiv.org; the same machinery is meant to
be generalisable to other publishing systems, so the BioHackrXiv-specific parts
should stay in configuration and templates rather than in the core.

**Status: scaffolding.** Nothing is implemented yet; the implementation language
is **Python**. This README records what the system is for and what the existing
pieces already do, so that the design starts from the code we have rather than
from a blank page.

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
- **How does Python reach the renderer?** `bhxiv-gen-pdf` is Ruby and
  `preview.biohackrxiv.org` is Ruby/Sinatra, so the seam is either a process
  boundary (call `gen-pdf` as the preview service does) or a rewrite of the
  renderer in Python. Calling it keeps one implementation of the header checks;
  it also keeps a Ruby-and-texlive runtime next to the Python one.

## The transport, so far

`xiv_publish/` holds the first piece: a paper goes into a Zenodo **draft**, and
nothing is published. Publishing registers a DataCite DOI, and undoing it needs
a support request once Zenodo's 30-day window has passed, so the publish action
is not implemented at all rather than defaulted off.

```
$ export ZENODO_TOKEN=...          # personal access token, deposit:write
$ python -m xiv_publish draft PAPER_DIR --pdf paper.pdf --dry-run   # see the metadata
$ python -m xiv_publish draft PAPER_DIR --pdf paper.pdf
created draft 24463126: https://zenodo.org/deposit/24463126
reserved DOI (not registered until published): 10.5281/zenodo.24463126
uploaded paper.pdf: 315052 bytes
$ python -m xiv_publish show 24463126
$ python -m xiv_publish delete 24463126
$ python -m xiv_publish --sandbox draft ...                        # sandbox.zenodo.org
```

What it does:

* `xiv_publish/paper.py` reads `PAPER_DIR/paper.md`, the same YAML header
  `bhxiv-gen-pdf` renders from, and maps it to deposit metadata: title,
  creators (with ORCIDs and affiliations), keywords from the tags, publication
  date, the opening prose as the description, the event as notes and `git_url`
  as a related identifier.  Fields the header does not carry are left out
  rather than guessed.
* `xiv_publish/zenodo.py` is the deposit API: create a draft, PUT the file into
  the deposition's bucket, edit metadata, delete.  The token comes from
  `$ZENODO_TOKEN` and never from an argument — a command line is visible in
  `ps` to every user on the box.

Not done yet: publishing, versions, the DOI in the PDF, any record of what was
deposited, and the queue the README's open questions ask about.

## Development

The development environment is GNU Guix. The shared profile at
`~/tmp/ai-root/.guix-profile` already provides python 3.12, pandoc, texlive,
typst, unzip and universal-ctags:

```sh
export PATH=$PATH:$HOME/tmp/ai-root/.guix-profile/bin
```

The Ruby side (`bhxiv-gen-pdf`, `preview.biohackrxiv.org`) is reached through
`gen-pdf` on `PATH`, as `preview.biohackrxiv.org/.guix-deploy` arranges today.

Reasoning and history for this repository are kept in `ai-memory.sqlite`
(gitignored, local) — see `ai-memory -C . list`, `ai-memory -C . why SYMBOL`.
That store is the record of why the design looks the way it does; the commits
and this README only say what it is.

## Licence

GNU Affero General Public License, version 3 or later; see [LICENSE](LICENSE).
