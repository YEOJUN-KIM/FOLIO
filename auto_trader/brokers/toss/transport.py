"""Toss transport methods. The facade owns shared locks and caches."""

import json
import zlib
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from .types import TossApiError
from .request_budget import (MAX_BUDGETED_BODY_BYTES, RequestBudgetExceeded, current_budget, current_payload_tap,
                             request_wait, request_lock)


MAX_DECODED_BODY_BYTES = 16 * 1024 * 1024      # gzip output cap (the 4 MiB wire cap says nothing about the inflated size)
_INFLATE_STEP = 64 * 1024


def _gunzip_bounded(raw: bytes, limit: int = MAX_DECODED_BODY_BYTES) -> bytes:
    """Incremental gzip decode that never holds more than `limit` bytes (+ one step): each decompress call is capped by
    max_length, so a decompression bomb is refused BEFORE it is allocated. Concatenated members are accepted like
    gzip.decompress does. Corrupt, truncated or over-limit input raises TossApiError (fail closed)."""
    out, pos, size = bytearray(), 0, len(raw)
    view = memoryview(raw)             # members are walked by offset: no per-member copy of the remaining input
    try:
        while pos < size:
            inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
            while not inflater.eof:
                data = inflater.unconsumed_tail
                if not data:
                    data = bytes(view[pos:pos + _INFLATE_STEP])
                    pos += len(data)
                chunk = inflater.decompress(data, min(_INFLATE_STEP, limit - len(out) + 1))
                out += chunk
                if len(out) > limit:
                    raise TossApiError("토스 API 응답의 압축 해제 크기가 허용 한도를 넘습니다.", error_code="invalid-response")
                if not inflater.eof and not data and not chunk:
                    raise TossApiError("토스 API 압축 응답이 중간에 끊겼습니다.", error_code="invalid-response")
            pos -= len(inflater.unused_data)       # at most one step was over-fed
            if pos < size and view[pos] == 0 and not bytes(view[pos:]).strip(b"\0"):
                break                              # trailing NUL padding is tolerated, as gzip.decompress does
    except zlib.error as exc:
        raise TossApiError("토스 API 압축 응답이 손상됐습니다.", error_code="invalid-response") from exc
    return bytes(out)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None            # a redirect becomes an HTTPError: it would otherwise be an uncounted extra request


_no_redirect_opener = build_opener(_NoRedirect)


def _open_without_redirect(request, timeout):
    return _no_redirect_opener.open(request, timeout=timeout)


class TossTransport:
    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)


    @staticmethod
    def _read_budgeted(response, budget) -> bytes:
        """Body read that re-checks the cycle deadline between chunks and shrinks the socket timeout to what is left,
        so a response that trickles in cannot outlast the budget by more than one short read. Best effort: it cannot
        interrupt a blocking connect/DNS call or a single recv already in progress (bounded by the timeout it was given)."""
        if getattr(response, "fp", None) is None:           # not a real socket-backed response (e.g. a test double)
            return response.read()
        chunks, size = [], 0
        sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
        base = sock.gettimeout() if sock is not None else None         # never loosen the configured per-read timeout
        while True:
            left = budget.remaining()                       # raises RequestBudgetExceeded('time_budget')
            if sock is not None:
                try:
                    sock.settimeout(min(left, base) if base else left)
                except OSError:
                    sock = None
            chunk = getattr(response, "read1", response.read)(65536)     # read1: return what has arrived, don't wait to fill
            if not chunk:
                declared = response.headers.get("Content-Length") if getattr(response, "headers", None) else None
                if declared is not None and str(declared).isdigit() and size < int(declared):
                    raise TossApiError("토스 API 응답이 중간에 끊겼습니다.", error_code="invalid-response")
                return b"".join(chunks)
            size += len(chunk)
            if size > MAX_BUDGETED_BODY_BYTES:
                raise TossApiError("토스 API 응답이 허용 크기를 넘습니다.", error_code="invalid-response")
            chunks.append(chunk)

    @staticmethod
    def _read_json(response) -> dict:
        budget = current_budget.get()
        raw = TossTransport._read_budgeted(response, budget) if budget is not None and budget.max_requests is not None \
            else response.read()
        if raw[:2] == b"\x1f\x8b" or response.headers.get("Content-Encoding") == "gzip":
            raw = _gunzip_bounded(raw)
        return json.loads(raw.decode("utf-8"))


    @staticmethod
    def _error_details(payload: dict) -> tuple[str | None, str | None]:
        error = payload.get("error")
        if isinstance(error, dict):
            return error.get("code"), error.get("message")
        code = payload.get("code") or (error if isinstance(error, str) else None)
        detail = payload.get("message") or payload.get("error_description")
        return code, detail


    @staticmethod
    def _request_group(request: Request) -> str:
        path = urlparse(request.full_url).path
        method = request.get_method()
        if path == "/oauth2/token":
            return "AUTH"
        if path == "/api/v1/accounts":
            return "ACCOUNT"
        if path == "/api/v1/holdings":
            return "ASSET"
        if path in {"/api/v1/buying-power", "/api/v1/sellable-quantity", "/api/v1/commissions"}:
            return "ORDER_INFO"
        if path == "/api/v1/orders" and method == "GET" or (path.startswith("/api/v1/orders/") and method == "GET"):
            return "ORDER_HISTORY"
        if path.startswith("/api/v1/orders"):
            return "ORDER"
        if path == "/api/v1/stocks/all":
            return "STOCK_ALL"
        if path == "/api/v1/stocks" or path.startswith("/api/v1/stocks/"):
            return "STOCK"
        if path.startswith("/api/v1/market-calendar/") or path == "/api/v1/exchange-rate":
            return "MARKET_INFO"
        if path == "/api/v1/candles":
            return "MARKET_DATA_CHART"
        if path == "/api/v1/market-indicators/prices":
            return "MARKET_INDICATOR"
        if path.startswith("/api/v1/market-indicators/") and path.endswith("/candles"):
            return "MARKET_INDICATOR_CHART"
        if path in {"/api/v1/prices", "/api/v1/orderbook", "/api/v1/trades", "/api/v1/price-limits"}:
            return "MARKET_DATA"
        if path == "/api/v1/rankings":
            return "RANKING"
        return "OTHER"


    def _group_lock(self, group: str) -> Lock:
        with self._group_locks_lock:
            return self._group_locks.setdefault(group, Lock())


    def _json_request(self, request: Request) -> dict:
        # 조회만 제한적으로 재시도한다. 주문 생성/취소 요청은 재전송하지 않는다.
        group = self._request_group(request)
        deadline = monotonic() + 20
        for attempt in range(3):
            budget = current_budget.get()
            if budget is not None:
                budget.remaining()
            try:
                result = self._json_request_once(request)
                if budget is not None:
                    budget.last_error = None
                return result
            except TossApiError as exc:
                if budget is not None:
                    budget.last_error = exc
                chart_transient = group in {"MARKET_DATA_CHART", "MARKET_INDICATOR_CHART"} and (
                    exc.error_code in {"timeout", "network"}
                    or (exc.status_code is not None and 500 <= exc.status_code < 600)
                )
                if (exc.status_code != 429 and not chart_transient) or request.get_method() != "GET" or attempt == 2:
                    raise
                backoff = 0.5 * 2 ** attempt if chart_transient else 0.1
                remaining = max(backoff, self._group_rate_limit_until.get(group, 0) - monotonic())
                if monotonic() + remaining > deadline:
                    raise
                request_wait(self._request_waiter, remaining)


    def _json_request_once(self, request: Request) -> dict:
        group = self._request_group(request)
        with request_lock(self._group_lock(group)):
            remaining = self._group_rate_limit_until.get(group, 0.0) - monotonic()
            if remaining > 0:
                raise TossApiError(
                    f"토스 API {group} 그룹 요청 한도 대기 중입니다. 약 {max(1, round(remaining))}초 후 다시 시도해 주세요.",
                    status_code=429, error_code="rate-limit-exceeded",
                )
            request_delay = self._group_intervals.get(group, 0.1) - (
                monotonic() - self._group_last_request_at.get(group, 0.0)
            )
            if request_delay > 0:
                request_wait(self._request_waiter, request_delay)
            try:
                budget = current_budget.get()
                timeout = min(self.timeout, budget.remaining()) if budget is not None else self.timeout
                if budget is not None:
                    budget.reserve_request()
                    budget.requests += 1
                capped = budget is not None and budget.max_requests is not None
                with (_open_without_redirect if capped else urlopen)(request, timeout=timeout) as response:
                    payload = self._read_json(response)
                    headers = response.headers
                    tap = current_payload_tap.get()
                    if tap is not None:
                        tap(request.full_url, payload)
                self._group_last_request_at[group] = monotonic()
                try:
                    limit = float(headers.get("X-RateLimit-Limit", "0"))
                    if limit > 0:
                        self._group_intervals[group] = max(self._group_intervals.get(group, 0.1), 1 / limit + 0.02)
                except (TypeError, ValueError):
                    pass
                return payload
            except HTTPError as exc:
                self._group_last_request_at[group] = monotonic()
                try:
                    payload = self._read_json(exc)
                except (OSError, ValueError, UnicodeDecodeError, RequestBudgetExceeded, TossApiError):
                    payload = {}
                code, detail = self._error_details(payload)
                message = f"토스 API 요청 실패({exc.code})"
                if code:
                    message += f": {code}"
                if detail:
                    message += f" - {detail}"
                if exc.code == 429:
                    try:
                        retry_after = float(exc.headers.get("Retry-After", "0"))
                    except (TypeError, ValueError):
                        retry_after = 0
                    try:
                        reset_after = float(exc.headers.get("X-RateLimit-Reset", "0"))
                    except (TypeError, ValueError):
                        reset_after = 0
                    # Reset은 상대 초 또는 Unix 시각으로 전달될 수 있다.
                    if reset_after > 1_000_000_000:
                        reset_after = max(0, reset_after - datetime.now(timezone.utc).timestamp())
                    retry_after = max(1.0, retry_after, reset_after) + 0.1
                    self._group_intervals[group] = min(2.0, self._group_intervals.get(group, 0.1) * 1.5)
                    now = monotonic()
                    self._group_rate_limit_until[group] = max(
                        self._group_rate_limit_until.get(group, 0.0), now + retry_after
                    )
                raise TossApiError(message, status_code=exc.code, error_code=code) from exc
            except (URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                self._last_request_at = monotonic()
                if group in {"MARKET_DATA_CHART", "MARKET_INDICATOR_CHART"}:
                    self._group_last_request_at[group] = monotonic()
                if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
                    code = "invalid-response"
                elif isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError)):
                    code = "timeout"
                else:
                    code = "network"
                raise TossApiError("토스 API 서버에 연결하지 못했습니다.", error_code=code) from exc


    def _invalidate_access_token(self, rejected_token: str) -> None:
        with request_lock(self._token_lock):
            if self._access_token == rejected_token:
                self._access_token = None
                self._token_expires_at = None


    def _authorized_json_request(
        self, url: str, *, headers: dict[str, str] | None = None,
        method: str = "GET", body: dict | None = None,
    ) -> dict:
        token = self.access_token()

        def request(access_token: str) -> Request:
            request_headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
            request_headers.update(headers or {})
            data = None
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                request_headers["Content-Type"] = "application/json"
            return Request(url, data=data, method=method, headers=request_headers)

        try:
            return self._json_request(request(token))
        except TossApiError as exc:
            recoverable_codes = {"invalid-token", "expired-token", "token-revoked"}
            if exc.status_code != 401 or exc.error_code not in recoverable_codes:
                raise
            self._invalidate_access_token(token)
            return self._json_request(request(self.access_token()))


    def access_token(self) -> str:
        now = datetime.now(timezone.utc)
        if self._access_token and self._token_expires_at and now < self._token_expires_at:
            return self._access_token
        if not self.configured:
            raise TossApiError("TOSS_CLIENT_ID와 TOSS_CLIENT_SECRET을 먼저 설정하세요.")
        with request_lock(self._token_lock):
            now = datetime.now(timezone.utc)
            if self._access_token and self._token_expires_at and now < self._token_expires_at:
                return self._access_token
            body = urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                              "client_secret": self.client_secret}).encode("utf-8")
            payload = self._json_request(Request(
                f"{self.base_url}/oauth2/token", data=body, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            ))
            token = payload.get("access_token")
            if not token:
                raise TossApiError("토스 API 토큰 응답에 access_token이 없습니다.")
            expires_in = max(60, int(payload.get("expires_in", 3600)))
            self._access_token = token
            self._token_expires_at = now + timedelta(seconds=max(30, expires_in - 60))
            return token
