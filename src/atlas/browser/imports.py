"""`atlas browser check-imports` (MINI-VENV-1): the modules a browser try loads, imported before
a new version is switched to, so a broken environment fails here and not in every try of a run.

On the Apple silicon minis the ready-made indexed-zstd 1.6.1 wheel does not load (symbol not
found '_ZSTD_DCtx_reset'); fpgen imports it only when the first fingerprint is drawn, so a host
with that wheel starts, then fails each try with ImportError. scripts/mini-prepare.sh installs a
new version with indexed-zstd built from source (INSTALL_APPLE_SILICON) and runs this check.
"""

from __future__ import annotations

import importlib
from types import ModuleType

from ..errors import UserError

# What driver.launch and a try's fingerprint load; fpgen comes last, through camoufox (_fpgen).
MODULES = (
    "playwright.async_api",
    "camoufox",
    "camoufox.async_api",
    "camoufox.pkgman",
    "indexed_zstd",
)
FPGEN = "fpgen"
INSTALL_APPLE_SILICON = (
    "CPATH=/opt/homebrew/include LIBRARY_PATH=$HOME/proxy-index-browser/build-zstd/lib "
    "uv sync --locked --no-dev --extra browser --python 3.12 "
    "--no-binary-package indexed-zstd --reinstall-package indexed-zstd"
)

_import = importlib.import_module


def _fpgen() -> ModuleType:
    """fpgen as a try loads it: camoufox installs its pinned, SHA-256-checked model first (a
    plain `import fpgen` would fetch an unpinned one; docs/browser.html, Install)."""
    return _import("camoufox.fpgen_model").load_fpgen()


def _reason(exc: Exception) -> str:
    """An import error's own text (the missing module or symbol, which the fix depends on);
    any other error by its type alone, as the command line prints errors (errors.py)."""
    if isinstance(exc, ImportError | OSError):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def check_imports() -> dict[str, object]:
    """Import every module of MODULES and fpgen; the first that fails stops the check with a
    UserError naming it, the error and the Apple silicon install."""
    loaders = [(name, lambda name=name: _import(name)) for name in MODULES]
    for name, load in [*loaders, (FPGEN, _fpgen)]:
        try:
            load()
        # A broken native module raises ImportError (or OSError), a model install its own
        # error: each stops a try the same way, so each fails the check.
        except Exception as exc:
            raise UserError(
                f"{name} does not load ({_reason(exc)}). This environment would "
                "fail every browser try: do not switch to it. On an Apple silicon mini, install "
                f"it with indexed-zstd built from source: {INSTALL_APPLE_SILICON} "
                "(scripts/mini-prepare.sh does this; docs/browser.html, Install)"
            ) from exc
    return {"imports": [*MODULES, FPGEN], "ok": True}
