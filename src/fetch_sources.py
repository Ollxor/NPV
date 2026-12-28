"""Fetches articles from all configured sources."""

import json
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

import kb_xsearch


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; NPV-OmvarldsBot/1.0; "
        "+https://github.com/npv-sverige/omvarldsbevakning)"
    )
}


def _semantic_scholar_headers() -> dict:
    """Semantic Scholar headers, with the API key attached when available.
    An authenticated key gets a dedicated 1 req/s rate limit instead of
    sharing an unauthenticated pool — the persistent 429s we were seeing
    were from that shared pool, not our own (very low) request volume."""
    headers = dict(HEADERS)
    api_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "")
    if api_key:
        headers["x-api-key"] = api_key
    return headers

# Shared same-day fetch cache. The daily Slack scan (06:00 UTC) and the web
# feed (06:30 UTC) both call fetch_all(); the first fetch of the UTC day hits
# the sources and writes this file, the second reads it — halving load on the
# sources (notably the EUCTR scraper). Both workflows commit
# data/fetch_cache.json so it is shared across runners.
_DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
FETCH_CACHE_FILE = os.path.join(_DATA_DIR, "fetch_cache.json")

# Per-source health. Each fetcher records a hard failure (HTTP error,
# parse error, etc.) here; fetch_all() folds these plus per-source counts
# into data/source_health.json so a source that silently dies (as
# DART-Europe, OpenAIRE and EMCDDA all did) becomes visible. Distinguishing
# an *error* from a legitimately-empty result is deliberate: sparse sources
# like EUCTR or SwePub often return 0 with no problem, and shouldn't alarm.
SOURCE_HEALTH_FILE = os.path.join(_DATA_DIR, "source_health.json")
HEALTH_ALERT_THRESHOLD = 2  # consecutive error-runs before a source is flagged
# Every source returns its latest items, so a long run of empty answers means
# the query is broken even without an error (Semantic Scholar returned 0 for
# 176 runs unnoticed). Working sources have never been empty more than 3 runs.
ZERO_ALERT_THRESHOLD = 5
_run_errors: dict[str, str] = {}


def _record_error(source: str, err: Exception) -> None:
    _run_errors[source] = str(err)

PUBMED_SEARCH = (
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    "?db=pubmed&term=psilocybin+OR+psilocin+OR+psychedelic+OR+mdma"
    "+OR+ayahuasca+OR+hallucinogen+OR+mescaline+OR+ketamine+AND+psychiatry"
    "&retmax=20&sort=date&usehistory=y&retmode=json"
)
PUBMED_FETCH = (
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    "?db=pubmed&rettype=abstract&retmode=xml"
)
# The bulk endpoint supports boolean queries ("|" = OR) and sorting. The plain
# /paper/search does neither: it treated "OR" as a word and matched nothing.
SEMANTIC_SCHOLAR_API = "https://api.semanticscholar.org/graph/v1/paper/search/bulk"
SEMANTIC_SCHOLAR_QUERY = "psilocybin | psychedelic | mdma | ayahuasca"
SEMANTIC_SCHOLAR_MAX = 10
PSYCHEDELIC_ALPHA_RSS = "https://psychedelicalpha.com/feed/"
PSYCHEDELIC_ALPHA_NEWS = "https://psychedelicalpha.com/news/"
# Swepub harvests DiVA and the universities' own repositories.
SWEPUB_TERMS = (
    "psilocybin OR psilocin OR psykedelika OR psychedelic OR hallucinogen"
    " OR mdma OR ayahuasca"
)
SWEPUB_MAX = 10

# European sources
EUROPE_PMC_API = (
    "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    "?query=psilocybin+OR+psychedelic+OR+MDMA+OR+ayahuasca+OR+ketamine"
    "&resultType=core&pageSize=10&format=json&sort=P_PDATE_D%20desc"
)
EUCTR_SEARCH = (
    "https://www.clinicaltrialsregister.eu/ctr-search/search"
    "?query=psilocybin+OR+psychedelic+OR+MDMA+OR+ketamine"
)
OPENAIRE_API = (
    "https://api.openaire.eu/search/publications"
    "?keywords=psilocybin+psychedelic&format=json&size=10"
    "&sortBy=resultdateofacceptance,descending"
)


@dataclass
class Article:
    title: str
    url: str
    source: str
    abstract: str = ""
    date: str = ""
    authors: list[str] = field(default_factory=list)
    doi: str = ""


def _today_str() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


_MONTH_ABBR = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
    "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
}


def _normalize_month(m: str) -> str:
    """PubMed month fields are inconsistent — sometimes numeric ('6'),
    sometimes a 3-letter name ('Jun'). Normalize to zero-padded numeric
    so different date fields can be compared."""
    if not m:
        return ""
    if m.isdigit():
        return m.zfill(2)
    return _MONTH_ABBR.get(m[:3].lower(), "")


def _pubmed_history_day(article_el, year: str, month: str) -> str:
    """Borrow a day from PubMed's History section when the journal's own
    PubDate has year+month but no day. History/PubMedPubDate entries
    (when PubMed indexed/revised the record) are always day-precise —
    a reasonable proxy for "when this became publicly available",
    used only when its year and month agree with the journal's PubDate."""
    target_month = _normalize_month(month)
    for status in ("pubmed", "entrez", "medline", "revised"):
        h = article_el.find(f".//PubmedData/History/PubMedPubDate[@PubStatus='{status}']")
        if h is None:
            continue
        h_year = h.findtext("Year", "")
        h_month = _normalize_month(h.findtext("Month", ""))
        h_day = h.findtext("Day", "")
        if h_year == year and h_month == target_month and h_day:
            return h_day
    return ""


def _entry_date(entry) -> str:
    """Robustly extract an ISO date (YYYY-MM-DD) from a feedparser entry.

    feedparser normalizes many source formats (RFC 822, ISO, etc.) into
    *_parsed time.struct_time fields — use those instead of slicing the
    raw string, which mangles non-ISO formats like "Mon, 29 Jun 2026 ..."
    into garbage such as "Mon, 29 Ju".
    """
    for key in ("published_parsed", "updated_parsed"):
        struct = entry.get(key)
        if struct:
            try:
                return time.strftime("%Y-%m-%d", struct)
            except (TypeError, ValueError, OverflowError):
                pass
    raw = entry.get("published") or entry.get("updated") or ""
    if raw:
        try:
            return date_parser.parse(raw).strftime("%Y-%m-%d")
        except (ValueError, TypeError, OverflowError):
            pass
    return _today_str()


# ── Same-day fetch cache ────────────────────────────────────────────────────


def _cache_disabled() -> bool:
    # Skip the cache on dry runs (want fresh data, don't pollute the file)
    # or when explicitly disabled.
    return (
        os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
        or os.environ.get("FETCH_NO_CACHE", "").lower() in ("1", "true", "yes")
    )


def _load_cache() -> list[Article] | None:
    """Return today's cached articles, or None on miss/stale/disabled."""
    if _cache_disabled():
        return None
    try:
        with open(FETCH_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if data.get("date") != _today_str():
        return None
    articles = [Article(**a) for a in data.get("articles", [])]
    return articles or None


def _write_cache(articles: list[Article]) -> None:
    if _cache_disabled():
        return
    payload = {
        "date": _today_str(),
        "cached_at": datetime.utcnow().isoformat() + "+00:00",
        "articles": [asdict(a) for a in articles],
    }
    os.makedirs(os.path.dirname(FETCH_CACHE_FILE), exist_ok=True)
    with open(FETCH_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


# ── Per-source health ───────────────────────────────────────────────────────


def _load_health() -> dict:
    try:
        with open(SOURCE_HEALTH_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sources": {}, "last_updated": ""}


def _save_health(data: dict) -> None:
    data["last_updated"] = datetime.utcnow().isoformat() + "+00:00"
    os.makedirs(os.path.dirname(SOURCE_HEALTH_FILE), exist_ok=True)
    with open(SOURCE_HEALTH_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _update_source_health(counts: dict[str, int]) -> None:
    """Record this run's per-source outcome. Tracks consecutive *error*-runs
    (hard failures — the real breakage signal) separately from zero-result
    runs (which are normal for sparse sources like EUCTR/SwePub). Skipped on
    dry runs so they don't perturb the persisted state."""
    if _cache_disabled():
        return
    data = _load_health()
    sources = data.setdefault("sources", {})
    today = _today_str()
    for name, count in counts.items():
        st = sources.setdefault(
            name,
            {"error_streak": 0, "zero_streak": 0, "last_ok": "", "alerted": False, "last_error": ""},
        )
        if name in _run_errors:
            st["error_streak"] = st.get("error_streak", 0) + 1
            st["last_error"] = _run_errors[name]
        else:
            st["error_streak"] = 0
            st["last_error"] = ""
        if count > 0:
            st["zero_streak"] = 0
            st["last_ok"] = today
        else:
            st["zero_streak"] = st.get("zero_streak", 0) + 1
    _save_health(data)


def check_source_health() -> list[dict]:
    """Called by the alerter (the daily scan) after fetch_all(). Returns
    sources that have newly crossed the error or empty-result threshold, managing an
    'alerted' flag so each outage is reported once and re-armed on recovery.
    Returns a list of {source, error_streak, zero_streak, last_error}."""
    if _cache_disabled():
        return []
    data = _load_health()
    newly: list[dict] = []
    changed = False
    for name, st in data.get("sources", {}).items():
        if (
            st.get("error_streak", 0) >= HEALTH_ALERT_THRESHOLD
            or st.get("zero_streak", 0) >= ZERO_ALERT_THRESHOLD
        ):
            if not st.get("alerted"):
                st["alerted"] = True
                changed = True
                newly.append({
                    "source": name,
                    "error_streak": st.get("error_streak", 0),
                    "zero_streak": st.get("zero_streak", 0),
                    "last_error": st.get("last_error", ""),
                })
        elif st.get("alerted"):
            st["alerted"] = False  # recovered — re-arm for the next outage
            changed = True
    if changed:
        _save_health(data)
    return newly


# ── PubMed ─────────────────────────────────────────────────────────────────


def fetch_pubmed() -> list[Article]:
    articles: list[Article] = []
    try:
        r = requests.get(PUBMED_SEARCH, headers=HEADERS, timeout=20)
        r.raise_for_status()
        ids = r.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return articles

        fetch_url = PUBMED_FETCH + "&id=" + ",".join(ids)
        r2 = requests.get(fetch_url, headers=HEADERS, timeout=30)
        r2.raise_for_status()
        root = ET.fromstring(r2.content)

        for article_el in root.findall(".//PubmedArticle"):
            try:
                pmid = article_el.findtext(".//PMID", "")
                title = article_el.findtext(".//ArticleTitle", "").strip()
                abstract_texts = article_el.findall(".//AbstractText")
                abstract = " ".join(
                    (el.text or "") for el in abstract_texts
                ).strip()
                year = article_el.findtext(".//PubDate/Year", "")
                month = article_el.findtext(".//PubDate/Month", "")
                day = article_el.findtext(".//PubDate/Day", "")

                # Prefer the electronic publication date (ArticleDate) when
                # present — usually more precise than the journal's
                # issue-level PubDate, and always day-precise when present.
                ad = article_el.find(".//Article/ArticleDate")
                if ad is not None:
                    ad_year = ad.findtext("Year", "")
                    ad_month = ad.findtext("Month", "")
                    ad_day = ad.findtext("Day", "")
                    if ad_year and ad_month and ad_day:
                        year, month, day = ad_year, ad_month, ad_day

                # PubMed's PubDate is often incomplete (year-only or
                # year+month). Rather than fabricate a day, borrow one from
                # History (see _pubmed_history_day) when possible; the
                # frontend displays precision-aware dates based on whatever
                # structure survives here.
                if month and not day:
                    day = _pubmed_history_day(article_el, year, month)

                if month and day:
                    date = f"{year}-{month}-{day}"
                elif month:
                    date = f"{year}-{month}"
                else:
                    date = year
                authors_els = article_el.findall(".//Author")
                authors = []
                for a in authors_els[:3]:
                    last = a.findtext("LastName", "")
                    fore = a.findtext("ForeName", "")
                    if last:
                        authors.append(f"{last} {fore}".strip())

                doi = next(
                    (el.text for el in article_el.findall(".//ArticleId")
                     if el.get("IdType") == "doi" and el.text),
                    ""
                )
                url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
                if title and pmid:
                    articles.append(
                        Article(
                            title=title,
                            url=url,
                            source="PubMed",
                            abstract=abstract,
                            date=date,
                            authors=authors,
                            doi=doi,
                        )
                    )
            except Exception:
                continue
    except Exception as e:
        print(f"[PubMed] Error: {e}")
        _record_error("PubMed", e)
    return articles


# ── Semantic Scholar ────────────────────────────────────────────────────────


def search_semantic_scholar(date_from: str, date_to: str, limit: int) -> list[Article]:
    """Newest papers in a date range (YYYY-MM-DD). Raises on failure."""
    params = {
        "query": SEMANTIC_SCHOLAR_QUERY,
        "fields": "title,abstract,year,authors,externalIds,publicationDate",
        "sort": "publicationDate:desc",
        "publicationDateOrYear": f"{date_from}:{date_to}",
    }
    # 429s still happen now and then despite the API key, so back off and retry.
    for wait in (3, 6, 12, 24, 0):
        r = requests.get(
            SEMANTIC_SCHOLAR_API,
            params=params,
            headers=_semantic_scholar_headers(),
            timeout=30,
        )
        if r.status_code != 429 or not wait:
            break
        print(f"[Semantic Scholar] 429 rate-limited, retrying in {wait}s...")
        time.sleep(wait)
    r.raise_for_status()

    articles: list[Article] = []
    for paper in (r.json().get("data") or [])[:limit]:
        doi = (paper.get("externalIds") or {}).get("DOI", "")
        articles.append(
            Article(
                title=(paper.get("title") or "").strip(),
                url=(
                    f"https://doi.org/{doi}"
                    if doi
                    else f"https://www.semanticscholar.org/paper/{paper.get('paperId', '')}"
                ),
                source="Semantic Scholar",
                abstract=(paper.get("abstract") or "").strip(),
                date=paper.get("publicationDate") or str(paper.get("year") or ""),
                authors=[a.get("name", "") for a in (paper.get("authors") or [])[:3]],
                doi=doi,
            )
        )
    return articles


def fetch_semantic_scholar() -> list[Article]:
    try:
        # Ending today keeps out papers with a future issue date.
        today = datetime.utcnow()
        return search_semantic_scholar(
            (today - timedelta(days=60)).strftime("%Y-%m-%d"),
            today.strftime("%Y-%m-%d"),
            SEMANTIC_SCHOLAR_MAX,
        )
    except Exception as e:
        print(f"[Semantic Scholar] Error: {e}")
        _record_error("Semantic Scholar", e)
        return []


# ── Psychedelic Alpha ───────────────────────────────────────────────────────


def fetch_psychedelic_alpha() -> list[Article]:
    articles: list[Article] = []

    # Try RSS first
    try:
        feed = feedparser.parse(
            PSYCHEDELIC_ALPHA_RSS, request_headers={"User-Agent": HEADERS["User-Agent"]}
        )
        if feed.entries:
            for entry in feed.entries[:10]:
                articles.append(
                    Article(
                        title=entry.get("title", "").strip(),
                        url=entry.get("link", ""),
                        source="Psychedelic Alpha",
                        abstract=BeautifulSoup(
                            entry.get("summary", ""), "lxml"
                        ).get_text()[:500],
                        date=_entry_date(entry),
                    )
                )
            return articles
    except Exception:
        pass

    # Fallback: scrape news index
    try:
        time.sleep(2)
        r = requests.get(PSYCHEDELIC_ALPHA_NEWS, headers=HEADERS, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        for item in soup.select("article, .post, .news-item")[:10]:
            a_tag = item.find("a", href=True)
            if not a_tag:
                continue
            title = a_tag.get_text(strip=True)
            href = a_tag["href"]
            if not href.startswith("http"):
                href = "https://psychedelicalpha.com" + href
            articles.append(
                Article(
                    title=title,
                    url=href,
                    source="Psychedelic Alpha",
                    abstract="",
                    date=_today_str(),
                )
            )
    except Exception as e:
        print(f"[Psychedelic Alpha] Error: {e}")
        _record_error("Psychedelic Alpha", e)
    return articles


# ── Swepub ─────────────────────────────────────────────────────────────────


def fetch_swepub() -> list[Article]:
    articles: list[Article] = []
    try:
        now = datetime.utcnow()
        # Universities register publications late, so keep last year's in
        # view during the first quarter.
        years = f"{now.year - 1} OR {now.year}" if now.month <= 3 else str(now.year)
        records = kb_xsearch.search(
            f"({SWEPUB_TERMS}) AND år:({years})", HEADERS, database="swepub"
        )
        records.sort(key=lambda rec: rec.added, reverse=True)
        for rec in records[:SWEPUB_MAX]:
            # Swepub only gives a publication year. The date the record was
            # added is day-precise; use it when it falls in that same year.
            same_year = rec.added and rec.added[:4] == rec.year
            articles.append(
                Article(
                    title=rec.title,
                    url=rec.url,
                    source="SwePub",
                    abstract=rec.abstract,
                    date=rec.added if same_year else rec.year,
                    authors=rec.authors,
                    doi=rec.doi,
                )
            )
    except Exception as e:
        print(f"[SwePub] Error: {e}")
        _record_error("SwePub", e)
    return articles


# ── Europe PMC ─────────────────────────────────────────────────────────────


def fetch_europe_pmc() -> list[Article]:
    articles: list[Article] = []
    try:
        r = requests.get(EUROPE_PMC_API, headers=HEADERS, timeout=60)
        r.raise_for_status()
        results = r.json().get("resultList", {}).get("result", [])
        for item in results:
            doi = item.get("doi", "")
            pmid = item.get("pmid", "")
            pmcid = item.get("pmcid", "")
            if doi:
                url = f"https://doi.org/{doi}"
            elif pmid:
                url = f"https://europepmc.org/article/MED/{pmid}"
            elif pmcid:
                url = f"https://europepmc.org/article/PMC/{pmcid}"
            else:
                continue
            title = item.get("title", "").strip()
            if not title:
                continue
            author_str = item.get("authorString", "")
            authors = [a.strip() for a in author_str.split(",")][:3] if author_str else []
            date = item.get("firstPublicationDate", str(item.get("pubYear", "")))
            articles.append(
                Article(
                    title=title,
                    url=url,
                    source="Europe PMC",
                    abstract=item.get("abstractText", "").strip(),
                    date=date,
                    authors=authors,
                    doi=doi,
                )
            )
    except Exception as e:
        print(f"[Europe PMC] Error: {e}")
        _record_error("Europe PMC", e)
    return articles


# ── EU Clinical Trials Register ─────────────────────────────────────────────


def fetch_euctr() -> list[Article]:
    articles: list[Article] = []
    try:
        time.sleep(2)
        r = requests.get(EUCTR_SEARCH, headers=HEADERS, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "lxml")
        for trial in soup.select(".result, li.result, .search-result")[:10]:
            a_tag = trial.find("a", href=True)
            if not a_tag:
                continue
            title = a_tag.get_text(strip=True)
            href = a_tag["href"]
            if not href.startswith("http"):
                href = "https://www.clinicaltrialsregister.eu" + href
            desc_el = trial.find(class_=["outcome", "objective", "description", "summary"])
            abstract = desc_el.get_text(strip=True)[:500] if desc_el else ""
            date_el = trial.find(class_=["date", "start-date", "first-received"])
            date = date_el.get_text(strip=True)[:10] if date_el else _today_str()
            if title:
                articles.append(
                    Article(
                        title=title,
                        url=href,
                        source="EU Clinical Trials Register",
                        abstract=abstract,
                        date=date,
                    )
                )
    except Exception as e:
        print(f"[EUCTR] Error: {e}")
        _record_error("EU Clinical Trials Register", e)
    return articles


# ── OpenAIRE ───────────────────────────────────────────────────────────────


def _openaire_str(obj) -> str:
    """Extract a string value from OpenAIRE's deeply nested JSON."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        return obj.get("$", "")
    if isinstance(obj, list) and obj:
        return _openaire_str(obj[0])
    return ""


def fetch_openaire() -> list[Article]:
    articles: list[Article] = []
    try:
        r = requests.get(OPENAIRE_API, headers=HEADERS, timeout=30)
        r.raise_for_status()
        results = (
            r.json()
            .get("response", {})
            .get("results", {})
            .get("result", [])
        )
        if not isinstance(results, list):
            results = [results]
        for item in results:
            meta = (
                item.get("metadata", {})
                .get("oaf:entity", {})
                .get("oaf:result", {})
            )
            title = _openaire_str(meta.get("title", ""))
            if not title:
                continue

            # DOI → best URL
            pids = meta.get("pid", [])
            if not isinstance(pids, list):
                pids = [pids]
            doi = next(
                (
                    p.get("$", "")
                    for p in pids
                    if isinstance(p, dict) and p.get("@classid") == "doi"
                ),
                "",
            )
            url = f"https://doi.org/{doi}" if doi else ""

            # Fallback: first web resource in instances
            if not url:
                instances = meta.get("instance", [])
                if not isinstance(instances, list):
                    instances = [instances]
                for inst in instances:
                    wr = inst.get("webresource", []) if isinstance(inst, dict) else []
                    if not isinstance(wr, list):
                        wr = [wr]
                    for w in wr:
                        candidate = _openaire_str(w)
                        if candidate.startswith("http"):
                            url = candidate
                            break
                    if url:
                        break
            if not url:
                continue

            abstract = _openaire_str(meta.get("description", ""))[:1500]
            date = _openaire_str(meta.get("dateofacceptance", ""))[:10]
            creators = meta.get("creator", [])
            if not isinstance(creators, list):
                creators = [creators]
            authors = [_openaire_str(c) for c in creators[:3]]

            articles.append(
                Article(
                    title=title.strip(),
                    url=url,
                    source="OpenAIRE",
                    abstract=abstract,
                    date=date or _today_str(),
                    authors=authors,
                    doi=doi,
                )
            )
    except Exception as e:
        print(f"[OpenAIRE] Error: {e}")
        _record_error("OpenAIRE", e)
    return articles


# ── Main ───────────────────────────────────────────────────────────────────


def fetch_all() -> list[Article]:
    cached = _load_cache()
    if cached is not None:
        print(f"[fetch] Using today's cache ({len(cached)} articles) — "
              f"skipping live fetch. Set FETCH_NO_CACHE=1 to force refresh.")
        return cached

    _run_errors.clear()

    print("[fetch] PubMed...")
    pubmed = fetch_pubmed()
    print(f"  → {len(pubmed)} articles")

    time.sleep(1)
    print("[fetch] Semantic Scholar...")
    ss = fetch_semantic_scholar()
    print(f"  → {len(ss)} articles")

    time.sleep(2)
    print("[fetch] Psychedelic Alpha...")
    pa = fetch_psychedelic_alpha()
    print(f"  → {len(pa)} articles")

    time.sleep(1)
    print("[fetch] SwePub...")
    swepub = fetch_swepub()
    print(f"  → {len(swepub)} articles")

    time.sleep(2)
    print("[fetch] Europe PMC...")
    epmc = fetch_europe_pmc()
    print(f"  → {len(epmc)} articles")

    time.sleep(3)
    print("[fetch] EU Clinical Trials Register...")
    euctr = fetch_euctr()
    print(f"  → {len(euctr)} articles")

    time.sleep(2)
    print("[fetch] OpenAIRE...")
    openaire = fetch_openaire()
    print(f"  → {len(openaire)} articles")

    by_source = {
        "PubMed": pubmed,
        "Semantic Scholar": ss,
        "Psychedelic Alpha": pa,
        "SwePub": swepub,
        "Europe PMC": epmc,
        "EU Clinical Trials Register": euctr,
        "OpenAIRE": openaire,
    }
    _update_source_health({name: len(items) for name, items in by_source.items()})

    all_articles = [a for items in by_source.values() for a in items]
    all_articles = [a for a in all_articles if a.url and a.title]

    # Deduplicate: DOI first (catches cross-source duplicates), then URL
    seen_dois: set[str] = set()
    seen_urls: set[str] = set()
    deduped: list[Article] = []
    for a in all_articles:
        if a.doi:
            if a.doi in seen_dois:
                continue
            seen_dois.add(a.doi)
        if a.url in seen_urls:
            continue
        seen_urls.add(a.url)
        deduped.append(a)

    removed = len(all_articles) - len(deduped)
    if removed:
        print(f"  → dedup removed {removed} cross-source duplicates")

    _write_cache(deduped)
    return deduped
