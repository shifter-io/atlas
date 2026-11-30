"""Why a window's uptimePct and downtimeMinutes do not reconcile (UPTIME-RECON-1).

The API serves uptimePct = metrics.uptime x 100 (outage_uptime()'s value, the measured-time
basis) and downtimeMinutes = uptime.downtime_s / uptime.countries / 60 at 1 dp. The value
divides the downtime inside each tested country's measured span by the sum of those spans;
downtime_s is the window's whole downtime of the tested countries. So 1 - downtimeMinutes /
window minutes is not the uptime: the two fixtures below reproduce the pairs a 7d window
published on 30 Nov 2026 (31.1 min with 99.772%, and 1,715.5 min with 80.13%).
"""

from datetime import UTC, datetime, timedelta

from atlas.calculated.outage_time import outage_uptime

END = datetime(2026, 11, 30, 18, 10, tzinfo=UTC)
SINCE = END - timedelta(days=7)
WINDOW_MIN = 7 * 1440


def at(minutes):
    """The instant `minutes` after the window start."""
    return SINCE + timedelta(minutes=minutes)


def run(country, start, last):
    return {"country": country, "started_at": start, "last": last}


def down(country, start, stop):
    return {"country": country, "started_at": start, "ended_at": stop}


def served(runs, outages):
    """The window's (uptimePct at 3 dp, downtimeMinutes) as the API serves them."""
    tested = {}
    for r in runs:
        tested[r["country"]] = max(tested.get(r["country"], r["last"]), r["last"])
    up = outage_uptime(outages, tested, SINCE, END, runs)
    return round(up["value"] * 100, 3), round(up["downtime_s"] / up["countries"] / 60, 1)


def test_downtime_outside_a_measured_span_is_in_the_minutes_not_the_uptime():
    # Four countries. DE's outage began before the window and no DE run was started until it
    # ended 32.5 min into the window, so DE's measured span starts there: those 32.5 min are in
    # downtime_s, not in the uptime. US, FR and GB are measured all week; 91.9 min of their
    # downtime is inside their spans.
    runs = [run(c, SINCE - timedelta(minutes=5), END) for c in ("US", "FR", "GB")]
    runs.append(run("DE", at(32.5), END))
    outages = [
        down("DE", SINCE - timedelta(days=3), at(32.5)),
        down("US", at(2000), at(2060)),
        down("FR", at(5000), at(5031.9)),
    ]
    uptime_pct, minutes = served(runs, outages)
    assert (uptime_pct, minutes) == (99.772, 31.1)
    # uptime = 1 - downtime inside the spans / the spans (3 x 10,080 + 10,047.5 min) ...
    assert uptime_pct == round(100 * (1 - 91.9 / (4 * WINDOW_MIN - 32.5)), 3)
    # ... while 1 - minutes / window minutes would be 99.691%, and the span that would
    # reconcile them (minutes / (1 - uptime)) is longer than the 168 h window.
    assert round(100 * (1 - minutes / WINDOW_MIN), 3) == 99.691
    assert minutes / (1 - uptime_pct / 100) / 60 > 7 * 24


def test_countries_measured_for_part_of_the_window_divide_by_their_spans():
    # Two countries, all their downtime inside their spans: US measured all week, DE only for
    # its first 7,187 min (its runs stopped). The spans sum to 17,267 min, not 2 x 10,080.
    runs = [run("US", SINCE, END), run("DE", SINCE, at(7187))]
    outages = [down("US", at(100), at(1300)), down("DE", at(3000), at(5231))]
    uptime_pct, minutes = served(runs, outages)
    assert (uptime_pct, minutes) == (80.13, 1715.5)
    assert uptime_pct == round(100 * (1 - (1200 + 2231) / (WINDOW_MIN + 7187)), 3)
    # 1 - minutes / window minutes would be 82.98%.
    assert round(100 * (1 - minutes / WINDOW_MIN), 2) == 82.98
