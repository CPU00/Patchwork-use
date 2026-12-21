"""Read-only loopback HTTP/JSON StateSource contract with ETag caching and tick monotonicity.

Inspired by ``dcc-cua``'s ``StateSource`` / ``StateWatcher`` contract:
- Loopback-only host validation (``127.0.0.1``, ``localhost``, literal ``::1``), HTTP-only,
  no embedded userinfo, no fragments, and redirects strictly disabled (SSRF defense).
- Read-only ``GET`` polling with ``If-None-Match`` ETag caching (``304 Not Modified``).
- Monotonic unsigned-integer ``tick_pointer`` verification (RFC 6901 JSON Pointer).
- Streaming ``max_response_bytes`` cap enforced on both ``Content-Length`` and body bytes.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlsplit

LOOPBACK_STATE_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_MAX_RESPONSE_BYTES: int = 1_048_576
DEFAULT_STATE_TIMEOUT_S: float = 2.0


class StateSourceError(RuntimeError):
    """Base error raised by :class:`LoopbackStateSource` contract validation."""


class InvalidStateSourceUrlError(StateSourceError, ValueError):
    """Raised when a StateSource URL violates loopback-only or HTTP constraints."""


class StateHttpStatusError(StateSourceError):
    """Raised when a StateSource endpoint returns an unexpected HTTP status or redirect."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code: int = int(status_code)
        super().__init__(message or f"StateSource returned HTTP {self.status_code}")


class StateInvalidContentTypeError(StateSourceError):
    """Raised when a StateSource endpoint does not return ``application/json``."""

    def __init__(self, content_type: str) -> None:
        self.content_type: str = content_type
        super().__init__(f"StateSource did not return application/json (got {content_type!r})")


class StateResponseTooLargeError(StateSourceError):
    """Raised when a StateSource payload exceeds ``max_response_bytes``."""

    def __init__(self, max_bytes: int, observed_bytes: int | None = None) -> None:
        self.max_bytes: int = int(max_bytes)
        self.observed_bytes: int | None = observed_bytes
        detail = f" ({observed_bytes} bytes)" if observed_bytes is not None else ""
        super().__init__(f"StateSource response exceeds max_response_bytes={self.max_bytes}{detail}")


class StateContractError(StateSourceError):
    """Raised when a StateSource payload fails JSON parsing or JSON Pointer lookup."""


class StateSchemaMismatchError(StateContractError):
    """Raised when ``schema_version_pointer`` does not match ``expected_schema_version``."""

    def __init__(self, expected: str, actual: Any) -> None:
        self.expected: str = expected
        self.actual: Any = actual
        super().__init__(f"StateSource schema version {actual!r} does not match expected {expected!r}")


class StateInvalidTickError(StateContractError):
    """Raised when the value at ``tick_pointer`` is not a non-negative integer."""

    def __init__(self, tick_value: Any) -> None:
        self.tick_value: Any = tick_value
        super().__init__(f"StateSource tick must be an unsigned integer, got {tick_value!r}")


class StateNonMonotonicTickError(StateContractError):
    """Raised when a changed StateSource payload has a non-advancing tick."""

    def __init__(self, previous_tick: int, actual_tick: int) -> None:
        self.previous_tick: int = int(previous_tick)
        self.actual_tick: int = int(actual_tick)
        super().__init__(
            f"StateSource tick did not advance: previous={self.previous_tick}, actual={self.actual_tick}"
        )


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def validate_json_pointer(pointer: str) -> str:
    """Validate an RFC 6901 JSON Pointer string (non-empty, starts with ``'/'``)."""
    if (
        not isinstance(pointer, str)
        or not pointer
        or len(pointer) > 256
        or not pointer.startswith("/")
        or _has_control_chars(pointer)
    ):
        raise StateContractError(f"Invalid JSON Pointer: {pointer!r}")
    return pointer


def extract_json_pointer(document: Any, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON Pointer against a decoded JSON ``document``."""
    ptr = validate_json_pointer(pointer)
    cur = document
    for raw_seg in ptr[1:].split("/"):
        seg = raw_seg.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, Mapping):
            if seg not in cur:
                raise StateContractError(f"Missing JSON Pointer segment {seg!r} in {ptr!r}")
            cur = cur[seg]
        elif isinstance(cur, list):
            if not seg.isdigit():
                raise StateContractError(f"Non-numeric list index {seg!r} in {ptr!r}")
            idx = int(seg)
            if idx < 0 or idx >= len(cur):
                raise StateContractError(f"List index {idx} out of range in {ptr!r}")
            cur = cur[idx]
        else:
            raise StateContractError(f"Cannot traverse into scalar at segment {seg!r} in {ptr!r}")
    return cur


def validate_loopback_state_url(url: str) -> str:
    """Validate that ``url`` is an ``http://`` loopback URL with no credentials or fragment."""
    raw = str(url or "").strip()
    if not raw or _has_control_chars(raw):
        raise InvalidStateSourceUrlError(f"Refusing invalid loopback StateSource URL: {url!r}")
    parts = urlsplit(raw)
    if parts.scheme.lower() != "http":
        raise InvalidStateSourceUrlError(
            f"Refusing non-HTTP StateSource URL (scheme={parts.scheme!r}): {url!r}"
        )
    host = (parts.hostname or "").lower()
    if host not in LOOPBACK_STATE_HOSTS:
        raise InvalidStateSourceUrlError(
            f"Refusing non-loopback StateSource host {parts.hostname!r}: {url!r}"
        )
    if parts.username or parts.password is not None:
        raise InvalidStateSourceUrlError(f"Refusing StateSource URL with embedded credentials: {url!r}")
    if parts.fragment:
        raise InvalidStateSourceUrlError(f"Refusing StateSource URL with fragment: {url!r}")
    try:
        _ = parts.port
    except ValueError as exc:
        raise InvalidStateSourceUrlError(f"Invalid port in StateSource URL: {url!r}") from exc
    return raw


class _NoRedirectHandler(url_request.HTTPRedirectHandler):
    def redirect_request(  # type: ignore[override]
        self,
        req: url_request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> url_request.Request | None:
        _ = (req, fp, headers, newurl)
        raise StateHttpStatusError(code, f"Redirects are forbidden for loopback StateSource ({code} {msg})")


@dataclass(frozen=True, slots=True)
class StateObservation:
    """Validated JSON state snapshot captured from a loopback StateSource."""

    source_id: str
    tick: int
    schema_version: str
    etag: str | None
    state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "tick": self.tick,
            "schema_version": self.schema_version,
            "etag": self.etag,
            "state": dict(self.state),
        }


@dataclass(frozen=True, slots=True)
class StateReadResult:
    """Result returned by :meth:`LoopbackStateSource.poll`."""

    status: Literal["changed", "not_modified"]
    modified: bool
    source_id: str
    etag: str | None = None
    observation: StateObservation | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "modified": self.modified,
            "source_id": self.source_id,
            "etag": self.etag,
            "observation": self.observation.to_dict() if self.observation is not None else None,
        }


@dataclass(frozen=True, slots=True)
class StateSourceConfig:
    """Immutable configuration for :class:`LoopbackStateSource`."""

    url: str
    source_id: str = "default"
    tick_pointer: str = "/tickId"
    schema_version_pointer: str = "/schemaVersion"
    expected_schema_version: str = ""
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    timeout_s: float = DEFAULT_STATE_TIMEOUT_S
    use_etag: bool = True
    allow_equal_tick: bool = False
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_loopback_state_url(self.url)
        validate_json_pointer(self.tick_pointer)
        if self.expected_schema_version:
            validate_json_pointer(self.schema_version_pointer)
        if (
            isinstance(self.max_response_bytes, bool)
            or not isinstance(self.max_response_bytes, int)
            or self.max_response_bytes < 1
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        if self.timeout_s <= 0.0:
            raise ValueError("timeout_s must be positive")


@dataclass(frozen=True, slots=True)
class HttpRawResponse:
    """Minimal HTTP response envelope returned by custom StateSource transports."""

    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


StateTransportFn = Callable[[str, Mapping[str, str], float], HttpRawResponse]


def _header_lookup(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return None


def _validate_etag_header(etag: str) -> str:
    if _has_control_chars(etag):
        raise StateContractError(f"Invalid ETag header value: {etag!r}")
    return etag


class LoopbackStateSource:
    """Read-only loopback HTTP/JSON state observer with ETag caching and tick monotonicity."""

    def __init__(
        self,
        url: str,
        *,
        source_id: str = "default",
        tick_pointer: str = "/tickId",
        schema_version_pointer: str = "/schemaVersion",
        expected_schema_version: str = "",
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        timeout_s: float = DEFAULT_STATE_TIMEOUT_S,
        use_etag: bool = True,
        allow_equal_tick: bool = False,
        headers: Mapping[str, str] | None = None,
        transport: StateTransportFn | None = None,
    ) -> None:
        self.config: StateSourceConfig = StateSourceConfig(
            url=url,
            source_id=source_id.strip() or "default",
            tick_pointer=tick_pointer,
            schema_version_pointer=schema_version_pointer,
            expected_schema_version=expected_schema_version.strip(),
            max_response_bytes=max_response_bytes,
            timeout_s=float(timeout_s),
            use_etag=bool(use_etag),
            allow_equal_tick=bool(allow_equal_tick),
            headers={str(k): str(v) for k, v in (headers or {}).items()},
        )
        self._transport: StateTransportFn | None = transport
        self._opener = url_request.build_opener(_NoRedirectHandler())
        self._lock = threading.RLock()
        self._etag: str | None = None
        self._last_tick: int | None = None
        self._last_observation: StateObservation | None = None

    @classmethod
    def from_config(
        cls,
        config: StateSourceConfig,
        *,
        transport: StateTransportFn | None = None,
    ) -> LoopbackStateSource:
        return cls(
            config.url,
            source_id=config.source_id,
            tick_pointer=config.tick_pointer,
            schema_version_pointer=config.schema_version_pointer,
            expected_schema_version=config.expected_schema_version,
            max_response_bytes=config.max_response_bytes,
            timeout_s=config.timeout_s,
            use_etag=config.use_etag,
            allow_equal_tick=config.allow_equal_tick,
            headers=config.headers,
            transport=transport,
        )

    @property
    def url(self) -> str:
        return self.config.url

    @property
    def etag(self) -> str | None:
        with self._lock:
            return self._etag

    @property
    def last_tick(self) -> int | None:
        with self._lock:
            return self._last_tick

    @property
    def last_observation(self) -> StateObservation | None:
        with self._lock:
            return self._last_observation

    def reset(self) -> None:
        """Clear cached ETag, last tick, and cached observation."""
        with self._lock:
            self._etag = None
            self._last_tick = None
            self._last_observation = None

    def _default_http_get(self, url: str, req_headers: Mapping[str, str], timeout_s: float) -> HttpRawResponse:
        req = url_request.Request(url, headers=dict(req_headers), method="GET")
        try:
            with self._opener.open(req, timeout=timeout_s) as resp:
                status_code = int(getattr(resp, "status", 200))
                resp_headers = {k: v for k, v in resp.headers.items()}
                cl_raw = _header_lookup(resp_headers, "Content-Length")
                if cl_raw is not None:
                    try:
                        cl_val = int(cl_raw.strip())
                    except ValueError:
                        cl_val = -1
                    if cl_val > self.config.max_response_bytes:
                        raise StateResponseTooLargeError(self.config.max_response_bytes, cl_val)
                body = resp.read(self.config.max_response_bytes + 1)
                if len(body) > self.config.max_response_bytes:
                    raise StateResponseTooLargeError(self.config.max_response_bytes, len(body))
                return HttpRawResponse(status_code=status_code, headers=resp_headers, body=body)
        except url_error.HTTPError as exc:
            resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}
            if exc.code == 304:
                return HttpRawResponse(status_code=304, headers=resp_headers, body=b"")
            raise StateHttpStatusError(exc.code, f"StateSource HTTP {exc.code}: {exc.reason}") from exc
        except url_error.URLError as exc:
            raise StateSourceError(f"StateSource request failed: {exc.reason}") from exc

    def _parse_and_validate_body(self, raw_bytes: bytes, resp_headers: Mapping[str, str]) -> tuple[int, str, dict[str, Any]]:
        ctype_raw = _header_lookup(resp_headers, "Content-Type") or ""
        ctype_media = ctype_raw.split(";", 1)[0].strip().lower()
        if ctype_media != "application/json":
            raise StateInvalidContentTypeError(ctype_raw)

        if len(raw_bytes) > self.config.max_response_bytes:
            raise StateResponseTooLargeError(self.config.max_response_bytes, len(raw_bytes))

        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateContractError(f"StateSource returned invalid JSON: {exc}") from exc

        if not isinstance(decoded, dict):
            raise StateContractError("StateSource JSON root must be an object")

        schema_version = ""
        if self.config.expected_schema_version:
            schema_val = extract_json_pointer(decoded, self.config.schema_version_pointer)
            if not isinstance(schema_val, str) or schema_val != self.config.expected_schema_version:
                raise StateSchemaMismatchError(self.config.expected_schema_version, schema_val)
            schema_version = schema_val
        elif self.config.schema_version_pointer:
            try:
                maybe_sv = extract_json_pointer(decoded, self.config.schema_version_pointer)
                if isinstance(maybe_sv, str):
                    schema_version = maybe_sv
            except StateContractError:
                schema_version = ""

        tick_val = extract_json_pointer(decoded, self.config.tick_pointer)
        if isinstance(tick_val, bool) or not isinstance(tick_val, int) or tick_val < 0:
            raise StateInvalidTickError(tick_val)

        return tick_val, schema_version, decoded

    def poll(self) -> StateReadResult:
        """Issue one read-only GET poll with ``If-None-Match`` caching and monotonicity verification."""
        url = validate_loopback_state_url(self.config.url)
        with self._lock:
            prev_etag = self._etag
            prev_tick = self._last_tick
            cached_obs = self._last_observation

        req_headers: dict[str, str] = {
            **self.config.headers,
            "Accept": "application/json",
        }
        if self.config.use_etag and prev_etag is not None:
            req_headers["If-None-Match"] = _validate_etag_header(prev_etag)

        fetcher = self._transport if self._transport is not None else self._default_http_get
        resp = fetcher(url, req_headers, self.config.timeout_s)
        resp_etag = _header_lookup(resp.headers, "ETag")

        if resp.status_code == 304:
            effective_etag = resp_etag if resp_etag is not None else prev_etag
            with self._lock:
                if effective_etag is not None:
                    self._etag = effective_etag
            return StateReadResult(
                status="not_modified",
                modified=False,
                source_id=self.config.source_id,
                etag=effective_etag,
                observation=cached_obs,
            )

        if resp.status_code != 200:
            raise StateHttpStatusError(resp.status_code)

        cl_raw = _header_lookup(resp.headers, "Content-Length")
        if cl_raw is not None:
            try:
                cl_val = int(cl_raw.strip())
            except ValueError:
                cl_val = -1
            if cl_val > self.config.max_response_bytes:
                raise StateResponseTooLargeError(self.config.max_response_bytes, cl_val)

        actual_tick, schema_version, state_dict = self._parse_and_validate_body(resp.body, resp.headers)

        with self._lock:
            # Re-read latest tick under lock to keep concurrent polls serialized safely.
            latest_tick = self._last_tick if self._last_tick is not None else prev_tick
            if latest_tick is not None:
                if self.config.allow_equal_tick:
                    if actual_tick < latest_tick:
                        raise StateNonMonotonicTickError(latest_tick, actual_tick)
                elif actual_tick <= latest_tick:
                    raise StateNonMonotonicTickError(latest_tick, actual_tick)

            obs = StateObservation(
                source_id=self.config.source_id,
                tick=actual_tick,
                schema_version=schema_version,
                etag=resp_etag,
                state=state_dict,
            )
            self._last_tick = actual_tick
            self._last_observation = obs
            if resp_etag is not None:
                self._etag = resp_etag

        return StateReadResult(
            status="changed",
            modified=True,
            source_id=self.config.source_id,
            etag=resp_etag,
            observation=obs,
        )


__all__ = [
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_STATE_TIMEOUT_S",
    "LOOPBACK_STATE_HOSTS",
    "HttpRawResponse",
    "InvalidStateSourceUrlError",
    "LoopbackStateSource",
    "StateContractError",
    "StateHttpStatusError",
    "StateInvalidContentTypeError",
    "StateInvalidTickError",
    "StateNonMonotonicTickError",
    "StateObservation",
    "StateReadResult",
    "StateResponseTooLargeError",
    "StateSchemaMismatchError",
    "StateSourceConfig",
    "StateSourceError",
    "StateTransportFn",
    "extract_json_pointer",
    "validate_json_pointer",
    "validate_loopback_state_url",
]
