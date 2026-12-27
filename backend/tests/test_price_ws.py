"""The live price WebSocket, WS /api/prices/stream: who may connect, how many
sockets there may be, what a client may send, which ticks reach which socket,
and that a socket ends when its token does.

The endpoint runs for real inside the session's TestClient (one event loop for
the whole run) against the test Redis: the connection slots, the revocation
markers and the `price_ticks` stream are the real ones. Only the producer is
missing; a test publishes ticks the way `data_pipeline/live_stream.py` does.

Under the TestClient a socket refused before the handshake shows up as
WebSocketDisconnect raised by `websocket_connect` itself (a real server answers
HTTP 403 there); one refused after it is a close frame with a code and reason.
"""
import asyncio
import base64
import contextlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import anyio
import pytest
from starlette.websockets import WebSocketDisconnect

from api import realtime_prices as rt
from api.realtime_prices import price_manager
from core.auth import auth_manager
from core.redis_client import redis_client
from core.redis_streams import PRICE_TICKS_STREAM, WS_SLOT_KEY_PREFIX, redis_streams
from database.models import User

from tests.support import NEW_PASSWORD, PASSWORD, bearer, holding, sign_in

URL = "/api/prices/stream"

POLICY, UNSUPPORTED, TOO_BIG, TRY_LATER = 1008, 1003, 1009, 1013


# ── Helpers ─────────────────────────────────────────────────────────────────

async def _reset_manager() -> None:
    for name in ("redis_listener_task", "janitor_task"):
        task = getattr(price_manager, name)
        setattr(price_manager, name, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=3)
    price_manager._janitor_wakeup = None
    for connection_id in list(price_manager.connections):
        price_manager._unregister(connection_id)
    if price_manager._closing:
        await asyncio.wait(set(price_manager._closing), timeout=3)
    price_manager.price_cache.clear()
    price_manager._local_slots.clear()
    price_manager._slot_warning_at = 0.0


@pytest.fixture(autouse=True)
def fresh_price_manager(client):
    """The manager is one per worker process and outlives every socket: stop
    its stream reader and its janitor and forget what it knows, around every test."""
    client.portal.call(_reset_manager)
    yield
    leftover = len(price_manager.connections)
    client.portal.call(_reset_manager)
    assert leftover == 0, "a test left a price-stream socket open"


def token_of(account) -> str:
    """An access token for `account`: its session's, or one minted by the application."""
    return account.headers["Authorization"].split(" ", 1)[1]


def short_token(account, seconds: float, **claims) -> str:
    return auth_manager.create_access_token(
        {"sub": str(account.id), "username": account.username, **claims},
        expires_delta=timedelta(seconds=seconds),
    )


def receive(ws, timeout: float = 5.0) -> dict:
    """The next message from the server. Raises WebSocketDisconnect on a close
    frame, and fails the test (rather than hanging the run) when nothing comes."""
    async def _next():
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    try:
        message = ws.portal.call(_next)
    except TimeoutError:
        pytest.fail(f"the server sent nothing within {timeout}s")
    ws._raise_on_close(message)
    return json.loads(message["text"])


def silent(ws, seconds: float = 0.3) -> bool:
    """True if the server sends nothing at all for `seconds`."""
    async def _next():
        with anyio.move_on_after(seconds):
            return await ws._send_rx.receive()
        return None

    return ws.portal.call(_next) is None


def close_frame(ws, timeout: float = 5.0) -> tuple:
    """(code, reason) of the close frame that must be the next thing the server sends."""
    with pytest.raises(WebSocketDisconnect) as closed:
        receive(ws, timeout)
    return closed.value.code, closed.value.reason


def eventually(condition, what: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"{what}: not within {timeout}s")
        time.sleep(0.01)


@contextlib.contextmanager
def price_stream(client, token: str, via: str = "message"):
    """An authenticated socket; `ws.hello` is the server's greeting. `via` is how
    the token is presented: first message, query string or subprotocol."""
    if via == "query":
        connecting = client.websocket_connect(f"{URL}?token={token}")
    elif via == "subprotocol":
        connecting = client.websocket_connect(URL, subprotocols=[rt.WS_BEARER_SUBPROTOCOL, token])
    else:
        connecting = client.websocket_connect(URL)
    known = set(price_manager.connections)
    with connecting as ws:
        if via == "message":
            ws.send_json({"type": "auth", "token": token})
        ws.hello = receive(ws)
        (ws.connection_id,) = set(price_manager.connections) - known
        yield ws


def refusal(client, token: str, via: str = "message") -> tuple:
    """(code, reason) with which a socket presenting `token` is turned away."""
    with pytest.raises(WebSocketDisconnect) as refused:
        with price_stream(client, token, via):
            pass
    return refused.value.code, refused.value.reason


def holds_slots(redis, connection_id: str) -> bool:
    return any(
        redis.zscore(key, connection_id) is not None for key in redis.scan_iter(f"{WS_SLOT_KEY_PREFIX}*")
    )


def hang_up(ws, redis=None) -> None:
    """Close from the client side and wait until the server has let go of the
    socket and, with `redis`, of its slots. (Leaving the `with` block is not
    enough for that: the TestClient cancels the handler as soon as the block
    ends, which can cut the release short. A real server does not.)"""
    ws.close()
    eventually(lambda: ws.connection_id not in price_manager.connections, "the server noticing the disconnect")
    if redis is not None:
        eventually(lambda: not holds_slots(redis, ws.connection_id), "the socket's slots being released")


def slots(redis, key: str) -> int:
    return redis.zcard(f"{WS_SLOT_KEY_PREFIX}{key}")


def publish(redis, symbol, price, **extra) -> None:
    """One tick on the stream, as the producer writes it."""
    payload = {"symbol": symbol, "price": price, "timestamp": "2026-06-01T12:00:00+00:00", **extra}
    redis.xadd(PRICE_TICKS_STREAM, {"data": json.dumps(payload)})


def wait_until_live(redis) -> None:
    """Block until this worker's reader is past its starting point: only ticks
    published after that are live (the backlog is deliberately not replayed).
    Needs one served socket, which is what starts the reader."""
    def arrived():
        if "WARMUPUSDT" in price_manager.price_cache:
            return True
        publish(redis, "WARMUPUSDT", "1")
        time.sleep(0.02)
        return False

    eventually(arrived, "the stream reader starting")


def subscribe(ws, *symbols) -> list:
    ws.send_json({"type": "subscribe", "symbols": list(symbols)})
    reply = receive(ws)
    assert reply["type"] == "subscription_confirmed", reply
    return reply["symbols"]


def unsubscribe(ws, *symbols) -> list:
    ws.send_json({"type": "unsubscribe", "symbols": list(symbols)})
    reply = receive(ws)
    assert reply["type"] == "unsubscription_confirmed", reply
    return reply["symbols"]


def subscriptions_of(ws) -> set:
    return set(price_manager.connection_subscriptions[ws.connection_id])


def ping(ws) -> dict:
    ws.send_json({"type": "ping"})
    return receive(ws)


@pytest.fixture
def from_address(client, monkeypatch):
    """Make the following connections come from `ip` (what the server sees as the peer)."""
    def _set(ip: str) -> None:
        monkeypatch.setattr(client._transport, "client", (ip, 50000))

    _set("198.51.100.1")
    return _set


@pytest.fixture
def limits(monkeypatch):
    """Change the WS_* settings for one test: `limits(WS_MAX_CONNECTIONS_PER_USER=2)`."""
    def _set(**values):
        for name, value in values.items():
            assert hasattr(rt, name), f"unknown setting {name}"
            monkeypatch.setattr(rt, name, value)

    return _set


@pytest.fixture
def fast_recheck(limits):
    """Re-check every open socket's token five times a second instead of every 30 s."""
    limits(WS_RECHECK_SECONDS=0.2)


# ── Who may connect ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("via", ["message", "query", "subprotocol"])
def test_a_valid_token_opens_the_stream_however_it_is_presented(client, db, user, via):
    holding(db, user, "ETH", "2", "3000")
    holding(db, user, "BTC", "1", "50000")
    holding(db, user, "USDT", "500", "1")  # a stablecoin has no <symbol>USDT market
    holding(db, user, "SOL", "0", "100")   # sold out: no longer held
    token = short_token(user, 1800)

    with price_stream(client, token, via) as ws:
        hello = ws.hello

        assert hello["type"] == "connection_established"
        assert hello["subscribed_symbols"] == ["BTCUSDT", "ETHUSDT"]  # the portfolio, subscribed by itself
        expires = datetime.fromisoformat(hello["token_expires_at"])
        assert timedelta(minutes=29) < expires - datetime.now(timezone.utc) <= timedelta(minutes=30)
        assert ws.accepted_subprotocol == ("vaultx.bearer" if via == "subprotocol" else None)
        assert ping(ws) == {"type": "pong"}


def test_a_session_token_from_login_opens_the_stream(client, user):
    account = sign_in(client, user)

    with price_stream(client, account.tokens["access_token"]) as ws:
        assert ws.hello["type"] == "connection_established" and ws.hello["subscribed_symbols"] == []


def test_a_socket_that_never_authenticates_is_closed(client, limits):
    limits(WS_AUTH_TIMEOUT_SECONDS=0.2)

    with client.websocket_connect(URL) as ws:
        assert close_frame(ws) == (POLICY, "Authentication required")
    assert price_manager.connections == {}


@pytest.mark.parametrize("first_message", [
    '{"type": "subscribe", "symbols": ["BTCUSDT"]}',  # anything but auth
    '{"type": "auth"}',
    '{"type": "auth", "token": ""}',
    '{"type": "auth", "token": 12345}',
    '["auth", "token"]',
    "not json",
    "",
], ids=["subscribe", "no-token", "empty-token", "numeric-token", "a-list", "not-json", "empty"])
def test_the_first_message_must_be_the_token(client, first_message):
    with client.websocket_connect(URL) as ws:
        ws.send_text(first_message)

        assert close_frame(ws) == (POLICY, "Authentication required")
    assert price_manager.connections == {}


def test_a_binary_first_message_is_not_a_token(client, user):
    with client.websocket_connect(URL) as ws:
        ws.send_bytes(json.dumps({"type": "auth", "token": token_of(user)}).encode())

        assert close_frame(ws) == (POLICY, "Authentication required")


def bad_tokens(account) -> dict:
    good = short_token(account, 1800)
    return {
        "garbage": "not-a-token",
        "empty": "",
        "tampered": good[:-4] + ("AAAA" if not good.endswith("AAAA") else "BBBB"),
        "expired": short_token(account, -60),
        "another purpose": short_token(account, 1800, type="password_reset"),
        "unknown user": auth_manager.create_access_token({"sub": "999999", "username": "nobody"}),
        "no subject": auth_manager.create_access_token({"username": account.username}),
    }


@pytest.mark.parametrize("via", ["message", "query", "subprotocol"])
def test_a_token_that_is_not_a_live_access_token_is_refused(client, user, via):
    for kind, token in bad_tokens(user).items():
        if kind == "empty" and via == "message":
            continue  # an auth message without a token is "authentication required" (tested above)
        assert refusal(client, token, via) == (POLICY, "Authentication failed"), kind
    assert price_manager.connections == {}


def test_a_bearer_subprotocol_without_a_token_is_refused(client):
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect(URL, subprotocols=[rt.WS_BEARER_SUBPROTOCOL]):
            pass

    assert (refused.value.code, refused.value.reason) == (POLICY, "Authentication failed")


def test_a_refresh_token_is_not_an_access_token(client, user):
    account = sign_in(client, user)

    assert refusal(client, account.tokens["refresh_token"]) == (POLICY, "Authentication failed")


def test_a_logged_out_token_cannot_connect(client, user):
    account = sign_in(client, user)
    assert client.post("/api/auth/logout", headers=account.headers).status_code == 200

    assert refusal(client, account.tokens["access_token"]) == (POLICY, "Authentication failed")


@pytest.mark.parametrize("columns", [{"is_active": False}, {"is_verified": False}], ids=["disabled", "unverified"])
def test_a_disabled_or_unverified_account_cannot_connect(client, db, user, columns):
    db.query(User).filter(User.id == user.id).update(columns)
    db.commit()

    assert refusal(client, token_of(user)) == (POLICY, "Authentication failed")


def test_a_guest_token_opens_the_stream_with_the_demo_portfolio(client, db, demo_user, guest_headers):
    holding(db, demo_user, "BTC", "1", "50000")
    guest_token = guest_headers["Authorization"].split(" ", 1)[1]

    with price_stream(client, guest_token) as ws:
        assert ws.hello["type"] == "connection_established"
        assert ws.hello["subscribed_symbols"] == ["BTCUSDT"]
        # Reading prices is all a socket can do, so a guest may subscribe like anyone else.
        assert subscribe(ws, "ETHUSDT") == ["ETHUSDT"]
        (connection,) = price_manager.connections.values()
        assert connection.is_guest is True and connection.user_id == demo_user.id


def test_when_revocation_cannot_be_checked_the_socket_is_asked_to_come_back(client, user, monkeypatch):
    token = token_of(user)
    monkeypatch.setattr(redis_client, "get_token_revocation", lambda *args, **kwargs: None)  # Redis is not answering

    # Not "authentication failed": the token may be perfectly good.
    assert refusal(client, token) == (TRY_LATER, "Try again shortly")


# ── How many sockets ────────────────────────────────────────────────────────

def test_a_user_may_hold_only_so_many_sockets(client, redis, user, other_user, limits, from_address):
    limits(WS_MAX_CONNECTIONS_PER_USER=2)
    token = token_of(user)

    with price_stream(client, token) as first, price_stream(client, token, "query"):
        assert slots(redis, f"conns:user:{user.id}") == 2

        # From another address too: the cap is on the user, not on the address.
        from_address("198.51.100.2")
        assert refusal(client, token) == (POLICY, "Too many connections")
        assert refusal(client, token, "query") == (POLICY, "Too many connections")
        assert len(price_manager.connections) == 2 and slots(redis, f"conns:user:{user.id}") == 2

        # Somebody else is not affected.
        with price_stream(client, token_of(other_user)) as theirs:
            assert theirs.hello["type"] == "connection_established"
            hang_up(theirs, redis)

        # Closing one makes room again.
        hang_up(first, redis)
        assert slots(redis, f"conns:user:{user.id}") == 1
        with price_stream(client, token) as third:
            assert third.hello["type"] == "connection_established"
            hang_up(third, redis)


def test_one_address_may_hold_only_so_many_sockets_whoever_they_belong_to(
    client, redis, make_user, limits, from_address
):
    limits(WS_MAX_CONNECTIONS_PER_IP=2)
    first, second, third = make_user(), make_user(), make_user()

    with price_stream(client, token_of(first)), price_stream(client, token_of(second)):
        assert slots(redis, "conns:ip:198.51.100.1") == 2

        # A third user from the same address. Turned away before the token is
        # even looked at, so a garbage token gets the same answer.
        assert refusal(client, token_of(third)) == (POLICY, "Too many connections")
        assert refusal(client, "not-a-token", "query") == (POLICY, "Too many connections")

        from_address("198.51.100.2")
        with price_stream(client, token_of(third)) as elsewhere:
            assert elsewhere.hello["type"] == "connection_established"
            assert slots(redis, "conns:ip:198.51.100.2") == 1
            hang_up(elsewhere, redis)


def test_a_socket_still_waiting_to_authenticate_already_counts_against_its_address(client, user, limits, from_address):
    limits(WS_MAX_CONNECTIONS_PER_IP=1)

    with client.websocket_connect(URL) as waiting:  # connected, has not said who it is
        assert refusal(client, token_of(user)) == (POLICY, "Too many connections")

        waiting.send_json({"type": "auth", "token": token_of(user)})
        assert receive(waiting)["type"] == "connection_established"


def test_all_sockets_together_are_capped(client, redis, make_user, limits, from_address):
    limits(WS_MAX_CONNECTIONS_TOTAL=2)
    first, second, third = make_user(), make_user(), make_user()

    with price_stream(client, token_of(first)):
        from_address("198.51.100.2")
        with price_stream(client, token_of(second)) as last_in:
            assert slots(redis, "conns:all") == 2

            from_address("198.51.100.3")  # another user from another address: still one too many
            assert refusal(client, token_of(third)) == (POLICY, "Too many connections")

            hang_up(last_in, redis)
            with price_stream(client, token_of(third)) as ws:
                assert ws.hello["type"] == "connection_established"
                hang_up(ws, redis)


def test_guests_share_one_account_so_they_are_capped_per_address(client, redis, demo_user, limits, from_address):
    limits(WS_MAX_GUEST_CONNECTIONS_PER_IP=2, WS_MAX_CONNECTIONS_PER_USER=1)
    tokens = [client.post("/api/auth/guest").json()["access_token"] for _ in range(3)]

    # Two guests from one address: the per-user cap of 1 does not apply to them.
    with price_stream(client, tokens[0]), price_stream(client, tokens[1]):
        assert slots(redis, "conns:guest-ip:198.51.100.1") == 2
        assert slots(redis, f"conns:user:{demo_user.id}") == 0

        assert refusal(client, tokens[2]) == (POLICY, "Too many connections")

        from_address("198.51.100.2")  # a guest somewhere else is not held back by them
        with price_stream(client, tokens[2]) as elsewhere:
            assert elsewhere.hello["type"] == "connection_established"
            hang_up(elsewhere, redis)


def test_sockets_on_other_workers_count_and_lapsed_ones_do_not(client, redis, user, limits):
    limits(WS_MAX_CONNECTIONS_PER_USER=2)
    key = f"{WS_SLOT_KEY_PREFIX}conns:user:{user.id}"
    # Two sockets this process knows nothing about, held by another worker.
    redis.zadd(key, {"socket-on-worker-2": time.time() + 60, "another-on-worker-2": time.time() + 60})

    assert refusal(client, token_of(user)) == (POLICY, "Too many connections")

    # That worker was killed: it stopped renewing, and one of its slots has run out.
    redis.zadd(key, {"another-on-worker-2": time.time() - 1})
    with price_stream(client, token_of(user)) as ws:
        assert ws.hello["type"] == "connection_established"
        assert redis.zscore(key, "another-on-worker-2") is None  # cleared on the way in
        hang_up(ws, redis)


def test_a_cap_of_zero_is_no_cap(client, user, limits):
    limits(WS_MAX_CONNECTIONS_PER_USER=0, WS_MAX_CONNECTIONS_PER_IP=0, WS_MAX_CONNECTIONS_TOTAL=0)
    token = token_of(user)

    with contextlib.ExitStack() as stack:
        sockets = [stack.enter_context(price_stream(client, token)) for _ in range(7)]  # the default is 5 per user

        assert len(sockets) == 7 and len(price_manager.connections) == 7


def test_the_shipped_caps(client, user):
    assert rt.WS_MAX_CONNECTIONS_PER_USER == 5
    assert rt.WS_MAX_CONNECTIONS_PER_IP == 20
    assert rt.WS_MAX_GUEST_CONNECTIONS_PER_IP == 5
    assert rt.WS_MAX_CONNECTIONS_TOTAL == 1000
    token = token_of(user)

    with contextlib.ExitStack() as stack:
        for _ in range(5):
            stack.enter_context(price_stream(client, token))

        assert refusal(client, token) == (POLICY, "Too many connections")


def test_without_redis_the_caps_still_hold_within_the_worker(client, redis, user, limits, monkeypatch):
    limits(WS_MAX_CONNECTIONS_PER_USER=1)

    async def unreachable(*args, **kwargs):
        raise ConnectionError("redis is down")

    for name in ("acquire_slots", "release_slots", "refresh_slots"):
        monkeypatch.setattr(redis_streams, name, unreachable)
    token = token_of(user)

    with price_stream(client, token) as ws:
        assert ws.hello["type"] == "connection_established"  # a Redis outage does not shut the stream
        assert slots(redis, f"conns:user:{user.id}") == 0

        assert refusal(client, token) == (POLICY, "Too many connections")

        hang_up(ws)
    with price_stream(client, token) as again:
        assert again.hello["type"] == "connection_established"


def test_the_setting_parser_keeps_bad_values_harmless(monkeypatch):
    monkeypatch.setenv("WS_TEST_VALUE", "12")
    assert rt._env_number("WS_TEST_VALUE", 5, 0) == 12
    monkeypatch.setenv("WS_TEST_VALUE", "-3")
    assert rt._env_number("WS_TEST_VALUE", 5, 0) == 0          # never below the minimum
    monkeypatch.setenv("WS_TEST_VALUE", "many")
    assert rt._env_number("WS_TEST_VALUE", 5, 0) == 5          # not a number: the default
    monkeypatch.setenv("WS_TEST_VALUE", "  ")
    assert rt._env_number("WS_TEST_VALUE", 5, 0) == 5
    monkeypatch.setenv("WS_TEST_VALUE", "0.25")
    assert rt._env_number("WS_TEST_VALUE", 5.0, 0.5, float) == 0.5
    monkeypatch.delenv("WS_TEST_VALUE")
    assert rt._env_number("WS_TEST_VALUE", 30.0, 1.0, float) == 30.0


# ── A socket ends when its token does ───────────────────────────────────────

def test_logout_closes_the_sockets_of_that_session_only(client, user, fast_recheck):
    laptop, phone = sign_in(client, user), sign_in(client, user)

    with price_stream(client, laptop.tokens["access_token"]) as on_laptop, \
            price_stream(client, phone.tokens["access_token"]) as on_phone:
        assert client.post("/api/auth/logout", headers=laptop.headers).status_code == 200

        assert close_frame(on_laptop) == (POLICY, "Token has been invalidated")
        assert silent(on_phone, 0.5) and ping(on_phone) == {"type": "pong"}
        assert len(price_manager.connections) == 1


def test_logout_closes_a_socket_opened_with_an_earlier_token_of_the_session(client, user, fast_recheck):
    account = sign_in(client, user)
    earlier = account.tokens["access_token"]

    with price_stream(client, earlier) as ws:
        # The page refreshed its tokens while the socket stayed open, then the user logged out.
        refreshed = client.post("/api/auth/refresh", json={"refresh_token": account.tokens["refresh_token"]}).json()
        assert client.post("/api/auth/logout", headers=bearer(refreshed["access_token"])).status_code == 200
        assert client.get("/api/auth/profile", headers=bearer(earlier)).status_code == 401

        assert close_frame(ws) == (POLICY, "Token has been invalidated")


def test_ending_a_session_from_the_sessions_list_closes_its_socket(client, user, fast_recheck):
    laptop, phone = sign_in(client, user), sign_in(client, user)

    with price_stream(client, phone.tokens["access_token"]) as on_phone, \
            price_stream(client, laptop.tokens["access_token"]) as on_laptop:
        ended = client.delete(f"/api/auth/sessions/{phone.tokens['session_id']}", headers=laptop.headers)
        assert ended.status_code == 200

        assert close_frame(on_phone) == (POLICY, "Token has been invalidated")
        assert silent(on_laptop, 0.5) and ping(on_laptop) == {"type": "pong"}


def test_logging_out_everywhere_closes_every_socket_of_the_user(client, user, other_user, fast_recheck):
    laptop, phone = sign_in(client, user), sign_in(client, user)

    with price_stream(client, laptop.tokens["access_token"]) as on_laptop, \
            price_stream(client, phone.tokens["access_token"]) as on_phone, \
            price_stream(client, token_of(user)) as sessionless, \
            price_stream(client, token_of(other_user)) as somebody_else:
        assert client.post("/api/auth/logout-all", headers=laptop.headers).status_code == 200

        for ws in (on_laptop, on_phone, sessionless):
            assert close_frame(ws) == (POLICY, "Token has been invalidated")
        assert silent(somebody_else, 0.5) and ping(somebody_else) == {"type": "pong"}


def test_changing_the_password_closes_the_users_sockets(client, user, fast_recheck):
    account = sign_in(client, user)

    with price_stream(client, account.tokens["access_token"]) as ws:
        changed = client.post("/api/auth/change-password", headers=account.headers,
                              json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})
        assert changed.status_code == 200, changed.text

        assert close_frame(ws) == (POLICY, "Token has been invalidated")


def test_deactivating_or_deleting_an_account_closes_its_sockets(client, db, user, other_user, fast_recheck):
    with price_stream(client, token_of(user)) as disabled, price_stream(client, token_of(other_user)) as deleted:
        db.query(User).filter(User.id == user.id).update({"is_active": False})
        db.query(User).filter(User.id == other_user.id).delete()
        db.commit()

        assert close_frame(disabled) == (POLICY, "User account is disabled")
        assert close_frame(deleted) == (POLICY, "User not found")


def test_a_socket_is_closed_when_its_token_expires(client, redis, user):
    token = short_token(user, 2)  # good for one to two seconds (expiry is in whole seconds)

    with price_stream(client, token) as ws:
        opened = time.monotonic()
        expires = datetime.fromisoformat(ws.hello["token_expires_at"])

        assert close_frame(ws) == (POLICY, "Token expired")

        closed = datetime.now(timezone.utc)
        assert expires <= closed < expires + timedelta(seconds=2)  # not a moment early, and promptly
        assert time.monotonic() - opened < 4.0
        eventually(lambda: slots(redis, f"conns:user:{user.id}") == 0, "the expired socket's slot being released")


def test_a_guest_socket_ends_with_the_guest_session(client, demo_user, guest_headers, fast_recheck):
    guest_token = guest_headers["Authorization"].split(" ", 1)[1]
    other_guest = client.post("/api/auth/guest").json()["access_token"]

    with price_stream(client, guest_token) as leaving, price_stream(client, other_guest) as staying:
        assert client.post("/api/auth/logout", headers=guest_headers).status_code == 200

        assert close_frame(leaving) == (POLICY, "Token has been invalidated")
        assert silent(staying, 0.5) and ping(staying) == {"type": "pong"}


def test_a_socket_nobody_can_vouch_for_is_closed_after_three_failed_rechecks(client, user, limits, monkeypatch):
    assert rt.WS_MAX_FAILED_RECHECKS == 3
    limits(WS_RECHECK_SECONDS=3600)  # the janitor stays out of it: the re-checks below are run by hand

    with price_stream(client, token_of(user)) as ws:
        (connection,) = price_manager.connections.values()
        monkeypatch.setattr(redis_client, "get_token_revocation", lambda *args, **kwargs: None)  # Redis is not answering

        client.portal.call(price_manager._recheck_sessions)
        client.portal.call(price_manager._recheck_sessions)
        # Two blips are tolerated: an outage says nothing about the token.
        assert connection.failed_rechecks == 2 and ping(ws) == {"type": "pong"}

        client.portal.call(price_manager._recheck_sessions)
        assert close_frame(ws) == (TRY_LATER, "Session could not be verified")


def test_a_recheck_that_succeeds_forgives_earlier_failures(client, user, limits, monkeypatch):
    limits(WS_RECHECK_SECONDS=3600)

    with price_stream(client, token_of(user)) as ws:
        (connection,) = price_manager.connections.values()
        with monkeypatch.context() as outage:
            outage.setattr(redis_client, "get_token_revocation", lambda *args, **kwargs: None)
            client.portal.call(price_manager._recheck_sessions)
            client.portal.call(price_manager._recheck_sessions)
        assert connection.failed_rechecks == 2

        client.portal.call(price_manager._recheck_sessions)  # Redis is back

        assert connection.failed_rechecks == 0 and ping(ws) == {"type": "pong"}


def test_the_janitor_keeps_a_live_sockets_slots_from_lapsing(client, redis, user, fast_recheck):
    key = f"{WS_SLOT_KEY_PREFIX}conns:user:{user.id}"

    with price_stream(client, token_of(user)) as ws:
        (connection,) = price_manager.connections.values()
        granted = redis.zscore(key, connection.id)
        assert granted == pytest.approx(time.time() + rt.WS_SLOT_TTL_SECONDS, abs=5)

        eventually(lambda: redis.zscore(key, connection.id) > granted, "the slot being renewed")
        assert ping(ws) == {"type": "pong"}  # a re-check that finds nothing wrong leaves the socket alone


# ── What a client may send ──────────────────────────────────────────────────

def test_messages_faster_than_the_limit_close_the_socket(client, redis, user, limits):
    limits(WS_MESSAGE_BURST=5, WS_MESSAGE_RATE_PER_SECOND=0.1)

    with price_stream(client, token_of(user)) as ws:
        for _ in range(5):  # the burst allowance
            assert ping(ws) == {"type": "pong"}

        ws.send_json({"type": "ping"})

        assert close_frame(ws) == (POLICY, "Message rate exceeded")
        eventually(lambda: slots(redis, f"conns:user:{user.id}") == 0, "its slot being released")
        assert price_manager.connections == {}


def test_the_message_allowance_refills_over_time_up_to_the_burst(client, user, limits):
    limits(WS_MESSAGE_BURST=2, WS_MESSAGE_RATE_PER_SECOND=0.5)

    with price_stream(client, token_of(user)) as ws:
        (connection,) = price_manager.connections.values()
        assert ping(ws) == {"type": "pong"} and ping(ws) == {"type": "pong"}  # the allowance is used up
        connection.message_clock -= 60  # a minute goes by: thirty more are due, capped at the burst of two

        assert ping(ws) == {"type": "pong"} and ping(ws) == {"type": "pong"}
        ws.send_json({"type": "ping"})
        assert close_frame(ws) == (POLICY, "Message rate exceeded")


def test_the_shipped_message_limits():
    assert rt.WS_MESSAGE_BURST == 20 and rt.WS_MESSAGE_RATE_PER_SECOND == 5.0
    assert rt.MAX_CLIENT_MESSAGE_CHARS == 16_384 and rt.MAX_SUBSCRIPTIONS_PER_CONNECTION == 100


def test_an_oversized_message_closes_the_socket(client, user):
    with price_stream(client, token_of(user)) as ws:
        ws.send_text("x" * 16_384)  # the largest allowed: not JSON, but not too big either
        assert receive(ws) == {"type": "error", "message": "Invalid message"}

        ws.send_text(json.dumps({"type": "subscribe", "symbols": ["BTCUSDT"], "padding": "x" * 16_384}))

        assert close_frame(ws) == (TOO_BIG, "Message too big")
    assert price_manager.symbol_connections == {}  # and it was not acted on


def test_a_binary_message_closes_the_socket(client, user):
    with price_stream(client, token_of(user)) as ws:
        ws.send_bytes(b'{"type": "ping"}')

        assert close_frame(ws) == (UNSUPPORTED, "Text messages only")


@pytest.mark.parametrize("text", ["not json", "[1, 2, 3]", '"ping"', "42", "null", "{", ""],
                         ids=["words", "a-list", "a-string", "a-number", "null", "half-an-object", "empty"])
def test_a_message_that_is_not_a_json_object_is_answered_with_an_error(client, user, text):
    with price_stream(client, token_of(user)) as ws:
        ws.send_text(text)

        assert receive(ws) == {"type": "error", "message": "Invalid message"}
        assert ping(ws) == {"type": "pong"}  # and the socket stays open


def test_a_second_auth_message_does_not_switch_the_socket_to_another_user(client, user, other_user):
    with price_stream(client, token_of(user)) as ws:
        ws.send_json({"type": "auth", "token": token_of(other_user)})

        assert receive(ws) == {"type": "error", "message": "Already authenticated"}
        (connection,) = price_manager.connections.values()
        assert connection.user_id == user.id


def test_an_unknown_message_type_is_ignored(client, user):
    with price_stream(client, token_of(user)) as ws:
        ws.send_json({"type": "order", "symbol": "BTCUSDT", "side": "BUY"})
        ws.send_json({"no": "type"})

        assert ping(ws) == {"type": "pong"}  # the next thing the server says: nothing came before it


# ── Subscriptions ───────────────────────────────────────────────────────────

def test_subscribe_keeps_well_formed_symbols_and_drops_the_rest(client, user):
    with price_stream(client, token_of(user)) as ws:
        confirmed = subscribe(
            ws, " btcusdt ", "ETHUSDT", "ETHUSDT", "bad-symbol!", "BTC/USDT", "X", "A" * 25, "", 42, None,
            ["SOLUSDT"], {"symbol": "SOLUSDT"}, "1INCHUSDT",
        )

        # Trimmed, upper-cased, once each; 2 to 24 letters and digits.
        assert confirmed == ["BTCUSDT", "ETHUSDT", "1INCHUSDT"]
        (connection_id,) = price_manager.connections
        assert price_manager.connection_subscriptions[connection_id] == {"BTCUSDT", "ETHUSDT", "1INCHUSDT"}
        assert set(price_manager.symbol_connections) == {"BTCUSDT", "ETHUSDT", "1INCHUSDT"}


@pytest.mark.parametrize("symbols", ["BTCUSDT", {"BTCUSDT": True}, 7, None, True],
                         ids=["a-string", "an-object", "a-number", "null", "a-boolean"])
def test_subscribe_with_something_that_is_not_a_list_subscribes_to_nothing(client, user, symbols):
    with price_stream(client, token_of(user)) as ws:
        ws.send_json({"type": "subscribe", "symbols": symbols})

        assert receive(ws) == {"type": "subscription_confirmed", "symbols": []}
        assert price_manager.symbol_connections == {}


def test_subscribe_without_symbols_subscribes_to_nothing(client, user):
    with price_stream(client, token_of(user)) as ws:
        ws.send_json({"type": "subscribe"})

        assert receive(ws) == {"type": "subscription_confirmed", "symbols": []}


def test_a_socket_holds_at_most_a_hundred_subscriptions(client, db, user):
    holding(db, user, "BTC", "1", "50000")  # one is taken by the portfolio

    with price_stream(client, token_of(user)) as ws:
        wanted = [f"COIN{n:03d}USDT" for n in range(120)]

        confirmed = subscribe(ws, *wanted)

        assert confirmed == wanted[:99]  # 99 more fit; the other 21 are left out, not an error
        (connection_id,) = price_manager.connections
        assert len(price_manager.connection_subscriptions[connection_id]) == 100
        # Asking again for ones it already has still confirms them; new ones still do not fit.
        assert subscribe(ws, "BTCUSDT", "COIN000USDT", "COIN119USDT") == ["BTCUSDT", "COIN000USDT"]


def test_unsubscribe_drops_some_symbols_and_then_all_of_them(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT", "ETHUSDT", "SOLUSDT")

        assert unsubscribe(ws, "ETHUSDT") == ["ETHUSDT"]

        assert subscriptions_of(ws) == {"BTCUSDT", "SOLUSDT"}
        assert set(price_manager.symbol_connections) == {"BTCUSDT", "SOLUSDT"}

        assert unsubscribe(ws, "SOLUSDT", "BTCUSDT") == ["SOLUSDT", "BTCUSDT"]

        assert subscriptions_of(ws) == set()
        assert price_manager.symbol_connections == {}  # no empty entry is left behind per symbol
        assert ping(ws) == {"type": "pong"}  # the socket itself stays open
        # Subscribing adds to the set (it never replaced it), so what was dropped can be taken again.
        assert subscribe(ws, "BTCUSDT") == ["BTCUSDT"] and subscribe(ws, "ETHUSDT") == ["ETHUSDT"]
        assert subscriptions_of(ws) == {"BTCUSDT", "ETHUSDT"}


def test_unsubscribe_normalises_symbols_as_subscribe_does_and_drops_the_rest(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT", "ETHUSDT", "1INCHUSDT", "SOLUSDT")

        confirmed = unsubscribe(
            ws, " btcusdt ", "ETHUSDT", "ETHUSDT", "bad-symbol!", "BTC/USDT", "X", "A" * 25, "", 42, None,
            ["SOLUSDT"], {"symbol": "SOLUSDT"}, "1inchusdt",
        )

        # Trimmed, upper-cased, once each; the malformed ones are left out, not an error.
        assert confirmed == ["BTCUSDT", "ETHUSDT", "1INCHUSDT"]
        assert subscriptions_of(ws) == {"SOLUSDT"}  # naming it inside a list or an object did not drop it


def test_unsubscribing_from_something_not_subscribed_is_not_an_error(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")

        # Confirmed all the same: the socket is not subscribed to them, which is what was asked for.
        assert unsubscribe(ws, "DOGEUSDT", "BTCUSDT", "ETHUSDT") == ["DOGEUSDT", "BTCUSDT", "ETHUSDT"]
        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]  # twice

        assert subscriptions_of(ws) == set() and price_manager.symbol_connections == {}


def test_unsubscribe_before_any_subscribe(client, user):
    with price_stream(client, token_of(user)) as ws:
        assert ws.hello["subscribed_symbols"] == []

        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]
        assert unsubscribe(ws) == []

        assert subscriptions_of(ws) == set() and price_manager.symbol_connections == {}
        assert subscribe(ws, "BTCUSDT") == ["BTCUSDT"]  # and it did not block a later subscribe


@pytest.mark.parametrize("symbols", ["BTCUSDT", {"BTCUSDT": True}, 7, None, True],
                         ids=["a-string", "an-object", "a-number", "null", "a-boolean"])
def test_unsubscribe_with_something_that_is_not_a_list_drops_nothing(client, user, symbols):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")

        ws.send_json({"type": "unsubscribe", "symbols": symbols})

        assert receive(ws) == {"type": "unsubscription_confirmed", "symbols": []}
        assert subscriptions_of(ws) == {"BTCUSDT"}


def test_unsubscribe_without_symbols_drops_nothing(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")

        ws.send_json({"type": "unsubscribe"})  # not "everything": there is no wildcard

        assert receive(ws) == {"type": "unsubscription_confirmed", "symbols": []}
        assert subscriptions_of(ws) == {"BTCUSDT"}


def test_unsubscribing_makes_room_under_the_subscription_cap(client, user):
    with price_stream(client, token_of(user)) as ws:
        wanted = [f"COIN{n:03d}USDT" for n in range(100)]
        assert subscribe(ws, *wanted) == wanted
        assert subscribe(ws, "BTCUSDT") == []  # full

        assert unsubscribe(ws, "COIN000USDT", "COIN001USDT") == ["COIN000USDT", "COIN001USDT"]

        assert subscribe(ws, "BTCUSDT", "ETHUSDT", "SOLUSDT") == ["BTCUSDT", "ETHUSDT"]  # two fit again
        assert len(subscriptions_of(ws)) == 100


def test_unsubscribe_counts_against_the_message_rate(client, redis, user, limits):
    limits(WS_MESSAGE_BURST=3, WS_MESSAGE_RATE_PER_SECOND=0.1)

    with price_stream(client, token_of(user)) as ws:
        assert subscribe(ws, "BTCUSDT") == ["BTCUSDT"]
        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]
        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]  # the burst allowance is used up

        ws.send_json({"type": "unsubscribe", "symbols": ["BTCUSDT"]})

        assert close_frame(ws) == (POLICY, "Message rate exceeded")
        eventually(lambda: slots(redis, f"conns:user:{user.id}") == 0, "its slot being released")
        assert price_manager.connections == {}


def test_an_oversized_unsubscribe_closes_the_socket_and_is_not_acted_on(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")
        connection_id = ws.connection_id
        dropped = []
        unsubscribe_ = price_manager.unsubscribe
        price_manager.unsubscribe = lambda *args: dropped.append(args) or unsubscribe_(*args)
        try:
            ws.send_text(json.dumps({"type": "unsubscribe", "symbols": ["BTCUSDT"], "padding": "x" * 16_384}))

            assert close_frame(ws) == (TOO_BIG, "Message too big")
        finally:
            price_manager.unsubscribe = unsubscribe_
    assert dropped == [] and connection_id not in price_manager.connections


def test_subscriptions_end_with_the_socket(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")
        assert set(price_manager.symbol_connections) == {"BTCUSDT"}
        hang_up(ws)

    assert price_manager.symbol_connections == {} and price_manager.connection_subscriptions == {}
    assert price_manager.outboxes == {}


def test_normalize_symbols():
    assert rt.normalize_symbols(["btcusdt", "BTCUSDT", " ethusdt"]) == ["BTCUSDT", "ETHUSDT"]
    assert rt.normalize_symbols(("solusdt",)) == ["SOLUSDT"]
    assert rt.normalize_symbols(["A", "AB", "A" * 24, "A" * 25]) == ["AB", "A" * 24]
    assert rt.normalize_symbols(["BTC-USDT", "BTC USDT", "BTCUSDT;DROP", "ΒTCUSDT", "btc\nusdt"]) == []
    assert rt.normalize_symbols("BTCUSDT") == [] and rt.normalize_symbols(None) == []


# ── Which ticks reach which socket ──────────────────────────────────────────

def test_a_tick_reaches_the_sockets_subscribed_to_its_symbol_and_no_others(client, redis, user, other_user):
    with price_stream(client, token_of(user)) as wants_btc, \
            price_stream(client, token_of(other_user)) as wants_eth, \
            price_stream(client, token_of(other_user)) as wants_nothing:
        subscribe(wants_btc, "BTCUSDT")
        subscribe(wants_eth, "ETHUSDT")
        wait_until_live(redis)

        publish(redis, "BTCUSDT", "50000.5")
        publish(redis, "ETHUSDT", "3000.25")

        assert receive(wants_btc) == {
            "type": "price_update",
            "data": {"symbol": "BTCUSDT", "price": 50000.5, "timestamp": "2026-06-01T12:00:00+00:00"},
        }
        assert receive(wants_eth) == {
            "type": "price_update",
            "data": {"symbol": "ETHUSDT", "price": 3000.25, "timestamp": "2026-06-01T12:00:00+00:00"},
        }
        # Both ticks have been fanned out by now; nothing else is on its way to anybody.
        for ws in (wants_btc, wants_eth, wants_nothing):
            assert ping(ws) == {"type": "pong"}
        assert silent(wants_nothing, 0.2) and silent(wants_btc, 0.1) and silent(wants_eth, 0.1)


def test_the_portfolio_is_streamed_without_asking(client, db, redis, user, other_user):
    holding(db, user, "BTC", "1", "50000")

    with price_stream(client, token_of(user)) as holder, price_stream(client, token_of(other_user)) as bystander:
        wait_until_live(redis)

        publish(redis, "BTCUSDT", "51000")

        assert receive(holder)["data"] == {
            "symbol": "BTCUSDT", "price": 51000.0, "timestamp": "2026-06-01T12:00:00+00:00",
        }
        assert ping(bystander) == {"type": "pong"} and silent(bystander, 0.2)


def test_two_sockets_of_one_user_have_their_own_subscriptions(client, redis, user):
    token = token_of(user)

    with price_stream(client, token) as first_tab, price_stream(client, token) as second_tab:
        subscribe(first_tab, "BTCUSDT")
        subscribe(second_tab, "ETHUSDT", "BTCUSDT")
        wait_until_live(redis)

        publish(redis, "ETHUSDT", "3000")
        publish(redis, "BTCUSDT", "50000")

        assert receive(second_tab)["data"]["symbol"] == "ETHUSDT"
        assert receive(second_tab)["data"]["symbol"] == "BTCUSDT"
        assert receive(first_tab)["data"]["symbol"] == "BTCUSDT"  # its first message: ETH never came here
        assert ping(first_tab) == {"type": "pong"}


def test_ticks_for_an_unsubscribed_symbol_stop_and_the_others_continue(client, redis, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT", "ETHUSDT")
        wait_until_live(redis)
        publish(redis, "BTCUSDT", "50000")
        assert receive(ws)["data"] == {"symbol": "BTCUSDT", "price": 50000.0, "timestamp": "2026-06-01T12:00:00+00:00"}

        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]
        publish(redis, "BTCUSDT", "50001")
        publish(redis, "ETHUSDT", "3000")
        publish(redis, "BTCUSDT", "50002")

        assert receive(ws)["data"]["symbol"] == "ETHUSDT"  # the next thing to arrive: no BTC before it
        assert ping(ws) == {"type": "pong"} and silent(ws, 0.2)  # and none after it

        # Subscribed again, the stream for it resumes with what is published from then on.
        assert subscribe(ws, "BTCUSDT") == ["BTCUSDT"]
        publish(redis, "BTCUSDT", "50003")
        assert receive(ws)["data"]["price"] == 50003.0


def test_a_price_still_waiting_to_be_sent_is_dropped_by_unsubscribe(client, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT", "ETHUSDT")

        async def queue_then_unsubscribe():
            # On the event loop, with no chance for the sender task to run in between:
            # both prices are in the outbox when BTC is dropped.
            for symbol, price in (("BTCUSDT", 50000.0), ("ETHUSDT", 3000.0)):
                price_manager._queue_price_update(symbol, {"symbol": symbol, "price": price, "timestamp": "t"})
            return price_manager.unsubscribe(ws.connection_id, ["BTCUSDT"])

        assert client.portal.call(queue_then_unsubscribe) == ["BTCUSDT"]

        assert receive(ws)["data"]["symbol"] == "ETHUSDT"
        assert ping(ws) == {"type": "pong"}


def test_unsubscribing_on_one_socket_leaves_the_users_other_sockets_alone(client, redis, user):
    token = token_of(user)

    with price_stream(client, token) as first_tab, price_stream(client, token) as second_tab:
        subscribe(first_tab, "BTCUSDT", "ETHUSDT")
        subscribe(second_tab, "BTCUSDT", "ETHUSDT")
        wait_until_live(redis)

        assert unsubscribe(first_tab, "BTCUSDT", "ETHUSDT") == ["BTCUSDT", "ETHUSDT"]

        assert subscriptions_of(first_tab) == set()
        assert subscriptions_of(second_tab) == {"BTCUSDT", "ETHUSDT"}
        publish(redis, "BTCUSDT", "50000")
        publish(redis, "ETHUSDT", "3000")
        assert receive(second_tab)["data"]["symbol"] == "BTCUSDT"
        assert receive(second_tab)["data"]["symbol"] == "ETHUSDT"
        assert ping(first_tab) == {"type": "pong"} and silent(first_tab, 0.2)
        # What the status endpoint reports for the user follows: still both, through the other tab ...
        assert client.get(f"{URL}/status", headers=user.headers).json()["status"]["user_subscriptions"] == 2
        # ... until that one lets go of one as well.
        assert unsubscribe(second_tab, "ETHUSDT") == ["ETHUSDT"]
        assert client.get(f"{URL}/status", headers=user.headers).json()["status"]["user_subscriptions"] == 1


def test_a_portfolio_symbol_can_be_unsubscribed_and_portfolio_watch_brings_it_back(client, db, redis, user):
    holding(db, user, "BTC", "1", "50000")
    holding(db, user, "ETH", "2", "3000")
    token = token_of(user)

    with price_stream(client, token) as ws, price_stream(client, token) as other_tab:
        assert ws.hello["subscribed_symbols"] == ["BTCUSDT", "ETHUSDT"]  # streamed without asking
        wait_until_live(redis)

        # A portfolio symbol is an ordinary subscription once the socket is open.
        assert unsubscribe(ws, "BTCUSDT") == ["BTCUSDT"]

        assert subscriptions_of(ws) == {"ETHUSDT"} and subscriptions_of(other_tab) == {"BTCUSDT", "ETHUSDT"}
        publish(redis, "BTCUSDT", "51000")
        publish(redis, "ETHUSDT", "3100")
        assert receive(ws)["data"]["symbol"] == "ETHUSDT"  # BTC, published first, did not come
        assert receive(other_tab)["data"]["symbol"] == "BTCUSDT"
        assert receive(other_tab)["data"]["symbol"] == "ETHUSDT"

        # Asking for the portfolio again puts it back on every socket of the user.
        assert client.post("/api/prices/portfolio-watch", headers=user.headers).json()["symbols"] == ["BTCUSDT", "ETHUSDT"]
        assert subscriptions_of(ws) == {"BTCUSDT", "ETHUSDT"}
        publish(redis, "BTCUSDT", "52000")
        assert receive(ws)["data"]["price"] == 52000.0
        assert receive(other_tab)["data"]["price"] == 52000.0

    # And so does a new socket: the choice was that socket's, not the account's.
    with price_stream(client, token) as later:
        assert later.hello["subscribed_symbols"] == ["BTCUSDT", "ETHUSDT"]


def test_ticks_from_before_the_reader_started_are_not_replayed_as_live(client, redis, user):
    publish(redis, "BTCUSDT", "40000")  # hours of backlog wait on the stream for the database writer

    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")
        wait_until_live(redis)

        publish(redis, "BTCUSDT", "50000")

        assert receive(ws)["data"]["price"] == 50000.0  # the stale 40000 was never sent


def test_a_burst_for_one_symbol_is_delivered_as_its_latest_price(client, redis, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT", "ETHUSDT")
        wait_until_live(redis)

        burst = redis.pipeline(transaction=True)  # lands on the stream in one piece
        for symbol, price in [("BTCUSDT", "50000"), ("ETHUSDT", "3000"), ("BTCUSDT", "50001"), ("BTCUSDT", "50002")]:
            burst.xadd(PRICE_TICKS_STREAM, {"data": json.dumps({"symbol": symbol, "price": price})})
        burst.execute()

        updates = [receive(ws)["data"], receive(ws)["data"]]
        assert [(u["symbol"], u["price"]) for u in updates] == [("ETHUSDT", 3000.0), ("BTCUSDT", 50002.0)]
        assert all(u["timestamp"] for u in updates)  # the producer sent none: stamped on arrival
        assert ping(ws) == {"type": "pong"}  # the two superseded prices were dropped, not queued


def test_a_malformed_tick_is_skipped_and_the_stream_goes_on(client, redis, user):
    with price_stream(client, token_of(user)) as ws:
        subscribe(ws, "BTCUSDT")
        wait_until_live(redis)

        redis.xadd(PRICE_TICKS_STREAM, {"data": "not json"})
        redis.xadd(PRICE_TICKS_STREAM, {"data": json.dumps(["BTCUSDT", "1"])})
        redis.xadd(PRICE_TICKS_STREAM, {"something": "else"})
        publish(redis, "BTCUSDT", "not-a-number")
        publish(redis, None, "49000")
        redis.xadd(PRICE_TICKS_STREAM, {"data": json.dumps({"symbol": "BTCUSDT"})})
        publish(redis, "BTCUSDT", "50000")

        assert receive(ws)["data"]["price"] == 50000.0


def test_a_closed_socket_gets_nothing_more_and_the_others_carry_on(client, redis, user, other_user):
    with price_stream(client, token_of(user)) as staying:
        subscribe(staying, "BTCUSDT")
        with price_stream(client, token_of(other_user)) as leaving:
            subscribe(leaving, "BTCUSDT")
            wait_until_live(redis)
            hang_up(leaving, redis)
        assert {len(ids) for ids in price_manager.symbol_connections.values()} == {1}

        publish(redis, "BTCUSDT", "50000")

        assert receive(staying)["data"]["price"] == 50000.0


def test_the_status_endpoint_counts_the_open_sockets(client, redis, user, other_user):
    with price_stream(client, token_of(user)) as mine, price_stream(client, token_of(other_user)):
        subscribe(mine, "BTCUSDT", "ETHUSDT")
        wait_until_live(redis)

        status = client.get(f"{URL}/status", headers=user.headers).json()["status"]

        assert status["active_connections"] == 2 and status["total_connections"] == 2
        assert status["subscribed_users"] == 2 and status["user_subscriptions"] == 2
        assert status["worker"]["listener_running"] is True


def test_portfolio_watch_adds_new_holdings_to_the_sockets_already_open(client, db, redis, user):
    with price_stream(client, token_of(user)) as ws:
        assert ws.hello["subscribed_symbols"] == []
        holding(db, user, "BTC", "1", "50000")  # bought after the socket was opened

        watched = client.post("/api/prices/portfolio-watch", headers=user.headers)

        assert watched.status_code == 200 and watched.json()["symbols"] == ["BTCUSDT"]
        wait_until_live(redis)
        publish(redis, "BTCUSDT", "50000")
        assert receive(ws)["data"]["symbol"] == "BTCUSDT"


# ── Tokens stay out of the log ──────────────────────────────────────────────

def token_parts(token: str) -> list:
    # The whole token, and each of its three parts on its own.
    return [token] + [part for part in token.split(".") if len(part) >= 16]


def test_no_token_is_ever_written_to_the_log(client, user, other_user, caplog, limits):
    limits(WS_MESSAGE_BURST=2, WS_MESSAGE_RATE_PER_SECOND=0.1, WS_RECHECK_SECONDS=0.2,
           WS_MAX_CONNECTIONS_PER_USER=3, WS_MAX_CONNECTIONS_PER_IP=0)
    caplog.set_level(logging.DEBUG)
    account = sign_in(client, user)
    good = account.tokens["access_token"]
    bad = bad_tokens(other_user)
    second = token_of(other_user)
    presented = [good, second] + [token for token in bad.values() if token]

    for via in ("message", "query", "subprotocol"):
        with price_stream(client, good, via) as ws:  # accepted, then closed for flooding
            ws.send_json({"type": "auth", "token": second})
            ws.send_json({"type": "ping"})
            ws.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect):
                for _ in range(3):
                    receive(ws)
        for kind in ("garbage", "tampered", "expired", "another purpose", "unknown user"):
            assert refusal(client, bad[kind], via)[0] == POLICY  # refused
    with price_stream(client, good) as a, price_stream(client, good, "query") as b, \
            price_stream(client, good, "subprotocol") as c:
        assert refusal(client, good, "query") == (POLICY, "Too many connections")  # over the cap
        client.post("/api/auth/logout", headers=account.headers)                   # revoked while open
        for ws in (a, b, c):
            assert close_frame(ws) == (POLICY, "Token has been invalidated")

    logged = caplog.text + "".join(f"{record.getMessage()} {record.args!r}" for record in caplog.records)
    assert "price-stream" in logged and "Rejected" in logged  # the events themselves were logged
    for token in presented:
        for part in token_parts(token):
            assert part not in logged


@pytest.mark.parametrize("logger_name", ["uvicorn", "uvicorn.error", "uvicorn.access"])
def test_the_servers_own_request_lines_lose_the_token(caplog, logger_name):
    caplog.set_level(logging.INFO)
    # Token-shaped, never valid: assembled here so that no whole token sits in
    # the source for secret scanners to report.
    secret = ".".join(
        base64.urlsafe_b64encode(part).rstrip(b"=").decode()
        for part in (b'{"alg":"HS256"}', b'{"sub":"1"}', b"signature")
    )
    assert secret.endswith(".c2lnbmF0dXJl")
    server_log = logging.getLogger(logger_name)

    # The two lines uvicorn writes with the full query string.
    server_log.info('%s - "WebSocket %s" [accepted]', ("203.0.113.7", 51234), f"/api/prices/stream?token={secret}")
    server_log.info('%s - "%s %s HTTP/%s" %d', "203.0.113.7:51234", "GET",
                    f"/api/prices/current?symbols=BTCUSDT&access_token={secret}&x=1", "1.1", 200)
    server_log.info(f'connection rejected: "GET /api/prices/stream?TOKEN={secret}" 403')

    assert secret not in caplog.text and "c2lnbmF0dXJl" not in caplog.text
    lines = [record.getMessage() for record in caplog.records]
    assert lines == [
        '(\'203.0.113.7\', 51234) - "WebSocket /api/prices/stream?token=[redacted]" [accepted]',
        '203.0.113.7:51234 - "GET /api/prices/current?symbols=BTCUSDT&access_token=[redacted]&x=1 HTTP/1.1" 200',
        'connection rejected: "GET /api/prices/stream?TOKEN=[redacted]" 403',
    ]


def test_the_log_filter_is_installed_once_and_leaves_other_lines_alone(caplog):
    caplog.set_level(logging.INFO)
    rt.install_token_log_filter()
    rt.install_token_log_filter()

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, rt.TokenRedactingLogFilter)]
        assert len(filters) == 1, name

    logging.getLogger("uvicorn.error").info("Application startup complete (%s workers, %d tokens)", 4, 12)
    assert caplog.records[-1].getMessage() == "Application startup complete (4 workers, 12 tokens)"
