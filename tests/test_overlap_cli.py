"""`atlas overlap show|mode|set` (overlap/cli.py) on a real database, and the commands the
phase's other overlap modules register lazily."""

import importlib
import json
import sys
import types

import pytest

from atlas.cli import main
from atlas.overlap import cli as overlap_cli
from atlas.overlap import estimate
from atlas.storage import connect

pytest_plugins = ["test_storage"]

GROUP = {
    "id": "limit-a",
    "kind": "residential",
    "members": [{"provider": "net-a", "since": "2026-11-20T00:00:00+00:00", "until": None}],
    "early": {"since": "2026-11-14T18:00:00+00:00", "until": "2026-11-19T00:00:00+00:00"},
    "reference": {},
}


def run(capsys, *argv):
    code = main(["overlap", *argv])
    out = capsys.readouterr()
    return code, json.loads(out.out) if code == 0 else out.err


def stored(database):
    with connect(database) as conn:
        return estimate.read(conn)


def test_show_mode_and_set_print_the_change_and_write_only_with_apply(database, tmp_path, capsys):
    db = str(database)
    assert run(capsys, "show", "--database-file", db) == (
        0,
        {"mode": "counted", "groups": [], "problem": "overlap_limits is not set"},
    )
    limits = tmp_path / "limits.json"
    limits.write_text(json.dumps({"version": 1, "groups": [GROUP]}))
    preview = {"before": [], "after": [GROUP], "applied": False}
    assert run(capsys, "set", "--file", str(limits), "--database-file", db) == (0, preview)
    assert stored(database).groups == ()
    assert run(capsys, "set", "--file", str(limits), "--database-file", db, "--apply")[0] == 0
    assert stored(database).groups == (GROUP,)
    change = {"before": "counted", "after": "estimated", "applied": False}
    assert run(capsys, "mode", "estimated", "--database-file", db) == (0, change)
    assert stored(database).mode == "counted"
    assert run(capsys, "mode", "estimated", "--database-file", db, "--apply")[0] == 0
    code, shown = run(capsys, "show", "--database-file", db)
    assert (code, shown) == (0, {"mode": "estimated", "groups": [GROUP], "problem": None})


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "cannot read limits.json: JSONDecodeError"),
        (json.dumps({"version": 2, "groups": []}), "the file needs version 1"),
        (json.dumps({"version": 1, "groups": [GROUP, GROUP]}), "used twice"),
    ],
)
def test_set_refuses_a_bad_file_and_writes_nothing(database, tmp_path, capsys, content, message):
    limits = tmp_path / "limits.json"
    limits.write_text(content)
    argv = ("set", "--file", str(limits), "--database-file", str(database), "--apply")
    code, err = run(capsys, *argv)
    assert code == 2
    assert message in err
    assert stored(database).groups == ()


def test_set_refuses_a_missing_file(database, tmp_path, capsys):
    missing = str(tmp_path / "limits.json")
    code, err = run(capsys, "set", "--file", missing, "--database-file", str(database))
    assert (code, "cannot read limits.json: FileNotFoundError" in err) == (2, True)


def test_a_module_that_exists_adds_its_commands(monkeypatch):
    calls = []

    def add_arguments(parser):
        parser.add_argument("--network", required=True)

    def run_preview(args):
        calls.append(args.network)
        return 0

    module = types.ModuleType("atlas.overlap.preview")
    module.COMMANDS = {"preview": (add_arguments, run_preview)}
    monkeypatch.setitem(sys.modules, "atlas.overlap.preview", module)
    assert main(["overlap", "preview", "--network", "net-b"]) == 0
    assert calls == ["net-b"]


def test_a_missing_module_has_no_command_but_a_broken_one_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "atlas.overlap.preview", None)
    with pytest.raises(SystemExit):
        main(["overlap", "preview"])
    real = importlib.import_module

    def broken(name):
        if name == "atlas.overlap.detect":
            raise ModuleNotFoundError("No module named 'a_dependency'", name="a_dependency")
        return real(name)

    monkeypatch.setattr(overlap_cli.importlib, "import_module", broken)
    with pytest.raises(ModuleNotFoundError):
        overlap_cli._commands()
