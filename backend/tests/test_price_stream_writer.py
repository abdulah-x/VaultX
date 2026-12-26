"""The stream writer's loop (data_pipeline/stream_writer.py): its consumer
group on the `price_ticks` Redis Stream, read -> write -> acknowledge, picking
up what a crashed writer left unacknowledged, and stopping without leaving
anything half-done. (tests/test_price_pipeline.py covers the batch write.)

The loop runs for real against the test Redis and the test database, on the
session TestClient's event loop: the shared async Redis client belongs to one
loop. Only its waits are shortened.
"""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import redis as redis_errors

from core.redis_streams import (
    HEARTBEAT_KEY_PREFIX, PRICE_TICKS_STREAM, PRICE_WRITER_GROUP, STREAM_WRITER_HEARTBEAT, redis_streams,
)
from data_pipeline import stream_writer
from database.models import CurrentPrice, PriceHistory

from tests.support import asset

STREAM, GROUP = PRICE_TICKS_STREAM, PRICE_WRITER_GROUP
T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def quick_writer(monkeypatch):
    """The loop as shipped, with its waits cut from seconds to hundredths."""
    monkeypatch.setattr(stream_writer, "_asset_map", None)  # symbol -> asset id; ids restart with every test
    monkeypatch.setattr(stream_writer, "BLOCK_MS", 50)
    monkeypatch.setattr(stream_writer, "FLUSH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(redis_streams, "_last_heartbeat", {})
    pause = stream_writer.sleep_or_stop

    async def brief_pause(stop, seconds):
        await pause(stop, 0.02)

    monkeypatch.setattr(stream_writer, "sleep_or_stop", brief_pause)


class Writer:
    """`with Writer(client):` runs the loop until the block ends, then stops it
    the way SIGTERM does. `written` is what the run reported."""

    def __init__(self, client):
        self.client = client
        self.written = None

    def __enter__(self):
        async def start():
            self.stop = asyncio.Event()
            self.task = asyncio.create_task(stream_writer.run_stream_writer(stop=self.stop))

        self.client.portal.call(start)
        return self

    def __exit__(self, *exc):
        async def finish():
            self.stop.set()
            try:
                return await asyncio.wait_for(self.task, 10)
            except asyncio.TimeoutError:
                return None

        self.written = self.client.portal.call(finish)
        assert self.written is not None, "the writer did not stop within 10 s of being asked to"


def publish(redis, symbol, price, seconds=0) -> None:
    payload = {"symbol": symbol, "price": price, "timestamp": (T0 + timedelta(seconds=seconds)).isoformat()}
    redis.xadd(STREAM, {"data": json.dumps(payload)})


def stored(db) -> int:
    db.rollback()
    return db.query(PriceHistory).count()


def unacknowledged(redis):
    """Entries delivered to the group and not acknowledged; None while there is no group."""
    try:
        return redis.xpending(STREAM, GROUP)["pending"]
    except redis_errors.ResponseError:
        return None


def eventually(condition, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"{what}: not within {timeout}s")
        time.sleep(0.02)


def claim_at_once(monkeypatch) -> None:
    """Entries qualify for reclaiming after 30 s idle; no test waits that long."""
    claim = redis_streams.claim_stale_pending
    monkeypatch.setattr(
        redis_streams, "claim_stale_pending", lambda consumer, **kwargs: claim(consumer, min_idle_ms=0, **kwargs)
    )


def test_ticks_on_the_stream_are_written_and_acknowledged(client, db, redis):
    btc, eth = asset(db, "BTC"), asset(db, "ETH")
    publish(redis, "BTCUSDT", "50000.12345678", 0)  # already waiting when the writer starts
    publish(redis, "ETHUSDT", "3000", 1)

    with Writer(client) as writer:
        eventually(lambda: stored(db) == 2, "the waiting ticks being written")
        publish(redis, "BTCUSDT", "50100", 2)  # and one that arrives while it runs
        eventually(lambda: stored(db) == 3 and unacknowledged(redis) == 0, "the new tick being written and acknowledged")

    assert writer.written == 3
    rows = db.query(PriceHistory.asset_id, PriceHistory.price_usd, PriceHistory.timestamp).order_by(PriceHistory.timestamp)
    assert [tuple(row) for row in rows] == [
        (btc.id, Decimal("50000.12345678"), T0), (eth.id, Decimal("3000"), T0 + timedelta(seconds=1)),
        (btc.id, Decimal("50100"), T0 + timedelta(seconds=2)),
    ]
    current = {row.asset_id: row.price_usd for row in db.query(CurrentPrice)}
    assert current == {btc.id: Decimal("50100"), eth.id: Decimal("3000")}
    (group,) = redis.xinfo_groups(STREAM)
    assert (group["name"], group["pending"], group["lag"]) == (GROUP, 0, 0)  # nothing delivered-and-unwritten, nothing unread
    assert redis.xlen(STREAM) == 3  # the entries stay on the stream for the WebSocket readers; trimming is the producer's
    beat = int(redis.get(f"{HEARTBEAT_KEY_PREFIX}{STREAM_WRITER_HEARTBEAT}"))
    assert abs(time.time() - beat) < 15  # what /health and the compose healthcheck read


def test_an_idle_writer_still_reports_itself_alive(client, redis):
    with Writer(client) as writer:
        eventually(lambda: redis.exists(f"{HEARTBEAT_KEY_PREFIX}{STREAM_WRITER_HEARTBEAT}") == 1, "the heartbeat")

    assert writer.written == 0
    assert 0 < redis.ttl(f"{HEARTBEAT_KEY_PREFIX}{STREAM_WRITER_HEARTBEAT}") <= 120  # lapses if the process dies


def test_ticks_a_crashed_writer_left_unacknowledged_are_picked_up(client, db, redis, monkeypatch):
    asset(db, "BTC")
    publish(redis, "BTCUSDT", "50000", 0)
    publish(redis, "BTCUSDT", "50100", 1)
    redis.xgroup_create(STREAM, GROUP, id="0")
    redis.xreadgroup(GROUP, "a-writer-that-crashed", {STREAM: ">"}, count=10)  # delivered to it, never written
    assert unacknowledged(redis) == 2

    with Writer(client):
        eventually(lambda: redis.exists(f"{HEARTBEAT_KEY_PREFIX}{STREAM_WRITER_HEARTBEAT}") == 1, "a first pass")
        time.sleep(0.2)
    # Delivered a moment ago: their consumer may still be writing them, so they are left alone.
    assert stored(db) == 0 and unacknowledged(redis) == 2

    claim_at_once(monkeypatch)  # ... half a minute later
    with Writer(client):
        eventually(lambda: stored(db) == 2 and unacknowledged(redis) == 0, "the abandoned ticks being written")

    assert [row.price_usd for row in db.query(PriceHistory).order_by(PriceHistory.timestamp)] == [
        Decimal("50000"), Decimal("50100"),
    ]


def test_a_batch_that_could_not_be_written_is_not_acknowledged_and_is_written_later(
    client, db, redis, monkeypatch, caplog
):
    asset(db, "BTC")
    publish(redis, "BTCUSDT", "50000", 0)
    publish(redis, "BTCUSDT", "50100", 1)
    write = stream_writer._write_batch
    failed = []

    async def database_down_once(entries):
        if not failed:
            failed.append(len(entries))
            raise RuntimeError("the database went away")
        return await write(entries)

    monkeypatch.setattr(stream_writer, "_write_batch", database_down_once)
    monkeypatch.setattr(stream_writer, "CLAIM_INTERVAL_SECONDS", 0.0)
    claim_at_once(monkeypatch)

    with caplog.at_level(logging.ERROR, logger="data_pipeline.stream_writer"):
        with Writer(client):
            eventually(lambda: bool(failed), "the first attempt")
            assert stored(db) == 0 and unacknowledged(redis) == 2  # not acknowledged: Redis still owes them
            eventually(lambda: stored(db) == 2 and unacknowledged(redis) == 0, "the batch being written after all")

    assert failed == [2]
    assert stored(db) == 2  # once each
    errors = [record.getMessage() for record in caplog.records if record.name == "data_pipeline.stream_writer"]
    assert "Stream writer batch failed: the database went away" in errors


def test_the_consumer_group_is_recreated_when_redis_lost_its_data(client, db, redis):
    asset(db, "BTC")

    with Writer(client) as writer:
        eventually(lambda: unacknowledged(redis) == 0, "the writer creating its group")
        redis.delete(STREAM)  # Redis was restarted without its data: the stream and the group are gone
        publish(redis, "BTCUSDT", "50000", 0)
        eventually(lambda: stored(db) == 1 and unacknowledged(redis) == 0, "the tick being written after the loss")

    assert writer.written == 1


def test_stopping_finishes_the_batch_in_hand_and_the_next_run_carries_on(client, db, redis, monkeypatch):
    monkeypatch.setattr(stream_writer, "BATCH_COUNT", 10)
    monkeypatch.setattr(stream_writer, "MAX_BATCH_ENTRIES", 10)  # forty ticks are four batches
    asset(db, "BTC")
    for second in range(40):
        publish(redis, "BTCUSDT", str(50000 + second), second)

    with Writer(client) as first:
        eventually(lambda: stored(db) >= 10, "the first batch")  # ... and it is asked to stop while more is waiting

    # Whatever it had read is written and acknowledged; the rest was never taken off the stream.
    assert first.written == stored(db) and first.written % 10 == 0
    assert unacknowledged(redis) == 0

    with Writer(client) as second:
        eventually(lambda: stored(db) == 40 and unacknowledged(redis) == 0, "the rest being written")

    assert first.written + second.written == 40
    assert db.query(PriceHistory.timestamp).distinct().count() == 40  # every tick once
    assert db.query(CurrentPrice).one().price_usd == Decimal("50039")
