"""A very small HTTP layer for the real provider adapters (package 8).

The adapters for WhatsApp, Grow, Morning and Twilio talk plain HTTPS + JSON / form data, so
they need no SDK and no extra dependency: the default transport is the standard library
(urllib). Every adapter takes an optional `transport`; the tests pass a transport that
replays recorded responses (tests/adapters/), so no test ever opens a socket.

    transport.request("POST", url, headers={...}, body=b"...", timeout=10.0) -> HttpResponse
"""
from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlencode

DEFAULT_TIMEOUT = 15.0


class ProviderError(RuntimeError):
    """A provider answered with an error, or could not be reached. `status` is the HTTP
    status (0 = no answer), `code` the provider's own error code when it gave one."""

    def __init__(self, message: str, *, status: int = 0, code: str | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body[:2000]


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self):
        try:
            return json.loads(self.body.decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderError("the provider's answer is not JSON", status=self.status,
                                body=self.body[:500].decode("utf-8", "replace")) from exc

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


class HttpTransport(Protocol):
    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
                timeout: float = DEFAULT_TIMEOUT) -> HttpResponse: ...


class UrllibTransport:
    """The production transport. HTTPS only: a provider URL is never plain http."""

    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
                timeout: float = DEFAULT_TIMEOUT) -> HttpResponse:
        if not url.lower().startswith("https://"):
            raise ProviderError(f"refusing a non-HTTPS provider URL: {url[:60]}")
        req = urllib.request.Request(url, data=body, method=method.upper(), headers=headers or {})  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https only, checked above
                return HttpResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
        except urllib.error.HTTPError as exc:          # 4xx / 5xx: still an answer; the adapter decides
            return HttpResponse(exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read())
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(f"could not reach the provider: {type(exc).__name__}: {exc}") from exc


def json_body(data: dict) -> tuple[bytes, dict[str, str]]:
    return json.dumps(data, ensure_ascii=False).encode("utf-8"), {"Content-Type": "application/json"}


def form_body(fields: dict[str, object]) -> tuple[bytes, dict[str, str]]:
    """application/x-www-form-urlencoded (Twilio)."""
    return (urlencode({k: str(v) for k, v in fields.items() if v is not None}).encode("utf-8"),
            {"Content-Type": "application/x-www-form-urlencoded"})


def multipart_body(fields: dict[str, object], files: dict[str, tuple[str, bytes, str]] | None = None
                   ) -> tuple[bytes, dict[str, str]]:
    """multipart/form-data (Grow; WhatsApp media upload). files: name -> (filename, data, content type)."""
    boundary = "----bm" + secrets.token_hex(12)
    out: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        out.append(str(value).encode("utf-8") + b"\r\n")
    for name, (filename, data, content_type) in (files or {}).items():
        safe = filename.replace('"', "").replace("\r", "").replace("\n", "")
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{safe}"\r\n'
                   f"Content-Type: {content_type}\r\n\r\n".encode())
        out.append(data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def default_transport() -> HttpTransport:
    return UrllibTransport()


def nest_form(fields: dict[str, str]) -> dict:
    """{"data[customFields][cField1]": "x", "status": "1"} -> {"data": {"customFields": {"cField1": "x"}}, "status": "1"}
    (PHP-style form names, the way Grow posts its server-to-server update)."""
    out: dict = {}
    for name, value in fields.items():
        head, _, rest = name.partition("[")
        keys = [head] + [part.rstrip("]") for part in rest.split("[")] if rest else [head]
        node = out
        for key in keys[:-1]:
            child = node.get(key)
            if not isinstance(child, dict):
                child = node[key] = {}
            node = child
        node[keys[-1]] = value
    return out
