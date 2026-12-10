"""ENDPOINT-COMPARE-1: scripts/api/endpoint_snapshot.py snapshots every endpoint and variant of
an API and compares two snapshots field by field, against a fake API in a thread."""

from __future__ import annotations

import json
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "api"))
import endpoint_snapshot as es  # noqa: E402
import snapshot_diff as sd  # noqa: E402

KINDS = ["residential", "datacenter", "mobile", "isp"]
RANGES = ["24h", "7d", "30d"]


def param(name, values=None, source=None):
    return {
        "name": name,
        **({"values": values} if values else {}),
        **({"source": source} if source else {}),
    }


# The shape `siteapi routes --json` prints, for a few routes of each kind.
ROUTES = {
    "ranges": RANGES,
    "kinds": KINDS,
    "routes": [
        {"pattern": "/v1/networks", "path": [], "query": []},
        {"pattern": "/v1/countries", "path": [], "query": []},
        {
            "pattern": "/v1/networks/{slug}",
            "path": [param("slug", source="networks")],
            "query": [param("kind", source="kinds")],
        },
        {
            "pattern": "/v1/rankings",
            "path": [],
            "query": [param("range", RANGES), param("kind", source="kinds")],
        },
        {
            "pattern": "/v1/countries/{cc}/cities",
            "path": [param("cc", source="countries")],
            "query": [
                param("range", RANGES),
                param("q", source="query"),
                param("page", source="pages"),
            ],
        },
        {
            "pattern": "/v1/places/{dimension}/{key}",
            "path": [param("dimension", ["city"]), param("key", source="places")],
            "query": [param("range", RANGES)],
        },
        {
            "pattern": "/v1/events",
            "answer": "",
            "path": [],
            "query": [param("network", source="networks"), param("since")],
        },
        {"pattern": "/healthz", "path": [], "query": []},
    ],
}


class FakeAPI:
    """Answers by path and query from a table the test edits; counts every request."""

    def __init__(self):
        self.generated = "2026-12-10T00:00:00Z"
        self.as_of = "2026-12-09T23:00:00Z"
        self.cut_first: dict[str, int] = {}  # a 503 whose body is cut short
        self.overrides: dict[str, tuple[int, object]] = {}
        self.fail_first: dict[str, int] = {}
        self.asked: list[str] = []

    def answer(self, target: str) -> tuple[int, object]:
        if target in self.overrides:
            return self.overrides[target]
        path, q = urlsplit(target).path, dict(parse_qsl(urlsplit(target).query))
        g = {"generatedAt": self.generated}
        if path == es.META:
            return 200, {**g, "snapshot": {"id": "s1", "asOf": self.as_of}}
        if path == "/v1/networks":
            return 200, {
                **g,
                "networks": [
                    {"slug": "n1", "kinds": ["residential"]},
                    {"slug": "n2", "kind": "mobile", "kinds": []},
                ],
            }
        if path == "/v1/countries":
            return 200, {**g, "countries": [{"countryCode": "AA"}, {"countryCode": "BB"}]}
        if path.startswith("/v1/countries/") and path.endswith("/cities"):
            page, rng = int(q.get("page", "1")), q.get("range", "30d")
            return 200, {
                **g,
                "dimension": "city",
                "range": rng,
                "page": page,
                "pages": 3,
                "rows": [{"key": f"{path.split('/')[3]}-c{page}-{rng}", "ipsSum": 3}],
            }
        if path.startswith("/v1/networks/") or path.startswith("/v1/places/"):
            return 200, {**g, "path": path, "query": q, "rows": [{"value": 1}]}
        if path in ("/v1/rankings", "/v1/events", "/healthz"):
            return 200, {**g, "query": q, "builtAt": self.generated}
        return 404, {"error": {"code": "not_found"}}


def serve(api: FakeAPI):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            api.asked.append(self.path)
            if api.fail_first.get(self.path, 0) > 0:
                api.fail_first[self.path] -= 1
                self.send_response(503)
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            if api.cut_first.get(self.path, 0) > 0:
                api.cut_first[self.path] -= 1
                self.send_response(503)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"error"')
                self.close_connection = True
                return
            status, body = api.answer(self.path)
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def api(tmp_path):
    fake = FakeAPI()
    server, base = serve(fake)
    routes = tmp_path / "routes.json"
    routes.write_text(json.dumps(ROUTES))
    yield fake, base, routes
    server.shutdown()


def snap(base, routes, out, *extra):
    return es.main(
        [
            "snapshot",
            "--base",
            base,
            "--out",
            str(out),
            "--routes",
            str(routes),
            "--rate",
            "0",
            "--backoff",
            "0",
            *extra,
        ]
    )


def manifest(out: Path) -> dict:
    return json.loads((out / sd.MANIFEST).read_text())


def test_every_variant_is_asked_and_saved_privately(api, tmp_path, capsys):
    fake, base, routes = api
    out = tmp_path / "private" / "before"
    assert snap(base, routes, out) == 0
    planned = manifest(out)["planned"]
    # range x kind, none given included: 4 x 5.
    assert sum(1 for r in planned.values() if r == "/v1/rankings") == 20
    assert "/v1/rankings?kind=isp&range=7d" in planned
    # Each network and all; a network's own kinds only, all with its default.
    assert {
        "/v1/networks/n1",
        "/v1/networks/n1?kind=residential",
        "/v1/networks/n2?kind=mobile",
        "/v1/networks/all",
    } <= set(planned)
    assert (
        "/v1/networks/n1?kind=mobile" not in planned
        and "/v1/networks/all?kind=residential" not in planned
    )
    # Every page of a paged list, and the place keys of each range.
    assert {
        "/v1/countries/AA/cities?page=2",
        "/v1/countries/BB/cities?page=3&range=24h",
        "/v1/countries/AA/cities?q=aa",
        "/v1/places/city/AA-c3-24h?range=24h",
    } <= set(planned)
    assert "/v1/places/city/AA-c3-24h?range=7d" not in planned
    assert {"/v1/events?network=n1", "/v1/events?network=n2"} <= set(planned)
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (
        summary["non2xx"] == 0
        and summary["notAsked"] == []
        and summary["unvaried"] == ["/v1/events since"]
    )
    assert summary["requests"] == len(planned) == len(fake.asked) - 2  # + /v1/meta twice
    assert fake.asked[0] == fake.asked[-1] == es.META and summary["asOf"] == fake.as_of
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    files = list((out / "answers").iterdir())
    assert len(files) == len(planned)
    assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)
    saved = sd.read_answer(out, "/v1/rankings?range=7d")
    assert (
        saved["status"] == 200
        and "generatedAt" not in saved["body"]
        and saved["body"]["query"] == {"range": "7d"}
    )
    host = base.split("//")[1]
    assert not any(host in f.read_text() for f in [*files, out / sd.MANIFEST])


def test_compare_fails_on_a_changed_field_and_a_500_and_ignores_a_volatile_one(
    api, tmp_path, capsys
):
    fake, base, routes = api
    before, same, after = tmp_path / "before", tmp_path / "same", tmp_path / "after"
    assert snap(base, routes, before) == 0
    fake.generated = "2026-12-11T00:00:00Z"  # volatile: generatedAt and builtAt everywhere
    assert snap(base, routes, same) == 0
    assert es.main(["compare", str(before), str(same)]) == 0
    fake.overrides["/v1/networks/n1?kind=residential"] = (
        200,
        {"rows": [{"value": 2}], "query": {"kind": "residential"}, "path": "/v1/networks/n1"},
    )
    fake.overrides["/v1/rankings?range=7d"] = (500, {"error": {"code": "internal_error"}})
    capsys.readouterr()
    assert snap(base, routes, after) == 1
    assert es.main(["compare", str(before), str(after)]) == 1
    out = capsys.readouterr().out
    assert "DIFF /v1/networks/{slug}: 5 variants, 1 differ: .rows[].value (1)" in out
    assert "DIFF /v1/rankings: 20 variants, 0 differ, 1 missing or non-2xx" in out
    assert "ok /healthz: 1 variants, 0 differ" in out
    report = json.loads((after / "compare-report.json").read_text())
    entries = {e["id"]: e for e in report["entries"]}
    assert set(entries) == {"/v1/networks/n1?kind=residential", "/v1/rankings?range=7d"}
    assert entries["/v1/networks/n1?kind=residential"]["diffs"] == [
        {"path": ".rows[0].value", "before": "1", "after": "2"}
    ]
    assert entries["/v1/rankings?range=7d"]["problem"] == "status 200 before, 500 after"
    # A status both snapshots share is taken as an answer only when asked, and said so.
    assert es.main(["compare", str(after), str(after), "--allow-status", "500"]) == 0
    assert "--allow-status" in capsys.readouterr().out
    assert es.main(["compare", str(after), str(after)]) == 1


def test_a_missing_request_is_a_difference(api, tmp_path, capsys):
    fake, base, routes = api
    before, after = tmp_path / "before", tmp_path / "after"
    assert snap(base, routes, before) == 0
    fake.overrides["/v1/countries"] = (200, {"countries": [{"countryCode": "AA"}]})
    assert snap(base, routes, after) == 0
    assert es.main(["compare", str(before), str(after)]) == 1
    report = json.loads((after / "compare-report.json").read_text())
    assert {"id": "/v1/countries/BB/cities", "problem": "missing in after"} in report["entries"]


def test_retries_and_resume(api, tmp_path):
    fake, base, routes = api
    out = tmp_path / "out"
    fake.fail_first["/v1/networks"] = 2
    fake.overrides["/healthz"] = (502, {})
    assert snap(base, routes, out, "--retries", "2") == 1
    assert fake.asked.count("/v1/networks") == 3 and fake.asked.count("/healthz") == 3
    assert sd.read_answer(out, "/v1/networks")["status"] == 200
    # A second run asks only what failed.
    del fake.overrides["/healthz"]
    fake.asked.clear()
    assert snap(base, routes, out) == 0
    assert fake.asked == [es.META, "/healthz", es.META]


def test_allow_status_takes_a_404_as_an_answer_and_lists_it(api, tmp_path, capsys):
    fake, base, routes = api
    assert snap(base, routes, tmp_path / "first") == 0
    planned = manifest(tmp_path / "first")["planned"]
    one = "/v1/networks/n1?kind=residential"
    fake.overrides[one] = (404, {"error": {"code": "not_found"}})
    assert snap(base, routes, tmp_path / "plain") == 1  # without the flag a 404 is non-2xx
    assert manifest(tmp_path / "plain")["non2xx"] == 1
    capsys.readouterr()
    out = tmp_path / "out"
    assert snap(base, routes, out, "--allow-status", "404") == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["non2xx"] == 0 and summary["allowedStatuses"] == [404]
    assert summary["allowedNon2xx"] == {"/v1/networks/{slug}": {"count": 1, "examples": [one]}}
    assert manifest(out)["allowedNon2xx"] == summary["allowedNon2xx"]
    assert sd.read_answer(out, one)["status"] == 404
    # Many 404s on one route: the count is whole, the examples stop at 5.
    for rid in planned:
        if rid.startswith("/v1/rankings"):
            fake.overrides[rid] = (404, {})
    many = tmp_path / "many"
    assert snap(base, routes, many, "--allow-status", "404") == 0
    seen = manifest(many)["allowedNon2xx"]["/v1/rankings"]
    assert seen["count"] == 20 and len(seen["examples"]) == 5
    # A resume does not ask a saved 404 again, and still lists it.
    fake.asked.clear()
    assert snap(base, routes, many, "--allow-status", "404") == 0
    assert fake.asked == [es.META, es.META]
    assert manifest(many)["allowedNon2xx"]["/v1/rankings"]["count"] == 20


def test_allow_status_never_covers_a_5xx_or_an_unasked_route(api, tmp_path):
    fake, base, routes = api
    fake.overrides["/healthz"] = (500, {})
    out = tmp_path / "five"
    assert snap(base, routes, out, "--allow-status", "404", "--retries", "0") == 1
    assert manifest(out)["non2xx"] == 1 and manifest(out)["allowedNon2xx"] == {}
    del fake.overrides["/healthz"]
    fake.overrides["/v1/countries"] = (200, {"countries": []})  # no code: no city request
    out = tmp_path / "unasked"
    assert snap(base, routes, out, "--allow-status", "404") == 1
    assert "/v1/countries/{cc}/cities" in manifest(out)["notAsked"]
    for code in ("500", "503", "0", "301", "200"):
        with pytest.raises(SystemExit) as e:
            snap(base, routes, tmp_path / "bad", "--allow-status", code)
        assert e.value.code == 2


def test_compare_with_a_404_in_both_and_a_404_that_appears(api, tmp_path):
    fake, base, routes = api
    one = "/v1/networks/n1?kind=residential"
    before, same, gone = tmp_path / "before", tmp_path / "same", tmp_path / "gone"
    fake.overrides[one] = (404, {"error": {"code": "not_found"}})
    for out in (before, same):
        assert snap(base, routes, out, "--allow-status", "404") == 0
    assert es.main(["compare", str(before), str(same)]) == 1
    assert es.main(["compare", str(before), str(same), "--allow-status", "404"]) == 0
    del fake.overrides[one]  # the 404 disappears: a status change, still a difference
    assert snap(base, routes, gone, "--allow-status", "404") == 0
    assert es.main(["compare", str(before), str(gone), "--allow-status", "404"]) == 1


def test_a_cut_error_body_is_retried(api, tmp_path):
    fake, base, routes = api
    fake.cut_first["/v1/countries"] = 1
    assert snap(base, routes, tmp_path / "out", "--retries", "1") == 0
    assert fake.asked.count("/v1/countries") == 2


def test_compare_refuses_another_as_of(api, tmp_path, capsys):
    fake, base, routes = api
    before, after, moved = tmp_path / "before", tmp_path / "after", tmp_path / "moved"
    assert snap(base, routes, before) == 0 and snap(base, routes, after) == 0
    assert es.main(["compare", str(before), str(after)]) == 0
    assert "as-of: before 2026-12-09T23:00:00Z, after 2026-12-09T23:00:00Z: same" in (
        capsys.readouterr().out
    )
    fake.as_of = "2026-12-10T23:00:00Z"  # stripped as volatile: no answer differs
    assert snap(base, routes, moved) == 0 and manifest(moved)["asOf"] == fake.as_of
    assert es.main(["compare", str(before), str(moved)]) == 1
    assert "DIFFERS or unknown" in capsys.readouterr().out
    assert es.main(["compare", str(before), str(moved), "--allow-asof-change"]) == 0
    # A resume into a folder an earlier build filled cannot claim one as-of.
    assert snap(base, routes, before) == 0 and manifest(before)["asOf"] is None


def test_plan_prints_counts_and_writes_nothing(api, tmp_path, capsys):
    fake, base, routes = api
    assert (
        es.main(["snapshot", "--base", base, "--routes", str(routes), "--plan", "--rate", "5"]) == 0
    )
    out = capsys.readouterr().out
    assert "     20  /v1/rankings" in out and "(+ every place key the lists give)" in out
    assert "h at 5/s" in out and "never varied (no value source): /v1/events since" in out
    assert base not in out and not list(tmp_path.glob("*/answers"))


def test_max_values_and_pages_cap_the_run(api, tmp_path):
    fake, base, routes = api
    out = tmp_path / "out"
    assert snap(base, routes, out, "--max-values", "1", "--max-pages", "2") == 0
    planned = manifest(out)["planned"]
    assert (
        "/v1/countries/BB/cities" not in planned and "/v1/countries/AA/cities?page=3" not in planned
    )
    assert "/v1/countries/AA/cities?page=2" in planned


def test_out_inside_the_repository_is_refused(api):
    _, base, routes = api
    with pytest.raises(SystemExit) as e:
        snap(base, routes, ROOT / "snapshots")
    assert e.value.code == 2


def test_a_report_inside_the_repository_is_refused(tmp_path):
    with pytest.raises(SystemExit) as e:
        es.main(["compare", str(tmp_path), str(tmp_path), "--report", str(ROOT / "r.json")])
    assert e.value.code == 2 and not (ROOT / "r.json").exists()


def test_the_volatile_list_needs_a_reason_per_line(tmp_path, api, capsys):
    _, base, routes = api
    bad = tmp_path / "volatile.txt"
    bad.write_text("*  **.generatedAt  # why\n/v1/meta  snapshot.id\n")
    assert snap(base, routes, tmp_path / "out", "--volatile", str(bad)) == 2
    assert "volatile.txt:2" in capsys.readouterr().err
    for line in (
        "v1/meta x  # no slash",
        "* a.[]  # ends in a list",
        "* **  # no key",
        "* a..b  # empty",
    ):
        bad.write_text(line + "\n")
        with pytest.raises(sd.VolatileListError):
            sd.load_volatile(bad)
    # The reviewed list itself loads, every line with its reason.
    assert all(v.reason for v in sd.load_volatile(es.VOLATILE))


def test_normalise_and_diff():
    vol = [
        sd.Volatile("*", ("**", "generatedAt"), "r"),
        sd.Volatile("/v1/x", ("rows", "[]", "*"), "r"),
    ]
    body = sd.normalise(
        b'{"generatedAt": 1, "a": {"generatedAt": 2, "n": 1.0}, "rows": [{"k": 1}]}', "/v1/x", vol
    )
    assert body == {"a": {"n": 1.0}, "rows": [{}]}
    assert sd.normalise(b"<html>", "/v1/y", vol) == {"_text": "<html>"}
    assert sd.diff({"a": [1, 2], "n": 1}, {"a": [1], "n": 1.0, "b": None}) == [
        (".a[1]", 2, sd.ABSENT),
        (".b", sd.ABSENT, None),
    ]
    assert sd.diff({"a": 1}, [1]) == [(".", {"a": 1}, [1])]
    assert sd.diff({"{x}": [1]}, {"{x}": [2]}) == [(".{x}[0]", 1, 2)]
    assert sd.short("x" * 500).endswith("...") and sd.short(sd.ABSENT) == sd.ABSENT
