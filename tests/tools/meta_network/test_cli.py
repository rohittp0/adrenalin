from pathlib import Path

import pytest

from adrenalin.cli import discover_tools, main
from adrenalin.tools.meta_network import api
from adrenalin.tools.meta_network.api import NetworkResult


def result(**kw):
    d = Path("out/meta-network/2026-11-30")
    base = dict(out_dir=d, pages_csv=d / "pages.csv", operators_csv=d / "operators.csv", links_csv=d / "links.csv",
                summary_path=d / "summary.json", pages=3, operators=2, links=4, skipped=[], missing=[],
                missing_columns={})
    return NetworkResult(**{**base, **kw})


def capture(monkeypatch, res=None):
    seen = []
    monkeypatch.setattr(api, "analyse", lambda out, pages=None, **kw: seen.append((out, pages)) or (res or result()))
    return seen


def test_tool_discovered():
    assert "meta-network" in discover_tools()


def test_cli_passes_options(monkeypatch, capsys):
    seen = capture(monkeypatch)
    url = "https://www.facebook.com/ads/library/?view_all_page_id=120740541030"
    assert main(["meta-network", "--pages", "673636242493504", url, "--out", "/tmp/o", "-v"]) == 0
    assert seen == [(Path("/tmp/o"), ["673636242493504", "120740541030"])]
    out = capsys.readouterr().out
    assert "out/meta-network/2026-11-30" in out and "3 Pages, 2 Operators, 4 links" in out


def test_cli_defaults(monkeypatch):
    seen = capture(monkeypatch)
    assert main(["meta-network"]) == 0
    assert seen == [(Path("out"), None)]


def test_cli_rejects_bad_page(monkeypatch):
    capture(monkeypatch)
    with pytest.raises(SystemExit) as e:
        main(["meta-network", "--pages", "https://www.facebook.com/makemytrip"])
    assert e.value.code == 2


def test_cli_takes_no_input_file(monkeypatch, tmp_path):
    capture(monkeypatch)
    f = tmp_path / "pages.csv"
    f.write_text("page\n673636242493504\n")
    with pytest.raises(SystemExit) as e:
        main(["meta-network", "--input", str(f)])
    assert e.value.code == 2


def test_cli_takes_no_positional(monkeypatch):
    capture(monkeypatch)
    with pytest.raises(SystemExit) as e:
        main(["meta-network", "673636242493504"])
    assert e.value.code == 2


def test_cli_exit_codes(monkeypatch, capsys):
    capture(monkeypatch, result(missing=["999"]))
    assert main(["meta-network", "--pages", "999"]) == 1
    assert "999" in capsys.readouterr().err
    capture(monkeypatch, result(pages=0))
    assert main(["meta-network"]) == 1
    assert "no Meta Ad Library runs" in capsys.readouterr().err


def test_cli_real_run(tmp_path, capsys):
    assert main(["meta-network", "--out", str(tmp_path)]) == 1  # nothing to read
    assert (tmp_path / "meta-network").is_dir()
