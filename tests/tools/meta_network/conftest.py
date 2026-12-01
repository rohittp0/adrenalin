"""A fake `out/meta-ad-library/` tree: entity folders with runs holding `ads.csv`, `summary.json` and a
`state.sqlite3` with the queue's `items` table."""
import csv
import json
import os
import sqlite3
from pathlib import Path

import pytest

OLD_FIELDS = ["library_id", "page_id", "page_name", "variation", "collation_id", "link_url", "caption", "payer",
              "beneficiary", "eu_total_reach", "image_files"]
NEW_FIELDS = OLD_FIELDS + ["campaign_name", "destination", "landing_domain", "media_hash"]


def ad(library_id, payer="", *, variation=1, link_url="", caption="", campaign_name="", landing_domain="",
       media_hash="", page_name=None) -> dict:
    row = {"library_id": library_id, "variation": variation, "link_url": link_url, "caption": caption,
           "payer": payer, "beneficiary": payer, "campaign_name": campaign_name, "landing_domain": landing_domain,
           "media_hash": media_hash}
    if page_name is not None:
        row["page_name"] = page_name
    return row


class OutTree:
    ad = staticmethod(ad)

    def __init__(self, root: Path):
        self.root = root

    def run(self, folder: str, run: str, rows: list[dict] | None, *, page_name: str = "", new_columns: bool = True,
            listing_complete: bool = True, detail: list[str] | None = None, mtime: float | None = None,
            stage_seconds: dict | None = None) -> Path:
        """One run of a Page. `rows=None`: no ads.csv. `detail`: the statuses of its `detail` items (None: the run
        did not use --eu-reach)."""
        page_id = folder.rsplit("-", 1)[-1]
        d = self.root / "meta-ad-library" / folder / "runs" / run
        d.mkdir(parents=True, exist_ok=True)
        if rows is not None:
            fields = NEW_FIELDS if new_columns else OLD_FIELDS
            with open(d / "ads.csv", "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                for r in rows:
                    w.writerow({"page_id": page_id, "page_name": page_name, **r})
            if mtime is not None:
                os.utime(d / "ads.csv", (mtime, mtime))
            (d / "summary.json").write_text(json.dumps({
                "listed": len({r["library_id"] for r in rows}), "listing_complete": listing_complete,
                "rows": len(rows), "stage_seconds": stage_seconds or {}}))
        db = sqlite3.connect(d / "state.sqlite3")
        db.execute("PRAGMA journal_mode=WAL")  # as WorkQueue
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, stage TEXT NOT NULL, key TEXT NOT NULL,"
                   " payload TEXT NOT NULL, result TEXT, status TEXT NOT NULL DEFAULT 'pending', error TEXT,"
                   " attempts INTEGER NOT NULL DEFAULT 0, UNIQUE(stage, key))")
        for i, status in enumerate(detail or []):
            db.execute("INSERT INTO items (stage, key, payload, result, status) VALUES ('detail', ?, '{}', ?, ?)",
                       (f"k{i}", json.dumps({"eu_reach": None}) if status == "done" else None, status))
        db.commit()
        db.close()
        return d


@pytest.fixture
def tree(tmp_path) -> OutTree:
    return OutTree(tmp_path / "out")
