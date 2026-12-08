"""PROXY-AUTH-PAUSE-1: a network's tests paused and resumed in a manager's files.

The same three moves as the operator's pause by hand (docs/campaign.html, "Re-enabling
proxy-cheap"), each one skipped when it is already done, so a call is safe to repeat:

- pulses: its entry of `pulse/fleet.json` moves to `pulse/paused-networks.json` (merged with
  the networks already there), so the HH:57 pulse hour plans none of its droplets;
- daily: `daily/formulas/<network>.json` moves to `daily/formulas-paused/`, so the HH:56 daily
  hour plans none of its countries;
- browser: its host entry in the browser settings ("<network>/<product>") is renamed
  "<network>/paused": the host keeps its slots, so every host's start times stay the same, and
  the planner skips the paused slots at once without a run, each batch marked with the network
  (test_batches.paused_network, VERIFY-PAUSED-BATCH-1), so the hour report expects it. The edited
  file must pass browser.settings.load_settings before it replaces the live one.

Copies of every file changed go to `archive/<network>-<pause|resume>-<UTC time>/` under the
root first. The hours read these files at HH:56 and HH:57, so nothing moves at minutes QUIET.
Resuming (`atlas daily resume-network`) first runs a small login test through the network's
pulse provider config and credentials (login_test) and refuses while it does not pass.

PAUSE-PARTS-1: parts() reads where each of the three parts is now (live, paused, absent, or
unknown: a browser settings path unset or missing), and wrong() names the parts not on the side
asked, so a pause or resume never reports a part it skipped as done. A network with no browser
entry on purpose is listed in the setting browser.exempt_networks ({network: reason}).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import proxy_login
from .errors import UserError
from .onboarding.files import atomic_json, private_dir, read_json

QUIET = range(54, 59)  # the daily hour reads its formulas at HH:56, the pulse hour at HH:57
PRODUCT_SQL = "SELECT product_id FROM products WHERE provider=%s AND name=%s"
PAUSED = "paused"  # a paused network's browser entry: "<network>/paused"
LOGIN_TARGET = "generic_https"
LOGIN_REQUESTS = 5
PARTS = ("pulses", "daily", "browser")
LIVE, HELD, ABSENT, UNKNOWN = "live", "paused", "absent", "unknown"  # where a part is (parts())
NO_BROWSER = "browser settings file unset or missing"


class PauseError(UserError):
    """A pause or resume that cannot be done (named without values)."""


@dataclass(frozen=True)
class Places:
    """The manager root (its pulse and daily folders) and the browser settings file, if any."""

    root: Path
    browser: Path | None = None
    exempt: frozenset[str] = frozenset()  # browser.exempt_networks: no browser entry on purpose
    browser_on: bool = True  # browser.enabled

    def exempted(self, browser: str) -> bool:
        """Whether the network of the browser entry `browser` ("<network>/<product>") has no
        browser entry on purpose (listed by its network or by that entry)."""
        return bool({browser, browser.split("/")[0]} & self.exempt)

    def skips(self, browser: str, found: dict[str, str]) -> bool:
        """Whether the browser part is not compared: exempt, or no settings file while the
        browser is off (nothing plans from it then)."""
        return self.exempted(browser) or (not self.browser_on and found["browser"] == UNKNOWN)

    @property
    def fleet(self) -> Path:
        return self.root / "pulse" / "fleet.json"

    @property
    def held(self) -> Path:
        return self.root / "pulse" / "paused-networks.json"

    def formula(self, network: str, paused: bool = False) -> Path:
        folder = "formulas-paused" if paused else "formulas"
        return self.root / "daily" / folder / f"{network}.json"


def quiet(now: datetime) -> bool:
    """Whether `now` is in the minutes the hours read the files (nothing moves then)."""
    return now.minute in QUIET


def pause(places: Places, network: str, browser: str, now: datetime) -> tuple[list, list]:
    """Pause the network's pulses, daily tests and browser entry `browser`; returns the parts
    now paused (moved now or before) and the problems (a browser edit the settings refuse)."""
    names = (browser, f"{network}/{PAUSED}")
    return _move(places, network, names, _copies(places, network, now))[:2]


def resume(places: Places, network: str, browser: str, now: datetime) -> tuple[list, list, bool]:
    """Put back what pause() moved; returns the parts back in place, the problems and whether
    anything moved now. A daily formula already back in place (a newer one) is kept, the paused
    copy left where it is."""
    names = (f"{network}/{PAUSED}", browser)
    return _move(places, network, names, _copies(places, network, now, "resume"), back=True)


def _copies(places: Places, network: str, now: datetime, action: str = "pause") -> Path:
    return places.root / "archive" / f"{network}-{action}-{now:%Y%m%dT%H%M%S}"


def _move(places: Places, network: str, names: tuple, copies: Path, back: bool = False):
    done, problems = [], []
    if _fleet(places, network, copies, back):
        done.append("pulses")
    if _formula(places, network, copies, back):
        done.append("daily")
    try:
        if _browser(places.browser, *names, copies):
            done.append("browser")
    except UserError as error:
        problems.append(f"browser settings refused the edit ({error})")
    return done, problems, copies.exists()  # every move keeps its copies there first


def _keep(copies: Path, *paths: Path) -> None:
    private_dir(copies)
    for path in paths:
        if path.exists():
            shutil.copy2(path, copies / f"{path.parent.name}-{path.name}")


def _fleet(places: Places, network: str, copies: Path, back: bool) -> bool:
    """Move the fleet entry; True when it is (now) on the asked side."""
    if not places.fleet.exists():
        return False
    fleet = read_json(places.fleet)
    held = read_json(places.held) if places.held.exists() else {}
    source, target = (held, fleet["networks"]) if back else (fleet["networks"], held)
    if network in source and network not in target:
        _keep(copies, places.fleet, places.held)
        target[network] = source.pop(network)
        atomic_json(places.held, held)
        atomic_json(places.fleet, fleet)
    return network in target


def _formula(places: Places, network: str, copies: Path, back: bool) -> bool:
    live, held = places.formula(network), places.formula(network, paused=True)
    source, target = (held, live) if back else (live, held)
    if source.exists() and not (back and live.exists()):
        _keep(copies, live, held)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        os.replace(source, target)
    return live.exists() if back else held.exists() and not live.exists()


def _browser(path: Path | None, old: str, new: str, copies: Path) -> bool:
    """Rename the browser entry `old` to `new` everywhere in the settings file, checked first."""
    if path is None or not path.exists():
        return False
    from .browser.settings import load_settings

    text = path.read_text()
    if f'"{old}"' in text:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.partial")
        temporary.write_text(text.replace(f'"{old}"', f'"{new}"'))
        os.chmod(temporary, 0o600)
        try:
            load_settings(temporary)
        except UserError:
            temporary.unlink()
            raise
        _keep(copies, path)
        os.replace(temporary, path)
        text = path.read_text()
    return f'"{new}"' in text


def parts(places: Places, network: str, browser: str) -> dict[str, str]:
    """PAUSE-PARTS-1: where each part of the network (fleet key `network`, browser entry
    `browser`) is now: LIVE, HELD (paused), ABSENT, or UNKNOWN (no browser settings file)."""
    fleet = read_json(places.fleet).get("networks", {}) if places.fleet.exists() else {}
    held = read_json(places.held) if places.held.exists() else {}
    found = {"pulses": _side(network in fleet, network in held)}
    paused = places.formula(network, paused=True).exists()
    found["daily"] = _side(places.formula(network).exists(), paused)
    found["browser"] = UNKNOWN
    if places.browser is not None and places.browser.exists():
        text = places.browser.read_text()
        found["browser"] = _side(f'"{browser}"' in text, f'"{network}/{PAUSED}"' in text)
    return found


def _side(live: bool, held: bool) -> str:
    return LIVE if live else HELD if held else ABSENT


def wrong(found: dict[str, str], side: str, exempt: bool, check=PARTS) -> list[str]:
    """The parts of `check` not on `side` (LIVE or HELD) in parts()' `found`: pulses or daily
    absent count as on it (the network has none); the browser does only when `exempt`."""
    return [
        part
        for part in check
        if found[part] != side and not (exempt if part == "browser" else found[part] == ABSENT)
    ]


def named(found: dict[str, str], listed: list[str], problems=()) -> list[str]:
    """The parts `listed` in words, each with where it is ("browser (browser settings file
    unset or missing)"), then the problems."""
    words = {UNKNOWN: NO_BROWSER, ABSENT: "no entry", LIVE: "still live", HELD: "still paused"}
    return [f"{part} ({words[found[part]]})" for part in listed] + list(problems)


def exempt_networks(value: dict | None) -> frozenset[str]:
    """The setting browser.exempt_networks ({network or "<network>/<product>": reason}): the
    networks with no browser entry on purpose. An entry without a reason is a PauseError."""
    bare = sorted(name for name, reason in (value or {}).items() if not str(reason or "").strip())
    if bare:
        raise PauseError(f"browser.exempt_networks: no reason for {', '.join(bare)}")
    return frozenset(value or {})


def entries(places: Places) -> dict:
    """Every pulse fleet entry by its key, the paused ones (paused-networks.json) first."""
    held = read_json(places.held) if places.held.exists() else {}
    fleet = read_json(places.fleet).get("networks", {}) if places.fleet.exists() else {}
    return fleet | held


def entry(places: Places, network: str) -> dict:
    """The network's pulse fleet entry (`network`: its fleet key), paused or not: its product,
    provider config, credentials."""
    found = entries(places)
    if network in found:
        return found[network]
    raise PauseError(f"{network}: no pulse fleet entry, so no login to test")


def fleet_products(places: Places, provider: str) -> dict[str, list[str]]:
    """{product: its fleet keys} of the entries whose provider (default: the key) is `provider`."""
    found: dict[str, list[str]] = {}
    for key, value in sorted(entries(places).items()):
        if value.get("provider", key) == provider:
            found.setdefault(value.get("product"), []).append(key)
    return found


def fleet_product(places: Places, provider: str, product: str | None = None) -> tuple[str, str]:
    """ASK-EVIDENCE-2: (fleet key, product) of the network its ask names `provider`: the one
    entry with that provider and `product` (the provider's only one when None). A key may differ
    from its entry's provider (pulse_fleet.load_config). None or several is a PauseError."""
    offered = fleet_products(places, provider)
    if product is None and len(offered) == 1:
        product = next(iter(offered))
    if len(offered.get(product, ())) == 1:
        return offered[product][0], product
    raise PauseError(_refusal(places, provider, product, offered))


def _refusal(places: Places, provider: str, product: str | None, offered: dict) -> str:
    if product in offered:
        return (
            f"{provider}: several pulse fleet entries for {product} ({', '.join(offered[product])})"
        )
    if product is None and offered:
        return f"{provider}: products {', '.join(offered)} in the pulse fleet: add --product <name>"
    named = entries(places).get(provider, {}).get("provider", provider)
    if named != provider:  # its fleet key typed instead of the name the ask prints
        return f"{provider}: a pulse fleet key, not the network's name: use {named}"
    listed = f" (its products: {', '.join(offered)})" if offered else ""
    return f"{provider}: no pulse fleet entry" + (f" for {product}{listed}" if product else "")


def fleet_network(conn, places: Places, network: str) -> tuple:
    """ASK-EVIDENCE-2: (fleet key, product_id, provider, product) of the network the ask names
    `network`: its products.provider, "<provider>/<product>" with `--product`
    (fleet_product; product_id None without a products row). A PauseError when none or
    several match, so nothing moves."""
    provider, _, product = network.partition("/")
    key, product = fleet_product(places, provider, product or None)
    row = conn.execute(PRODUCT_SQL, (provider, product)).fetchone()
    return key, row[0] if row else None, provider, product


def product_option(places: Places, provider: str, product: str) -> str:
    """The commands' " --product <product>" unless `product` is the provider's only product in
    the pulse fleet: without it a command would take that one, maybe another product than the
    ask's (also when the fleet cannot be read)."""
    try:
        alone = set(fleet_products(places, provider)) == {product}
    except (OSError, ValueError):
        alone = False
    return "" if alone else f" --product {product}"


def login_test(places: Places, network: str) -> dict:
    """LOGIN_REQUESTS requests through the network's pulse config and credentials; the summary."""
    from .models import RunConfig
    from .providers import load_provider
    from .runner import run
    from .sinks import JsonSink

    found, pulse = entry(places, network), places.root / "pulse"
    proxy = load_provider(
        pulse / found["provider_config"], credentials_file=pulse / found["credentials"]
    )
    config = RunConfig(LOGIN_TARGET, proxy, LOGIN_REQUESTS, LOGIN_REQUESTS, processes=1)
    with tempfile.TemporaryDirectory() as folder:
        return asyncio.run(run(config, JsonSink(folder))).to_dict()


def passed(summary: dict) -> bool:
    """A login test passes with at least one answer and no request refused at login."""
    errors = summary.get("errors") or {}
    return bool(summary.get("successes")) and not errors.get(proxy_login.ERROR)
