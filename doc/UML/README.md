# Diagrams

Two pictures, because one was unreadable: the whole workflow is a pipeline, and the
part with real state in it is the review.

| file | what it shows |
|---|---|
| `workflow.dot` | the whole path: author's repository → render → preview → deposit → review → ledger → CI → **bhxiv-index** → `/oai` → Europe PMC, with the maintenance loop that checks a deposit against the PDF it serves (`audit`) and acts on what it finds (`reconcile`).  Thick edges are the ordinary path, dashed ones are repairs; green boxes belong to the preview server, blue and pale ones to `xiv-publish`. |
| `review.dot` | one deposited version's states: pending, accepted, rejected, withdrawn, retired — including the two things that are easy to get wrong, that an acceptance can be *changed* for seven days, and that a decision is about a *version*, never about a paper. |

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
