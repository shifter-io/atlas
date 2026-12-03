"""`atlas browser check-imports` (MINI-VENV-1, browser/imports.py), with the imports mocked: the
check a new version passes on a mini before the node is switched to it."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from atlas import cli
from atlas.browser import imports
from atlas.errors import UserError

# What the ready-made indexed-zstd 1.6.1 wheel raises on an Apple silicon mini (run 277304).
BROKEN = "dlopen(indexed_zstd.so): symbol not found in flat namespace '_ZSTD_DCtx_reset'"


def mock_imports(monkeypatch, fail: dict[str, BaseException] | None = None) -> list[str]:
    """Replace the importer: each module named in `fail` raises its error, the rest load."""
    loaded: list[str] = []
    fail = fail or {}

    def load(name: str):
        if name in fail:
            raise fail[name]
        loaded.append(name)
        if name == "camoufox.fpgen_model":
            return SimpleNamespace(load_fpgen=lambda: loaded.append("fpgen") or object())
        return object()

    monkeypatch.setattr(imports, "_import", load)
    return loaded


def test_an_environment_whose_imports_load_passes(monkeypatch, capsys):
    loaded = mock_imports(monkeypatch)
    assert cli.main(["browser", "check-imports"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == {"imports": [*imports.MODULES, "fpgen"], "ok": True}
    # fpgen is loaded through camoufox, which installs the pinned model first; never directly.
    assert loaded == [*imports.MODULES, "camoufox.fpgen_model", "fpgen"]
    assert {"camoufox", "playwright.async_api", "indexed_zstd", "camoufox.pkgman"} <= set(loaded)


def test_the_broken_indexed_zstd_wheel_fails_with_the_install_to_use(monkeypatch, capsys):
    loaded = mock_imports(monkeypatch, {"indexed_zstd": ImportError(BROKEN)})
    assert cli.main(["browser", "check-imports"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "indexed_zstd does not load (ImportError: " in captured.err
    assert "'_ZSTD_DCtx_reset'" in captured.err and "do not switch to it" in captured.err
    assert imports.INSTALL_APPLE_SILICON in captured.err
    assert "--no-binary-package indexed-zstd --reinstall-package indexed-zstd" in captured.err
    assert "fpgen" not in loaded  # the first failure stops the check


def test_fpgen_failing_fails_the_check(monkeypatch):
    mock_imports(monkeypatch, {"camoufox.fpgen_model": ModuleNotFoundError("no fpgen_model")})
    with pytest.raises(UserError, match=r"^fpgen does not load \(ModuleNotFoundError: "):
        imports.check_imports()


def test_an_error_other_than_an_import_error_is_named_by_its_type_only(monkeypatch):
    secret = "https://user:pass@proxy.invalid"
    mock_imports(monkeypatch, {"camoufox": RuntimeError(secret)})
    with pytest.raises(UserError) as raised:
        imports.check_imports()
    assert str(raised.value).startswith("camoufox does not load (RuntimeError).")
    assert secret not in str(raised.value)


def test_the_real_importer_reports_a_missing_module(monkeypatch):
    monkeypatch.setattr(imports, "MODULES", ("atlas_no_such_module_1504",))
    with pytest.raises(UserError, match="atlas_no_such_module_1504 does not load"):
        imports.check_imports()
