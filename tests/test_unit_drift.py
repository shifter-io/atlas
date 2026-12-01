"""UNIT-DRIFT-1: a deploy installs no orchestrator unit and names the drift; the only writer,
`orchestrator-enable`, refuses before any change until the revocation list the unit loads exists.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from atlas.campaign import host_layout, manager_orch
from atlas.campaign.host_layout import Layout

MANAGER_IP = "203.0.113.10"
CID = "20270101t230000z-0123456789ab"
HOST = {"manager_kind": "host", "environment": "production"}


def release_unit(layout: Layout) -> str:
    name = layout.unit("orchestrator.service")
    return next(data for unit, data, _ in layout.unit_files() if unit == name).decode()


@pytest.mark.parametrize("environment", sorted(host_layout.OFFSETS))
def test_a_matching_unit_has_no_drift(environment):
    layout = Layout(environment)
    assert layout.orchestrator_drift(release_unit(layout)) == []


def test_the_drift_names_the_lines_a_deploy_does_not_install():
    """The 14 Nov unit: no arena line and no revocation list."""
    layout = Layout("production")
    release = release_unit(layout)
    crl = f" --client-crl {layout.translate(manager_orch.BROWSER_CRL, '%h')}"
    assert crl in release
    installed = release.replace("Environment=MALLOC_ARENA_MAX=4\n", "").replace(crl, "")
    drift = layout.orchestrator_drift(installed)
    assert "+ Environment=MALLOC_ARENA_MAX=4" in drift
    [old] = [line for line in drift if line.startswith("- ExecStart=")]
    [new] = [line for line in drift if line.startswith("+ ExecStart=")]
    assert new == "+" + old[1:] + crl
    assert len(drift) == 3


def enable_script() -> str:
    """The production host's `orchestrator-enable` script, as it runs on the server."""
    found = manager_orch.enable_script(MANAGER_IP, CID)
    return manager_orch._host_script(HOST, found)


def test_the_enable_check_tests_the_list_the_unit_loads():
    layout = Layout("production")
    checked = layout.translate(manager_orch.BROWSER_CRL)
    assert checked == "$HOME/.config/atlas/production/tls/browser-ca.crl"
    assert f"[ ! -e {checked} ]" in enable_script()
    assert f"--client-crl {layout.translate(manager_orch.BROWSER_CRL, '%h')}" in release_unit(
        layout
    )


def run_enable(home: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", enable_script()],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("files", "refusal"),
    [
        (("browser-ca.crt",), "browser-trust-missing"),  # no revocation list
        (("browser-ca.crt", "browser-ca.key"), "browser-ca-key-on-server"),  # before browser-trust
        (("browser-ca.crt", "browser-ca.crl"), None),
    ],
)
def test_enable_refuses_before_any_change_without_the_list(tmp_path, files, refusal):
    tls = tmp_path / ".config" / "atlas" / "production" / "tls"
    tls.mkdir(parents=True)
    for name in files:
        (tls / name).write_text("pem\n")
    out = run_enable(tmp_path)
    if refusal:
        assert (out.returncode, out.stdout.split()) == (3, [refusal])
    else:  # past the check: it stops at the missing database file, still before any change
        assert out.returncode == 1 and out.stdout == ""
    assert list((tmp_path / ".config" / "systemd" / "user").iterdir()) == []
    assert sorted(p.name for p in tls.iterdir()) == sorted(files)
