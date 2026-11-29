"""Check that what we believe about a deposit is what the deposit says.

Three claims are worth testing, and none of them needs the database to be right:

  * the record still exists (a DOI that answers 410 is a claim about nothing);
  * the PDF in the record is the file whose sha256 we recorded;
  * the PDF prints the concept DOI we recorded -- the identifier that is supposed
    never to change, and which the paper itself carries because rendering put it
    there.

The third one is why ``pdftotext`` is worth the dependency: it reads the claim out of
the artefact instead of trusting our copy of it.  It is a check, not a requirement, so
a missing ``pdftotext`` skips that line rather than failing the audit.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from .zenodo import PRODUCTION, SANDBOX, record_status

DOI_IN_TEXT = re.compile(r"10\.5281/zenodo\.(\d+)")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

OK = "ok"
GONE = "gone"
SHA_MISMATCH = "sha256 differs"
DOI_MISMATCH = "concept DOI differs"
OWN_VERSION_DOI = "prints its own version DOI"
NO_PDF = "no PDF in the record"
UNRECORDED = "sha256 never recorded"
UNAVAILABLE = "Zenodo did not answer"


def fetch_pdf(recid, *, sandbox=False, timeout=120):
    """The deposited PDF's bytes, or None.  No token: a published record is public."""
    base = SANDBOX if sandbox else PRODUCTION
    url = f"{base.replace('/api', '')}/records/{recid}/files/paper.pdf"
    request = urllib.request.Request(url, headers={"User-Agent": "xiv-publish"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except (urllib.error.HTTPError, urllib.error.URLError, OSError):
        return None


def concept_doi_in_pdf(pdf_bytes):
    """The concept DOI printed on the first page, or None.

    Rendering puts exactly one DOI in the title block -- the concept one, because a
    version DOI would be superseded by the next deposit -- so the first match is the
    answer, and a second distinct match would be a paper citing itself, which is not
    what this checks.
    """
    if not pdf_bytes:
        return None
    tool = shutil.which("pdftotext")
    if tool is None:
        return None
    with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
        handle.write(pdf_bytes)
        handle.flush()
        try:
            text = subprocess.run([tool, "-f", "1", "-l", "1", handle.name, "-"],
                                  capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    match = DOI_IN_TEXT.search(text or "")
    return f"10.5281/zenodo.{match.group(1)}" if match else None


def classify_printed(printed, concept_doi, version_doi):
    """What a PDF printing this DOI means.

    Three answers, because there are three situations:

      * it prints the concept DOI -- what rendering does now, and the durable one;
      * it prints its own version DOI -- what the earliest deposits did, before the
        concept DOI was printed.  Not wrong: that DOI resolves and named the paper
        when it was the only version.  Worth saying, not worth failing;
      * anything else -- a PDF whose text disagrees with the record it sits in.
    """
    if printed is None:
        return OK, "pdftotext unavailable or no DOI on page 1: text check skipped"
    if concept_doi and printed == concept_doi:
        return OK, None
    if version_doi and printed == version_doi:
        return OK, (f"{OWN_VERSION_DOI} ({printed}): deposited before the concept DOI "
                    "was printed on the paper")
    return DOI_MISMATCH, f"the record belongs to {concept_doi}, the PDF prints {printed}"


def audit_version(version, *, concept_doi=None, sandbox=False):
    """One version, checked three ways.  Returns a dict that json can carry."""
    recid = version["recid"]
    finding = {"recid": recid, "doi": version["doi"], "result": OK, "notes": []}

    status = record_status(recid, base_url=SANDBOX if sandbox else PRODUCTION)
    if status in (404, 410):
        finding["result"] = GONE
        finding["notes"].append(f"Zenodo answers HTTP {status}")
        return finding
    if status != 200:
        finding["result"] = UNAVAILABLE
        finding["notes"].append(f"Zenodo answers {status!r}")
        return finding

    pdf = fetch_pdf(recid, sandbox=sandbox)
    if pdf is None:
        finding["result"] = NO_PDF
        return finding

    finding["bytes"] = len(pdf)
    recorded = version.get("pdf_sha256") or ""
    actual = hashlib.sha256(pdf).hexdigest()
    finding["sha256"] = actual
    if not SHA256_RE.match(recorded):
        # Rows imported from the JSON index carry "unknown:<recid>": there is nothing
        # to disagree with, but it is worth saying the check could not be made.
        finding["notes"].append(f"{UNRECORDED} (stored value: {recorded!r})")
    elif recorded != actual:
        finding["result"] = SHA_MISMATCH
        finding["notes"].append(f"recorded {recorded[:16]}…, the record serves {actual[:16]}…")

    printed = concept_doi_in_pdf(pdf)
    finding["printed_doi"] = printed
    verdict, note = classify_printed(printed, concept_doi, version.get("doi"))
    if verdict != OK:
        finding["result"] = verdict
    if note:
        finding["notes"].append(note)

    return finding
