"""What every request passes through: the body size limit, security headers,
the error shape, request budgets (429), database slots (503) and the response
cache with its invalidation."""
import asyncio
import json
import time
import uuid

import jwt
import pytest
from sqlalchemy.exc import OperationalError

import main as app_main
from api import transfers as transfers_api
from core import cache
from core import dependencies as limits
from core.config import settings
from core.errors import RateLimitError
from database.models import Trade, Transfer

from tests.support import (
    assert_error, assert_money, bearer, days_ago, manual_trade, manual_transfer, post_trade, post_transfer,
    set_price,
)

ORIGIN = "http://localhost:3100"  # the one allowed origin of the test settings
ERROR_KEYS = {"code", "message", "details", "status", "timestamp", "request_id"}


def get(client, account, path):
    response = client.get(path, headers=account.headers)
    assert response.status_code == 200, response.text
    return response.json()


# ── Request body size limit ─────────────────────────────────────────────────

def test_a_body_over_the_limit_is_refused_before_it_is_read(client, db):
    limit = settings.max_request_body_bytes
    assert limit == 1_048_576
    body = b'{"username": "' + b"a" * limit + b'", "password": "x"}'

    response = client.post("/api/auth/login", content=body, headers={"Content-Type": "application/json"})

    error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert error["details"] == {"max_bytes": limit}
    assert str(limit) in error["message"]


def test_a_body_of_exactly_the_limit_is_let_through(client, app_settings):
    app_settings(max_request_body_bytes=200)
    body = json.dumps({"username": "nobody", "password": "x"}).encode()
    padded = body[:-1] + b" " * (200 - len(body)) + b"}"
    assert len(padded) == 200

    at_limit = client.post("/api/auth/login", content=padded, headers={"Content-Type": "application/json"})
    one_over = client.post("/api/auth/login", content=padded + b" ", headers={"Content-Type": "application/json"})

    assert_error(at_limit, 401, "AUTH_ERROR")  # reached the handler: the login simply fails
    assert_error(one_over, 413, "PAYLOAD_TOO_LARGE")


def test_the_limit_applies_before_authentication_and_to_every_route(client, db, user, guest_headers, app_settings):
    app_settings(max_request_body_bytes=300)
    body = manual_trade("BTCUSDT", "BUY", "1", "100", days_ago(2), notes="n" * 400)

    anonymous = client.post("/api/trades/manual", json=body)
    signed_in = client.post("/api/trades/manual", json=body, headers=user.headers)
    guest = client.post("/api/trades/manual", json=body, headers=guest_headers)
    unknown = client.post("/api/no/such/route", json=body)

    for response in (anonymous, signed_in, guest, unknown):
        error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
        assert error["details"] == {"max_bytes": 300}
    assert db.query(Trade).count() == 0


def test_a_body_sent_without_a_length_is_cut_off_at_the_limit(client, app_settings):
    app_settings(max_request_body_bytes=500)

    def chunks(total):
        yield b'{"username": "'
        for _ in range(total // 100):
            yield b"a" * 100
        yield b'", "password": "x"}'

    small = client.post("/api/auth/login", content=chunks(200), headers={"Content-Type": "application/json"})
    large = client.post("/api/auth/login", content=chunks(2000), headers={"Content-Type": "application/json"})

    assert large.request.headers.get("transfer-encoding") == "chunked"  # no Content-Length was sent
    assert_error(small, 401, "AUTH_ERROR")
    error = assert_error(large, 413, "PAYLOAD_TOO_LARGE")
    assert error["details"] == {"max_bytes": 500}


def test_csv_import_has_its_own_larger_limit(client, user, app_settings):
    app_settings(max_request_body_bytes=300, max_upload_body_bytes=3000)
    header = "executed_at,symbol,side,quantity,price\n"
    row = "2026-01-05T10:00:00Z,BTCUSDT,BUY,1,100\n"

    def upload(path, rows):
        return client.post(
            path, content=(header + row * rows).encode(), headers={**user.headers, "Content-Type": "text/csv"},
        )

    medium = upload("/api/trades/import/csv?dry_run=true", 20)   # ~850 bytes: over 300, under 3000
    too_big = upload("/api/trades/import/csv?dry_run=true", 100)  # ~4 kB
    elsewhere = upload("/api/trades/manual", 20)

    assert medium.status_code == 200, medium.text
    assert assert_error(too_big, 413, "PAYLOAD_TOO_LARGE")["details"] == {"max_bytes": 3000}
    assert assert_error(elsewhere, 413, "PAYLOAD_TOO_LARGE")["details"] == {"max_bytes": 300}


def test_a_refused_body_still_gets_the_headers_a_browser_needs(client, app_settings):
    app_settings(max_request_body_bytes=100)

    response = client.post(
        "/api/auth/login", content=b"x" * 500, headers={"Content-Type": "application/json", "Origin": ORIGIN},
    )

    error = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["x-content-type-options"] == "nosniff"
    assert error["request_id"] == response.headers["x-request-id"]
    assert "connection" not in response.headers  # five times the limit: the connection is kept

    huge = client.post(
        "/api/auth/login", content=b"x" * 1001, headers={"Content-Type": "application/json", "Origin": ORIGIN},
    )
    assert huge.status_code == 413 and huge.headers["connection"] == "close"  # over ten times the limit


# ── Security headers ────────────────────────────────────────────────────────

def security_headers_present(response) -> None:
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert uuid.UUID(response.headers["x-request-id"])
    assert "strict-transport-security" not in response.headers  # HSTS_ENABLED is off in the tests


def test_every_kind_of_response_carries_the_security_headers(client, user, guest_headers):
    responses = {
        "ok": client.get("/health"),
        "docs": client.get("/docs"),
        "not found": client.get("/api/no/such/route"),
        "unauthenticated": client.get("/api/transfers"),
        "invalid": client.post("/api/auth/login", json={}),
        "wrong method": client.delete("/api/auth/login"),
        "authenticated": client.get("/api/transfers", headers=user.headers),
        "guest refusal": client.post("/api/transfers/manual", json={}, headers=guest_headers),
        "preflight": client.options(
            "/api/transfers", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"},
        ),
    }

    assert {name: r.status_code for name, r in responses.items()} == {
        "ok": 200, "docs": 200, "not found": 404, "unauthenticated": 401, "invalid": 422, "wrong method": 405,
        "authenticated": 200, "guest refusal": 403, "preflight": 200,
    }
    for response in responses.values():
        security_headers_present(response)
    ids = [r.headers["x-request-id"] for r in responses.values()]
    assert len(set(ids)) == len(ids)  # one id per request


def test_answers_to_authenticated_requests_are_not_to_be_stored(client, user):
    private = client.get("/api/transfers", headers=user.headers)
    refused = client.get("/api/transfers", headers=bearer("not-a-token"))
    public = client.get("/health")

    assert private.headers["cache-control"] == "no-store"
    assert refused.status_code == 401 and refused.headers["cache-control"] == "no-store"
    assert "no-store" not in public.headers.get("cache-control", "")


def _respond_through(middleware, request_headers=()):
    """Drive one ASGI middleware around a handler that answers 200 with JSON."""
    async def handler(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": list(request_headers)}
    asyncio.run(middleware(handler)(scope, receive, send))
    return {name.decode().lower(): value.decode() for name, value in sent[0]["headers"]}


def test_hsts_is_sent_only_when_enabled(app_settings):
    assert "strict-transport-security" not in _respond_through(app_main.SecurityHeadersMiddleware)

    app_settings(hsts_enabled=True, hsts_max_age_seconds=600)
    headers = _respond_through(app_main.SecurityHeadersMiddleware)

    assert headers["strict-transport-security"] == "max-age=600; includeSubDomains"
    assert headers["x-frame-options"] == "DENY"


def test_cross_origin_requests_are_answered_only_for_the_allowed_origin(client):
    allowed = client.get("/health", headers={"Origin": ORIGIN})
    stranger = client.get("/health", headers={"Origin": "https://evil.example"})
    preflight = client.options("/api/trades/manual", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    refused_preflight = client.options("/api/trades/manual", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
    })

    assert allowed.headers["access-control-allow-origin"] == ORIGIN
    exposed = allowed.headers["access-control-expose-headers"]
    assert "Retry-After" in exposed and "X-Request-ID" in exposed
    assert "access-control-allow-origin" not in stranger.headers
    assert preflight.status_code == 200 and preflight.headers["access-control-allow-origin"] == ORIGIN
    assert "POST" in preflight.headers["access-control-allow-methods"]
    assert refused_preflight.status_code == 400
    assert "access-control-allow-origin" not in refused_preflight.headers


# ── Error shape ─────────────────────────────────────────────────────────────

def test_an_unknown_route_is_a_404_in_the_error_shape(client, user):
    for response in (client.get("/api/no/such/route"), client.get("/nowhere", headers=user.headers)):
        error = assert_error(response, 404, "NOT_FOUND")
        assert set(response.json()) == {"error"} and set(error) == ERROR_KEYS
        assert error["request_id"] == response.headers["x-request-id"]
        assert response.headers["content-type"] == "application/json"


def test_a_wrong_method_is_a_405_in_the_error_shape(client):
    response = client.delete("/api/auth/login")

    error = assert_error(response, 405, "METHOD_NOT_ALLOWED")
    assert set(error) == ERROR_KEYS and error["message"] == "Method Not Allowed"
    assert response.headers["allow"] == "POST"


def test_a_static_path_under_a_symbol_route_is_a_405_not_a_symbol(client, user):
    # /api/trades/import only takes POST; GET must not be read as the symbol "IMPORT".
    response = client.get("/api/trades/import", headers=user.headers)

    error = assert_error(response, 405)
    assert set(error) == ERROR_KEYS and error["message"] == "Method Not Allowed"
    assert response.headers["allow"] == "POST"


def test_every_405_has_the_same_error_code(client, user):
    from_the_router = client.delete("/api/auth/login")
    from_the_symbol_route = client.get("/api/trades/import", headers=user.headers)

    assert from_the_router.status_code == from_the_symbol_route.status_code == 405
    assert from_the_symbol_route.json()["error"]["code"] == from_the_router.json()["error"]["code"]


def test_malformed_and_invalid_bodies_are_422_in_the_error_shape(client, user):
    malformed = client.post(
        "/api/transfers/manual", content=b'{"asset": ', headers={**user.headers, "Content-Type": "application/json"},
    )
    wrong_type = client.post("/api/transfers/manual", json=["not", "an", "object"], headers=user.headers)
    bad_query = client.get("/api/transfers?page=first", headers=user.headers)

    for response in (malformed, wrong_type, bad_query):
        error = assert_error(response, 422, "VALIDATION_ERROR")
        assert set(error) == ERROR_KEYS


def test_an_unexpected_failure_is_a_500_that_reveals_nothing(client, user, monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("password=hunter2 at /srv/secret/path.py")

    monkeypatch.setattr(transfers_api.ledger, "list_transfers", explode)

    response = client.get("/api/transfers", headers={**user.headers, "Origin": ORIGIN})

    error = assert_error(response, 500)
    assert set(error) == ERROR_KEYS
    assert error["message"] == "An unexpected error occurred" and error["details"] == {}
    assert "hunter2" not in response.text and "RuntimeError" not in response.text
    # Produced inside the middleware stack, so a browser can still read it.
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert error["request_id"] == response.headers["x-request-id"]
    security_headers_present(response)
    assert client.get("/health").status_code == 200  # and the application carries on


def test_a_database_failure_is_reported_without_the_statement(client, user, monkeypatch):
    def explode(*args, **kwargs):
        raise OperationalError("SELECT secret_column FROM users", {}, Exception("connection refused at 10.0.0.5"))

    monkeypatch.setattr(transfers_api.ledger, "list_transfers", explode)

    response = client.get("/api/transfers", headers=user.headers)

    assert response.status_code in (500, 503)
    error = assert_error(response, response.status_code)
    assert set(error) == ERROR_KEYS
    assert "secret_column" not in response.text and "10.0.0.5" not in response.text


# ── Request budgets (429) ───────────────────────────────────────────────────

def test_requests_over_the_budget_get_429_with_retry_after(client, user, other_user, app_settings):
    app_settings(rate_limit_default_per_minute=4)
    for _ in range(4):
        assert client.get("/api/transfers", headers=user.headers).status_code == 200

    response = client.get("/api/transfers", headers={**user.headers, "Origin": ORIGIN})

    error = assert_error(response, 429, "RATE_LIMITED")
    assert set(error) == ERROR_KEYS
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert response.headers["access-control-allow-origin"] == ORIGIN
    security_headers_present(response)
    # The budget is per account: somebody else is not slowed down.
    assert client.get("/api/transfers", headers=other_user.headers).status_code == 200
    # Routes outside the routers (the health probe) are not budgeted.
    assert client.get("/health").status_code == 200


def test_the_budget_refills_when_its_window_ends(client, redis, user, app_settings):
    app_settings(rate_limit_default_per_minute=2)
    for _ in range(2):
        assert client.get("/api/transfers", headers=user.headers).status_code == 200
    assert client.get("/api/transfers", headers=user.headers).status_code == 429

    counters = [key for key in redis.scan_iter("ratelimit:*")]
    assert counters and all(0 < redis.ttl(key) <= 60 for key in counters)  # the window ends by itself
    redis.delete(*counters)  # ... which is what its end looks like

    assert client.get("/api/transfers", headers=user.headers).status_code == 200


def test_anonymous_callers_share_a_smaller_budget_per_address(client, user, app_settings):
    app_settings(rate_limit_default_per_minute=6, rate_limit_guest_percent=50)

    statuses = [client.get("/api/transfers").status_code for _ in range(4)]

    assert statuses == [401, 401, 401, 429]  # half of 6
    # A signed-in user is counted on their own, not with the address.
    assert client.get("/api/transfers", headers=user.headers).status_code == 200


def test_guests_are_counted_by_address_at_the_guest_rate(client, guest_headers, app_settings):
    app_settings(rate_limit_default_per_minute=6, rate_limit_guest_percent=50)

    statuses = [client.get("/api/transfers", headers=guest_headers).status_code for _ in range(4)]

    assert statuses == [200, 200, 200, 429]


def test_a_forged_token_cannot_spend_somebody_elses_budget(client, user, app_settings):
    app_settings(rate_limit_default_per_minute=4)
    forged = jwt.encode({"sub": str(user.id), "type": "access"}, "not-the-server-key-" * 3, algorithm="HS256")

    statuses = [client.get("/api/transfers", headers=bearer(forged)).status_code for _ in range(6)]

    assert statuses == [401, 401, 429, 429, 429, 429]  # counted against the address (half of 4)
    for _ in range(4):
        assert client.get("/api/transfers", headers=user.headers).status_code == 200


@pytest.mark.parametrize("setting, limited, unaffected", [
    ("rate_limit_default_per_minute", "/api/transfers", "/api/pnl/summary"),
    ("rate_limit_analytics_per_minute", "/api/pnl/summary", "/api/transfers"),
    ("rate_limit_heavy_per_minute", "/api/export/transactions?format=csv", "/api/transfers"),
])
def test_each_policy_has_its_own_budget(client, user, app_settings, setting, limited, unaffected):
    app_settings(**{setting: 2})
    for _ in range(2):
        assert client.get(limited, headers=user.headers).status_code == 200

    assert_error(client.get(limited, headers=user.headers), 429, "RATE_LIMITED")
    assert client.get(unaffected, headers=user.headers).status_code == 200


def test_the_budget_can_be_switched_off(client, user, app_settings):
    app_settings(rate_limit_default_per_minute=1, rate_limit_enabled=False)

    assert [client.get("/api/transfers", headers=user.headers).status_code for _ in range(5)] == [200] * 5


def test_too_many_requests_in_progress_are_refused_at_once(client, user, other_user, app_settings):
    app_settings(rate_limit_max_concurrent=2)
    caller = f"user:{user.id}"
    assert limits._in_flight.try_acquire(caller) and limits._in_flight.try_acquire(caller)  # two already running
    try:
        response = client.get("/api/transfers", headers=user.headers)

        error = assert_error(response, 429, "RATE_LIMITED")
        assert error["message"] == limits.TOO_MANY_IN_FLIGHT_MESSAGE
        assert response.headers["retry-after"] == "1"
        assert client.get("/api/transfers", headers=other_user.headers).status_code == 200
    finally:
        limits._in_flight.release(caller)
        limits._in_flight.release(caller)

    assert client.get("/api/transfers", headers=user.headers).status_code == 200


def test_a_finished_request_gives_its_place_back_whatever_the_outcome(client, user):
    caller = f"user:{user.id}"

    assert client.get("/api/transfers", headers=user.headers).status_code == 200
    assert client.get("/api/transfers?page=0", headers=user.headers).status_code == 422
    assert client.get("/api/pnl/summary", headers=user.headers).status_code == 200
    assert client.get("/api/pnl/NOSUCHCOIN", headers=user.headers).status_code == 404

    assert limits._in_flight.in_use(caller) == 0
    assert limits._policy_in_flight["analytics"].in_use(caller) == 0


def test_expensive_routes_run_a_few_at_a_time_per_caller(client, user, app_settings):
    app_settings(rate_limit_queue_seconds=0)  # do not wait for a place in this test
    analytics = limits._policy_in_flight["analytics"]
    caller = f"user:{user.id}"
    assert analytics.limit == settings.rate_limit_analytics_max_concurrent == 2
    assert analytics.try_acquire(caller) and analytics.try_acquire(caller)
    try:
        response = client.get("/api/pnl/summary", headers=user.headers)

        assert_error(response, 429, "RATE_LIMITED")
        assert client.get("/api/transfers", headers=user.headers).status_code == 200  # cheap routes go on
    finally:
        analytics.release(caller)
        analytics.release(caller)

    assert client.get("/api/pnl/summary", headers=user.headers).status_code == 200


def test_no_free_database_slot_is_a_503_with_retry_after(client, user, monkeypatch):
    monkeypatch.setattr(limits, "SLOT_TIMEOUT", 0.05)
    gate = limits._db_gate
    taken = 0
    while gate.try_acquire():
        taken += 1
    try:
        assert gate.stats()["in_use"] == gate.capacity

        response = client.get("/api/transfers", headers=user.headers)

        error = assert_error(response, 503, "SERVICE_UNAVAILABLE")
        assert set(error) == ERROR_KEYS
        assert int(response.headers["retry-after"]) >= 1
    finally:
        for _ in range(taken):
            gate.release()

    assert gate.stats() == {"capacity": gate.capacity, "in_use": 0, "waiting": 0}
    assert client.get("/api/transfers", headers=user.headers).status_code == 200
    assert gate.stats()["in_use"] == 0  # the request gave its slot back


def test_enforce_rate_limit_counts_per_scope_and_identifier(redis):
    for _ in range(3):
        limits.enforce_rate_limit("probe", "a", 3, 120)

    with pytest.raises(RateLimitError) as refused:
        limits.enforce_rate_limit("probe", "a", 3, 120)

    assert refused.value.status_code == 429 and refused.value.error_code == "RATE_LIMITED"
    assert 0 < int(refused.value.headers["Retry-After"]) <= 120
    limits.enforce_rate_limit("probe", "b", 3, 120)   # another identifier
    limits.enforce_rate_limit("other", "a", 3, 120)   # another scope


def test_concurrency_limiter_counts_per_key():
    limiter = limits.ConcurrencyLimiter("probe", 2)

    assert limiter.try_acquire("a") and limiter.try_acquire("a")
    assert not limiter.try_acquire("a")
    assert limiter.try_acquire("b")  # another caller has slots of their own
    assert (limiter.in_use("a"), limiter.in_use("b"), limiter.in_use("c")) == (2, 1, 0)
    with pytest.raises(RateLimitError):
        limiter.acquire_or_429("a")
    with pytest.raises(RateLimitError):
        with limiter.slot("a"):
            pytest.fail("no slot was free")

    limiter.release("a")
    with limiter.slot("a"):
        assert limiter.in_use("a") == 2
    assert limiter.in_use("a") == 1
    limiter.release("a")
    limiter.release("a")  # one release too many is harmless
    assert limiter.in_use("a") == 0


def test_concurrency_limiter_follows_a_changing_limit():
    allowed = {"n": 1}
    limiter = limits.ConcurrencyLimiter("probe", lambda: allowed["n"])

    assert limiter.try_acquire() and not limiter.try_acquire()
    allowed["n"] = 2
    assert limiter.try_acquire() and not limiter.try_acquire()


def test_concurrency_limiter_can_wait_briefly_for_a_slot():
    limiter = limits.ConcurrencyLimiter("probe", 1)

    async def scenario():
        assert limiter.try_acquire("a")
        asyncio.get_running_loop().call_later(0.1, limiter.release, "a")
        await limiter.wait_or_429("a", timeout=2)  # granted once the first holder is done
        assert limiter.in_use("a") == 1

        with pytest.raises(RateLimitError):
            await limiter.wait_or_429("a", timeout=0.15)  # nobody releases: the wait runs out
        with pytest.raises(RateLimitError):
            await limiter.wait_or_429("a", timeout=0)
        with pytest.raises(RateLimitError):
            await limiter.wait_or_429("a", timeout=5, max_waiting=0)  # the queue itself is bounded
        assert limiter.waiting("a") == 0

    asyncio.run(scenario())


def test_slot_gate_serves_waiters_in_order_and_times_out():
    gate = limits.SlotGate(2)

    async def scenario():
        assert await gate.acquire(0.01) and await gate.acquire(0.01)
        assert not gate.try_acquire()
        assert await gate.acquire(0.05) is False  # full: gives up after the timeout
        assert gate.stats() == {"capacity": 2, "in_use": 2, "waiting": 0}

        order = []

        async def waiter(name):
            assert await gate.acquire(2)
            order.append(name)

        first = asyncio.create_task(waiter("first"))
        await asyncio.sleep(0.01)
        second = asyncio.create_task(waiter("second"))
        await asyncio.sleep(0.01)
        assert gate.stats()["waiting"] == 2
        gate.release()
        await first
        assert order == ["first"] and not second.done()
        gate.release()
        await second
        assert order == ["first", "second"]

        for _ in range(5):  # more releases than slots never raise the capacity
            gate.release()
        assert gate.stats() == {"capacity": 2, "in_use": 0, "waiting": 0}

    asyncio.run(scenario())


# ── Response cache ──────────────────────────────────────────────────────────

CACHED_VALUES = [
    ("/api/pnl", lambda body: body["summary"]["total_portfolio_value"]),
    ("/api/pnl/summary", lambda body: body["summary"]["total_portfolio_value"]),
    ("/api/portfolio/summary", lambda body: body["portfolio_summary"]["total_portfolio_value_usd"]),
    ("/api/overview", lambda body: body["summary"]["total_value_usd"]),
    ("/api/portfolio/kpis", lambda body: body["kpis"]["portfolio_value_usd"]),
    ("/api/pnl/comprehensive?days=0", lambda body: body["pnl_summary"]["total_portfolio_value"]),
    ("/api/pnl/unrealized", lambda body: body["summary"]["total_current_value_usd"]),
]


@pytest.mark.parametrize("path, value", CACHED_VALUES, ids=[path for path, _ in CACHED_VALUES])
def test_a_cached_answer_is_replaced_as_soon_as_the_account_changes(client, db, user, path, value):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(5))
    set_price(db, "BTC", "150")

    first = get(client, user, path)
    assert_money(value(first), "150")

    # A price moves but the account does not: within its few seconds the answer comes from the cache.
    set_price(db, "BTC", "200")
    assert get(client, user, path) == first

    # A new trade must show at once, however fresh the cached answer is.
    post_trade(client, user, "BTCUSDT", "BUY", "2", "200", days_ago(1))
    assert_money(value(get(client, user, path)), "600")  # 3 BTC at the current 200


def test_only_listed_windows_are_cached(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(5))
    set_price(db, "BTC", "150")
    value = lambda days: get(client, user, f"/api/pnl/comprehensive?days={days}")["pnl_summary"]["total_portfolio_value"]
    assert_money(value(30), "150")
    assert_money(value(31), "150")

    set_price(db, "BTC", "200")

    assert_money(value(30), "150")  # one of the cached windows
    assert_money(value(31), "200")  # any other value is computed every time


def _writes(client, db, user):
    """Every kind of write to the ledger, as (name, callable) pairs run in order."""
    state = {}

    def create_trade():
        state["trade"] = post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(5))["trade"]["id"]

    def edit_trade():
        body = manual_trade("BTCUSDT", "BUY", "2", "100", days_ago(5))
        assert client.put(f"/api/trades/manual/{state['trade']}", json=body, headers=user.headers).status_code == 200

    def delete_trade():
        assert client.delete(f"/api/trades/manual/{state['trade']}", headers=user.headers).status_code == 200

    def import_csv():
        text = "executed_at,symbol,side,quantity,price\n2026-01-05T10:00:00Z,ETHUSDT,BUY,1,100\n"
        response = client.post("/api/trades/import/csv", json={"csv": text}, headers=user.headers)
        assert response.status_code == 200, response.text

    def create_transfer():
        state["transfer"] = post_transfer(client, user, "BTC", "deposit", "1", days_ago(3))["id"]

    def edit_transfer():
        body = manual_transfer("BTC", "deposit", "2", days_ago(3))
        url = f"/api/transfers/manual/{state['transfer']}"
        assert client.put(url, json=body, headers=user.headers).status_code == 200

    def delete_transfer():
        url = f"/api/transfers/manual/{state['transfer']}"
        assert client.delete(url, headers=user.headers).status_code == 200

    return [
        ("create trade", create_trade), ("edit trade", edit_trade), ("delete trade", delete_trade),
        ("import csv", import_csv), ("create transfer", create_transfer), ("edit transfer", edit_transfer),
        ("delete transfer", delete_transfer),
    ]


def test_every_ledger_write_invalidates_the_accounts_cache_and_nobody_elses(client, db, user, other_user):
    for name, write in _writes(client, db, user):
        before, bystander = cache.user_version(user.id), cache.user_version(other_user.id)

        write()

        assert cache.user_version(user.id) > before, f"{name} left the cached answers in place"
        assert cache.user_version(other_user.id) == bystander


def test_a_refused_write_changes_nothing_and_keeps_the_cache(client, db, user):
    post_trade(client, user, "BTCUSDT", "BUY", "1", "100", days_ago(5))
    version = cache.user_version(user.id)

    refused = client.post("/api/trades/manual", json=manual_trade("BTCUSDT", "BUY", "-1", "100", days_ago(5)),
                          headers=user.headers)

    assert refused.status_code == 422
    assert cache.user_version(user.id) == version
    assert db.query(Trade).count() == 1 and db.query(Transfer).count() == 0


def test_cache_entries_belong_to_one_data_version(redis):
    key = cache.user_key(7, "probe", 30)
    assert cache.cache_set(key, {"value": "1.50"}, 60) is True
    assert cache.cache_get(key) == {"value": "1.50"}
    assert 0 < redis.ttl(cache.PREFIX + key) <= 60

    assert cache.bump_user_version(7) is True

    new_key = cache.user_key(7, "probe", 30)
    assert new_key != key and cache.cache_get(new_key) is None
    assert cache.user_key(8, "probe", 30) != new_key  # and to one user


def test_cached_computes_once_and_does_not_store_nothing():
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    assert cache.cached("probe:one", 60, compute) == {"n": 1}
    assert cache.cached("probe:one", 60, compute) == {"n": 1}
    assert len(calls) == 1

    assert cache.cached("probe:none", 60, lambda: None) is None
    assert cache.cache_get("probe:none") is None


def test_the_cache_refuses_oversized_values_and_survives_a_dead_redis(app_settings, monkeypatch):
    app_settings(cache_max_value_bytes=50)
    assert cache.cache_set("probe:big", {"text": "x" * 100}, 60) is False
    assert cache.cache_get("probe:big") is None
    assert cache.cache_set("probe:small", {"n": 1}, 60) is True

    def unavailable(operation):
        raise cache._RedisUnavailable("redis is down")

    monkeypatch.setattr(cache.redis_client, "_run", unavailable)

    # Fail open: a miss, never an error.
    assert cache.cache_get("probe:small") is None
    assert cache.cache_set("probe:other", {"n": 2}, 60) is False
    assert cache.cached("probe:small", 60, lambda: {"n": 3}) == {"n": 3}
    assert cache.user_version(7) == 0


def test_an_invalidation_redis_could_not_record_bypasses_the_cache_until_it_can(monkeypatch):
    key = cache.user_key(9, "probe")
    assert cache.cache_set(key, {"stale": True}, 60)
    real_run = cache.redis_client._run

    def unavailable(operation):
        raise cache._RedisUnavailable("redis is down")

    monkeypatch.setattr(cache.redis_client, "_run", unavailable)
    assert cache.bump_user_version(9) is False
    monkeypatch.setattr(cache.redis_client, "_run", real_run)
    monkeypatch.setitem(cache._pending_state, "next_retry", time.monotonic() + 3600)  # no retry yet

    # Redis is back but still holds the old version: the stale entry must not be reachable.
    bypass = cache.user_key(9, "probe")
    assert bypass != key and cache.cache_get(bypass) is None
    assert cache.cache_set(bypass, {"fresh": True}, 60) is False
    assert cache.user_key(9, "probe") != bypass  # a different key on every call
    assert cache.pending_bump_count() == 1

    monkeypatch.setitem(cache._pending_state, "next_retry", 0.0)  # the retry comes round
    settled = cache.user_key(9, "probe")
    assert cache.pending_bump_count() == 0
    assert settled == cache.user_key(9, "probe") != key
