"""Fetches Swedish student theses from Libris, limited to the prize years being collected."""

from dataclasses import dataclass, field
from datetime import datetime

import kb_xsearch

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; NPV-UpsatsPrisBot/1.0; "
        "+https://github.com/Ollxor/NPV)"
    )
}


def prize_years(today: datetime) -> list[int]:
    """Innevarande år, plus föregående år till och med juni: priset delas ut på
    våren och uppsatser registreras ofta i efterhand."""
    return [today.year - 1, today.year] if today.month <= 6 else [today.year]


THESIS_TERMS = (
    "psilocybin OR psilocin OR psykedelika OR psykedelisk OR psychedelic"
    " OR hallucinogen OR mdma OR ayahuasca OR ketamin"
)


@dataclass
class Thesis:
    title: str
    url: str
    source: str
    abstract: str = ""
    date: str = ""
    authors: list[str] = field(default_factory=list)
    institution: str = ""
    level: str = ""  # kandidat / master / licentiat / doktorsavhandling


def fetch_all_theses() -> list[Thesis]:
    """Raises if Libris can't be searched, so an outage is never reported as
    "no new theses"."""
    years = " OR ".join(map(str, prize_years(datetime.utcnow())))
    print(f"[fetch_theses] Söker uppsatser från {years} i Libris...")
    records = kb_xsearch.search(
        f"({THESIS_TERMS}) AND mat:(uppsats) AND år:({years})", HEADERS
    )
    theses = [
        Thesis(
            title=rec.title,
            url=rec.url,
            source="Libris",
            abstract=rec.abstract,
            date=rec.year,
            authors=rec.authors,
            institution=rec.institution,
        )
        for rec in records
    ]
    print(f"  → {len(theses)} uppsatser")
    return theses
