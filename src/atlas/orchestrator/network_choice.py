"""PAUSE-ASK-1: a person's answer to a network's pause ask (network_pause_ask, login_pause).

- `atlas daily pause-network <network>` (pause_network): nothing at minutes 54 to 58
  (netpause.QUIET); else netpause.pause (its pulses, daily tests and browser entry) and the
  alert network_paused, `by: person`, its `since` the open ask's (the first refused request),
  else now. The login_pause ticks then end its open outages as not measured
  (PROXY-AUTH-PAUSE-2). Nothing new is posted for a network already paused.
  PAUSE-PARTS-1: a part it could not pause (netpause.wrong: still live, a browser settings
  path unset or missing, no browser entry unless browser.exempt_networks lists the network) is
  named in `not_paused`, in the alert's data and its message ("Not paused: browser (...)"), and
  the command exits 3; the parts that moved stay paused.
- `atlas daily keep-network <network>` (keep_network): the network keeps running; it posts
  network_kept, an acknowledged row (for the digest), which is the network's latest decision, so
  only a refusal after it asks again.

Both acknowledge the network's open ask and its proxy_login_refused triggers. An ask a person
only acknowledged by hand (seen, no decision) still counts as the network's ask for both.
`atlas daily resume-network` (login_pause.resume) ends a pause, as before.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from .. import netpause
from .ask_login import moment
from .login_pause import (
    ASK,
    CLEAR_SQL,
    COUNTS,
    DECIDED,
    KEPT,
    KIND,
    PERSON,
    RESUMED,
    RESUMED_SQL,
    TRIGGER,
)

PERSON_REASON = "paused by a person"
PRODUCTS_SQL = "SELECT product_id,name FROM products WHERE provider=%s ORDER BY product_id"
# The network's ask: its open one, else one acknowledged by hand since its latest decision,
# while it is not paused.
ASK_SQL = (
    f"SELECT a.data FROM alerts a WHERE a.kind='{ASK}' AND a.data->>{{}}=%(value)s "
    "AND (a.acknowledged_at IS NULL OR a.first_at>"
    + DECIDED.format("a.data->>'product_id'")
    + f") AND NOT EXISTS (SELECT 1 FROM alerts p WHERE p.kind='{KIND}' "
    "AND p.acknowledged_at IS NULL AND p.data->>'product_id'=a.data->>'product_id') "
    "ORDER BY a.acknowledged_at IS NULL DESC,a.first_at DESC LIMIT 1"
)
OPEN_PAUSE_SQL = (
    f"SELECT 1 FROM alerts WHERE kind='{KIND}' AND acknowledged_at IS NULL "
    "AND data->>'product_id'=%s"
)
REFRESH_SQL = (
    f"UPDATE alerts SET data=data||%s WHERE kind='{KIND}' AND acknowledged_at IS NULL "
    "AND data->>'product_id'=%s"
)
PAUSED_SQL = (
    "INSERT INTO alerts(kind,severity,message,data,dedupe_key) VALUES (%s,'major',%s,%s,%s)"
)


def pause_network(
    conn: psycopg.Connection, places: netpause.Places, network: str, reason=None, now=None
) -> dict[str, Any]:
    """`atlas daily pause-network`: the network's three parts paused (module docstring);
    `network` is the name its ask prints (netpause.fleet_network), `reason` the person's
    words, if any."""
    now = now or datetime.now(UTC)
    if netpause.quiet(now):
        raise netpause.PauseError("not at minutes 54 to 58: the hours read the files then")
    fleet, product, provider, name = netpause.fleet_network(conn, places, network)
    if product is None:
        raise netpause.PauseError(f"{provider}: its product {name} is not in the database")
    browser = f"{provider}/{name}"
    held, problems = netpause.pause(places, fleet, browser, now)
    done = {"network": network, "paused": held, "posted": False}
    done |= {"problems": problems} if problems else {}
    if not held:
        return done
    found = netpause.parts(places, fleet, browser)
    left = netpause.wrong(found, netpause.HELD, places.skips(browser, found))
    missed = netpause.named(found, left)  # PAUSE-PARTS-1: never dropped
    done |= {"not_paused": missed} if missed else {}
    parts = Jsonb({"paused": held, "not_paused": missed})
    if conn.execute(OPEN_PAUSE_SQL, (str(product),)).fetchone() is not None:
        conn.execute(REFRESH_SQL, (parts, str(product)))  # a retry: the parts as they are now
    else:
        asked = _open_ask(conn, "product_id", str(product)) or {}
        since = datetime.fromisoformat(asked["since"]) if asked.get("since") else now
        why = PERSON_REASON + (f": {reason}" if reason else "")
        data = {"product_id": product, "network": provider, "browser": browser, "reason": why}
        data |= {"by": PERSON, "since": since.isoformat(), "paused_at": now.isoformat()}
        data |= {key: asked.get(key, 0) for key in COUNTS}
        data |= {"paused": held, "problems": problems, "not_paused": missed}
        message = (
            f"{provider}: {why}. Its tests are paused and its open outages end, not measured, at "
            f"{moment(since, now)}. Resume after a passing login test: atlas daily "
            f"resume-network {provider}{netpause.product_option(places, provider, name)}."
        )
        message += f" Not paused: {'; '.join(missed)}." if missed else ""
        key = f"{KIND}:{product}:{now:%Y%m%dT%H%M%S}"
        conn.execute(PAUSED_SQL, (KIND, message, Jsonb(data), key))
        done["posted"] = True
    conn.execute(CLEAR_SQL, ([ASK, TRIGGER], str(product)))
    return done


def keep_network(conn: psycopg.Connection, network: str, now=None) -> dict[str, Any]:
    """`atlas daily keep-network`: the network's open ask answered "keep it running" (module
    docstring); `network` is the name its ask gives, "<network>/<product>" with `--product`. It
    moves no file, so it needs no pulse fleet entry. Nothing is posted without an open ask."""
    now = now or datetime.now(UTC)
    network, _, name = network.partition("/")
    asked = _named_ask(conn, network, name)
    if asked is None:
        return {"network": network, "kept": False}
    product = asked["product_id"]
    conn.execute(CLEAR_SQL, ([ASK, TRIGGER], str(product)))
    since = datetime.fromisoformat(asked["since"])
    message = (
        f"{network}: kept running by a person ({asked['refused']} of {asked['requests']} "
        f"requests refused since {moment(since, now)}). Only a refusal after now asks again."
    )
    data = {"product_id": product, "network": network, "since": asked["since"], "by": PERSON}
    conn.execute(RESUMED_SQL, (KEPT, message, Jsonb(data), f"{KEPT}:{product}:{now:%Y%m%dT%H%M%S}"))
    return {"network": network, "kept": True, "since": asked["since"]}


def _named_ask(conn: psycopg.Connection, network: str, product: str) -> dict | None:
    """The data of the ask of the network named `network` (its provider), of its `product` when
    given; asks open for several of its products need the product (a PauseError names them)."""
    rows = conn.execute(PRODUCTS_SQL, (network,)).fetchall()
    found = [(name, _open_ask(conn, "product_id", str(id_))) for id_, name in rows]
    found = [(name, data) for name, data in found if data and product in ("", name)]
    if len(found) > 1:
        named = ", ".join(name for name, _ in found)
        raise netpause.PauseError(f"{network}: asks open for products {named}: add --product")
    return found[0][1] if found else None


def _open_ask(conn: psycopg.Connection, field: str, value: str) -> dict | None:
    """The data of the network's ask (by its `field` in the data; ASK_SQL), or None."""
    params = {"value": value, "decided": [RESUMED, KEPT]}
    row = conn.execute(ASK_SQL.format(f"'{field}'"), params).fetchone()
    return row[0] if row else None
