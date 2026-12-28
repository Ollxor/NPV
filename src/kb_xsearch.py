"""Client for KB's open Xsearch API (libris.kb.se/xsearch).

Replaces both the DiVA export feed (answers 403 to bots since 2026-12-27) and
swepub.kb.se/api (sits behind a bot check and returns HTML, not JSON).
Swepub harvests research publications from DiVA and the universities' own
repositories; Libris holds the student theses.
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime

import requests

XSEARCH_URL = "https://libris.kb.se/xsearch"
MAX_RECORDS = 200  # Xsearch's own ceiling per request
_NS = {"m": "http://www.loc.gov/mods/v3"}


@dataclass
class Record:
    title: str
    url: str
    abstract: str = ""
    year: str = ""
    added: str = ""  # YYYY-MM-DD when the record was created at KB
    authors: list[str] = field(default_factory=list)
    institution: str = ""
    doi: str = ""


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def _added_date(raw: str) -> str:
    """MARC creation date, YYMMDD."""
    try:
        return datetime.strptime(raw, "%y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _parse_record(mods) -> Record:
    title = _text(mods.find("m:titleInfo/m:title", _NS))
    subtitle = _text(mods.find("m:titleInfo/m:subTitle", _NS))
    if subtitle:
        title = f"{title}: {subtitle}"

    # Only direct children: relatedItem carries the host journal's identifiers.
    links = [_text(e) for e in mods.findall("m:identifier[@type='uri']", _NS)]
    links += [_text(e) for e in mods.findall("m:location/m:url", _NS)]
    links = [u for u in links if u.startswith("http")]
    doi_url = next((u for u in links if "doi.org/" in u), "")

    names = mods.findall("m:name[@type='personal']", _NS)
    year = re.search(r"\d{4}", _text(mods.find("m:originInfo/m:dateIssued", _NS)))
    institution = _text(mods.find("m:originInfo/m:publisher", _NS)) or _text(
        mods.find("m:name/m:affiliation", _NS)
    )
    return Record(
        title=title,
        url=doi_url or (links[0] if links else ""),
        abstract=_text(mods.find("m:abstract", _NS)),
        year=year.group() if year else "",
        added=_added_date(_text(mods.find("m:recordInfo/m:recordCreationDate", _NS))),
        authors=[a for a in (_text(n.find("m:namePart", _NS)) for n in names[:3]) if a],
        institution=institution,
        doi=doi_url.split("doi.org/", 1)[1] if doi_url else "",
    )


def search(query: str, headers: dict, database: str = "libris") -> list[Record]:
    """Raises on HTTP errors and on anything that isn't an Xsearch answer
    (such as a bot-check page served with status 200)."""
    r = requests.get(
        XSEARCH_URL,
        params={"query": query, "database": database, "format": "mods", "n": MAX_RECORDS},
        headers=headers,
        timeout=30,
    )
    r.raise_for_status()
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError as e:
        raise ValueError(f"Xsearch svarade inte med XML: {e}") from e
    if root.tag != "xsearch" or "records" not in root.attrib:
        raise ValueError(f"Oväntat svar från Xsearch: <{root.tag}>")
    records = [_parse_record(m) for m in root.iter(f"{{{_NS['m']}}}mods")]
    if int(root.attrib["records"]) > 0 and not records:
        raise ValueError("Xsearch rapporterar träffar men inga poster kunde läsas")
    return [rec for rec in records if rec.title and rec.url]
