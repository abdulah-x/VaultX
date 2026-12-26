"""The background worker (app/worker.py): three jobs in one process. The jobs
themselves are replaced here; what is tested is how the worker starts them,
stops them and decides its exit code."""
import asyncio

import pytest

import worker


class Harness:
    """Stand-ins for the three jobs, and the worker's stop event."""

    def __init__(self, monkeypatch):
        self.stop = None
        self.started = []
        self.finished = []
        self.cleanup = []
        self.scheduler_stop_requested = False
        self.scheduler_installed_signals = None
        self.behaviour = {}  # job name -> coroutine function(stop) replacing the default
        harness = self

        def capture_stop(stop):
            harness.stop = stop

        async def job(name, stop):
            harness.started.append(name)
            try:
                if name in harness.behaviour:
                    return await harness.behaviour[name](stop)
                await stop.wait()
            finally:
                harness.finished.append(name)

        class FakeScheduler:
            def __init__(self):
                self._stop = asyncio.Event()

            def request_stop(self):
                harness.scheduler_stop_requested = True
                self._stop.set()

            async def run_forever(self, install_signals=True):
                harness.scheduler_installed_signals = install_signals
                return await job("auto-sync", self._stop)

        async def run_cleanup(steps):
            harness.cleanup = [name for name, _step in steps]

        monkeypatch.setattr(worker, "install_stop_signals", capture_stop)
        monkeypatch.setattr(worker.live_stream, "stream_binance_ticks", lambda stop: job("price-ingest", stop))
        monkeypatch.setattr(worker.stream_writer, "run_stream_writer", lambda stop: job("stream-writer", stop))
        monkeypatch.setattr(worker, "AutoSyncScheduler", FakeScheduler)
        monkeypatch.setattr(worker, "run_cleanup", run_cleanup)

    def run(self, during=None):
        async def main():
            task = asyncio.create_task(worker.run())
            await asyncio.sleep(0.05)  # let the jobs start
            if during is not None:
                await during()
            return await asyncio.wait_for(task, timeout=5)

        return asyncio.run(main())


@pytest.fixture
def harness(monkeypatch):
    return Harness(monkeypatch)


ALL = {"price-ingest", "stream-writer", "auto-sync"}


def test_a_stop_request_stops_all_three_jobs_and_exits_cleanly(harness):
    async def stop():
        assert set(harness.started) == ALL and harness.finished == []
        harness.stop.set()

    assert harness.run(stop) == 0

    assert set(harness.finished) == ALL
    assert harness.scheduler_stop_requested is True
    # The worker owns SIGTERM; the scheduler must not replace its handler.
    assert harness.scheduler_installed_signals is False
    assert harness.cleanup == ["price-ingest heartbeat", "stream-writer heartbeat", "redis", "database"]


@pytest.mark.parametrize("failing", sorted(ALL))
def test_a_job_that_dies_takes_the_worker_down_with_a_failure_code(harness, failing):
    async def crash(stop):
        raise RuntimeError("lost the connection for good")

    harness.behaviour[failing] = crash

    assert harness.run() == 1  # non-zero: the restart policy starts all three again

    assert set(harness.finished) == ALL  # the other two were stopped, not left running
    assert harness.cleanup  # and the connections were still closed


def test_a_job_that_returns_without_being_asked_is_a_failure_too(harness):
    async def give_up(stop):
        return None

    harness.behaviour["stream-writer"] = give_up

    assert harness.run() == 1
    assert set(harness.finished) == ALL


def test_a_job_that_ignores_the_stop_is_abandoned_after_the_timeout(harness, monkeypatch):
    monkeypatch.setattr(worker, "STOP_TIMEOUT_SECONDS", 0.2)

    async def hang(stop):
        await asyncio.sleep(3600)

    harness.behaviour["price-ingest"] = hang

    async def stop():
        harness.stop.set()

    assert harness.run(stop) == 1

    assert set(harness.finished) == ALL  # the hung job was cancelled
    assert harness.cleanup
