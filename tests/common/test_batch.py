"""`--input FILE`: run a tool once per CSV row (first column the id, other columns that row's flags)."""
from argparse import ArgumentParser, Namespace

import pytest

import adrenalin.cli as cli
from adrenalin.cli import main
from adrenalin.common.cli import add_period_arguments, resolve_period
from adrenalin.common.tool import Tool


def _add_arguments(p: ArgumentParser) -> None:
    p.add_argument("who")
    p.add_argument("--greeting", default="hi")
    p.add_argument("--loud", action="store_true")
    p.add_argument("--no-wave", action="store_false", dest="wave")
    p.add_argument("--tag", action="append", default=[], dest="tags")
    p.add_argument("--count", type=int, default=1)
    add_period_arguments(p)
    p.set_defaults(_parser=p)


def _check(args: Namespace) -> None:
    resolve_period(args, args._parser)
    if args.who == "bad":
        args._parser.error("who cannot be 'bad'")


def fake_tool(codes: dict[str, int] | None = None):
    runs: list[Namespace] = []

    def run(args: Namespace) -> int:
        _check(args)
        runs.append(args)
        return (codes or {}).get(args.who, 0)

    return Tool("hello", "says hi", _add_arguments, run, check=_check), runs


@pytest.fixture
def hello(monkeypatch):
    def install(codes=None):
        tool, runs = fake_tool(codes)
        monkeypatch.setattr(cli, "discover_tools", lambda: {"hello": tool})
        return runs
    return install


def write(tmp_path, text: str):
    f = tmp_path / "ids.csv"
    f.write_text(text, encoding="utf-8")
    return str(f)


def test_runs_once_per_row_in_order_with_command_line_flags(hello, tmp_path):
    runs = hello()
    f = write(tmp_path, "who\nann\nbob\n\ncy\n")
    assert main(["hello", "--input", f, "--greeting", "yo", "--count", "4"]) == 0
    assert [(r.who, r.greeting, r.count) for r in runs] == [("ann", "yo", 4), ("bob", "yo", 4), ("cy", "yo", 4)]


def test_first_column_is_the_id_whatever_its_header(hello, tmp_path):
    runs = hello()
    assert main(["hello", "--input", write(tmp_path, "page id,greeting\nann,hey\n")]) == 0
    assert (runs[0].who, runs[0].greeting) == ("ann", "hey")


def test_row_columns_override_command_line_and_blank_keeps_it(hello, tmp_path):
    runs = hello()
    f = write(tmp_path, "who,greeting,--count\nann,hey,2\nbob,,\n")
    assert main(["hello", "--input", f, "--greeting", "yo"]) == 0
    assert [(r.who, r.greeting, r.count) for r in runs] == [("ann", "hey", 2), ("bob", "yo", 1)]


def test_switch_columns(hello, tmp_path):
    runs = hello()
    f = write(tmp_path, "who,loud,no_wave\nann,yes,true\nbob,false,\ncy,,0\n")
    assert main(["hello", "--input", f, "--loud"]) == 0
    assert [(r.who, r.loud, r.wave) for r in runs] == [("ann", True, False), ("bob", False, True), ("cy", True, True)]


def test_append_column_replaces_command_line_values(hello, tmp_path):
    runs = hello()
    f = write(tmp_path, "who,tag\nann,x\nbob,\n")
    assert main(["hello", "--input", f, "--tag", "cli"]) == 0
    assert [r.tags for r in runs] == [["x"], ["cli"]]


def test_row_period_replaces_command_line_period(hello, tmp_path):
    runs = hello()
    f = write(tmp_path, "who,start,end\nann,2026-01-01,2026-01-31\nbob,,\n")
    assert main(["hello", "--input", f, "--days", "30"]) == 0
    assert (runs[0].days, str(runs[0].start), str(runs[0].end)) == (None, "2026-01-01", "2026-01-31")
    assert (runs[1].days, runs[1].start) == (30, None)


def test_value_starting_with_dash_is_a_value(hello, tmp_path):
    runs = hello()
    assert main(["hello", "--input", write(tmp_path, "who,greeting\nann,-hey\n")]) == 0
    assert runs[0].greeting == "-hey"


def test_excel_bom_and_spaces_are_ignored(hello, tmp_path):
    runs = hello()
    f = tmp_path / "ids.csv"
    f.write_text("who, greeting \n ann , hey \n", encoding="utf-8-sig")
    assert main(["hello", "--input", str(f)]) == 0
    assert (runs[0].who, runs[0].greeting) == ("ann", "hey")


def test_stops_on_block_and_continues_after_failure_or_incomplete(hello, tmp_path, capsys):
    runs = hello({"ann": 1, "bob": 3, "cy": 2})
    assert main(["hello", "--input", write(tmp_path, "who\nann\nbob\ncy\ndee\n")]) == 2
    assert [r.who for r in runs] == ["ann", "bob", "cy"]
    err = capsys.readouterr().err
    for line in ("ann: failed", "bob: incomplete", "cy: blocked", "dee: not run"):
        assert line in err


@pytest.mark.parametrize("codes, worst", [({}, 0), ({"bob": 3}, 3), ({"ann": 3, "bob": 1}, 1)])
def test_exit_code_is_the_worst_row(hello, tmp_path, codes, worst):
    hello(codes)
    assert main(["hello", "--input", write(tmp_path, "who\nann\nbob\n")]) == worst


def test_every_row_is_checked_before_anything_runs(hello, tmp_path, capsys):
    runs = hello()
    f = write(tmp_path, "who,count\nann,1\nbob,lots\n")
    with pytest.raises(SystemExit) as e:
        main(["hello", "--input", f])
    assert e.value.code == 2 and runs == []
    err = capsys.readouterr().err
    assert "row 3" in err and "bob" in err and "lots" in err


def test_tool_check_runs_on_every_row_first(hello, tmp_path, capsys):
    runs = hello()
    f = write(tmp_path, "who,days\nann,7\nbob,0\n")
    with pytest.raises(SystemExit):
        main(["hello", "--input", f])
    assert runs == []
    assert "row 3" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["hello", "--input", write(tmp_path, "who\nann\nbad\n")])
    assert runs == []


@pytest.mark.parametrize("text, message", [
    ("who,colour\nann,red\n", "unknown column 'colour'"),
    ("who,input\nann,x\n", "unknown column 'input'"),
    ("who,count,count\nann,1,2\n", "column 'count' appears twice"),
    ("who,greeting\n,hey\n", "row 2: no id"),
    ("who,count\nann,1,2\n", "row 2: more cells than columns"),
    ("who,loud\nann,maybe\n", "row 2: column 'loud' is a switch"),
    ("", "is empty"),
])
def test_bad_input_files(hello, tmp_path, capsys, text, message):
    runs = hello()
    with pytest.raises(SystemExit) as e:
        main(["hello", "--input", write(tmp_path, text)])
    assert e.value.code == 2 and runs == []
    assert message in capsys.readouterr().err


def test_input_and_id_together_or_neither_is_a_usage_error(hello, tmp_path, capsys):
    hello()
    with pytest.raises(SystemExit):
        main(["hello", "ann", "--input", write(tmp_path, "who\nbob\n")])
    assert "not both" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["hello"])
    assert "required: who" in capsys.readouterr().err


def test_missing_file_is_a_usage_error(hello, tmp_path, capsys):
    hello()
    with pytest.raises(SystemExit):
        main(["hello", "--input", str(tmp_path / "nope.csv")])
    assert "nope.csv" in capsys.readouterr().err


def test_single_id_still_works(hello):
    runs = hello()
    assert main(["hello", "ann", "--loud"]) == 0
    assert runs[0].who == "ann" and runs[0].loud


def test_tool_without_positional_gets_no_input_flag(monkeypatch, capsys):
    tool = Tool("bare", "no id", lambda p: p.add_argument("--x"), lambda a: 0)
    monkeypatch.setattr(cli, "discover_tools", lambda: {"bare": tool})
    with pytest.raises(SystemExit):
        main(["bare", "--input", "f.csv"])
    assert "unrecognized arguments" in capsys.readouterr().err


def test_tool_with_optional_positional_gets_no_input_flag_and_runs_without_id(monkeypatch):
    tool = Tool("opt", "optional id", lambda p: p.add_argument("who", nargs="?"), lambda a: 0 if a.who is None else 1)
    monkeypatch.setattr(cli, "discover_tools", lambda: {"opt": tool})
    assert main(["opt"]) == 0
