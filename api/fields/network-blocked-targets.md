### Network-blocked targets

`networkBlocked` (NETWORK-BLOCKED-1) tells a refusal by the network's own gateway apart
from the target site challenging or blocking the request. It is on every per-target result:
`/v1/networks/{slug}` `profile.targets[]`, `/v1/targets` `networks[].cells.<target>` and the
dataset file's `providers[].targets[]` and `productMeasurements.<kind>.targets[]`. It is a
value only (`true`, `false` or null), the same rule for every network, computed by the API
from the published window (`api/internal/build/network_blocked.go`), so the calculator and
its id do not change.

For a network, a target and a range (the window `w`):

- `tries` is `w.targets[id].metrics.completed`, and `refused` the tries the gateway itself
  refused: `error_categories.proxy_connect` (the gateway refused the connection or the
  tunnel, including a 402 or 403 it answers to the tunnel request) plus
  `error_categories.proxy_auth` (a 407: the credentials refused). A dropped connection
  (`connection`), the gateway's own name not resolving (`dns`), a timeout, a challenge, a
  block or any other status the target answered are not refusals; nor is the gateway's 502
  saying its own authentication service failed (`gateway_auth`, WEBSHARE-502-AUTH-1, also when
  it answers the tunnel request): it fails every target alike.
- null under 100 tries (the HTTP targets' scoring minimum), and in a snapshot without
  error categories.
- `true` when `refused ÷ tries` is at least 0.90 and the network's other targets in the
  window, together, have at least 100 tries of which under 0.50 are refused. A group target
  (`ai_answers`) is never one of the others, nor are a group's own sources, so no try counts
  twice.
- null when the share is at least 0.90 but the other targets are refused too (0.50 or more)
  or have under 100 tries: a refusal of the whole gateway or account is not one of the
  target, and shows as outages and uptime instead.
- `false` otherwise.

Every range (NETWORK-BLOCKED-2). The flag says whether the gateway refuses the target
now, so the 7d and 30d ranges carry the same verdict as the 24h range: the rule above on
the 24h window. Each range ends when the answer is built, and a refusal that began inside
a longer range covers only its part of that range's tries: one that began two days ago is
about 2/7 of the 7d window's tries, under 0.90, while the latest 24 hours are all refused.
Read on each range's own counts the flag would only turn true days after the refusal
began, and stay true for days after it ended. The range window's own counts decide, by
the same rule, only where the 24h verdict is null (under 100 tries in the latest 24 hours,
the other targets refused too, no error categories) or counts another engine (a browser
target whose main engine in the 24h window is not its main engine in the range). The
range's other figures (`requests`, rates, scores) stay the range's own, so a 30d cell can
read `true` beside a success rate that most of its days decided.

The network answer carries it per range as well: `/v1/networks/{slug}`
`ranges.<r>.targets[].networkBlocked`, the same value as that range's `/v1/targets` cell
of the network (the same product, the network's measured product of the answer's
category), and `profile.targets[].networkBlocked` as `ranges.30d`'s (the profile's range).
Null on `/v1/networks/all` (`not_applicable`: a refusal is one network's), and on a
network without a snapshot product.

A browser target's error categories are its main engine's (the one with the most tries),
so in a `/v1/targets` `engine=` body for another engine the cell's `networkBlocked` is null.

Known gap: on the plain-HTTP echo target (`generic_http`) a gateway that refuses a
destination answers the request itself with an ordinary HTTP status (a 403 with its own
reason header). Without a tunnel to refuse, the collector records it as the target's
status (`http_status`, a block), and response headers are not stored, so such a target
reads `false`. The HTTPS target (`generic_https`) and the browser targets go through a
tunnel, where the same refusal is a `proxy_connect`.

