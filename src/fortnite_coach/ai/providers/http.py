"""Minimal HTTPS client (standard library only) with a swappable transport for tests."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field


@dataclass
class HttpResponse:
    status: int
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    lines: Iterator[bytes] | None = None   # for streaming (server-sent events)

    def json(self):
        return json.loads(self.body or b"{}")


class TransportError(Exception):
    def __init__(self, kind: str, detail: str):  # kind: "timeout" | "network"
        super().__init__(detail)
        self.kind = kind


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float,
                     stream: bool = False) -> HttpResponse:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        r = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - fixed https endpoints
    except urllib.error.HTTPError as e:
        return HttpResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")
    except (socket.timeout, TimeoutError) as e:
        raise TransportError("timeout", str(e)) from e
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)):
            raise TransportError("timeout", str(e)) from e
        raise TransportError("network", str(e)) from e
    except OSError as e:
        raise TransportError("network", str(e)) from e
    hdrs = {k.lower(): v for k, v in r.headers.items()}
    if stream:
        def lines():
            with r:
                for line in r:
                    yield line
        return HttpResponse(r.status, hdrs, b"", lines())
    with r:
        return HttpResponse(r.status, hdrs, r.read())
