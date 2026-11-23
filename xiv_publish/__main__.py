"""Command line for the publishing transport.

  python -m xiv_publish draft PAPER_DIR [--pdf FILE] [--sandbox] [--dry-run]
  python -m xiv_publish show DEPOSITION_ID
  python -m xiv_publish delete DEPOSITION_ID

`draft` reads PAPER_DIR/paper.md, creates a Zenodo draft and puts the PDF in it.
It never publishes: publishing registers a DOI and is a separate decision (and
in Zenodo's API a separate call, which this codebase does not implement).

The token comes from $ZENODO_TOKEN; see xiv_publish/zenodo.py for why it is not
a command line option.
"""

import argparse
import json
import sys
from pathlib import Path

from .paper import PaperError, read_paper, zenodo_metadata
from .zenodo import PRODUCTION, SANDBOX, Zenodo, ZenodoError


def _client(args):
    return Zenodo(base_url=SANDBOX if args.sandbox else PRODUCTION)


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
    pdf = _pdf_path(paper, args.pdf)
    metadata = zenodo_metadata(paper)
    if args.dry_run:
        json.dump({"metadata": metadata, "file": str(pdf)}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    zenodo = _client(args)
    if args.deposition:
        # Retrying after a failed upload should not leave one draft per attempt.
        deposition = zenodo.get_deposition(args.deposition)
        deposition_id = deposition["id"]
        print(f"using existing draft {deposition_id}: {zenodo.draft_url(deposition)}")
        zenodo.update_metadata(deposition_id, metadata)
    else:
        deposition = zenodo.create_deposition(metadata)
        deposition_id = deposition["id"]
        print(f"created draft {deposition_id}: {zenodo.draft_url(deposition)}")
    if doi := zenodo.reserved_doi(deposition):
        print(f"reserved DOI (not registered until published): {doi}")
    name = args.name or pdf.name
    try:
        uploaded = zenodo.upload_file(deposition, pdf, name=name)
        print(f"uploaded {name}: {uploaded.get('size') or pdf.stat().st_size} bytes")
    except ZenodoError:
        print(
            f"upload failed; the empty draft {deposition_id} is still there and can "
            f"be deleted with: python -m xiv_publish delete {deposition_id}",
            file=sys.stderr,
        )
        raise
    print(f"draft: {zenodo.draft_url(deposition)}")
    return 0


def cmd_show(args):
    zenodo = _client(args)
    deposition = zenodo.get_deposition(args.deposition_id)
    json.dump(deposition, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_delete(args):
    zenodo = _client(args)
    zenodo.delete_deposition(args.deposition_id)
    print(f"deleted {args.deposition_id}")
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
    draft.set_defaults(func=cmd_draft)

    show = commands.add_parser("show", help="print a deposition as JSON")
    show.add_argument("deposition_id")
    show.set_defaults(func=cmd_show)

    delete = commands.add_parser("delete", help="delete a draft")
    delete.add_argument("deposition_id")
    delete.set_defaults(func=cmd_delete)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ZenodoError, PaperError) as error:
        print(f"error: {error}", file=sys.stderr)
        if getattr(error, "body", None):
            print(error.body, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
