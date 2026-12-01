"""Public API of the meta-ad-library tool: `scrape()` one Facebook Page x Region x Shown period to CSV."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from adrenalin.common.cache import ExtractionCache
from adrenalin.common.http import PacedSession, run_session
from adrenalin.common.ocr import recognize
from adrenalin.common.geo import region_label, region_to_geo_id
from adrenalin.common.output import (
    cache_dir, cached_entity_name, entity_dir, previous_stage_seconds, write_csv_atomic, write_json_atomic)
from adrenalin.common.pipeline import Pipeline, RunResult, WorkQueue
from adrenalin.common.progress import run_progress, stage_bar
from adrenalin.common.runlog import run_log
from adrenalin.tools.meta_ad_library.client import MetaClient, MetaQuery, country_code
from adrenalin.tools.meta_ad_library.hosts import HOSTS
from adrenalin.tools.meta_ad_library.landing import campaign_name, destination, landing_domain
from adrenalin.tools.meta_ad_library.parse import DocNotFound
from adrenalin.tools.meta_ad_library.stages import (
    FATAL,
    STAGE_NAMES,
    MetaContext,
    MetaStages,
    media_urls,
    row_from_payload,
    row_items,
)

TOOL_NAME = "meta-ad-library"
log = logging.getLogger(__name__)

CSV_FIELDS = [
    "library_id", "ad_library_url", "page_id", "page_name", "variation", "display_format", "is_active",
    "start_date", "end_date", "platforms", "collation_id", "collation_count", "body", "title", "link_description",
    "caption", "cta_text", "link_url", "card_titles", "card_bodies", "card_links", "image_urls", "image_files",
    "video_urls", "image_text", "eu_total_reach", "eu_reach_by_country", "uk_total_reach", "payer", "beneficiary",
    # from the row's own link_url (and caption) and its media files on disk, at export
    "campaign_name", "destination", "landing_domain", "media_hash",
]

EU_COUNTRIES = frozenset("AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split())
DOC_NOT_FOUND = ("Meta changed its Ad Library queries (GraphQL document not found); "
                 "update SEARCH_DOC_ID / DETAIL_DOC_ID in tools/meta_ad_library/client.py")
INACTIVE_NOTE = ("Inactive Creatives outside the EU are only partly listed by Meta; "
                 "don't read stopped counts as complete.")
NO_EARLIER_RUN = ("no earlier run of Page {page_id} under {out}: nothing to export "
                  "(run without --stage export first)")
_PAGE_ARG_ERROR = "expected a numeric Page ID or an Ad Library URL containing view_all_page_id=…"
_VIEW_ALL = re.compile(r"[?&]view_all_page_id=(\d+)(?:&|#|$)")


@dataclass(frozen=True)
class MetaOptions:
    page_id: str
    region: str = "anywhere"
    status: str = "all"  # all | active | inactive
    start: date | None = None
    end: date | None = None
    variations: bool = False  # one row per Variation (DCO Creatives), else Variation 1 only
    eu_reach: bool = False  # one detail request per Creative
    ocr: bool = False  # read the text in the downloaded media files
    wait_on_block: bool = False
    solve_captcha: bool = False
    stage: str | None = None  # list | fetch | export
    out: Path = Path("out")
    proxies: tuple[str, ...] = ()
    progress: bool = False  # tqdm progress bars on stderr


@dataclass
class MetaResult:
    csv_path: Path
    rows: int
    blocked_until: float | None
    failed: dict[str, int]
    errors: list[str] = field(default_factory=list)
    # False: the listing did not finish (Incomplete run), so the CSV covers only the Creatives listed so far
    listing_complete: bool = True
    listed: int = 0
    summary_path: Path | None = None
    # Meta changed its GraphQL queries (`DocNotFound`): the run stopped and the only fix is updating the doc_ids
    doc_not_found: bool = False


def parse_page_arg(text: str) -> str:
    """A Page ID from digits or from any URL with `view_all_page_id=<digits>`."""
    text = text.strip()
    if text.isascii() and text.isdigit():
        return text
    if m := _VIEW_ALL.search(text):
        return m.group(1)
    raise ValueError(_PAGE_ARG_ERROR)


def make_session(out: Path, proxies: tuple[str, ...] = (), wait_on_block: bool = False, *,
                 solve_captcha: bool = False) -> PacedSession:
    return run_session(out, HOSTS, proxies=proxies, wait_on_block=wait_on_block, solve_captcha=solve_captcha)


def _query(options: MetaOptions) -> MetaQuery:
    if options.start and options.end and options.start > options.end:
        raise ValueError(f"start {options.start} is after end {options.end}")
    region_to_geo_id(options.region)  # ValueError for an unknown Region
    if options.stage not in (None, "list", "fetch", "export"):
        raise ValueError(f"stage must be list, fetch or export, not {options.stage!r}")
    if options.status not in ("all", "active", "inactive"):
        raise ValueError(f"status must be all, active or inactive, not {options.status!r}")
    return MetaQuery(options.page_id, country_code(options.region), options.status, options.start, options.end)


def _entity_name(client: MetaClient, page_id: str, out: Path) -> str:
    """The entity folder's name: the Page's name and ID (two Pages can share a name), or the ID alone when the
    Page has no name. The name is cached in `meta_pages.json`, else taken from the first Creative of an
    unfiltered listing (so a narrow run still names the Page)."""
    def lookup() -> str | None:
        try:
            page = client.search(MetaQuery(page_id, "ALL", "all", None, None), None)
        except DocNotFound as e:
            raise ValueError(DOC_NOT_FOUND) from e
        return next((c.page_name for c in page.creatives if c.page_name), None)

    name = cached_entity_name(out, "meta_pages.json", page_id, lookup)
    return f"{name} {page_id}" if name else page_id


def _known_entity(out: Path, page_id: str, run_name: str) -> Path:
    """The entity folder an earlier run of the Page made, found offline from the `entity.json` markers (an export
    needs no Page name lookup). A folder holding the run wins when two belong to the Page."""
    found = []
    for marker in sorted((out / TOOL_NAME).glob("*/entity.json")):
        try:
            if json.loads(marker.read_text(encoding="utf-8")).get("id") == page_id:
                found.append(marker.parent)
        except (OSError, ValueError, AttributeError):
            continue
    if not found:
        raise ValueError(NO_EARLIER_RUN.format(page_id=page_id, out=out))
    return next((d for d in found if (d / "runs" / run_name).is_dir()), found[0])


def run_dir_name(options: MetaOptions) -> str:
    name = f"{region_label(options.region)}_{options.status}_{options.start or 'all'}_{options.end or 'all'}"
    return name + ("_variations" if options.variations else "")


def _join(values) -> str:
    return " | ".join(values)


def _blank(v) -> object:
    return "" if v is None else v


class _MediaHashes:
    """`media_hash` of a row: the first 16 hex digits of each media file's SHA-256, in `image_files` order, "" for
    a file missing on disk (so the hashes stay aligned with the files). Each file is hashed once per export."""

    def __init__(self, entity: Path):
        self._entity = entity
        self._known: dict[str, str] = {}

    def _hash(self, rel: str) -> str:
        if rel not in self._known:
            try:
                self._known[rel] = hashlib.sha256((self._entity / rel).read_bytes()).hexdigest()[:16]
            except OSError:
                self._known[rel] = ""
        return self._known[rel]

    def __call__(self, files: list[str]) -> str:
        hashes = [self._hash(rel) for rel in files]
        return _join(hashes) if any(hashes) else ""


def _fill_collation_counts(rows: list[dict]) -> None:
    """Meta gives a Collation group's count on its first member only: every row of the group gets the largest
    count any member has in this run."""
    counts: dict[str, int] = {}
    for r in rows:
        if r["collation_id"] and r["collation_count"] != "":
            counts[r["collation_id"]] = max(counts.get(r["collation_id"], 0), int(r["collation_count"]))
    for r in rows:
        if r["collation_id"] in counts:
            r["collation_count"] = counts[r["collation_id"]]


def _rows(q: WorkQueue, entity: Path) -> list[dict]:
    # whatever OCR results the queue holds, also from an earlier run with --ocr
    texts = {key: (r or {}).get("image_text", "") for key, r in q.results("ocr")}
    media_hash = _MediaHashes(entity)
    rows: dict[str, dict] = {}
    for item in row_items(q):
        if item.key in rows:
            continue
        c, v, n = row_from_payload(item.payload)
        eu = item.payload.get("eu_reach") or {}
        cards = v.cards
        files = ((item.result or {}).get("image_files")) or []
        rows[item.key] = {
            "library_id": c.library_id,
            "ad_library_url": f"https://www.facebook.com/ads/library/?id={c.library_id}",
            "page_id": c.page_id, "page_name": c.page_name, "variation": n, "display_format": c.display_format,
            "is_active": str(c.is_active).lower(), "start_date": c.start_date.isoformat(),
            "end_date": c.end_date.isoformat() if c.end_date else "", "platforms": _join(c.platforms),
            "collation_id": _blank(c.collation_id), "collation_count": _blank(c.collation_count),
            "body": v.body, "title": v.title, "link_description": v.link_description, "caption": v.caption,
            "cta_text": v.cta_text, "link_url": v.link_url,
            "card_titles": _join(k.title for k in cards), "card_bodies": _join(k.body for k in cards),
            "card_links": _join(k.link_url for k in cards),
            "image_urls": _join(media_urls(v)),
            "image_files": _join(files),
            "video_urls": _join([*v.video_urls, *(k.video_url for k in cards if k.video_url)]),
            "image_text": texts.get(item.key, ""),
            "eu_total_reach": _blank(eu.get("eu_total")),
            "eu_reach_by_country": json.dumps(eu["eu_by_country"], separators=(",", ":"), sort_keys=True)
            if eu.get("eu_by_country") else "",
            "uk_total_reach": _blank(eu.get("uk_total")),
            "payer": eu.get("payer", ""), "beneficiary": eu.get("beneficiary", ""),
            "campaign_name": campaign_name(v.link_url), "destination": destination(v.link_url),
            "landing_domain": landing_domain(v.link_url, v.caption), "media_hash": media_hash(files),
        }
    out = sorted(rows.values(), key=lambda r: (r["library_id"], r["variation"]))
    _fill_collation_counts(out)
    return out


def _listing_complete(q: WorkQueue) -> bool:
    return bool(q.get_meta("list_done")) and not any(
        it.status in ("pending", "running", "failed") for it in q.items("list"))


_STAGE_LABELS = {"list": ("list", "page"), "detail": ("detail", "creative"), "fetch": ("fetch", "ad"),
                 "ocr": ("ocr", "ad")}


def scrape(options: MetaOptions, *, session: PacedSession | None = None, ocr=recognize,
           poll: float = 0.2, today: Callable[[], date] = date.today) -> MetaResult:
    """Run (or resume) one scrape and export its CSV. Raises on setup errors; reports run outcomes.
    Messages go to the `adrenalin` logger (and `run.log` in the run folder). `today` dates the listing (an open
    Shown period is listed again at most once a day)."""
    query = _query(options)
    if options.stage == "export":
        return _export_only(options)
    own_session = session is None
    if own_session:
        session = make_session(options.out, options.proxies, options.wait_on_block,
                               solve_captcha=options.solve_captcha)
    cache: ExtractionCache | None = None
    q: WorkQueue | None = None
    try:
        client = MetaClient(session, today=today)
        ent = entity_dir(options.out, TOOL_NAME, options.page_id, _entity_name(client, options.page_id, options.out))
        cache = ExtractionCache(cache_dir(options.out) / "extract.sqlite3")
        run = ent / "runs" / run_dir_name(options)
        run.mkdir(parents=True, exist_ok=True)
        with run_log(run):
            q = WorkQueue(run / "state.sqlite3")
            ctx = MetaContext(client=client, session=session, query=query, entity=ent, cache=cache,
                              variations=options.variations, eu_reach=options.eu_reach, ocr=options.ocr,
                              today=today, recognize=ocr)
            return _scrape_run(options, q, MetaStages(ctx), run=run, entity=ent, poll=poll)
    finally:
        if q is not None:
            q.close()
        if cache is not None:
            cache.close()
        if own_session:
            session.close()


def _export_only(options: MetaOptions) -> MetaResult:
    """`--stage export`: the CSV from the queue and the media files on disk. Offline: no session, no browser and
    no Page name lookup (the entity folder is found from an earlier run's `entity.json`)."""
    run_name = run_dir_name(options)
    run = _known_entity(options.out, options.page_id, run_name) / "runs" / run_name
    run.mkdir(parents=True, exist_ok=True)
    with run_log(run):
        q = WorkQueue(run / "state.sqlite3")
        try:
            return _export(options, q, None, run=run, entity=run.parents[1])
        finally:
            q.close()


def _scrape_run(options: MetaOptions, q: WorkQueue, stages_obj: MetaStages, *, run: Path, entity: Path,
                poll: float) -> MetaResult:
    stages_obj.prepare(q, options.stage)
    stages = stages_obj.stages(q, options.stage)
    bars = [stage_bar(s.name, *_STAGE_LABELS[s.name]) for s in stages]
    with run_progress(q, bars, options.progress and bool(stages)):
        rr = Pipeline(q, stages, poll=poll, fatal=FATAL).run() if stages else RunResult()
    return _export(options, q, rr, run=run, entity=entity)


def _export(options: MetaOptions, q: WorkQueue, rr: RunResult | None, *, run: Path, entity: Path) -> MetaResult:
    """Write `ads.csv` and `summary.json` from the queue. `rr` is None when no stage ran (`--stage export`)."""
    rows = _rows(q, entity)
    csv_path = run / "ads.csv"
    n = write_csv_atomic(csv_path, CSV_FIELDS, rows)
    summary_path = run / "summary.json"
    if rr is None:  # nothing ran (`--stage export`): keep the stage times of the run that did the work
        rr = RunResult()
        rr.stage_seconds = previous_stage_seconds(summary_path)
    listed = {r["library_id"] for r in rows}
    complete = _listing_complete(q)
    write_json_atomic(summary_path, {
        "listed": len(listed), "listing_complete": complete, "rows": n,
        "inactive_listed": len({r["library_id"] for r in rows if r["is_active"] == "false"}),
        "stage_seconds": {s: {k: round(v, 1) for k, v in t.items()} for s, t in rr.stage_seconds.items()},
    })
    failed = {s: k for s in STAGE_NAMES if (k := q.count(s, "failed"))}
    result = MetaResult(csv_path, n, rr.blocked.until if rr.blocked else None, failed, list(rr.errors), complete,
                        len(listed), summary_path, any(isinstance(e, DocNotFound) for e in rr.fatal))
    _log_summary(result, options)
    return result


def _log_summary(r: MetaResult, options: MetaOptions) -> None:
    """The run's closing lines. The outcome lines (blocked until, INCOMPLETE) are printed by the CLI from the
    `MetaResult`, and library callers read the result. A changed query is the one line to show: nothing else in
    the run means anything until the doc_ids are updated."""
    if r.doc_not_found:
        log.error(DOC_NOT_FOUND)
        return
    log.info("exported %d rows to %s", r.rows, r.csv_path)
    if r.failed:
        log.info("failed items: " + ", ".join(f"{s}: {n}" for s, n in r.failed.items()))
    for e in r.errors:
        log.error("%s", e)
    if options.region.lower() != "anywhere" and options.region.upper() not in EU_COUNTRIES:
        log.info(INACTIVE_NOTE)


def incomplete_message(r: MetaResult) -> str:
    return f"INCOMPLETE: listed {r.listed:,} Creatives; rerun the same command to continue"
