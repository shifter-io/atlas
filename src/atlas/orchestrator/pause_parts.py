"""PAUSE-PARTS-1 (#1538): a network is never left partly paused without anyone knowing.

proxy-cheap's browser entry stayed "proxy-cheap/paused" for three weeks (17 Nov to 8 Dec 2026):
its resumes put back only its pulses and its daily formula, because the browser settings path
was not set for the command and the browser part was skipped in silence. So each tick of the
job login_pause compares, for every network of the pulse fleet (fleet.json and
paused-networks.json), where its three parts are (netpause.parts): its fleet entry, its daily
formula and its browser entry ("<network>/<product>" against "<network>/paused").

- Without an open network_paused, a part paused, or no browser entry while its other parts run,
  is a mismatch. A network listed in the setting browser.exempt_networks (with a reason) has no
  browser entry on purpose: its browser part is not compared.
- With an open network_paused, a part still live is one: the person's pause did not take effect.

Each mismatch is one major alert network_parts_mismatch per network (dedupe key
network_parts_mismatch:<fleet key>; policy `page | 15 | 6`), naming the parts and both fixes;
it is acknowledged by the tick once its parts agree. A browser settings path unset or missing
while browser.enabled is one alert of its own (network_parts_mismatch:browser-settings), and
no browser part is compared then. With browser.enabled off no browser part is compared. The
hour report lists each open mismatch on its own line (daily.verify).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import netpause
from .ask_login import moment
from .db import Database, setting
from .events import raise_alert

KIND = "network_parts_mismatch"
SETTINGS = f"{KIND}:browser-settings"
SETTINGS_MESSAGE = (
    "browser settings: the path (browser.settings_file) is unset or missing: browser entries "
    "cannot be compared, so a network's paused browser entry would go unseen. Fix: set "
    "browser.settings_file to the live browser settings file."
)
WORDS = {"pulses": "pulses", "daily": "daily tests", "browser": "browser entry"}
PAUSES_SQL = "SELECT data FROM alerts WHERE kind='network_paused' AND acknowledged_at IS NULL"
PRODUCTS_SQL = "SELECT product_id,provider,name FROM products"
OPEN_SQL = f"SELECT dedupe_key,message FROM alerts WHERE kind='{KIND}' AND acknowledged_at IS NULL"
ACK_SQL = "UPDATE alerts SET acknowledged_at=now() WHERE dedupe_key=ANY(%s)"
LINES_SQL = f"SELECT message FROM alerts WHERE kind='{KIND}' AND acknowledged_at IS NULL"


async def check(db: Database, root: Path, now: datetime | None = None) -> dict[str, Any]:
    """Raise, update or close the parts alerts (module docstring); changes no file. Returns the
    open mismatches' keys and the keys closed."""
    now = now or datetime.now(UTC)
    async with db.connection() as conn:
        on = bool(await setting(conn, "browser.enabled"))
        path = await setting(conn, "browser.settings_file")
        exempt = netpause.exempt_networks(await setting(conn, "browser.exempt_networks"))
        rows = await (await conn.execute(PAUSES_SQL)).fetchall()
        pauses = {row["data"]["product_id"]: row["data"] for row in rows}
        rows = await (await conn.execute(PRODUCTS_SQL)).fetchall()
    ids = {(row["provider"], row["name"]): row["product_id"] for row in rows}
    places = netpause.Places(root, Path(path) if path else None, exempt)
    found: dict[str, tuple[str, dict]] = {}
    unknown = on and (places.browser is None or not places.browser.exists())
    if unknown:
        found[SETTINGS] = (SETTINGS_MESSAGE, {"setting": "browser.settings_file"})
    for key, entry in sorted(netpause.entries(places).items()):
        network = Network(places, key, entry, on and not unknown)
        mismatch = network.mismatch(pauses.get(ids.get(network.pair)), now)
        if mismatch:
            found[f"{KIND}:{key}"] = mismatch
    return await _store(db, found)


async def _store(db: Database, found: dict[str, tuple[str, dict]]) -> dict[str, Any]:
    async with db.transaction() as conn:
        rows = await (await conn.execute(OPEN_SQL)).fetchall()
        opened = {row["dedupe_key"]: row["message"] for row in rows}
        for key, (message, data) in found.items():
            if opened.get(key) != message:  # new, or changed: unchanged ones are left alone
                await raise_alert(conn, KIND, message, severity="major", dedupe_key=key, data=data)
        closed = sorted(set(opened) - set(found))
        await conn.execute(ACK_SQL, (closed,))
    return {"mismatched": sorted(found), "closed": closed}


class Network:
    """One fleet entry's parts, as the tick compares them."""

    def __init__(self, places: netpause.Places, key: str, entry: dict, browser_on: bool):
        self.places, self.key = places, key
        self.provider, self.product = entry.get("provider", key), entry.get("product")
        self.pair = (self.provider, self.product)
        browser = f"{self.provider}/{self.product}"
        self.parts = netpause.parts(places, key, browser)
        if not browser_on or places.exempted(browser):
            self.parts.pop("browser")
        self.browser = browser

    def at(self, side: str) -> list[str]:
        return [part for part in netpause.PARTS if self.parts.get(part) == side]

    def mismatch(self, pause: dict | None, now: datetime) -> tuple[str, dict] | None:
        """The alert's message and data, or None when the parts agree."""
        live, held = self.at(netpause.LIVE), self.at(netpause.HELD)
        gone = self.parts.get("browser") == netpause.ABSENT and bool(live)
        if pause is not None and live:
            at = pause.get("paused_at") or pause.get("since")
            since = f" since {moment(at, now)}" if at else ""
            text = f"paused{since}, but its {_words(live)} still live: the pause did not take"
        elif pause is None and (held or gone):
            bits = [f"{_words(held)} paused{self._since()}"] if held else []
            bits += [f"no browser entry {self.browser} in the browser settings"] if gone else []
            text = "; ".join(bits) + (f" while its {_words(live)} run" if live else "")
            text += "; no pause is open"
        else:
            return None
        data = {"network": self.provider, "key": self.key, "product": self.product}
        data |= {"parts": self.parts, "paused": pause is not None}
        return f"{self.provider}: {text}. {self._fix(gone)}", data

    def _since(self) -> str:
        """ " (since 17 Nov 20:46 UTC, archive <name>)" from its latest pause copies, if any."""
        copies = sorted((self.places.root / "archive").glob(f"{self.key}-pause-*"))
        if not copies:
            return ""
        at = datetime.strptime(copies[-1].name[-15:], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
        return f" (since {at.day} {at:%b %H:%M} UTC, archive {copies[-1].name})"

    def _fix(self, gone: bool) -> str:
        named = self.provider + netpause.product_option(self.places, *self.pair)
        fix = (
            f"Fix: atlas daily resume-network {named}, or pause it fully with atlas daily "
            f"pause-network {named}."
        )
        if gone:
            fix += (
                " No browser entry on purpose: list the network with a reason in the setting "
                "browser.exempt_networks."
            )
        return fix


def _words(parts: list[str]) -> str:
    named = [WORDS[part] for part in parts]
    return ", ".join(named[:-1]) + " and " + named[-1] if len(named) > 1 else named[0]


def lines(cur) -> list[str]:
    """The hour report's open mismatches (dict-row cursor), one message each, oldest first."""
    rows = cur.execute(LINES_SQL + " ORDER BY first_at,alert_id").fetchall()
    return [row["message"] for row in rows]
