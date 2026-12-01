"""The BioHackathon list a submission is made against.

The truth list is bhxiv-index's `_data/meetings.yml`, which the index site builds its
per-meeting pages from.  Fetching it on every submission would make the preview service
depend on GitHub being up, and would make a form depend on a network call, so it is
cached in the submissions database and refreshed once a week.

Two dates matter and both are kept per entry:

  `org_date`   the date of the meeting.  The source gives a *year*, so this is that
               year's first of January and `year` is kept beside it as the fact;
  `updated_at` when this entry was last fetched, so a stale list is visible rather than
               assumed fresh.

A submitter may only choose a meeting from the last three years: the older ones are in
the list for the index's sake, not as a destination for a new paper.
"""
from __future__ import annotations

import datetime
import urllib.error
import urllib.request

from .store import name_key

SOURCE = ("https://raw.githubusercontent.com/biohackrxiv/bhxiv-index/"
          "refs/heads/main/_data/meetings.yml")
USER_AGENT = "xiv-publish/1 (https://biohackrxiv.org)"
REFRESH_DAYS = 7
SELECTABLE_YEARS = 3

# A submission always names a meeting; when the right one is not in the list (a new
# hackathon, or a paper that belongs to none) this is what it says.  A sentinel rather
# than an empty field, because "no meeting" and "nobody filled this in" must not look
# the same in the ledger or in the board's mail.
UNKNOWN = "unknown"


class MeetingError(RuntimeError):
    """The list could not be fetched or understood."""


def fetch(source=SOURCE, timeout=60):
    """The list as rows: tag, title, year, org_date, url."""
    request = urllib.request.Request(source, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8")
    except (urllib.error.HTTPError, urllib.error.URLError, OSError) as error:
        raise MeetingError(f"cannot fetch {source}: {error}") from error

    try:
        import yaml
        document = yaml.safe_load(text) or {}
    except ImportError as error:                       # pragma: no cover
        raise MeetingError("PyYAML is needed to read the meeting list") from error
    except Exception as error:
        raise MeetingError(f"{source} is not valid YAML: {error}") from error

    entries = document.get("meetings") or []
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        tag = str(entry.get("tag") or "").strip()
        title = str(entry.get("title") or "").strip()
        if not tag or not title:
            continue
        year = entry.get("year")
        try:
            year = int(year) if year is not None else None
        except (TypeError, ValueError):
            year = None
        aliases = entry.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        rows.append({
            "tag": tag,
            "title": title,
            "aliases": [str(a).strip() for a in aliases if str(a).strip()],
            "year": year,
            # The source has a year, not a day.  Storing a date anyway keeps the schema
            # honest about what the field means, and `year` keeps what was really said.
            "org_date": f"{year}-01-01" if year else None,
            "url": (str(entry.get("url")).strip() or None) if entry.get("url") else None,
        })
    if not rows:
        raise MeetingError(f"{source} lists no meetings")
    return rows


def stale(store, *, now=None, days=REFRESH_DAYS):
    """Is the cached list older than its refresh interval (or not there at all)?"""
    updated = store.meetings_updated_at()
    if not updated:
        return True
    try:
        stamp = datetime.datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except ValueError:
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return ((now or datetime.datetime.now(datetime.timezone.utc)) - stamp
            > datetime.timedelta(days=days))


def refresh(store, *, force=False, source=SOURCE, now=None):
    """Bring the cache up to date if it is stale.  Returns what happened.

    A failure is reported, not raised: a submission form whose dropdown is populated
    from last week's list is more useful than a form that will not render because
    GitHub was unreachable.
    """
    if not force and not stale(store, now=now):
        return {"refreshed": False, "reason": "fresh", "count": len(store.meetings()),
                "updated_at": store.meetings_updated_at()}
    try:
        rows = fetch(source)
    except MeetingError as error:
        return {"refreshed": False, "reason": "error", "error": str(error),
                "count": len(store.meetings()),
                "updated_at": store.meetings_updated_at()}
    stamp = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat(
        timespec="seconds")
    count = store.replace_meetings(rows, updated_at=stamp)
    # Every written form the list itself carries: the tag, the long title, and any
    # `aliases:' it names.  Resolution then asks this table, never a guess.
    aliases = []
    for row in rows:
        aliases.append((name_key(row["tag"]), row["tag"], row["tag"], "tag", stamp))
        aliases.append((name_key(row["title"]), row["tag"], row["title"], "title", stamp))
        for alias in row.get("aliases") or []:
            aliases.append((name_key(alias), row["tag"], alias, "list-alias", stamp))
    store.replace_meeting_aliases([a for a in aliases if a[0]], updated_at=stamp)
    return {"refreshed": True, "count": count, "aliases": len(aliases),
            "updated_at": stamp}


def selectable(store, *, year=None, years=SELECTABLE_YEARS):
    """The meetings a new submission may name: this year and the two before it.

    Entries without a year cannot be placed, so they are not offered.
    """
    current = year or datetime.date.today().year
    window = current - (years - 1)
    return [row for row in store.meetings()
            if row.get("year") is not None and row["year"] >= window]
