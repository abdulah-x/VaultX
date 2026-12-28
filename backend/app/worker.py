"""The background worker: every always-on job of the backend in one process.

    python -m worker        (PYTHONPATH=/app/app; the `worker` service in docker-compose.yml)

It runs three jobs on one event loop:

    price ingest    Binance WebSocket -> Redis Stream     (data_pipeline/live_stream.py)
    stream writer   Redis Stream -> TimescaleDB           (data_pipeline/stream_writer.py)
    auto-sync       scheduled Binance sync and backups    (services/scheduler/auto_sync.py)

They used to be three containers of the same image. They are light, mostly
waiting on the network, and none of them may ever have a second copy running,
so one container is enough. Each job still runs on its own as before
(`python -m data_pipeline.live_stream` and so on), which is how to split them
again should one of them outgrow the others.

All or nothing: if one job ends for any reason other than a stop request, the
others are asked to stop and the process exits non-zero, so the container's
restart policy brings all three back. Every job writes its own heartbeat, and
`/health` and the container healthcheck read all three, so a job that hangs
without ending is visible too.

Never start two workers: two price producers would store every tick twice.
"""
import asyncio
import logging
import os
import sys

from core.deployment import check_deployment
from core.redis_streams import redis_streams
from data_pipeline import live_stream, stream_writer
from data_pipeline.shutdown import install_stop_signals, run_cleanup
from database.connection import engine
from services.scheduler.auto_sync import AutoSyncScheduler

logger = logging.getLogger("worker")

# After a stop request the price jobs finish within a second or two and the
# scheduler within its own grace period; this is the ceiling for all of them
# together, inside the container's stop_grace_period.
STOP_TIMEOUT_SECONDS = 15.0


async def run() -> int:
    """Run the three jobs until SIGTERM/SIGINT. Returns the process exit code."""
    stop = asyncio.Event()
    install_stop_signals(stop)
    scheduler = AutoSyncScheduler()

    jobs = {
        "price-ingest": asyncio.create_task(live_stream.stream_binance_ticks(stop)),
        "stream-writer": asyncio.create_task(stream_writer.run_stream_writer(stop=stop)),
        # The worker owns the signal handlers and passes the stop on below.
        "auto-sync": asyncio.create_task(scheduler.run_forever(install_signals=False)),
    }
    logger.info("Worker started: %s", ", ".join(jobs))

    stop_wait = asyncio.create_task(stop.wait())
    await asyncio.wait({stop_wait, *jobs.values()}, return_when=asyncio.FIRST_COMPLETED)
    stop_wait.cancel()

    exit_code = 0
    if not stop.is_set():
        # A job ended by itself. That is never expected: take the others down
        # and let the restart policy start everything again.
        exit_code = 1
        for name, task in jobs.items():
            if task.done():
                error = None if task.cancelled() else task.exception()
                logger.error("%s ended unexpectedly%s; stopping the worker", name, f": {error!r}" if error else "")
        stop.set()
    scheduler.request_stop()

    _done, still_running = await asyncio.wait(jobs.values(), timeout=STOP_TIMEOUT_SECONDS)
    for name, task in jobs.items():
        if task in still_running:
            logger.warning("%s did not stop within %.0fs and is abandoned", name, STOP_TIMEOUT_SECONDS)
            task.cancel()
            exit_code = exit_code or 1
        elif not task.cancelled() and task.exception() is not None and exit_code == 0:
            logger.error("%s failed while stopping: %r", name, task.exception())
            exit_code = 1
    if still_running:
        await asyncio.wait(still_running, timeout=1.0)

    async def dispose_engine() -> None:
        engine.dispose()

    await run_cleanup([
        ("price-ingest heartbeat", lambda: redis_streams.clear_heartbeat(live_stream.HEARTBEAT_NAME)),
        ("stream-writer heartbeat", lambda: redis_streams.clear_heartbeat(stream_writer.HEARTBEAT_NAME)),
        ("redis", redis_streams.close),
        ("database", dispose_engine),
    ])
    logger.info("Worker stopped%s", "" if exit_code == 0 else " (exit code %d)" % exit_code)
    return exit_code


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    check_deployment()
    exit_code = asyncio.run(run())
    # Leave at once, as each job does when run alone: an abandoned sync run can
    # leave a thread blocked in a call that a normal exit would wait for.
    logging.shutdown()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(exit_code)


if __name__ == "__main__":
    main()
