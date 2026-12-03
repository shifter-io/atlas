"""scripts/mini-prepare.sh (MINI-VENV-1), a new version's install and import check on a browser
mini, against fake uv and uname on PATH. The fake uv writes a .venv/bin/atlas whose check fails
as the ready-made indexed-zstd wheel does on Apple silicon, unless indexed-zstd was built from
source. It runs under the Linux bash of CI; the script keeps to bash 3.2 (macOS)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "mini-prepare.sh"
BASH = os.environ.get("MINI_WATCH_BASH", "bash")  # a bash 3.2 build checks the macOS shell
SOURCE_BUILD = ["--no-binary-package", "indexed-zstd", "--reinstall-package", "indexed-zstd"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash script")

FAKE = r"""
import json, os, sys
from pathlib import Path
fake = Path(os.environ["FAKE"])
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
env = {k: os.environ.get(k) for k in ("CPATH", "LIBRARY_PATH")}
with open(fake / "argv.jsonl", "a") as log:
    log.write(json.dumps([tool, *args, env]) + "\n")
if tool == "uname":
    print((fake / "machine").read_text() if args == ["-m"] else (fake / "system").read_text())
elif tool == "uv":
    arm = (fake / "machine").read_text() == "arm64"
    broken = arm and "--no-binary-package" not in args
    atlas = Path(".venv/bin/atlas")
    atlas.parent.mkdir(parents=True, exist_ok=True)
    template = (fake / "atlas.py").read_text()
    atlas.write_text(f"#!{sys.executable}\n" + template.format(broken=broken))
    atlas.chmod(0o755)
"""
ATLAS = r"""
import sys
if {broken}:
    print("Command failed: indexed_zstd does not load (ImportError: symbol not found "
          "'_ZSTD_DCtx_reset').", file=sys.stderr)
    sys.exit(2)
print('{{"imports": ["indexed_zstd"], "ok": true}}')
"""


class Mini:
    def __init__(self, tmp: Path, machine: str = "arm64", system: str = "Darwin") -> None:
        self.fake, self.bin, self.home = tmp / "fake", tmp / "bin", tmp / "home"
        self.checkout = tmp / "atlas-new"
        for d in (self.fake, self.bin, self.home, self.checkout):
            d.mkdir()
        (self.checkout / "pyproject.toml").write_text("[project]\n")
        (self.fake / "machine").write_text(machine)
        (self.fake / "system").write_text(system)
        (self.fake / "atlas.py").write_text(ATLAS)
        for tool in ("uv", "uname"):
            path = self.bin / tool
            path.write_text(f"#!{sys.executable}\n{FAKE}")
            path.chmod(0o755)
        self.lib = self.home / "proxy-index-browser" / "build-zstd" / "lib"
        self.include = tmp / "include"

    def zstd(self) -> None:
        """The static libzstd and Homebrew's headers of the operator's setup."""
        self.lib.mkdir(parents=True)
        (self.lib / "libzstd.a").write_text("")
        self.include.mkdir()
        (self.include / "zstd.h").write_text("")

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "FAKE": str(self.fake),
            "HOME": str(self.home),
            "HOMEBREW_INCLUDE": str(self.include),
        }
        argv = [BASH, str(SCRIPT), *args]
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    def uv(self) -> list[list]:
        log = self.fake / "argv.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [call[1:] for call in map(json.loads, lines) if call[0] == "uv"]


def test_apple_silicon_builds_indexed_zstd_from_source_and_passes(tmp_path):
    mini = Mini(tmp_path)
    mini.zstd()
    result = mini.run(str(mini.checkout))
    assert result.returncode == 0, result.stderr
    assert "it can be switched to" in result.stdout
    [call] = mini.uv()
    *args, env = call
    assert args == ["sync", "--locked", "--no-dev", "--extra", "browser", "--python", "3.12"] + (
        SOURCE_BUILD
    )
    assert env == {"CPATH": str(mini.include), "LIBRARY_PATH": str(mini.lib)}


def test_a_checkout_synced_without_the_flag_fails_the_check(tmp_path):
    """Browser-2's 4 Dec switch: the plain install's indexed-zstd does not load on Apple silicon."""
    mini = Mini(tmp_path)
    mini.zstd()
    plain = [str(mini.bin / "uv"), "sync", "--locked", "--no-dev", "--extra", "browser"]
    subprocess.run(plain, cwd=mini.checkout, env={"FAKE": str(mini.fake)}, check=True)
    result = mini.run("--check", str(mini.checkout))
    assert result.returncode == 1
    assert "'_ZSTD_DCtx_reset'" in result.stderr and "do not switch to it" in result.stderr
    assert len(mini.uv()) == 1  # --check installs nothing


def test_a_missing_static_libzstd_stops_before_any_install(tmp_path):
    mini = Mini(tmp_path)
    result = mini.run(str(mini.checkout))
    assert result.returncode == 1
    assert "build-zstd/lib/libzstd.a: build zstd there first" in result.stderr
    assert mini.uv() == []


def test_an_intel_mini_installs_the_locked_wheels(tmp_path):
    mini = Mini(tmp_path, machine="x86_64")
    result = mini.run(str(mini.checkout))
    assert result.returncode == 0, result.stderr
    [call] = mini.uv()
    assert call[:-1] == ["sync", "--locked", "--no-dev", "--extra", "browser"]


def test_bad_arguments(tmp_path):
    mini = Mini(tmp_path)
    assert "usage:" in mini.run().stderr
    assert "not an Atlas checkout" in mini.run(str(tmp_path / "nowhere")).stderr
    result = mini.run("--check", str(mini.checkout))
    assert result.returncode == 1 and "run without --check first" in result.stderr
