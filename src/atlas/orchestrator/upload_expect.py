"""UPLOAD-PEAK-3: an upload's body only after 100 Continue (Expect: 100-continue).

A node asks before it sends a run's upload. aiohttp runs a route's Expect handler before the
middlewares, so the node and its network are not known there: /v1/results' handler (defer) sends
nothing, takes no thread and no database session, and api._results answers 100 Continue
(send_continue) only once the upload holds its network's slot, or refuses it before any body
byte. Such an answer closes the connection (unsent): the body the node never sent is not waited
for.
"""

from __future__ import annotations

from aiohttp import HttpVersion11, hdrs, web

# Set once this request was answered 100 Continue (its body may come).
CONTINUED_KEY: web.RequestKey[bool] = web.RequestKey("continued", bool)


def expects(request: web.Request) -> bool:
    """Whether the sender waits for 100 Continue before its body."""
    expect = request.headers.get(hdrs.EXPECT, "")
    return request.version == HttpVersion11 and expect.lower() == "100-continue"


async def defer(request: web.Request) -> None:
    """/v1/results' Expect handler: nothing sent yet (send_continue does it); an Expect other
    than 100-continue is 417, as in aiohttp's own handler."""
    expect = request.headers.get(hdrs.EXPECT, "")
    if request.version == HttpVersion11 and not expects(request):
        raise web.HTTPExpectationFailed(text=f"Unknown Expect: {expect}")


async def send_continue(request: web.Request) -> None:
    """100 Continue to a sender that waits for it: its body may come now."""
    if expects(request) and not request.get(CONTINUED_KEY):
        await request.writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        request.writer.output_size = 0  # the response proper has not started
        request[CONTINUED_KEY] = True


def unsent(request: web.Request, response: web.StreamResponse) -> bool:
    """True for an answer to an upload that waits for 100 Continue and never got it: its body
    was never sent, so the connection closes after the answer instead of waiting for one."""
    if not expects(request) or request.get(CONTINUED_KEY):
        return False
    response.force_close()
    return True
