"""`adrenalin meta-network`: a network of Pages and Operators from the Meta Ad Library runs on disk (no requests)."""
from __future__ import annotations

import argparse
import logging
from pathlib import Path

from adrenalin.common.cli import run_cli
from adrenalin.common.tool import Tool
from adrenalin.tools.meta_network import api

HELP = "Network of Pages and Operators from the Meta Ad Library runs on disk (no requests)"
log = logging.getLogger(__name__)


def add_arguments(p: argparse.ArgumentParser) -> None:
    # no positional: a tool with one would get `--input CSV` and run once per row (common/batch.py)
    p.add_argument("--pages", nargs="+", metavar="ID",
                   help="only these Pages: Page IDs or Ad Library URLs with view_all_page_id=<id> (default: all)")
    p.add_argument("--out", type=Path, default=Path("out"),
                   help="output root, read from <out>/meta-ad-library (default out/)")
    p.add_argument("-v", "--verbose", action="store_true", help="also print debug messages")
    p.set_defaults(_parser=p)


def check(args: argparse.Namespace) -> list[str] | None:
    """The Page IDs of `--pages` (usage errors exit), or None for all Pages."""
    if not args.pages:
        return None
    try:
        return [api.parse_page_arg(p) for p in args.pages]
    except ValueError as e:
        args._parser.error(f"--pages: {e}")


def run(args: argparse.Namespace) -> int:
    pages = check(args)

    def body() -> int:
        res = api.analyse(args.out, pages)
        print(f"{res.out_dir} ({res.pages} Pages, {res.operators} Operators, {res.links} links)")
        if not res.pages:
            log.error("no Meta Ad Library runs with an ads.csv under %s", args.out / "meta-ad-library")
            return 1
        if res.missing:
            log.error("no run on disk for Page %s", ", ".join(res.missing))
            return 1
        return 0

    return run_cli(args, body)


TOOL = Tool("meta-network", HELP, add_arguments, run, check)
