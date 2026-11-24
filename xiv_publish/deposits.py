"""Which paper is which record.

Zenodo cannot answer "does this paper already have a record?": the deposit API
knows records, not papers, and searching by title would be a guess about
somebody else's metadata.  So the mapping is kept here, in a small JSON file
under the state directory -- never in the repository, which is also why the
token and every other secret live in the environment instead.

A paper is identified by its git_url plus its title, hashed: the repository a
paper lives in and the title an author gave it are the two things that survive a
re-render, and neither is a position in a file.

The entry keeps the whole chain, because the identifiers differ by version:

    conceptrecid   10.5281/zenodo.<conceptrecid> never changes
    recid          the newest version's record id
    doi            that version's DOI
    concept_doi    the DOI to print on the paper

Losing this file does not lose the records; it means the next submission of the
same paper creates a *new* record instead of a version.  The DOI printed on an
earlier PDF still resolves, so nothing breaks publicly.
"""

import datetime
import hashlib
import json
import os
from pathlib import Path


class DepositIndex:
    def __init__(self, path=None):
        if path is None:
            state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
            path = Path(state) / "xiv-publish" / "deposits.json"
        self.path = Path(path)

    # -- storage -----------------------------------------------------------

    def _read(self):
        if not self.path.exists():
            return {}
        with open(self.path, encoding="utf-8") as source:
            return json.load(source)

    def _write(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".json.new")
        with open(temporary, "w", encoding="utf-8") as sink:
            json.dump(entries, sink, indent=2, sort_keys=True)
            sink.write("\n")
        # Replace in one step: a half-written index is worse than an old one.
        os.replace(temporary, self.path)
        os.chmod(self.path, 0o600)

    # -- the mapping -------------------------------------------------------

    @staticmethod
    def key(paper):
        """The identity of a paper: where it lives and what it is called."""
        material = f"{paper.header.get('git_url', '')}\n{paper.title}".encode()
        return hashlib.sha256(material).hexdigest()[:16]

    def get(self, paper):
        return self._read().get(self.key(paper))

    def record(self, paper, *, conceptrecid, recid, doi, concept_doi, version=None):
        entries = self._read()
        key = self.key(paper)
        previous = entries.get(key, {})
        versions = list(previous.get("versions") or [])
        versions.append(
            {
                "recid": recid,
                "doi": doi,
                "deposited": datetime.datetime.now(datetime.timezone.utc).isoformat(
                    timespec="seconds"
                ),
            }
        )
        entries[key] = {
            "title": paper.title,
            "git_url": paper.header.get("git_url"),
            "conceptrecid": conceptrecid,
            "concept_doi": concept_doi,
            "recid": recid,
            "doi": doi,
            "versions": versions,
            "paper_dir": str(Path(paper.directory).resolve()),
        }
        self._write(entries)
        return entries[key]
