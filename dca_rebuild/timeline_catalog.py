"""Unified dated LiteFeet timeline.

Combines editorial research chapters, attributed historical milestones, archived
events, moves, people and music. Unknown dates stay undated; period anchors for
research chapters describe an era, not a claimed date of creation.
"""
from functools import lru_cache
import re
from calendar import month_name
from datetime import date, datetime
from zoneinfo import ZoneInfo

from dca_rebuild.archive_catalog import all_records, PAGE_SIZE, MAX_PAGE_SIZE
from dca_rebuild.archive_history_guide import load_history_guide

# Contextual anchor years place long-running topics alongside dated records.
# They are NOT invented event dates.
TOPIC_PERIODS = {
    "what-is-litefeet": ("2000–2026 / OVERVIEW", 2000),
    "harlem-shake": ("1980S ONWARD / HISTORICAL CONTEXT", 1981),
    "early-get-lite": ("1999–2006 / HISTORICAL CONTEXT", 1999),
    "people-crews": ("2000S ONWARD / HISTORICAL CONTEXT", 2004),
    "movement-vocabulary": ("2000S ONWARD / HISTORICAL CONTEXT", 2004),
    "music-history": ("2006–2015 / HISTORICAL CONTEXT", 2006),
    "battles-spaces": ("2000S ONWARD / HISTORICAL CONTEXT", 2005),
    "showtime": ("2011–2015 / HISTORICAL CONTEXT", 2011),
    "beyond-new-york": ("2013–2026 / HISTORICAL CONTEXT", 2013),
    "documentaries": ("2013–2026 / HISTORICAL CONTEXT", 2013),
    "open-questions": ("ONGOING RESEARCH / NOT DATED", 0),
}


def _sources(guide, refs):
    return [
        {"title": guide["sources"][key]["title"],
         "url": guide["sources"][key]["url"]}
        for key in refs
    ]


def record_metadata(item):
    """Archive metadata: year/month/date/type, plus host for events only.

    Unknown dates remain explicitly unknown instead of being inferred from
    contextual sorting anchors or unpublished research.
    """
    full_date = item.get("date") or ""
    year, month, day = ("YEAR UNKNOWN", "MONTH UNKNOWN", "DATE UNKNOWN")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", full_date):
        year, month, day = full_date.split("-")
    elif re.fullmatch(r"\d{4}-\d{2}", full_date):
        year, month = full_date.split("-")
    elif re.fullmatch(r"\d{4}", full_date):
        year = full_date
    else:
        label = item.get("date_label") or ""
        match = re.search(r"\b(?:19|20)\d{2}\b", label)
        if match:
            year = match.group()
            month_labels = (
                "January", "February", "March", "April", "May", "June",
                "July", "August", "September", "October", "November", "December"
            )
            for index, name in enumerate(month_labels, 1):
                if re.search(r"\b" + name + r"\b", label, re.I):
                    month = name
                    break

    if month.isdigit() and 1 <= int(month) <= 12:
        month = month_name[int(month)]

    collection = item.get("collection")
    if collection == "events":
        hosts = [value for label, value in (item.get("information") or [])
                 if label in ("Host", "Hosts") and value]
        presenter = item.get("presenter") or ""
        # An organization on the actual flyer, not a guessed promoter.
        organization = (hosts[0] if hosts else presenter) or "HOST NOT CONFIRMED"
        return dict(meta_parts=(year, month, day, "EVENTS", organization))
    kind = {
        "dancer_profile": "DANCER",
        "team_profile": "TEAM",
        "crew_profile": "TEAM",
        "move_info": "LITEFEET MOVE",
        "historical_claim": "HISTORY",
        "award_archive": "AWARDS",
        "film": "SCHEDULED FILM RELEASE",
    }.get(item.get("record_type"))
    if not kind:
        kind = {"people": "DANCER / TEAM", "music": "LITEFEET MUSIC",
                "moves": "LITEFEET MOVE", "awards": "AWARDS",
                "history": "HISTORY"}.get(collection, "ARCHIVE")
    return dict(meta_parts=(year, month, day, kind))


def _milestone_year(label):
    years = re.findall(r"(?:19|20)\d{2}", label)
    return int(years[0]) if years else 0


@lru_cache(maxsize=1)
def all_timeline_entries():
    guide = load_history_guide()
    entries = [dict(
        slug="litefeet-awards-2026", title="5th Annual LiteFeet Awards",
        collection="awards", date="2026-11-22", date_label="November 22, 2026",
        period="November 22, 2026", sort_year=2026, sort_date="2026-11-22",
        href="/awards/litefeet-awards/2026",
        summary="The November 20–22 awards weekend concluded at District 385 in Ridgewood, Queens. The Vault’s results page records seven winners.",
        detail=[], kind="record",
        sources=[{"title": "LiteFeet Awards weekend announcement",
                  "url": "https://www.instagram.com/p/DfSiFkAijqf/"}],
        meta_parts=("2026", "November", "22", "Awards"),
        search="5th annual litefeet awards 2026 november ridgewood queens district 385 winners results",
    )]
    for item in all_records():
        # Music releases/research have separate Music and Media destinations.
        # Retain the source record and canonical detail URL for old bookmarks.
        if item.get("collection") == "music":
            continue
        label = item.get("date_label") or "DATE UNDER REVIEW"
        year = int(item["date"][:4]) if item.get("date") else 0
        sources = item.get("research_sources") or []
        if not sources and str(item.get("source_url", "")).startswith("https://"):
            sources = [{"url": item["source_url"], "title": item["source_label"]}]
        entries.append(dict(
            slug=item["slug"], title=item["title"], collection=item["collection"],
            date=item.get("date") or "", date_label=label,
            period=label if item.get("date") else "DATE UNDER REVIEW",
            sort_year=year, sort_date=item.get("date") or "",
            href="/archive/records/" + item["slug"],
            summary=item.get("summary") or "",
            detail=[], sources=sources, kind="record",
            **record_metadata(item),
            search=" ".join([item["title"], item.get("summary") or "",
                             item.get("collection") or "", item.get("related_to") or "",
                             item.get("presenter") or "",
                             " ".join(value for label, value in (item.get("information") or [])
                                      if label in ("Host", "Hosts") and value)]).casefold(),
        ))
    for index, milestone in enumerate(guide["timeline"]):
        year = _milestone_year(milestone["year"])
        sources = _sources(guide, milestone["sources"])
        text = milestone["detail"]
        entries.append(dict(
            slug="milestone-" + str(index), title=text,
            collection="history", date="", date_label=milestone["year"],
            period=milestone["year"], sort_year=year, sort_date=f"{year:04d}-01-01",
            href="", summary="", detail=[],
            sources=sources, kind="milestone",
            search=(" ".join([milestone["year"], text] + [s["title"] for s in sources])).casefold(),
        ))
    for chapter in guide["chapters"]:
        period, year = TOPIC_PERIODS[chapter["id"]]
        detail = []
        source_keys = []
        for paragraph in chapter["paragraphs"]:
            detail.append(dict(text=paragraph["text"],
                               sources=_sources(guide, paragraph["sources"])))
            source_keys.extend(paragraph["sources"])
        for title, description, keys in chapter["items"]:
            detail.append(dict(text=title + ": " + description,
                               sources=_sources(guide, keys)))
            source_keys.extend(keys)
        sources = _sources(guide, dict.fromkeys(source_keys))
        entries.append(dict(
            slug="topic-" + chapter["id"], title=chapter["title"],
            collection="history", date="", date_label=period, period=period,
            sort_year=year, sort_date=f"{year:04d}-01-01" if year else "",
            href="", summary=chapter["subtitle"], detail=detail,
            sources=sources, kind="chapter",
            search=(" ".join([chapter["title"], chapter["subtitle"], period] +
                             [item["text"] for item in detail])).casefold(),
        ))
    entries.sort(key=lambda x: (x["sort_year"], x["sort_date"], x["slug"]), reverse=True)
    if len({x["slug"] for x in entries}) != len(entries):
        raise ValueError("Duplicate timeline entries")
    return tuple(entries)


def special_event_entries(session_factory=None, today=None):
    """Include dated one-off public events without expanding recurring sessions."""
    from dca_rebuild.upcoming_calendar import curated_events, event_slug, CATEGORY_NAMES
    from dca_rebuild.models import VaultGatheringSubmission

    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    candidates = []
    for item in curated_events():
        if item.get("category") in ("lab", "class") or item.get("recurrence_rule", "none") != "none":
            continue
        candidates.append(dict(title=item.get("title"), date=item.get("date"),
            category=item.get("category"), host=item.get("host"),
            summary=item.get("description"), key="curated"))
    if session_factory is not None:
        with session_factory() as db:
            rows = db.query(VaultGatheringSubmission).filter(
                VaultGatheringSubmission.status == "approved",
                VaultGatheringSubmission.start_date <= today.isoformat()
            ).all()
            for row in rows:
                if (row.recurrence_rule or "none") != "none" or row.gathering_type in ("lab", "class"):
                    continue
                candidates.append(dict(title=row.title, date=row.start_date,
                    category=row.gathering_type, host=row.hosts, summary=row.description,
                    key=str(row.id)))
    entries = []
    for item in candidates:
        try:
            day = date.fromisoformat(item["date"])
        except (TypeError, ValueError):
            continue
        if day > today or not item["title"]:
            continue
        title, host = item["title"], item["host"] or "HOST NOT CONFIRMED"
        slug = "special-event-" + day.isoformat() + "-" + event_slug(title) + "-" + item["key"]
        href = "/calendar/events/" + day.isoformat() + "/" + event_slug(title)
        entries.append(dict(slug=slug, title=title, collection="events",
            date=day.isoformat(), date_label=day.strftime("%B %d, %Y"),
            period=day.strftime("%B %d, %Y"), sort_year=day.year, sort_date=day.isoformat(),
            href=href, summary=item["summary"] or "", detail=[], sources=[],
            kind="record", meta_parts=(str(day.year), month_name[day.month], str(day.day), "EVENTS", host),
            search=" ".join([title, host, item["summary"] or "", "events",
                             CATEGORY_NAMES.get(item["category"], "Event"), day.isoformat()]).casefold()))
    return entries


def timeline_browse(query="", collection="all", page=1, page_size=PAGE_SIZE, eras=(), session_factory=None):
    query = re.sub(r"\s+", " ", (query or "").strip()).casefold()[:120]
    page = max(1, min(int(page), 10000))
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    available = {"all", "events", "history", "moves", "people", "awards"}
    if collection == "music":
        return {"items": [], "count": 0, "page": page, "has_more": False,
                "next_page": None, "query": query, "collection": collection}
    if collection not in available:
        collection = "all"
    tokens = query.split()
    entries = list(all_timeline_entries())
    seen_events = {(item.get("date"), item["title"].casefold()) for item in entries
                   if item["collection"] == "events"}
    for item in special_event_entries(session_factory):
        identity = (item["date"], item["title"].casefold())
        if identity not in seen_events:
            entries.append(item)
            seen_events.add(identity)
    for index, era in enumerate(eras or ()):
        year = int(era.get("start_year") or 0)
        span = str(year) if year else "PERIOD UNDATED"
        if era.get("end_year") and int(era["end_year"]) != year:
            span += "–" + str(era["end_year"])
        description = era.get("description") or ""
        entries.append(dict(
            slug="published-era-" + str(index), title=era.get("name") or "HISTORICAL ERA",
            collection="history", date="", date_label=span,
            period=span + " / PUBLISHED ERA", sort_year=year,
            sort_date=f"{year:04d}-01-01" if year else "",
            href="", summary=description, detail=[], sources=[], kind="era",
            search=(" ".join([str(era.get("name") or ""), description, span])).casefold()
        ))
    entries.sort(key=lambda x: (x["sort_year"], x["sort_date"], x["slug"]), reverse=True)
    records = [item for item in entries
               if (collection == "all" or item["collection"] == collection)
               and all(token in item["search"] for token in tokens)]
    start = (page - 1) * page_size
    return dict(items=records[start:start + page_size], count=len(records),
                page=page, has_more=start + page_size < len(records),
                next_page=page + 1, query=query, collection=collection)


def timeline_payload(entry):
    """Public-safe, consistent payload for both static and loaded timeline rows."""
    payload = {key: entry[key] for key in (
        "slug", "title", "collection", "date", "date_label", "period",
        "href", "summary", "detail", "sources", "kind"
    )}
    if "meta_parts" in entry:
        payload["meta_parts"] = list(entry["meta_parts"])
    return payload
