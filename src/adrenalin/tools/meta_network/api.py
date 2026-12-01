"""Public API of the meta-network tool: `analyse()` the Meta Ad Library runs on disk into a network of Pages and
Operators. No requests: it reads `out/meta-ad-library/<entity>/runs/<run>/` (ads.csv, summary.json and the run's
state.sqlite3, read-only) and writes `out/meta-network/<date>/`.

Each payer is one Operator (CONTEXT.md). Payers sharing a Page stay separate Operators, and only a shared payer is
strong evidence; shared campaign-name tokens, media files and landing domains are listed as links between Pages
and never merge anything."""
from __future__ import annotations

import csv
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations
from pathlib import Path

from adrenalin.common.output import write_csv_atomic, write_json_atomic
from adrenalin.tools.meta_ad_library.api import TOOL_NAME as SOURCE_TOOL
from adrenalin.tools.meta_ad_library.api import parse_page_arg
from adrenalin.tools.meta_ad_library.landing import landing_domain

TOOL_NAME = "meta-network"
log = logging.getLogger(__name__)

PAGES_FIELDS = ["page_id", "page_name", "run", "listing_complete", "creatives", "payer_status", "operators",
                "landing_domains", "campaign_names", "campaign_tokens", "media_files"]
OPERATORS_FIELDS = ["operator", "pages", "creatives", "per_page", "co_payers"]
LINKS_FIELDS = ["page_a", "page_a_name", "page_b", "page_b_name", "evidence", "strength", "shared", "count"]
# evidence types in output order, with their strength
EVIDENCE = {"operator": "strong", "campaign_token": "medium", "media": "medium", "landing_domain": "weak"}
# ads.csv columns added later; older CSVs lack them (landing_domain is then derived, the others stay blank)
NEW_COLUMNS = ("campaign_name", "media_hash", "landing_domain")

# landing domains of Meta's and the app stores' own destinations (click-to-message, app installs): listed per Page
# but never a link between Pages, since any advertiser can land there
PLATFORM_DOMAINS = frozenset({
    "facebook.com", "m.facebook.com", "fb.com", "fb.me", "m.me", "messenger.com", "instagram.com", "whatsapp.com",
    "wa.me", "api.whatsapp.com", "apps.apple.com", "itunes.apple.com", "play.google.com"})

TOP_DOMAINS = 10
TOP_TOKENS = 15
TOP_SHARED = 10
_SEP = " | "
_TRAILING_PUNCT = ".,;:!?-–—·"
_PAGE_ID = re.compile(r"(\d+)$")


@dataclass
class NetworkResult:
    out_dir: Path
    pages_csv: Path
    operators_csv: Path
    links_csv: Path
    summary_path: Path
    pages: int  # Pages read
    operators: int
    links: int
    skipped: list[str] = field(default_factory=list)  # run folders without ads.csv, relative to `out`
    missing: list[str] = field(default_factory=list)  # requested Page IDs with no run on disk
    # column -> Page IDs whose chosen ads.csv lacks it (an older export)
    missing_columns: dict[str, list[str]] = field(default_factory=dict)


# -- pure rules -------------------------------------------------------------------------

def normalise_payer(name: str) -> str:
    """The grouping key of a payer name: whitespace collapsed, casefolded, trailing punctuation stripped. Blank
    when nothing is left (no payer)."""
    key = re.sub(r"\s+", " ", name).strip().casefold()
    return key.rstrip(_TRAILING_PUNCT).strip()


def _display(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()


def campaign_tokens(name: str) -> set[str]:
    """The `_`-separated tokens of a Campaign name that are alphabetic and at least 3 letters, casefolded (one
    buyer writes both `usa` and `USA`)."""
    return {t.casefold() for t in name.split("_") if len(t) >= 3 and t.isalpha()}


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split("|") if v.strip()]


def _top(counts: dict[str, set[str]], n: int) -> str:
    """`value (k)` for the `n` values on the most Creatives, then by value."""
    ranked = sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:n]
    return _SEP.join(f"{v} ({len(ids)})" for v, ids in ranked)


# -- reading ------------------------------------------------------------------------------

@dataclass
class _Run:
    page_id: str
    folder: Path  # entity folder
    path: Path  # run folder
    csv_mtime: float


@dataclass
class _Page:
    page_id: str
    page_name: str
    run: str
    listing_complete: bool | None
    payer_status: str
    creatives: set[str] = field(default_factory=set)
    payers: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # key -> library ids
    domains: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    names: set[str] = field(default_factory=set)  # Campaign names
    tokens: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    media: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    missing_columns: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.page_name} {self.page_id}" if self.page_name else self.page_id


def _entity_json(folder: Path) -> dict:
    try:
        data = json.loads((folder / "entity.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _folder_page_id(folder: Path) -> str | None:
    if m := _PAGE_ID.search(folder.name):
        return m.group(1)
    ident = str(_entity_json(folder).get("id") or "")
    return ident if ident.isdigit() else None


def _find_runs(out: Path) -> tuple[dict[str, _Run], list[str]]:
    """The newest run (by its ads.csv's mtime) of each Page, and the run folders without an ads.csv."""
    root = out / SOURCE_TOOL
    best: dict[str, _Run] = {}
    skipped: list[str] = []
    if not root.is_dir():
        return best, skipped
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        runs = folder / "runs"
        if not runs.is_dir():
            continue
        page_id = _folder_page_id(folder)
        for run in sorted(p for p in runs.iterdir() if p.is_dir()):
            csv_path = run / "ads.csv"
            if page_id is None or not csv_path.is_file():
                skipped.append(run.relative_to(out).as_posix())
                continue
            cand = _Run(page_id, folder, run, csv_path.stat().st_mtime)
            cur = best.get(page_id)
            if cur is None or (cand.csv_mtime, cand.path.name) > (cur.csv_mtime, cur.path.name):
                best[page_id] = cand
    return best, skipped


def _summary(run: Path) -> dict:
    try:
        data = json.loads((run / "summary.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _detail_counts(run: Path) -> tuple[int, int] | None:
    """(done, all) `detail` items of the run's queue, read-only; None when the queue can't be read."""
    db_path = run / "state.sqlite3"
    if not db_path.is_file():
        return None
    # The queue is in WAL mode: a read-only connection would leave -wal and -shm files beside a finished run's
    # database, so it is opened immutable (no locks, no side files) unless a run is writing it (a -wal exists).
    live = db_path.with_name(db_path.name + "-wal").exists()
    try:
        db = sqlite3.connect(db_path.resolve().as_uri() + ("?mode=ro" if live else "?immutable=1"), uri=True)
        try:
            done, total = db.execute(
                "SELECT COALESCE(SUM(status = 'done'), 0), COUNT(*) FROM items WHERE stage = 'detail'").fetchone()
        finally:
            db.close()
    except sqlite3.Error as e:
        log.warning("can't read %s: %s", db_path, e)
        return None
    return int(done), int(total)


def _payer_status(run: Path, summary: dict, any_payer: bool) -> str:
    """`fetched` (the run's EU reach detail is in, so a blank payer means Meta published none), `partial` (some
    Creatives' detail is still pending or failed) or `not_fetched` (the run did not use --eu-reach)."""
    counts = _detail_counts(run)
    if counts is None:
        return "fetched" if any_payer else "not_fetched"
    done, total = counts
    if done and done == total:
        return "fetched"
    if done:
        return "partial"
    if total == 0 and "detail" in (summary.get("stage_seconds") or {}):
        return "fetched"  # an --eu-reach run with nothing to detail
    return "not_fetched"


def _read_page(r: _Run, spellings: dict[str, Counter]) -> _Page:
    summary = _summary(r.path)
    complete = summary.get("listing_complete")
    with open(r.path / "ads.csv", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        columns = set(reader.fieldnames or ())
        rows = list(reader)
    names: Counter = Counter()
    page = _Page(r.page_id, "", r.path.name, complete if isinstance(complete, bool) else None, "",
                 missing_columns=tuple(c for c in NEW_COLUMNS if c not in columns))
    seen_spelling: set[tuple[str, str]] = set()
    for row in rows:
        get = lambda k: (row.get(k) or "").strip()  # noqa: E731 - a missing column reads as blank
        lib = get("library_id")
        if not lib:
            continue
        page.creatives.add(lib)
        if n := get("page_name"):
            names[n] += 1
        if key := normalise_payer(get("payer")):
            page.payers[key].add(lib)
            if (lib, key) not in seen_spelling:  # spellings counted once per Creative
                seen_spelling.add((lib, key))
                spellings[key][_display(get("payer"))] += 1
        domain = get("landing_domain")
        # an older ads.csv has no landing_domain column: derive it by the same rule
        domain = landing_domain("", domain) if domain else landing_domain(get("link_url"), get("caption"))
        if domain:
            page.domains[domain].add(lib)
        if name := get("campaign_name"):  # one per row; a buyer may put `|` in it
            page.names.add(name)
            for t in campaign_tokens(name):
                page.tokens[t].add(lib)
        for h in _split(get("media_hash")):
            page.media[h.lower()].add(lib)
    page.page_name = names.most_common(1)[0][0] if names else _entity_name(r)
    page.payer_status = _payer_status(r.path, summary, bool(page.payers))
    return page


def _entity_name(r: _Run) -> str:
    """The Page name from entity.json ("<name> <page_id>"), for a run with no rows."""
    name = str(_entity_json(r.folder).get("name") or "").strip()
    return name.removesuffix(r.page_id).strip()


# -- analysis -------------------------------------------------------------------------------

def _pick_spelling(c: Counter) -> str:
    return min(c.items(), key=lambda kv: (-kv[1], kv[0]))[0]


def _page_row(p: _Page, display: dict[str, str]) -> dict:
    ops = sorted(p.payers.items(), key=lambda kv: (-len(kv[1]), display[kv[0]]))
    return {
        "page_id": p.page_id, "page_name": p.page_name, "run": p.run,
        "listing_complete": "" if p.listing_complete is None else str(p.listing_complete).lower(),
        "creatives": len(p.creatives), "payer_status": p.payer_status,
        "operators": _SEP.join(f"{display[k]} ({len(ids)})" for k, ids in ops),
        "landing_domains": _top(p.domains, TOP_DOMAINS),
        "campaign_names": len(p.names),
        "campaign_tokens": _top(p.tokens, TOP_TOKENS),
        "media_files": len(p.media),
    }


def _operator_rows(pages: list[_Page], display: dict[str, str]) -> list[dict]:
    on: dict[str, list[_Page]] = defaultdict(list)  # Operator key -> its Pages
    for p in pages:
        for key in p.payers:
            on[key].append(p)
    rows = []
    for key, ps in on.items():
        ps = sorted(ps, key=lambda p: (-len(p.payers[key]), p.label))
        co: dict[str, list[_Page]] = defaultdict(list)
        for p in ps:
            for other in p.payers:
                if other != key:
                    co[other].append(p)
        co_ranked = sorted(co.items(), key=lambda kv: (-len(kv[1]), display[kv[0]]))
        rows.append({
            "operator": display[key], "pages": len(ps),
            "creatives": sum(len(p.payers[key]) for p in ps),
            "per_page": _SEP.join(f"{p.label} ({len(p.payers[key])})" for p in ps),
            "co_payers": _SEP.join(f"{display[k]} ({'; '.join(p.label for p in sorted(cps, key=lambda p: p.label))})"
                                   for k, cps in co_ranked),
        })
    return sorted(rows, key=lambda r: (-r["creatives"], r["operator"]))


def _evidence(p: _Page, kind: str) -> dict[str, set[str]]:
    return {"operator": p.payers, "campaign_token": p.tokens, "media": p.media, "landing_domain": p.domains}[kind]


def _link_rows(pages: list[_Page], display: dict[str, str]) -> list[dict]:
    ordered = sorted(pages, key=lambda p: (int(p.page_id), p.page_id))
    rows = []
    for kind, strength in EVIDENCE.items():
        found = []
        for a, b in combinations(ordered, 2):
            ea, eb = _evidence(a, kind), _evidence(b, kind)
            shared = set(ea) & set(eb)
            if kind == "landing_domain":
                shared -= PLATFORM_DOMAINS
            if not shared:
                continue
            ranked = sorted(shared, key=lambda v: (-(len(ea[v]) + len(eb[v])), v))[:TOP_SHARED]
            found.append({
                "page_a": a.page_id, "page_a_name": a.page_name, "page_b": b.page_id, "page_b_name": b.page_name,
                "evidence": kind, "strength": strength,
                "shared": _SEP.join(display[v] if kind == "operator" else v for v in ranked),
                "count": len(shared),
            })
        rows += sorted(found, key=lambda r: -r["count"])  # stable: Page order within a count
    return rows


def analyse(out: Path, pages: Sequence[str] | None = None, today: Callable[[], date] = date.today, *,
            out_dir: Path | None = None) -> NetworkResult:
    """Read the newest run of each Page under `out/meta-ad-library/` (only `pages`, Page IDs or Ad Library URLs,
    when given) and write pages.csv, operators.csv, links.csv and summary.json to `out_dir` (default
    `out/meta-network/<today>/`, rewritten by a rerun the same day). Raises ValueError for a bad Page argument."""
    out = Path(out)
    wanted = list(dict.fromkeys(parse_page_arg(p) for p in pages)) if pages else None
    runs, skipped = _find_runs(out)
    for s in skipped:
        log.info("skipped %s: no ads.csv", s)
    missing = [p for p in wanted if p not in runs] if wanted is not None else []
    for p in missing:
        log.warning("Page %s: no Meta Ad Library run with an ads.csv under %s", p, out / SOURCE_TOOL)
    chosen = [runs[p] for p in (wanted if wanted is not None else sorted(runs)) if p in runs]

    spellings: dict[str, Counter] = defaultdict(Counter)
    read = [_read_page(r, spellings) for r in chosen]
    display = {k: _pick_spelling(c) for k, c in spellings.items()}

    page_rows = sorted((_page_row(p, display) for p in read), key=lambda r: (-r["creatives"], r["page_id"]))
    operator_rows = _operator_rows(read, display)
    link_rows = _link_rows(read, display)

    dest = out_dir if out_dir is not None else out / TOOL_NAME / today().isoformat()
    res = NetworkResult(
        out_dir=dest, pages_csv=dest / "pages.csv", operators_csv=dest / "operators.csv",
        links_csv=dest / "links.csv", summary_path=dest / "summary.json", pages=len(read),
        operators=len(operator_rows), links=len(link_rows), skipped=skipped, missing=missing,
        missing_columns={c: ids for c in NEW_COLUMNS if (ids := [p.page_id for p in read if c in p.missing_columns])})
    write_csv_atomic(res.pages_csv, PAGES_FIELDS, page_rows)
    write_csv_atomic(res.operators_csv, OPERATORS_FIELDS, operator_rows)
    write_csv_atomic(res.links_csv, LINKS_FIELDS, link_rows)
    write_json_atomic(res.summary_path, {
        "date": today().isoformat(), "source": str(out / SOURCE_TOOL),
        "pages_read": len(read),
        "runs": {p.page_id: p.run for p in read},
        "skipped_runs": skipped, "missing_pages": missing,
        "operators": len(operator_rows),
        "links": {kind: n for kind in EVIDENCE if (n := sum(r["evidence"] == kind for r in link_rows))},
        "missing_columns": res.missing_columns,
        "payer_status": dict(Counter(p.payer_status for p in read)),
    })
    log.info("%d Pages, %d Operators, %d links -> %s", res.pages, res.operators, res.links, dest)
    return res
