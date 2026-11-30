"""Reading a BioHackrXiv paper and turning it into deposit metadata.

A publication is a directory holding paper.md (with a YAML header), paper.bib
and its images; bhxiv-gen-pdf turns it into a PDF, and this module turns the
same header into the metadata a deposit needs.  The header is the single source
of truth for title, authors, affiliations, tags, event and date, which is why
nothing here asks the caller for them.

The mapping is intentionally conservative: fields the header does not carry are
left out rather than guessed, because a draft can be edited but a published
record's metadata is what the DOI points at.
"""

import datetime
import html
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path

import yaml

MONTHS = {
    name: number
    for number, name in enumerate(
        "January February March April May June July August September October "
        "November December".split(),
        start=1,
    )
}

PUBLICATION_TYPE = "preprint"  # BioHackrXiv is a preprint service
PUBLISHER = "BioHackrXiv"
VENUE_URL = "https://biohackrxiv.org/"


@dataclass
class Paper:
    directory: Path
    header: dict
    body: str

    @property
    def title(self):
        return self.header.get("title", "").strip()

    @property
    def tags(self):
        return [str(tag) for tag in self.header.get("tags") or []]


class PaperError(RuntimeError):
    pass


def read_paper(directory):
    """Split paper.md into its YAML header and its markdown body."""
    directory = Path(directory)
    paper_md = directory / "paper.md"
    if not paper_md.exists():
        raise PaperError(f"no paper.md in {directory}")
    text = paper_md.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise PaperError(f"{paper_md} does not start with a YAML header")
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        raise PaperError(f"{paper_md} has no closing --- after the header")
    header = yaml.safe_load(parts[0].lstrip("-").lstrip("\n")) or {}
    body = parts[1].split("\n", 1)[1] if "\n" in parts[1] else ""
    return Paper(directory=directory, header=header, body=body)


def publication_date(header, default=None):
    """'15 November 2022' (and a few near misses) as an ISO date string."""
    raw = str(header.get("date") or "").strip()
    match = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", raw)
    if match:
        day, month, year = match.groups()
        number = MONTHS.get(month.capitalize())
        if number:
            return datetime.date(int(year), number, int(day)).isoformat()
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if match:
        return match.group(0)
    if default:
        return default
    return None


HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def abstract(body, paragraphs=2):
    """The opening prose of the paper, as the description of the record.

    Comment blocks are dropped (papers often carry an HTML note about where the
    source lives), as are blocks that are only a URL or markup, because the
    description of a record should read as prose.  Text before the first heading
    wins; when a paper opens with a heading -- and most do, "# Introduction" --
    the prose after it is used instead, and a section called Abstract or Summary
    is preferred over either.
    """
    blocks = [block.strip() for block in HTML_COMMENT.sub("", body).strip().split("\n\n")]
    blocks = [block for block in blocks if block]

    def prose(blocks):
        chosen = []
        for block in blocks:
            if block.startswith("#"):
                continue
            if block.startswith(("```", "<", "!", "|", ">")):  # code, html, image, table
                continue
            if re.fullmatch(r"\S+://\S+", block):  # a bare URL
                continue
            chosen.append(block)
            if len(chosen) >= paragraphs:
                break
        return chosen

    for index, block in enumerate(blocks):
        if re.match(r"#+\s*(abstract|summary)\b", block, re.I):
            return "\n\n".join(prose(blocks[index + 1:])).strip()

    before_first_heading = []
    for block in blocks:
        if block.startswith("#"):
            break
        before_first_heading.append(block)
    chosen = prose(before_first_heading) or prose(blocks[1:] if blocks and blocks[0].startswith("#") else blocks)
    if not chosen:
        chosen = prose(blocks)
    return "\n\n".join(chosen).strip()


# Markdown that would be noise in a mail message: image and link syntax keep
# their text, emphasis and code fences lose their markers.
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\(([^)]+)\)")
_MARKDOWN_EMPHASIS = re.compile(r"[*_`]{1,3}([^*_`]+)[*_`]{1,3}")


def plain_markdown(text):
    """Markdown reduced to the words a reader would see."""
    text = _MARKDOWN_LINK.sub(lambda m: m.group(1), str(text))
    text = _MARKDOWN_EMPHASIS.sub(r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def abstract_excerpt(body, lines=10, width=74):
    """The opening of the abstract, wrapped, for a mail message.

    Ten wrapped lines rather than ten source lines: papers write a paragraph as
    one long line, so counting source lines would either give the whole abstract
    or nothing.  ``lines`` is what was wrapped in total, so a caller can say that
    the excerpt stops short rather than pretending it is the abstract.
    """
    text = plain_markdown(abstract(body) or "")
    wrapped = textwrap.wrap(text, width=width) if text else []
    return {
        "excerpt": "\n".join(wrapped[:lines]),
        "lines": len(wrapped),
        "truncated": len(wrapped) > lines,
    }


def excerpt_from_text(text, lines=10, width=74):
    """An excerpt from prose that arrived as HTML: Zenodo's `description' is `<p>…'.

    Same shape as abstract_excerpt, because the same thing is being made: the opening of
    an abstract, wrapped, for a mail message -- only the source differs (a record's
    description rather than a paper.md).
    """
    plain = _plain(HTML_COMMENT.sub("", str(text or "")))
    wrapped = textwrap.wrap(plain, width=width) if plain else []
    return {
        "excerpt": "\n".join(wrapped[:lines]),
        "lines": len(wrapped),
        "truncated": len(wrapped) > lines,
    }


def as_html(text):
    """Enough markdown for a Zenodo description: paragraphs, emphasis, links."""
    paragraphs = []
    for block in text.split("\n\n"):
        block = " ".join(line.strip() for line in block.splitlines()).strip()
        if not block:
            continue
        block = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', block)
        block = re.sub(r"[*_]([^*_]+)[*_]", r"<em>\1</em>", block)
        paragraphs.append(f"<p>{block}</p>")
    return "\n".join(paragraphs)


def _plain(text):
    """Headers carry HTML now and then: '<nobr>William&nbsp;E.&nbsp;Byrd</nobr>'."""
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(text)))).strip()


def _split_name(name):
    """'Chris Mungall' -> ('Chris', 'Mungall'); Zenodo wants family, given."""
    parts = _plain(name).split()
    if len(parts) == 1:
        return "", parts[0]
    return " ".join(parts[:-1]), parts[-1]


def creators(header):
    affiliations = {
        item.get("index"): item.get("name")
        for item in header.get("affiliations") or []
        if isinstance(item, dict)
    }
    result = []
    for author in header.get("authors") or []:
        if not isinstance(author, dict):
            continue
        given, family = _split_name(author.get("name", ""))
        name = f"{family}, {given}".strip(", ")
        if not name:
            continue
        entry = {"name": name}
        affiliation = affiliations.get(author.get("affiliation"))
        if affiliation:
            entry["affiliation"] = affiliation
        if author.get("orcid"):
            entry["orcid"] = str(author["orcid"])
        result.append(entry)
    return result


def zenodo_metadata(paper, *, publication_type=PUBLICATION_TYPE, publisher=PUBLISHER,
                    access_right="open", default_date=None):
    """The legacy Zenodo deposit metadata for a Paper."""
    header = paper.header
    metadata = {
        "title": paper.title,
        "upload_type": "publication",
        "publication_type": publication_type,
        "access_right": access_right,
        # `publisher', not `imprint_publisher': the latter is the legacy deposit
        # field and does not survive into the record -- a published record made
        # with it has publisher: null, and that is the field Europe PMC builds
        # its attribution from ("bookOrReportDetails.publisher").
        "publisher": publisher,
    }
    people = creators(header)
    if people:
        metadata["creators"] = people
    keywords = list(paper.tags)
    # The event code is data, not prose in `notes': it is what the index keys its
    # per-meeting pages on, and what a harvest needs to place a paper.
    event = header.get("event")
    if event and str(event).strip():
        keywords.append(str(event).strip())
    if keywords:
        metadata["keywords"] = keywords
    date = publication_date(header, default=default_date)
    if date:
        metadata["publication_date"] = date
    summary = abstract(paper.body)
    if summary:
        metadata["description"] = as_html(summary)

    notes = []
    event = header.get("biohackathon_name")
    if event:
        place = ", ".join(
            str(header[field])
            for field in ("biohackathon_location", "event")
            if header.get(field)
        )
        notes.append(f"{event}" + (f" ({place})" if place else ""))
    if header.get("group"):
        notes.append(f"Working group: {header['group']}")
    if notes:
        metadata["notes"] = ". ".join(notes)

    identifiers = []
    git_url = header.get("git_url")
    if git_url:
        identifiers.append(
            {"identifier": str(git_url), "relation": "isSupplementedBy", "scheme": "url"}
        )
    # Which venue the record belongs to, as a machine-readable statement rather
    # than a sentence: a harvester can select on it and a reader can follow it.
    identifiers.append(
        {"identifier": VENUE_URL, "relation": "isPartOf", "scheme": "url"}
    )
    metadata["related_identifiers"] = identifiers
    return metadata


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".eps", ".webp"}


def source_files(paper):
    """The files a deposit should carry besides the rendered PDF.

    A record that holds only a PDF cannot be checked or rebuilt, so the sources
    go in as well: paper.md, the bibliography the header names, and the images
    it uses.  Images are collected from the markdown itself (so a figure in a
    subdirectory is found) and from image files sitting next to paper.md (so a
    paper that includes them dynamically still ships them).  PDFs are only taken
    from the markdown, never from the directory scan, or every deposit would
    upload its own rendering twice.
    """
    found = []

    def add(path):
        path = Path(path)
        if path.is_file() and path not in found:
            found.append(path)

    add(paper.directory / "paper.md")
    for field in ("cito-bibliography", "bibliography"):
        if name := paper.header.get(field):
            add(paper.directory / str(name))
    for reference in re.findall(r"!\[[^\]]*\]\(([^)\s]+)", paper.body):
        if "://" in reference:
            continue
        add(paper.directory / reference)
    for path in sorted(paper.directory.iterdir()):
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
            add(path)
    return found


# The record's landing page lists its files alphabetically and previews the
# first one.  "contrib/" sorts before "paper.pdf", so with that name the preview
# is whatever image the sources happen to contain; "sources/" sorts after it, and
# the PDF is what a visitor sees.  Zenodo's files.default_preview would settle it
# properly, but this deployment accepts that field without validating it (a
# nonexistent file name is taken without complaint) and ignores it.
SOURCES_DIR = "~contrib"


def contribution_key(paper, path):
    """Where a source file goes in the record: under sources/, path kept.

    The landing page a DOI resolves to is the thing a reader sees first, so the
    rendered PDF stays at the top level -- and by the name below it is also the
    first file alphabetically, which is what decides the preview.
    """
    relative = Path(path).resolve().relative_to(Path(paper.directory).resolve())
    return f"{SOURCES_DIR}/{relative.as_posix()}"
