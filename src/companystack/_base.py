"""Runtime for the generated client: httpx transport, retries, errors and pagination.

Hand-written; ``_generated.py`` builds the typed methods on top of it.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, List, Mapping, Optional, TypeVar
from urllib.parse import quote

import httpx

from ._version import __version__

DEFAULT_BASE_URL = "https://api.companystack.co.uk"
T = TypeVar("T")


class CompanyStackError(Exception):
    """Any non-2xx response, or a request that never got one (``status == 0``)."""

    def __init__(self, message: str, *, status: int, body: Any = None, headers: Optional[httpx.Headers] = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        self.headers = headers
        b = body if isinstance(body, dict) else {}
        #: Stable machine-readable code, e.g. ``plan_upgrade_required`` or ``rate_limited``
        self.code: Optional[str] = b.get("code") if isinstance(b.get("code"), str) else None
        #: The plans page, on plan and quota errors (see ``upgrade`` for the one plan that covers the request)
        self.upgrade_url: Optional[str] = b.get("upgrade_url") if isinstance(b.get("upgrade_url"), str) else None
        upgrade = b.get("upgrade")
        #: The smallest plan that covers what was tried, as the API sent it: ``recommendation`` (``plan``, ``contact``
        #: or ``current_plan``), ``minimum_plan`` (name, limits, price, ``checkout_url``), ``contact_url``,
        #: ``free_alternative`` (when the limit resets) and ``message``. ``None`` when the refusal has none.
        self.upgrade: Optional[Dict[str, Any]] = upgrade if isinstance(upgrade, dict) and isinstance(upgrade.get("recommendation"), str) else None
        retry = headers.get("retry-after") if headers is not None else None
        if retry is None:
            retry = b.get("retry_after_seconds")
        try:
            #: Seconds to wait, on a 429
            self.retry_after: Optional[float] = float(retry) if retry is not None else None
        except (TypeError, ValueError):
            self.retry_after = None
        #: The Idempotency-Key a write was sent with: send the same request with it to get its result without acting twice
        self.idempotency_key: Optional[str] = None
        #: CompanyStack kept the write during an outage (X-Request-Journaled: true) and will carry it out
        self.journaled: bool = headers is not None and headers.get("x-request-journaled") == "true"


class ValidationError(CompanyStackError):
    """400 / 422: the request was invalid."""


class AuthenticationError(CompanyStackError):
    """401: missing, malformed or revoked API key."""


class PermissionDeniedError(CompanyStackError):
    """403: the plan does not include this endpoint (see ``upgrade`` for the lowest plan that does), or the key may not call it."""


class NotFoundError(CompanyStackError):
    """404."""


class ConflictError(CompanyStackError):
    """409."""


class RateLimitError(CompanyStackError):
    """429: rate limit reached after the retries (see ``retry_after``, and ``upgrade`` for the smallest plan that covers what was sent)."""


class ServerError(CompanyStackError):
    """5xx."""


class APIConnectionError(CompanyStackError):
    """The request did not get a response (network error or timeout)."""


def _error_for(status: int, body: Any, headers: httpx.Headers) -> CompanyStackError:
    detail = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else (str(body)[:200] if body else "request failed")
    message = f"{status} {detail}"
    cls: type[CompanyStackError] = CompanyStackError
    if status in (400, 422):
        cls = ValidationError
    elif status == 401:
        cls = AuthenticationError
    elif status == 403:
        cls = PermissionDeniedError
    elif status == 404:
        cls = NotFoundError
    elif status == 409:
        cls = ConflictError
    elif status == 429:
        cls = RateLimitError
    elif status >= 500:
        cls = ServerError
    return cls(message, status=status, body=body, headers=headers)


def _seg(value: Any) -> str:
    """Encode one path segment."""
    return quote(str(value), safe="")


def _query(query: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, value in (query or {}).items():
        if value is None or value == "":
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            out[key] = ",".join(str(v) for v in value)
        else:
            out[key] = str(value)
    return out


class _Base:
    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        max_retry_delay: float = 60.0,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        #: Your API key (starts with ``cs_``). Defaults to the ``COMPANYSTACK_API_KEY`` environment variable.
        self.api_key = api_key if api_key is not None else os.environ.get("COMPANYSTACK_API_KEY")
        self.base_url = (base_url or os.environ.get("COMPANYSTACK_API_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout
        #: Retries after a 429 (any method) or a 5xx / network error (GET only)
        self.max_retries = max_retries
        self.max_retry_delay = max_retry_delay
        self._extra_headers = dict(headers or {})
        #: Rate-limit headers from the most recent response
        self.last_rate_limit: Dict[str, int] = {}

    def _headers(self, response: str, has_body: bool, auth: bool) -> Dict[str, str]:
        h = {
            "Accept": "application/json" if response == "json" else "*/*",
            "User-Agent": f"companystack-python/{__version__}",
            **self._extra_headers,
        }
        if auth and self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        if has_body:
            h["Content-Type"] = "application/json"
        return h

    def _delay(self, attempt: int, retry_after: Optional[str]) -> float:
        """Retry-After when given, else exponential backoff with jitter; capped at max_retry_delay."""
        if retry_after is not None:
            try:
                return min(max(float(retry_after), 0.0), self.max_retry_delay)
            except ValueError:
                pass
        return float(min(min(8.0, 0.5 * 2**attempt) * (0.75 + random.random() * 0.5), self.max_retry_delay))

    def _record(self, headers: httpx.Headers) -> None:
        if "x-ratelimit-limit" not in headers:
            return
        names = {
            "limit": "x-ratelimit-limit", "remaining": "x-ratelimit-remaining", "reset": "x-ratelimit-reset",
            "daily_limit": "x-ratelimit-daily-limit", "daily_remaining": "x-ratelimit-daily-remaining",
        }
        self.last_rate_limit = {k: int(headers[v]) for k, v in names.items() if v in headers and headers[v].lstrip("-").isdigit()}

    @staticmethod
    def _write_key(method: str, headers: Dict[str, str]) -> Optional[str]:
        """Every write carries an Idempotency-Key: the caller's (in ``headers``), or a new UUID kept for its retries.

        A write CompanyStack lists as keyed is then carried out once however often it is sent, and is kept through an
        outage (503 with ``X-Request-Journaled: true``); sending it again with the same key returns its result.
        """
        if method == "GET":
            return None
        for name, value in headers.items():
            if name.lower() == "idempotency-key":
                return value
        key = str(uuid.uuid4())
        headers["Idempotency-Key"] = key
        return key

    @staticmethod
    def _kept(key: Optional[str], res: httpx.Response) -> bool:
        """A write CompanyStack kept during an outage: asked for again with the same key."""
        return key is not None and res.headers.get("x-request-journaled") == "true"

    @staticmethod
    def _raise_with_key(res: httpx.Response, key: Optional[str]) -> None:
        try:
            _Base._raise(res)
        except CompanyStackError as err:
            err.idempotency_key = key
            raise

    @staticmethod
    def _retryable(method: str, status: int) -> bool:
        # A 429 is refused before the request is processed, so any method can be retried
        return status == 429 or (method == "GET" and status >= 500 and status != 501)

    @staticmethod
    def _decode(res: httpx.Response, response: str) -> Any:
        if response == "none":
            return None
        if response == "text":
            return res.text
        if response == "bytes":
            return res.content
        return res.json() if res.content else None

    @staticmethod
    def _raise(res: httpx.Response) -> None:
        try:
            body: Any = res.json()
        except (json.JSONDecodeError, ValueError):
            body = res.text
        raise _error_for(res.status_code, body, res.headers)


class SyncTransport(_Base):
    def __init__(self, api_key: Optional[str] = None, *, http_client: Optional[httpx.Client] = None, **kwargs: Any) -> None:
        super().__init__(api_key, **kwargs)
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=self.timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self: T) -> T:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None, body: Any = None,
                 response: str = "json", auth: bool = True) -> Any:
        url = self.base_url + path
        headers = self._headers(response, body is not None, auth)
        key = self._write_key(method, headers)
        content = json.dumps(body) if body is not None else None
        for attempt in range(self.max_retries + 1):
            try:
                res = self._client.request(method, url, params=_query(query), headers=headers, content=content, timeout=self.timeout)
            except httpx.HTTPError as err:
                if method == "GET" and attempt < self.max_retries:
                    time.sleep(self._delay(attempt, None))
                    continue
                failure = APIConnectionError(f"Could not reach {self.base_url}: {err}", status=0)
                failure.idempotency_key = key
                raise failure from err
            self._record(res.headers)
            if (self._retryable(method, res.status_code) or self._kept(key, res)) and attempt < self.max_retries:
                time.sleep(self._delay(attempt, res.headers.get("retry-after")))
                continue
            if res.status_code >= 400:
                self._raise_with_key(res, key)
            return self._decode(res, response)
        raise AssertionError("unreachable")

    def _paginate_offset(self, fetch: Callable[[int], Any], offset: int, items_key: str, total_key: Optional[str],
                         limit: Optional[int], max_items: Optional[int]) -> Iterator[Any]:
        yielded = 0
        while True:
            page = fetch(offset)
            items = page.get(items_key) or []
            if page.get("offset", offset) != offset:
                return  # the server did not honour offset (Free plan): do not repeat the first page
            for item in items:
                if max_items is not None and yielded >= max_items:
                    return
                yield item
                yielded += 1
            if _offset_done(page, offset, items, total_key, limit):
                return
            offset += len(items)

    def _paginate_cursor(self, fetch: Callable[[Optional[str]], Any], cursor: Optional[str], items_key: str,
                         max_items: Optional[int]) -> Iterator[Any]:
        yielded = 0
        while True:
            page = fetch(cursor)
            for item in page.get(items_key) or []:
                if max_items is not None and yielded >= max_items:
                    return
                yield item
                yielded += 1
            nxt = page.get("next_cursor")
            if not page.get("has_more") or not nxt or nxt == cursor:
                return
            cursor = nxt


class AsyncTransport(_Base):
    def __init__(self, api_key: Optional[str] = None, *, http_client: Optional[httpx.AsyncClient] = None, **kwargs: Any) -> None:
        super().__init__(api_key, **kwargs)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self.timeout)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self: T) -> T:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def _request(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None, body: Any = None,
                       response: str = "json", auth: bool = True) -> Any:
        url = self.base_url + path
        headers = self._headers(response, body is not None, auth)
        key = self._write_key(method, headers)
        content = json.dumps(body) if body is not None else None
        for attempt in range(self.max_retries + 1):
            try:
                res = await self._client.request(method, url, params=_query(query), headers=headers, content=content, timeout=self.timeout)
            except httpx.HTTPError as err:
                if method == "GET" and attempt < self.max_retries:
                    await asyncio.sleep(self._delay(attempt, None))
                    continue
                failure = APIConnectionError(f"Could not reach {self.base_url}: {err}", status=0)
                failure.idempotency_key = key
                raise failure from err
            self._record(res.headers)
            if (self._retryable(method, res.status_code) or self._kept(key, res)) and attempt < self.max_retries:
                await asyncio.sleep(self._delay(attempt, res.headers.get("retry-after")))
                continue
            if res.status_code >= 400:
                self._raise_with_key(res, key)
            return self._decode(res, response)
        raise AssertionError("unreachable")

    async def _paginate_offset(self, fetch: Callable[[int], Awaitable[Any]], offset: int, items_key: str,
                               total_key: Optional[str], limit: Optional[int], max_items: Optional[int]) -> AsyncIterator[Any]:
        yielded = 0
        while True:
            page = await fetch(offset)
            items = page.get(items_key) or []
            if page.get("offset", offset) != offset:
                return  # the server did not honour offset (Free plan): do not repeat the first page
            for item in items:
                if max_items is not None and yielded >= max_items:
                    return
                yield item
                yielded += 1
            if _offset_done(page, offset, items, total_key, limit):
                return
            offset += len(items)

    async def _paginate_cursor(self, fetch: Callable[[Optional[str]], Awaitable[Any]], cursor: Optional[str],
                               items_key: str, max_items: Optional[int]) -> AsyncIterator[Any]:
        yielded = 0
        while True:
            page = await fetch(cursor)
            for item in page.get(items_key) or []:
                if max_items is not None and yielded >= max_items:
                    return
                yield item
                yielded += 1
            nxt = page.get("next_cursor")
            if not page.get("has_more") or not nxt or nxt == cursor:
                return
            cursor = nxt


def _offset_done(page: Dict[str, Any], offset: int, items: List[Any], total_key: Optional[str], limit: Optional[int]) -> bool:
    """Last page: empty, short, or the total is reached."""
    if not items:
        return True
    page_limit = page.get("limit", limit)
    if page_limit is not None and len(items) < int(page_limit):
        return True
    total = page.get(total_key) if total_key else None
    return isinstance(total, int) and offset + len(items) >= total
