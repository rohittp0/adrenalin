"""`--input CSV` for every tool: run the tool once per row of a CSV, one row after another.

The first column is the tool's id argument (an Advertiser ID, a Page ID or URL), whatever its header says. Every
other column is a flag for that row, named as on the command line without the dashes (`region`, `days`,
`eu-reach` or `eu_reach`). A filled cell overrides the command line for its row; a blank cell keeps it. A switch
column takes yes/no. Setting any Shown period column (`start`, `end`, `days`) replaces the command line's period.

Every row is parsed and checked (`Tool.check`) before the first run, so a typo in the last row is a usage error up
front. Rows run in file order; a blocked row (exit 2) stops the rest, any other outcome moves on. The exit code is
the worst row's: blocked 2, failed 1, incomplete 3, ok 0."""
from __future__ import annotations

import argparse
import copy
import csv
import io
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from adrenalin.common.cli import PERIOD_DESTS
from adrenalin.common.tool import Tool

INPUT_DEST = "input_csv"
_ON = {"yes", "y", "true", "1", "on"}
_OFF = {"no", "n", "false", "0", "off"}
_OUTCOMES = {0: "ok", 1: "failed", 2: "blocked", 3: "incomplete"}
_RANK = {0: 0, 3: 1, 1: 2, 2: 3}  # worst last: blocked > failed > incomplete > ok


class InputError(Exception):
    pass


@dataclass(frozen=True)
class Row:
    line: int  # line in the file, the header being line 1
    id: str
    args: argparse.Namespace


def _id_action(parser: argparse.ArgumentParser) -> argparse.Action | None:
    """The tool's id argument: its first positional."""
    return next((a for a in parser._actions if not a.option_strings), None)


def add_input_argument(parser: argparse.ArgumentParser) -> None:
    """Add `--input` to a tool's parser and make its id positional optional. A tool without a single-valued
    positional takes no input file."""
    ident = _id_action(parser)
    if ident is None or ident.nargs is not None or "--input" in parser._option_string_actions:
        return
    ident.nargs, ident.required = "?", False
    parser.add_argument(
        "--input", dest=INPUT_DEST, type=Path, metavar="CSV",
        help=f"run once per row of a CSV instead of one {ident.dest}: the first column is the {ident.dest}, "
             "other columns are flags for that row (header row required, e.g. region,days)")


def run_tool(tool: Tool, parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """Run `tool` once on its id, or once per row of its `--input` file."""
    ident = _id_action(parser)
    path = getattr(args, INPUT_DEST, None)
    if ident is None or not hasattr(args, INPUT_DEST):  # the tool took no `--input` (see add_input_argument)
        return tool.run(args)
    given = getattr(args, ident.dest)
    if path is None:
        if given is None:
            parser.error(f"the following arguments are required: {ident.dest} (or --input CSV)")
        return tool.run(args)
    if given is not None:
        parser.error(f"give one {ident.dest} or --input, not both")
    try:
        id_column, rows = read_rows(path, parser, args)
        if tool.check is not None:
            for row in rows:
                with _raising(parser, f"row {row.line} ({row.id})"):
                    tool.check(row.args)
    except InputError as e:
        parser.error(f"{path}: {e}")
    _say(f"{path}: {len(rows)} rows; {ident.dest} from column {id_column!r} (the first row is always the header)")
    return run_rows(tool, rows)


def read_rows(path: Path, parser: argparse.ArgumentParser, base: argparse.Namespace) -> tuple[str, list[Row]]:
    """Parse every row of the input file into the tool's arguments, with `base` (the command line) as defaults.
    Returns the id column's header and the rows."""
    try:
        text = path.read_text(encoding="utf-8-sig")  # Excel writes a BOM
    except OSError as e:
        raise InputError(e.strerror or str(e)) from None
    reader = csv.reader(io.StringIO(text, newline=""))
    header = [c.strip() for c in next(reader, [])]
    if not any(header):
        raise InputError("is empty; it needs a header row, then one id per row")
    columns: list[tuple[str, argparse.Action]] = []
    for name in header[1:]:
        key, action = _column(parser, name)
        if any(a is action for _, a in columns):
            raise InputError(f"column {key!r} appears twice")
        columns.append((key, action))
    rows = []
    for raw in reader:
        cells = [c.strip() for c in raw]
        if not any(cells):
            continue
        line = reader.line_num
        if len(cells) > len(header):
            raise InputError(f"row {line}: more cells than columns")
        if not cells[0]:
            raise InputError(f"row {line}: no id in the first column")
        rows.append(Row(line, cells[0], _row_args(parser, base, columns, cells, line)))
    if not rows:
        raise InputError("has no rows after the header")
    return header[0], rows


def _column(parser: argparse.ArgumentParser, name: str) -> tuple[str, argparse.Action]:
    key = name.lstrip("-")
    for option in dict.fromkeys((f"--{key}", f"--{key.replace('_', '-')}")):
        action = parser._option_string_actions.get(option)
        if action is not None and action.dest not in (INPUT_DEST, "help"):
            return key, action
    raise InputError(f"unknown column {key!r}; columns after the first are flag names, e.g. region or days")


def _long(action: argparse.Action) -> str:
    return max(action.option_strings, key=len)


def _row_args(parser: argparse.ArgumentParser, base: argparse.Namespace,
              columns: list[tuple[str, argparse.Action]], cells: list[str], line: int) -> argparse.Namespace:
    ns = argparse.Namespace(**{k: copy.copy(v) if isinstance(v, list) else v for k, v in vars(base).items()})
    setattr(ns, INPUT_DEST, None)
    filled = [(key, action, cell) for (key, action), cell in zip(columns, cells[1:]) if cell]
    if any(action.dest in PERIOD_DESTS for _, action, _ in filled):
        for dest in PERIOD_DESTS:
            if hasattr(ns, dest):
                setattr(ns, dest, parser.get_default(dest))
    tokens = []
    for key, action, cell in filled:
        setattr(ns, action.dest, copy.copy(action.default))  # the row replaces the command line's value
        if action.nargs == 0:
            if cell.lower() in _ON:
                tokens.append(_long(action))
            elif cell.lower() not in _OFF:
                raise InputError(f"row {line}: column {key!r} is a switch; use yes or no, not {cell!r}")
        else:
            tokens.append(f"{_long(action)}={cell}")  # `=` so a value starting with '-' stays a value
    tokens += ["--", cells[0]]
    with _raising(parser, f"row {line} ({cells[0]})"):
        return parser.parse_args(tokens, namespace=ns)


@contextmanager
def _raising(parser: argparse.ArgumentParser, where: str) -> Iterator[None]:
    """Turn the parser's usage errors (from parsing or from `Tool.check`) into an InputError naming the row."""
    def error(message: str):
        raise InputError(f"{where}: {message}")
    parser.error = error  # type: ignore[method-assign]
    try:
        yield
    finally:
        del parser.error


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run_rows(tool: Tool, rows: list[Row]) -> int:
    """Run each row in order; stop at the first blocked row. Print one outcome line per row, return the worst code."""
    outcomes: list[str] = []
    codes: list[int] = []
    for i, row in enumerate(rows, 1):
        _say(f"[{i}/{len(rows)}] row {row.line}: {row.id}")
        try:
            code = tool.run(row.args)
            outcomes.append(_OUTCOMES.get(code, f"exit {code}"))
        except SystemExit as e:  # a usage error the up-front check could not see; argparse printed it
            code = 1
            outcomes.append(f"usage error (exit {e.code})")
        codes.append(code)
        if code == 2:
            break
    outcomes += ["not run"] * (len(rows) - len(outcomes))
    _say(f"input: {len(rows)} rows")
    for row, outcome in zip(rows, outcomes):
        _say(f"  row {row.line} {row.id}: {outcome}")
    if codes and codes[-1] == 2 and len(codes) < len(rows):
        _say("stopped at a block; rerun the same command later to continue")
    return max(codes, key=lambda c: _RANK.get(c, 2))
