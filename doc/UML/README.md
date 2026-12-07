# Diagrams

Two pictures, because one was unreadable: the whole workflow is a pipeline, and the
part with real state in it is the review.

| file | what it shows |
|---|---|
| `workflow.dot` | the whole path: author's repository → render → preview → deposit → review → ledger → CI → **bhxiv-index** → `/oai` → Europe PMC.  It also carries what a submission now asks (the submitter's address, a BioHackathon from a cache of bhxiv-index's `_data/meetings.yml`), the two mails that follow it (the board's request with its one-click spam link, and the submitter's receipt), and the maintenance loop (`audit`, `reconcile`, `backfill`/`adopt`).  Thick edges are the ordinary path, dashed ones are repairs; green boxes belong to the preview server, blue and pale ones to `xiv-publish`. |
| `review.dot` | one deposited version's states: pending, accepted, rejected, **spam**, withdrawn, retired — including the things that are easy to get wrong: an acceptance can be *changed* for seven days, a decision is about a *version* and never about a paper, and spam is a state of its own because nobody was written to and no review happened.  It also carries the two facts that ride along with a review without changing its state: **who decided** (shown on the board's copy of the mail, never the submitter's) and **whether the submitter's address was confirmed** (shown beside the spam check, and mailed to nobody). |

Regenerate:

```sh
make                    # both, as .svg and .png
make workflow.svg       # one
```

`dot` is not part of the tool's closure — it is a drawing tool, not something
`xiv-publish` runs — so it has to be available (`guix install graphviz`, or any
Graphviz from your distribution).

Both files are the source: the `.svg` and `.png` next to them are generated, and
should be regenerated rather than edited.  The prose that goes with these pictures is
in [`../ledger.md`](../ledger.md) and [`../zenodo-git-flow.md`](../zenodo-git-flow.md).
