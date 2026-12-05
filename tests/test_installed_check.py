"""scripts/server-setup/installed-check.py: the deploy's installed-package check (DEPLOY-CHECK-1).

The repository's own wheel is built once, as the deploy's `uv sync` builds it, and its atlas
package is unpacked: the check must accept it as it is, and name each changed byte, in a
force-included file as in a normal source file. A pyproject or file layout the deploy would
refuse (the 5 Dec 2026 deploy, after #1506 force-included overlap-combos.sql) fails here first.
Like the deploy's checkout, it assumes a clean tree: a git-ignored file under src/atlas (the
wheel leaves it out) shows as `missing`.
"""

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "scripts" / "server-setup" / "installed-check.py"


def check(checkout: Path, installed: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(CHECK), str(checkout), str(installed)],
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    """The repository's wheel (uv build, as the deploy's sync builds it), its atlas/ unpacked."""
    out = tmp_path_factory.mktemp("wheel")
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    subprocess.run(
        ["uv", "build", "-q", "--wheel", "--python", sys.executable, "--out-dir", str(out)],
        cwd=ROOT,
        env=env,
        check=True,
        timeout=120,
    )
    (wheel,) = out.glob("atlas-*.whl")
    with zipfile.ZipFile(wheel) as z:
        z.extractall(out / "unpacked", [n for n in z.namelist() if n.startswith("atlas/")])
    return out / "unpacked" / "atlas"


@pytest.fixture
def installed(built, tmp_path) -> Path:
    """A copy of the built package this test may change."""
    return Path(shutil.copytree(built, tmp_path / "atlas"))


def flip_first_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[0] ^= 1
    path.write_bytes(bytes(data))


def test_the_built_package_passes(built):
    """Every force-include (configs/, overlap-combos.sql) is in the wheel and equals its source."""
    assert (built / "overlap" / "overlap-combos.sql").is_file()
    assert (built / "configs" / "regions.yaml").is_file()
    out = check(ROOT, built)
    assert out.stderr == ""
    assert out.returncode == 0


def test_a_changed_byte_is_named_in_every_kind_of_file(installed):
    for rel in ("overlap/overlap-combos.sql", "configs/regions.yaml", "__init__.py"):
        flip_first_byte(installed / rel)
    out = check(ROOT, installed)
    assert out.returncode == 1
    assert out.stderr.splitlines() == [
        "differs __init__.py",
        "differs configs/regions.yaml",
        "differs overlap/overlap-combos.sql",
    ]


def test_missing_and_extra_files_are_named(installed):
    (installed / "overlap" / "overlap-combos.sql").unlink()
    (installed / "stale.py").write_text("")
    (installed / "__pycache__").mkdir(exist_ok=True)
    (installed / "__pycache__" / "x.pyc").write_bytes(b"\0")
    out = check(ROOT, installed)
    assert out.returncode == 1
    assert out.stderr.splitlines() == ["missing overlap/overlap-combos.sql", "extra stale.py"]


def small_checkout(tmp_path: Path, force: str) -> Path:
    """A checkout with src/atlas/a.py, configs/x/{one,two}.toml and the given force-include
    table lines."""
    repo = tmp_path / "repo"
    for rel, text in {
        "src/atlas/a.py": "A = 1\n",
        "configs/x/one.toml": "one = 1\n",
        "configs/x/two.toml": "two = 2\n",
        "pyproject.toml": f"[tool.hatch.build.targets.wheel.force-include]\n{force}",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    return repo


def test_a_folder_entry_stands_for_its_files_and_outside_targets_are_ignored(tmp_path):
    repo = small_checkout(tmp_path, '"configs/x" = "atlas/conf"\n"src/atlas/a.py" = "other/a.py"\n')
    pkg = tmp_path / "pkg"
    shutil.copytree(repo / "src" / "atlas", pkg)
    shutil.copytree(repo / "configs" / "x", pkg / "conf")
    assert check(repo, pkg).returncode == 0
    (pkg / "conf" / "two.toml").unlink()
    out = check(repo, pkg)
    assert (out.returncode, out.stderr) == (1, "missing conf/two.toml\n")


def test_a_folder_put_at_the_package_top(tmp_path):
    repo = small_checkout(tmp_path, '"configs/x" = "atlas"\n')
    pkg = Path(shutil.copytree(repo / "src" / "atlas", tmp_path / "pkg"))
    out = check(repo, pkg)
    assert (out.returncode, out.stderr) == (1, "missing one.toml\nmissing two.toml\n")
    shutil.copytree(repo / "configs" / "x", pkg, dirs_exist_ok=True)
    assert check(repo, pkg).returncode == 0


def test_a_force_include_without_its_source_is_named(tmp_path):
    repo = small_checkout(tmp_path, '"scripts/db/gone.sql" = "atlas/gone.sql"\n')
    pkg = tmp_path / "pkg"
    shutil.copytree(repo / "src" / "atlas", pkg)
    (pkg / "gone.sql").write_text("SELECT 1;\n")
    out = check(repo, pkg)
    assert (out.returncode, out.stderr) == (1, "no source scripts/db/gone.sql for gone.sql\n")


def test_without_pyproject_only_src_atlas_counts(tmp_path):
    repo = small_checkout(tmp_path, "")
    (repo / "pyproject.toml").unlink()
    pkg = Path(shutil.copytree(repo / "src" / "atlas", tmp_path / "pkg"))
    assert check(repo, pkg).returncode == 0


@pytest.mark.parametrize("args", [[], ["only-one"], ["no-such-checkout", "no-such-package"]])
def test_bad_arguments(tmp_path, args):
    out = subprocess.run(
        [sys.executable, "-I", str(CHECK), *args],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
    )
    assert out.returncode == 2
