"""Who the journal has published before, from bhxiv-index.

`https://index.biohackrxiv.org/api/v1/listAuthors.json` is the truth list: every author
with their ORCID and the preprints they appear on (827 of them, every one with an ORCID).
It is cached in the submissions database so a submission does not wait on another host,
and refreshed on the same weekly rhythm as the meeting list -- both are somebody else's
file, and both are replaced wholesale when they change: an author who leaves the list
should leave here too.
"""
from __future__ import annotations

import datetime
import json
import urllib.error
import urllib.request

from . import meetings
from .store import name_key

SOURCE = "https://index.biohackrxiv.org/api/v1/listAuthors.json"
USER_AGENT = "xiv-publish/1 (https://biohackrxiv.org)"


class AuthorListError(RuntimeError):
    """The list could not be fetched or understood."""


def fetch(source=SOURCE, timeout=120):
    """The list as rows: orcid, name, preprints."""
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            document = json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as error:
        raise AuthorListError(f"cannot fetch {source}: {error}") from error
    except json.JSONDecodeError as error:
        raise AuthorListError(f"{source} is not valid JSON: {error}") from error

    entries = document.get("authors") if isinstance(document, dict) else document
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        orcid = str(entry.get("orcid") or "").strip().replace("https://orcid.org/", "")
        rows.append({"orcid": orcid or None, "name": name,
                     "preprints": len(entry.get("preprints") or [])})
    if not rows:
        raise AuthorListError(f"{source} lists no authors")
    return rows


def refresh(store, *, force=False, source=SOURCE, now=None):
    """Bring the cache up to date if it is stale.  A failure keeps the old list."""
    updated = store.authors_updated_at()
    if not force and updated:
        try:
            stamp = datetime.datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
        except ValueError:
            stamp = None
        if stamp is not None:
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=datetime.timezone.utc)
            age = (now or datetime.datetime.now(datetime.timezone.utc)) - stamp
            if age < datetime.timedelta(days=meetings.REFRESH_DAYS):
                return {"refreshed": False, "reason": "fresh",
                        "count": store.authors_count(), "updated_at": updated}
    try:
        rows = fetch(source)
    except AuthorListError as error:
        return {"refreshed": False, "reason": "error", "error": str(error),
                "count": store.authors_count(), "updated_at": updated}
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(timespec="seconds")
    count = store.replace_authors(rows, updated_at=stamp)
    return {"refreshed": True, "count": count, "updated_at": stamp}


def normalise(entry):
    """A manuscript author as (name, orcid), whatever shape it arrived in."""
    if isinstance(entry, dict):
        orcid = str(entry.get("orcid") or "").strip().replace("https://orcid.org/", "")
        return str(entry.get("name") or entry.get("full_name") or "").strip(), (orcid or None)
    return str(entry or "").strip(), None


def known_count(store, entries):
    """How many of these manuscript authors the journal has published before."""
    known = []
    for entry in entries or []:
        name, orcid = normalise(entry)
        found = store.known_author(name=name, orcid=orcid)
        if found:
            known.append({"name": name, "orcid": orcid or found.get("orcid"),
                          "as": found["name"], "preprints": found.get("preprints")})
    return known


def name_keys(entries):
    return [name_key(normalise(entry)[0]) for entry in entries or [] if normalise(entry)[0]]
