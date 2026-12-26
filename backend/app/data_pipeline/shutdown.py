"""
Clean shutdown for the pipeline jobs (price ingest, stream writer) and worker.py.

Both run as PID 1 of their container (`python -m data_pipeline...` is the
compose entrypoint, no shell in between). PID 1 is special: the kernel only
delivers a signal to it if the process installed a handler for that signal,
so without one `docker stop` waited out its grace period and then SIGKILLed
the process (exit 137) in the middle of whatever it was doing. With the
handler below SIGTERM/SIGINT set an event, the main loop finishes the piece of
work it has in hand, and the process exits 0.
"""
import asyncio
import logging
import signal
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)
# Each clean-up step (closing a socket, a pool) gets this long. They are best
# effort: the work that matters was finished before they run.
CLEANUP_STEP_TIMEOUT_SECONDS = 2.0


def install_stop_signals(stop: asyncio.Event) -> None:
    """Make SIGTERM and SIGINT set `stop`. Call from inside the running loop."""
    loop = asyncio.get_running_loop()

    def _request_stop(signame: str) -> None:
        if stop.is_set():
            return
        logger.info("Received %s, shutting down", signame)
        stop.set()

    for sig in STOP_SIGNALS:
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except (NotImplementedError, RuntimeError, ValueError):
            # Event loops without signal support (Windows): fall back to a
            # plain handler that hands over to the loop thread.
            try:
                signal.signal(
                    sig, lambda signum, _frame: loop.call_soon_threadsafe(
                        _request_stop, signal.Signals(signum).name
                    )
                )
            except (ValueError, OSError):
                logger.warning("Could not install a handler for %s", sig.name)


async def sleep_or_stop(stop: asyncio.Event, seconds: float) -> bool:
    """Sleep up to `seconds`, returning early (True) once `stop` is set."""
    if seconds <= 0:
        return stop.is_set()
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return False
    return True


async def run_cleanup(steps: list[tuple[str, Callable[[], Awaitable[None]]]]) -> None:
    """Run each named clean-up step, bounded and isolated from the others."""
    for name, step in steps:
        try:
            await asyncio.wait_for(step(), timeout=CLEANUP_STEP_TIMEOUT_SECONDS)
        except Exception as e:  # incl. the timeout
            logger.warning("Shutdown step %r did not complete: %s: %s", name, type(e).__name__, e)
