"""HTTP and SOCKS5 adapters. Request failures expose codes, never credentials."""

from __future__ import annotations

import asyncio
import socket
import ssl
import time
import uuid
from contextvars import ContextVar
from dataclasses import replace
from typing import Any, Protocol
from urllib.parse import urlsplit

import aiohttp
from aiohttp_socks import (
    ProxyConnectionError,
    ProxyConnector,
    ProxyError,
    ProxyTimeoutError,
    ProxyType,
)

from . import bytes_io, node_dns, proxy_login, refusals
from .bytes_io import ByteCount, Exchange
from .models import Outcome, ProxyConfig, RequestContext, RunConfig, protocol_of
from .outcome import (
    BODY_CODES,
    GATEWAY_AUTH,
    NO_EXIT_STATUS,
    Verdict,
    echo_404,
    failed_response,
    gateway_auth,
    sniff_body,
)
from .targets import EchoIpTarget, RequestSpec, Target, echo_host

# The socket of the connection serving the current request. A response whose
# body arrives with its headers releases (and, with force_close, closes) its
# connection before `session.request` returns, so the connector records the
# socket the moment the connection is made. Each request runs in its own task
# context, so concurrent requests on one session never see each other's slot.
_SOCKET: ContextVar[list[Any] | None] = ContextVar("atlas_request_socket", default=None)
# The connector also adds the gateway socket it creates (`_gateway_socket`), before connecting,
# so a try that fails before any response still reads what crossed.
# Gateway redirect statuses a 'mixed' network may answer plain HTTP with.
REDIRECTS = frozenset({301, 302, 303, 307, 308})
# A CONNECT answered with one of these is the gateway refusing our login: proxy_auth. Some
# gateways answer 401 instead of 407 (proxy-cheap, 17 Nov 2026: PROXY-AUTH-PAUSE-2), and a 402
# (Payment Required) refuses our account for its payment, as ours to fix as a login
# (PAUSE-402-1; proxy_login.PAYMENT_STATUS).
LOGIN_STATUSES = frozenset({401, 402, 407})


class _SocketTap:
    async def connect(self, req, traces, timeout):  # noqa: ASYNC109 - aiohttp signature
        connection = await super().connect(req, traces, timeout)  # type: ignore[misc]
        slot = _SOCKET.get()
        if slot is not None and connection.transport is not None:
            # The TLS transport, including a CONNECT or SOCKS tunnel, exposes
            # the raw TCP socket to the gateway, which is what is metered.
            slot.append(connection.transport.get_extra_info("socket"))
        return connection


class _TapTCPConnector(_SocketTap, aiohttp.TCPConnector):
    pass


def _gateway_socket(addr_info: Any) -> socket.socket:
    """aiohttp's socket factory: the try's TCP socket to the gateway (or a direct target)."""
    family, kind, proto, _, _ = addr_info
    sock = bytes_io.GatewaySocket(family, kind, proto)
    slot = _SOCKET.get()
    if slot is not None:
        slot.append(sock)
    return sock


class _TapProxyConnector(_SocketTap, ProxyConnector):
    pass


class Transport(Protocol):
    async def __aenter__(self) -> Transport: ...
    async def __aexit__(self, *args: object) -> None: ...
    async def execute(
        self,
        target: Target,
        *,
        context: RequestContext | None = None,
    ) -> Outcome: ...


class HttpTransport:
    def __init__(self, config: RunConfig, *, ssl_context: ssl.SSLContext | None = None):
        self.config = config
        self.ssl_context = ssl_context
        self.session: aiohttp.ClientSession | None = None
        self._opened = False
        self._run_id = str(uuid.uuid4())
        self._request_index = 0
        # Only a 'mixed' network follows a gateway's HTTP-to-HTTPS redirect (models).
        self._mixed = protocol_of(config.proxy) == "mixed"
        # This process's share of the run's refused-answer samples (refusals.py).
        self._refusals = refusals.Quota()
        # The network's "authentication service failed" 502 ([testing] gateway_auth), or None.
        self._auth_marker = getattr(config.proxy, "gateway_auth", None)

    async def __aenter__(self) -> HttpTransport:
        # HTTP auth is per request. A dynamic SOCKS source needs an isolated
        # connector per request, closed immediately, never an unbounded SID cache.
        if isinstance(self.config.proxy, ProxyConfig) or self.config.proxy.scheme == "http":
            self.session = self._make_session(
                self.config.proxy if isinstance(self.config.proxy, ProxyConfig) else None
            )
        self._opened = True
        return self

    def _make_session(self, proxy: ProxyConfig | None) -> aiohttp.ClientSession:
        options = {"limit": self.config.concurrency, "force_close": True}
        if self.ssl_context is not None:
            options["ssl"] = self.ssl_context
        if proxy is not None and proxy.scheme == "socks5":
            connector = _TapProxyConnector(
                proxy_type=ProxyType.SOCKS5,
                host=proxy.host,
                port=proxy.port,
                username=proxy.username,
                password=proxy.password,
                rdns=True,
                **options,
            )
        else:
            connector = _TapTCPConnector(socket_factory=_gateway_socket, **options)
        session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(
                total=self.config.timeout_seconds,
                ceil_threshold=float("inf"),
            ),
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
            trust_env=False,
            skip_auto_headers={"User-Agent", "Accept", "Accept-Encoding"},
        )
        # aiohttp retries idempotent requests once on disconnect, even on fresh
        # connections. No public switch exists in 3.x; keep the shim here and
        # cover a disconnect with an integration test counting gateway accepts.
        session._retry_connection = False
        return session

    async def __aexit__(self, *args: object) -> None:
        if self.session:
            await self.session.close()
        self.session = None
        self._opened = False

    async def execute(self, target: Target, *, context: RequestContext | None = None) -> Outcome:
        if not self._opened:
            raise RuntimeError("Transport must be used as an async context manager")
        spec = target.build_request()
        if context is None:
            context = RequestContext(self._run_id, self._request_index, 0)
            self._request_index += 1
        proxy = self.config.proxy.resolve(context)
        if proxy.scheme != self.config.proxy.scheme:
            raise ValueError("Provider transport scheme cannot change within a run")
        first, location = await self._attempt(target, spec, proxy, self.config.timeout_seconds)
        upgrade = _https_upgrade(spec.url, first.status, location) if self._mixed else None
        if upgrade is None:
            return _echo_404(first, target, spec, proxy)
        # A 'mixed' network: the same request over HTTPS, within the one timeout budget and
        # on the same resolved proxy (session), measured and billed as one test.
        remaining = max(0.0, self.config.timeout_seconds - first.latency_ms / 1000)
        spec = replace(spec, url=upgrade)
        second, _ = await self._attempt(target, spec, proxy, remaining)
        second = _echo_404(second, target, spec, proxy)
        return replace(
            second,
            latency_ms=first.latency_ms + second.latency_ms,
            response_body_bytes=first.response_body_bytes + second.response_body_bytes,
            bytes_up=first.bytes_up + second.bytes_up,
            bytes_down=first.bytes_down + second.bytes_down,
            bytes_exact=first.bytes_exact and second.bytes_exact,
            redirected=True,
        )

    async def _attempt(
        self,
        target: Target,
        spec: RequestSpec,
        proxy: ProxyConfig,
        budget: float,
    ) -> tuple[Outcome, str | None]:
        """One request; returns its outcome and any redirect Location header."""
        kwargs = _proxy_kwargs(spec, proxy)
        raw = bytearray()
        status = location = error = exit_ip = detail = answer = None
        verdict: str | None = None
        counted: ByteCount | None = None
        tls = spec.url.startswith("https:")
        slot: list[Any] = []
        token = _SOCKET.set(slot)
        session = self.session if self.session is not None else self._make_session(proxy)
        started = time.perf_counter()
        try:
            # Outer timeout also bounds SOCKS negotiation and all body reads.
            async with (
                asyncio.timeout(budget),
                session.request(
                    spec.method, spec.url, data=spec.body, allow_redirects=False, **kwargs
                ) as response,
            ):
                status, answer = response.status, (_leg(spec, proxy), response.raw_headers)
                location = response.headers.get("Location")
                sock = slot[-1] if slot else None

                def measure() -> ByteCount:
                    # Kernel counters are read before any await can let the
                    # connector close the socket; the estimate is the fallback.
                    exact = bytes_io.from_socket(sock)
                    if exact is not None:
                        return exact
                    return _estimate(spec, response, proxy, len(raw), tls)

                counted = measure()
                # read(n) may return a partial chunk; continue through EOF.
                while len(raw) <= spec.max_body_bytes:
                    part = await response.content.read(spec.max_body_bytes + 1 - len(raw))
                    counted = measure()
                    if not part:
                        break
                    raw.extend(part)
                error, exit_ip, verdict = _assess(target, spec, status, bytes(raw))
                if _login_refused(target, spec, proxy, status):
                    error, verdict = "proxy_auth", Verdict.PROXY_ERROR
        except Exception as exc:
            classified = _classify(exc)
            if classified is None:
                raise
            error, verdict, status = classified[0], classified[1], classified[2] or status
            answer = ("connect", getattr(exc, "headers", None)) if classified[2] else answer
            detail = node_dns.detail(exc) if error == "dns" else None  # the cause (node_dns)
        finally:
            latency_ms = (time.perf_counter() - started) * 1000
            _SOCKET.reset(token)
            if counted is None:
                # No response arrived: what crossed, read before a per-request session closes.
                answered = status is not None or error == "tls"
                counted = _failed_count(slot, tls and proxy.scheme == "http", answered)
            if session is not self.session:
                await session.close()
        if (gateway := self._gateway_error(target, spec.url, answer, status, raw)) is not None:
            error, verdict = gateway, Verdict.PROXY_ERROR
        return Outcome(
            latency_ms=latency_ms,
            ip=exit_ip,
            error=error,
            status=status,
            response_body_bytes=len(raw),
            verdict=verdict,
            bytes_up=counted.up,
            bytes_down=counted.down,
            bytes_exact=counted.exact,
            detail=detail,
            refusal=self._refusal(answer, status, raw, proxy),
        ), location

    def _gateway_error(
        self, target: Target, url: str, answer: Any, status: int | None, body: bytearray
    ) -> str | None:
        """The error code of an answer the gateway itself gave about our side or its own, else
        None: the IP-check host refused our account (proxy_login.ERROR: ours, not the
        network's), or its authentication service failed (GATEWAY_AUTH: the network's, never
        "no exit"; outcome.gateway_auth, its grammar's [testing] gateway_auth)."""
        if self._host_forbidden(target, url, answer, status, body):
            return proxy_login.ERROR
        if answer is not None and gateway_auth(self._auth_marker, answer[0], status, answer[1]):
            return GATEWAY_AUTH
        return None

    def _host_forbidden(
        self, target: Target, url: str, answer: Any, status: int | None, body: bytearray
    ) -> bool:
        """Whether an echo target's answer is the gateway refusing our account the IP-check
        host: the answer the network's grammar declares ([testing] forbidden_host,
        WEBSHARE-ECHO-2; a proxy source without one never matches it), or, for every network,
        the gateway's bare 403 to a request for our IP-check host (ECHO-REFUSED-1:
        proxy_login.bare, targets.echo_host)."""
        if answer is None or not isinstance(target, EchoIpTarget):
            return False
        source, (leg, headers) = self.config.proxy, answer
        marker = getattr(source, "forbidden_host", None)
        if proxy_login.forbidden_host(marker, leg, status, headers):
            return True
        # bare() first: it reads only the answer, echo_host() the network's grammar.
        return proxy_login.bare(leg, status, headers, body) and echo_host(target, url, source)

    def _refusal(
        self,
        answer: tuple[str, Any] | None,
        status: int | None,
        body: bytearray,
        proxy: ProxyConfig,
    ) -> dict[str, Any] | None:
        """A sample of a non-200 answer while this process has sampled fewer of its kind than the
        quota (refusals.py); None for every other outcome."""
        if answer is None or status in (None, 200) or not self._refusals.take((answer[0], status)):
            return None
        return refusals.capture(answer[0], status, answer[1], body, _secrets(proxy))


def _echo_404(outcome: Outcome, target: Target, spec: RequestSpec, proxy: ProxyConfig) -> Outcome:
    """The outcome, an echo target's 404 recorded as the gateway's "no exit" answer or as the
    target side's (outcome.echo_404, NO-EXIT-404-1); every other outcome unchanged."""
    if outcome.status != NO_EXIT_STATUS or not isinstance(target, EchoIpTarget):
        return outcome
    connect = outcome.error == "proxy_connect"
    leg = "connect" if connect else _leg(spec, proxy)
    error, verdict = echo_404(leg, outcome.error, outcome.response_body_bytes)
    return replace(outcome, error=error, verdict=verdict or outcome.verdict)


def _leg(spec: RequestSpec, proxy: ProxyConfig) -> str:
    """How a received answer arrived (refusals.LEGS): to a plain-HTTP request sent to an HTTP
    gateway, else through a tunnel."""
    return "plain" if proxy.scheme == "http" and spec.url.startswith("http:") else "tunnel"


def _secrets(proxy: ProxyConfig) -> tuple[str, ...]:
    """The request's login strings a sample must not keep: the Basic header, its token, the user
    name and the password."""
    if proxy.username is None:
        return ()
    auth = aiohttp.encode_basic_auth(proxy.username, proxy.password)
    return (auth, auth.split()[-1], proxy.username, proxy.password or "")


def _failed_count(slot: list[Any], connect: bool, answered: bool) -> ByteCount:
    """Bytes of a try that failed before any response. The gateway socket's kernel count, read
    now or kept when it closed (else a SOCKS tunnel's, while it is open); without one, only the
    CONNECT exchange that surely crossed: its request once the TCP connection was made, its
    response once the proxy answered (a status, a TLS error, or a tunnel). Never a handshake."""
    finals = [s.final() for s in slot if isinstance(s, bytes_io.GatewaySocket)]
    tunnels = [s for s in slot if not isinstance(s, bytes_io.GatewaySocket)]
    counts = [count for count, _ in finals if count is not None]
    if not finals:
        counts = [count for s in tunnels if (count := bytes_io.from_socket(s)) is not None]
    if counts:
        return sum(counts, ByteCount())
    reached = connect and any(made for _, made in finals)
    down = reached and (answered or bool(tunnels))
    return ByteCount(
        bytes_io.CONNECT_REQUEST_BYTES if reached else 0,
        bytes_io.CONNECT_RESPONSE_BYTES if down else 0,
        exact=False,
    )


def _proxy_kwargs(spec: RequestSpec, proxy: ProxyConfig) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"headers": dict(spec.headers)}
    if proxy.scheme == "http":
        host = f"[{proxy.host}]" if ":" in proxy.host else proxy.host
        kwargs["proxy"] = f"http://{host}:{proxy.port}"
        if proxy.username is not None:
            # Plain HTTP goes to the gateway in absolute-URI form. For
            # HTTPS the credentials belong on CONNECT only, never TLS traffic.
            header_key = "proxy_headers" if spec.url.startswith("https:") else "headers"
            auth_header = aiohttp.encode_basic_auth(proxy.username, proxy.password)
            kwargs.setdefault(header_key, {})["Proxy-Authorization"] = auth_header
    return kwargs


def _assess(
    target: Target,
    spec: RequestSpec,
    status: int,
    raw: bytes,
) -> tuple[str | None, str | None, str]:
    """(error, exit IP, verdict) for a received response body."""
    if len(raw) > spec.max_body_bytes:
        # Too large to assess, but a challenge page announces
        # itself in its first few hundred bytes.
        sniffed = sniff_body(raw) if status == 200 else None
        return (
            BODY_CODES[sniffed] if sniffed else "body_too_large",
            None,
            sniffed or failed_response(status, raw),
        )
    assessment = target.assess(status, raw)
    verdict = assessment.verdict
    if verdict is None:
        verdict = Verdict.OK if assessment.error is None else failed_response(status, raw)
    return assessment.error, assessment.ip, verdict


def _login_refused(target: Target, spec: RequestSpec, proxy: ProxyConfig, status: int) -> bool:
    """Whether a received 401 or 402 is the HTTP gateway refusing our login or our account's
    payment (PROXY-AUTH-PAUSE-2, PAUSE-402-1): the plain-HTTP request went to the gateway itself,
    in absolute-URI form, and an echo-IP target never asks for a login or a payment. A 401 or 402
    inside an HTTPS tunnel or from a site target is the target's."""
    return (
        status in (401, 402)
        and proxy.scheme == "http"
        and spec.url.startswith("http:")
        and isinstance(target, EchoIpTarget)
    )


def _classify(exc: Exception) -> tuple[str, str, int | None] | None:
    """(error, verdict, gateway status) for a request failure; None re-raises it."""
    if isinstance(exc, (TimeoutError, ProxyTimeoutError)):
        return "timeout", Verdict.TIMEOUT, None
    if isinstance(exc, aiohttp.ClientHttpProxyError):
        # How a CONNECT-tunnelled request surfaces a gateway status.
        error = "proxy_auth" if exc.status in LOGIN_STATUSES else "proxy_connect"
        return error, Verdict.PROXY_ERROR, exc.status
    if isinstance(
        exc, (aiohttp.ClientConnectorCertificateError, aiohttp.ClientSSLError, ssl.SSLError)
    ):
        return "tls", Verdict.ERROR, None
    if isinstance(exc, aiohttp.ClientConnectorDNSError):
        # The gateway's name did not resolve: the proxy side failed.
        return "dns", Verdict.PROXY_ERROR, None
    if isinstance(exc, (aiohttp.ClientProxyConnectionError, ProxyConnectionError)):
        return "proxy_connect", Verdict.PROXY_ERROR, None
    if isinstance(exc, ProxyError):
        error = "proxy_auth" if "authentication" in str(exc).lower() else "proxy_connect"
        return error, Verdict.PROXY_ERROR, None
    if isinstance(exc, aiohttp.ClientPayloadError):
        return "protocol", Verdict.ERROR, None
    if isinstance(exc, (aiohttp.ClientConnectionError, OSError)):
        # aiohttp wraps raw SOCKS TLS failures in ClientOSError. Classify
        # by the exception chain, without retaining/publishing its text.
        # A reset or dropped connection to the gateway is a proxy error.
        cause: BaseException | None = exc
        while cause is not None:
            if isinstance(cause, ssl.SSLError):
                return "tls", Verdict.ERROR, None
            cause = cause.__cause__
        return "connection", Verdict.PROXY_ERROR, None
    if isinstance(exc, aiohttp.ClientError):
        return "protocol", Verdict.ERROR, None
    return None


def _https_upgrade(url: str, status: int | None, location: str | None) -> str | None:
    """The HTTPS URL to follow when a gateway redirects a plain-HTTP request to the same
    host over HTTPS; None for any other response (which stays the request's outcome)."""
    if status not in REDIRECTS or not location or not url.startswith("http:"):
        return None
    try:
        source, destination = urlsplit(url), urlsplit(location)
        if (
            destination.scheme.lower() != "https"
            or destination.hostname is None
            or destination.hostname != source.hostname
            or destination.username is not None
            or destination.password is not None
        ):
            return None
        return destination._replace(fragment="").geturl()
    except ValueError:
        return None


def _estimate(
    spec: RequestSpec,
    response: aiohttp.ClientResponse,
    proxy: ProxyConfig,
    body: int,
    tls: bool,
) -> ByteCount:
    """Wire-size estimate from what was actually sent and received."""
    info = response.request_info
    url = info.url
    # A plaintext request through an HTTP gateway carries the absolute URI;
    # a tunnelled or SOCKS request carries only the path.
    absolute = proxy.scheme == "http" and not tls
    target = str(url) if absolute else (url.raw_path_qs or "/")
    request_line = len(info.method) + 1 + len(target) + len(" HTTP/1.1\r\n")
    version = response.version
    status_line = len(
        f"HTTP/{version.major}.{version.minor} {response.status} {response.reason or ''}\r\n"
        if version is not None
        else f"HTTP/1.1 {response.status} {response.reason or ''}\r\n"
    )
    extra_up = extra_down = 0
    if proxy.scheme == "socks5":
        extra_up, extra_down = bytes_io.socks5_handshake(
            username=proxy.username,
            password=proxy.password,
            host=url.host or "",
        )
    elif tls and proxy.username is not None:
        # The credential rides on the CONNECT, outside the request headers.
        auth = aiohttp.encode_basic_auth(proxy.username, proxy.password)
        extra_up = len("Proxy-Authorization: ") + len(auth) + 2
    return bytes_io.estimate(
        Exchange(
            request_line=request_line,
            request_headers=bytes_io.header_bytes(info.headers),
            request_body=len(spec.body or b""),
            response_headers=status_line + bytes_io.header_bytes(response.raw_headers),
            response_body=body,
            tls=tls,
            connect=tls and proxy.scheme == "http",
            extra_up=extra_up,
            extra_down=extra_down,
        )
    )
