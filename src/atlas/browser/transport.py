"""BrowserTransport: the runner's Transport for browser targets (docs/browser.html, Runner).

One execute() is one try: lease a pooled browser, open a fresh context through the try's
proxy (in the run country's locale, time zone and geolocation), navigate, settle, let the
target interact, read the PageView, judge it, hand the try record to the recorder and return
the Outcome the runner counts like an HTTP request.

Bytes (BYTES-TRUTH-1): the context's proxy is the try's local relay (relay.py), which forwards to
the gateway and counts both ways, so `bytes_up` and `bytes_down` are the wire bytes of the whole
try, exact (`bytes_exact`): the CONNECT or SOCKS5 exchange, TLS, headers, uploads, failed
sub-requests and aborted loads included. A try cut at its deadline or by a browser error keeps
what crossed before; a gateway that refused the connection records 0. `bytes_down_est`, the summed
body sizes the browser reported, stays in tries.jsonl as a cross-check; only a try that never
opened its relay (SOCKS5 with credentials, refused) falls back to it, inexact.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import re
import time
import uuid
from collections import Counter
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import urlsplit

from ..bytes_io import ByteCount
from ..models import Outcome, RequestContext, RunConfig
from ..targets import BrowserTarget, PageSpec, PageView
from .asset_cache import AssetCache, network_cache
from .contracts import (
    AI_SOURCES,
    GOOGLE_SEARCH,
    TIMINGS,
    TOKEN,
    bundle_members,
    classify_navigation_error,
    try_record,
)
from .driver import BrowserHung, NavigationError, Page, UserAgentRefused
from .gate import Gate
from .geo import GeoRefused
from .judge import PageAssessment, failed, selectors
from .lean import Lean
from .pool import BrowserPool, EnginePool
from .relay import relayed
from .settings import BrowserOptions, TargetSettings
from .targets.ai import ANSWER_CHARS

log = logging.getLogger(__name__)

TEXT_HEAD = 4096
# Google's consent interstitial and its accept control; accepted once per try's context.
CONSENT_HOST = re.compile(r"consent\.google\.[a-z.]+")
CONSENT_ACCEPT = 'button#L2AGLb, form[action*="consent.google"] button'


class Recorder(Protocol):
    """Receives every try: its validated tries.jsonl record and its screenshot, if taken."""

    def try_done(self, record: dict[str, Any], screenshot: bytes | None) -> None: ...


class NullRecorder:
    """The default recorder: keeps nothing (BP-DATA supplies the file recorder)."""

    def try_done(self, record: dict[str, Any], screenshot: bytes | None) -> None:
        return None


def try_seconds(target: Any, page_timeout_s: float) -> float:
    """The try timeout: the page timeout plus the target's answer or challenge wait."""
    budget = getattr(target, "budget_s", None)
    wait = budget() if budget is not None else getattr(target, "challenge_wait_s", 0)
    return float(page_timeout_s + wait)


def _abandon(browser: Any) -> None:
    """A hung browser: not alive from now on, so the pool closes and replaces it."""
    abandon = getattr(browser, "abandon", None)
    if abandon is not None:
        abandon()


def _ms(since: float) -> int:
    return round((time.perf_counter() - since) * 1000)


class LaunchFailed(Exception):
    """A browser could not start (an import failed, its files are missing or broken): the
    host's own fault, never the network's (NODE-FAULT-2). Its cause is the launch's error."""


def _exception_reason(exc: BaseException) -> str:
    """A browser_error try's reason: the exception's class name, lower-cased."""
    name = type(exc).__name__.lower()
    return name if re.fullmatch(TOKEN, name) else "exception"


def _reason(name: str | None) -> str:
    lowered = (name or "").lower()
    return lowered if re.fullmatch(TOKEN, lowered) else "navigation_error"


def _numbers(extra: Any, found: dict[str, int]) -> dict[str, int]:
    """interact()'s named numbers, added to PageView.found after the selector counts; a name
    that is also a selector, or a value that is not an int, is refused (browser_error)."""
    numbers = dict(extra or {})
    if set(numbers) & set(found) or any(type(value) is not int for value in numbers.values()):
        raise ValueError("interact() returned a selector's name or a value that is not an int")
    return numbers


def _page_url(url: str) -> str | None:
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.hostname else None


async def _accept_consent(page: Page, target: Any) -> None:
    """One click on accept when the consent page or form hides the results (a banner beside
    the results is left alone, as GoogleSearch judges it)."""
    host = urlsplit(await page.url()).hostname or ""
    hidden = await page.count(target.CONSENT_FORM) and not await page.count(target.RESULTS)
    # Without the accept control there is nothing to click: the judge reads the consent page.
    if (CONSENT_HOST.fullmatch(host) or hidden) and await page.count(CONSENT_ACCEPT):
        await page.click(CONSENT_ACCEPT)


def lean_rules(
    browser: BrowserOptions, settings: TargetSettings, cache: AssetCache | None = None
) -> Lean:
    """The try's traffic rules: each of the target's own, else the [browser] default; with
    cache_urls, served from `cache` (the run's network's)."""

    def own(name: str) -> Any:
        value = getattr(settings, name)
        return getattr(browser, name) if value is None else value

    block_urls, cache_urls = own("block_urls"), own("cache_urls")
    waits, services = own("wait_until"), own("chrome_services")
    return Lean(own("block_resources"), block_urls, cache_urls, waits, services, cache)


class BrowserTransport:
    """A run's browser tries on the host's shared pool, or on one engine's pool of it (then
    every try record names that `engine`). `settings` is the target's [[target]]:
    its inputs, and its timeout_s and traffic rules (lean_rules) overriding the [browser]
    defaults.
    `view_sink`, if given, receives (request index, the PageView judge() got) after the try is
    recorded, once per try that reached a view; only scripts/browser_capture.py passes one.
    `gate`, a budgeted network's (gate.py; the host's RunTransport sets it), holds its tries to
    one at a time and their gateway connections to its limit."""

    gate: Gate | None = None

    def __init__(
        self,
        config: RunConfig,
        *,
        pool: BrowserPool | EnginePool,
        browser: BrowserOptions,
        settings: TargetSettings,
        recorder: Recorder | None = None,
        deadline: float | None = None,
        view_sink: Callable[[int, PageView], None] | None = None,
    ) -> None:
        self.config, self.pool, self.deadline = config, pool, deadline
        self.engine = pool.name if isinstance(pool, EnginePool) else None
        self.view_sink = view_sink
        self.recorder = recorder if recorder is not None else NullRecorder()
        self.inputs = settings.inputs
        self.timeout_s = settings.timeout_s or browser.page_timeout_s
        cache = network_cache(config.provider, config.product)
        self.block = lean_rules(browser, settings, cache)
        self.screenshots = browser.screenshots
        self.idle_s = browser.idle_timeout_s
        # The reasons of the tries the node itself failed (launch or import, NODE-FAULT-2).
        self.node_faults: Counter[str] = Counter()
        self._run_id, self._index = str(uuid.uuid4()), 0

    @classmethod
    def factory(
        cls, pool: BrowserPool | EnginePool, recorder: Recorder | None = None, **options: Any
    ) -> Callable[[RunConfig], BrowserTransport]:
        """The runner's transport_factory; `options` are browser, settings and deadline."""
        return functools.partial(cls, pool=pool, recorder=recorder, **options)

    async def __aenter__(self) -> BrowserTransport:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def _budget(self) -> asyncio.Timeout:
        """Cancels an in-flight try at the deadline plus one page timeout. Under runner.run
        the runner cancels its tries at the deadline itself; this is the backstop for any
        other caller, and for a transport given a deadline its runner does not have."""
        if self.deadline is None:
            return asyncio.timeout(None)
        remaining = self.deadline + self.timeout_s - time.time()
        return asyncio.timeout_at(asyncio.get_running_loop().time() + remaining)

    async def execute(
        self, target: BrowserTarget, *, context: RequestContext | None = None
    ) -> Outcome:
        if context is None:
            context = RequestContext(self._run_id, self._index, 0)
            self._index += 1
        began = time.perf_counter()
        timings: dict[str, int | None] = dict.fromkeys(TIMINGS)
        # The try's facts as its steps learn them (timings_ms, main status, URL, bytes, shot).
        state: dict[str, Any] = {"timings": timings, "status": None, "final_url": None}
        state |= {"bytes": None, "shot": None, "found": {}, "view": None, "fingerprint": None}
        state["relay"] = None
        budget = self._budget()
        try:
            async with budget:
                assessment = await self._attempt(target, context, state)
        except (UserAgentRefused, GeoRefused):
            raise
        except Exception as exc:  # boundary: a failed try is recorded, never raised
            if isinstance(exc, TimeoutError) and budget.expired():
                assessment = failed("timeout", "deadline")
            else:
                assessment = self._browser_error(exc)
        timings["total"] = _ms(began)
        relay = state["relay"]
        wire = relay.count if relay is not None else ByteCount(0, state["bytes"] or 0, False)
        outcome = Outcome(
            latency_ms=float((timings["navigate"] or 0) + (timings["settle"] or 0)),
            error=assessment.error,
            status=state["status"],
            verdict=assessment.verdict,
            bytes_up=wire.up,
            bytes_down=wire.down,
            bytes_exact=wire.exact,
            completed_at=time.perf_counter(),
        )
        self._record(target, context, outcome, getattr(assessment, "reason", None), state)
        # After the record, so a sink changes neither the try's timings nor its record.
        if self.view_sink is not None and state["view"] is not None:
            self.view_sink(context.request_index, state["view"])
        return outcome

    def _browser_error(self, exc: Exception) -> PageAssessment:
        """A crash or unexpected exception (the pool replaces a disconnected browser), reason
        its class name; a launch's (LaunchFailed: its cause's) or an import's is also counted
        in node_faults."""
        cause = exc.__cause__ if isinstance(exc, LaunchFailed) and exc.__cause__ else exc
        log.warning("Browser try failed (%s)", type(cause).__name__)
        reason = _exception_reason(cause)
        if isinstance(exc, LaunchFailed | ImportError):
            self.node_faults[reason] += 1
        return failed("browser_error", reason)

    async def _attempt(self, target: BrowserTarget, context: RequestContext, state: dict) -> Any:
        timings = state["timings"]
        proxy = self.config.proxy.resolve(context)
        if proxy.scheme == "socks5" and proxy.username is not None:
            network = (self.config.provider, self.config.product)
            if network not in self.pool.refused_networks:
                self.pool.refused_networks.add(network)
                log.warning("Browser tries refuse SOCKS5 with credentials (%s/%s)", *network)
            return failed("proxy_connect", "socks5_auth_unsupported")
        spec = target.page(context, self.inputs)
        mark = time.perf_counter()
        turn = self.gate.tries if self.gate is not None else contextlib.nullcontext()
        async with (
            turn,
            self.pool.browser() as browser,
            relayed(proxy, self.gate) as (through, relay),
        ):
            timings["queue"] = _ms(mark)
            # Read once the relay has closed, after the context: whatever crossed, however the
            # try ends.
            state["relay"] = relay
            # A hung Chrome or page never returns: past its own longest time plus idle_s the
            # try is a timeout and its browser is replaced; the run goes on (IDLE-TIMEOUT-1).
            limit = try_seconds(target, self.timeout_s) + self.idle_s
            try:
                async with asyncio.timeout(limit) as overrun:
                    return await self._in_context(browser, through, target, spec, state)
            except (TimeoutError, BrowserHung):
                # A hung Chrome may not close the cancelled try's context either: BrowserHung
                # then replaces the cancel, and the try is still this overrun's timeout.
                if not overrun.expired():
                    raise
                _abandon(browser)
                log.warning("Browser try hung for %.0f s; its browser is replaced", limit)
                return failed("timeout", "idle")

    async def _in_context(
        self, browser: Any, through: Any, target: BrowserTarget, spec: PageSpec, state: dict
    ) -> Any:
        mark = time.perf_counter()
        timeout_ms, country = self.timeout_s * 1000, self.config.requested_country
        async with browser.context(through, self.block, timeout_ms, country=country) as page:
            state["timings"]["context"] = _ms(mark)
            return await self._on_page(page, target, spec, state)

    async def _on_page(self, page: Page, target: BrowserTarget, spec: PageSpec, state: dict) -> Any:
        # First, so a try that fails in any way still records its fingerprint (a Chrome try's).
        state["fingerprint"] = getattr(page, "fingerprint", None)
        try:
            assessment = await self._load(page, target, spec, state)
        except NavigationError as exc:
            code, verdict = classify_navigation_error(exc.name)
            assessment = PageAssessment(error=code, verdict=verdict, reason=_reason(exc.name))
        state["final_url"] = _page_url(await page.url())
        state["bytes"] = await page.bytes_down_est()
        failure = assessment.error is not None
        # Privacy: a screenshot of an AI source that showed answer text would hold the answer.
        answered = target.id in AI_SOURCES and state["found"].get(ANSWER_CHARS, 0) > 0
        policy = self.screenshots == "all" or (failure and self.screenshots == "failures")
        if policy and not answered:
            with contextlib.suppress(Exception):
                state["shot"] = await page.screenshot()
        return assessment

    async def _load(self, page: Page, target: BrowserTarget, spec: PageSpec, state: dict) -> Any:
        """Navigate, then settle: consent, ready (else wait_for), settle_ms and interact()."""
        timings = state["timings"]
        timeout_ms = self.timeout_s * 1000
        mark = time.perf_counter()
        state["status"] = await page.goto(spec.url, timeout_ms)
        timings["navigate"] = _ms(mark)
        mark = time.perf_counter()
        if target.id == GOOGLE_SEARCH:
            await _accept_consent(page, target)
        if wait := spec.ready or spec.wait_for:
            await page.wait_for(wait, timeout_ms)
        await asyncio.sleep(spec.settle_ms / 1000)
        extra = await target.interact(page, spec)
        timings["settle"] = _ms(mark)
        found = {selector: await page.count(selector) for selector in selectors(spec.wait_for)}
        found |= _numbers(extra, found)
        state["found"] = found
        view = PageView(
            final_url=await page.url(),
            status=state["status"],
            title=await page.title(),
            text_head=(await page.text("body"))[:TEXT_HEAD],
            found=found,
            timings_ms=dict(timings),
        )
        state["view"] = view
        return target.judge(view)

    def _record(
        self,
        target: BrowserTarget,
        context: RequestContext,
        outcome: Outcome,
        reason: str | None,
        state: dict,
    ) -> None:
        i, shot = context.request_index, state["shot"]
        fingerprint = state["fingerprint"]
        record = try_record(
            i=i,
            **target.try_fields(context, self.inputs),
            verdict=outcome.verdict,
            error=outcome.error,
            status=outcome.status,
            final_url=state["final_url"],
            timings_ms=state["timings"],
            bytes_down_est=state["bytes"],
            reason=reason,
            screenshot=bundle_members().screenshot(i) if shot is not None else None,
            **({"fingerprint": fingerprint} if fingerprint is not None else {}),
            **({"engine": self.engine} if self.engine is not None else {}),
        )
        self.recorder.try_done(record, shot)
