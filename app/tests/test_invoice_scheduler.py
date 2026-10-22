"""Shutdown lets a running invoice run finish, within a bounded wait."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import pytest
from apscheduler.schedulers.base import STATE_STOPPED

from apps.billing import scheduler as invoice_scheduler

JOB_ID = "issue-jalali-monthly-invoices"


@pytest.fixture(autouse=True)
def _scheduler_logger_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings.config_logger() disables loggers that already exist; in
    # production uvicorn's log config re-enables them when main.py starts.
    monkeypatch.setattr(invoice_scheduler.logger, "disabled", False)


class _SlowIssuer:
    """Stand-in for issue_monthly_invoices that takes `seconds` to finish."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.started = asyncio.Event()
        self.finished = False
        self.cancelled = False

    async def __call__(self, **_kwargs: object) -> dict:
        self.started.set()
        try:
            await asyncio.sleep(self.seconds)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        self.finished = True
        return {"issued": 1, "skipped": 0, "period_jalali": "1405-08"}


async def _start_invoice_run(
    monkeypatch: pytest.MonkeyPatch, seconds: float
) -> tuple[object, _SlowIssuer]:
    issuer = _SlowIssuer(seconds)
    monkeypatch.setattr(invoice_scheduler, "issue_monthly_invoices", issuer)
    scheduler = invoice_scheduler.create_invoice_scheduler()
    scheduler.start()
    scheduler.modify_job(JOB_ID, next_run_time=datetime.now(invoice_scheduler.TEHRAN))
    await asyncio.wait_for(issuer.started.wait(), timeout=5)
    return scheduler, issuer


async def test_stop_waits_for_running_invoice_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    scheduler, issuer = await _start_invoice_run(monkeypatch, seconds=0.3)

    with caplog.at_level(logging.INFO, logger=invoice_scheduler.__name__):
        await invoice_scheduler.stop_invoice_scheduler(scheduler, wait_seconds=5)

    assert issuer.finished
    assert not issuer.cancelled
    assert scheduler.state == STATE_STOPPED
    assert "invoice.issue.complete issued=1" in caplog.text
    assert not invoice_scheduler._running_invoice_runs


async def test_stop_cancels_run_after_timeout_and_logs_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    scheduler, issuer = await _start_invoice_run(monkeypatch, seconds=30)

    with caplog.at_level(logging.INFO, logger=invoice_scheduler.__name__):
        await invoice_scheduler.stop_invoice_scheduler(scheduler, wait_seconds=0.2)
        await asyncio.sleep(0.05)  # let the cancellation reach the run

    assert issuer.cancelled
    assert not issuer.finished
    assert scheduler.state == STATE_STOPPED
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("waited up to 0.2s" in r.getMessage() for r in errors)
    assert not invoice_scheduler._running_invoice_runs


async def test_stop_waits_for_run_submitted_in_the_same_iteration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issuer = _SlowIssuer(0.3)
    monkeypatch.setattr(invoice_scheduler, "issue_monthly_invoices", issuer)
    scheduler = invoice_scheduler.create_invoice_scheduler()
    scheduler.start()
    # The cron fires right as shutdown begins: the executor has created the
    # run's task, but the task has not run yet when the stop starts.
    executor = scheduler._lookup_executor("default")
    executor.submit_job(
        scheduler.get_job(JOB_ID), [datetime.now(invoice_scheduler.TEHRAN)]
    )

    await invoice_scheduler.stop_invoice_scheduler(scheduler, wait_seconds=5)

    assert issuer.finished
    assert not issuer.cancelled
    assert scheduler.state == STATE_STOPPED
    assert not invoice_scheduler._running_invoice_runs


async def test_cancelled_stop_still_shuts_down_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    scheduler, issuer = await _start_invoice_run(monkeypatch, seconds=30)

    with caplog.at_level(logging.INFO, logger=invoice_scheduler.__name__):
        stop = asyncio.create_task(
            invoice_scheduler.stop_invoice_scheduler(scheduler, wait_seconds=30)
        )
        await asyncio.sleep(0.1)  # stop is now waiting for the run
        # A forced exit cancels the lifespan teardown mid-wait.
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stop
        await asyncio.sleep(0.05)  # let the deferred shutdown cancel the run

    assert scheduler.state == STATE_STOPPED
    assert issuer.cancelled
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("still running at shutdown" in r.getMessage() for r in errors)
    assert not invoice_scheduler._running_invoice_runs


async def test_stop_without_running_run_is_immediate() -> None:
    scheduler = invoice_scheduler.create_invoice_scheduler()
    scheduler.start()

    await asyncio.wait_for(
        invoice_scheduler.stop_invoice_scheduler(scheduler, wait_seconds=30), timeout=1
    )

    assert scheduler.state == STATE_STOPPED


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, invoice_scheduler.DEFAULT_SHUTDOWN_WAIT_SECONDS),
        ("12", 12.0),
        ("0", 0.0),
        ("-1", invoice_scheduler.DEFAULT_SHUTDOWN_WAIT_SECONDS),
        ("soon", invoice_scheduler.DEFAULT_SHUTDOWN_WAIT_SECONDS),
    ],
)
def test_shutdown_wait_seconds(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    if raw is None:
        monkeypatch.delenv("INVOICE_SCHEDULER_SHUTDOWN_SECONDS", raising=False)
    else:
        monkeypatch.setenv("INVOICE_SCHEDULER_SHUTDOWN_SECONDS", raw)

    assert invoice_scheduler.shutdown_wait_seconds() == expected
