"""Background APScheduler runner for periodic transfer reconciliation."""

import logging

from apscheduler.schedulers.background import BackgroundScheduler

from app.adapters.payments_paystack import PaystackPaymentProvider
from app.core.config import settings
from app.core.database import SessionLocal
from app.services.reconciliation import reconcile_pending_transfers

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None


def _run_reconciliation_job() -> None:
    db = SessionLocal()
    try:
        provider = PaystackPaymentProvider()
        summary = reconcile_pending_transfers(db, payment_provider=provider)
        if summary.checked > 0:
            logger.info(
                "Reconciled %d transfers (settled=%d, retried=%d, reversed=%d, pending=%d, errors=%d)",
                summary.checked,
                summary.settled,
                summary.retried,
                summary.reversed,
                summary.still_pending,
                summary.errors,
            )
    except Exception:
        logger.exception("Transfer reconciliation job failed.")
    finally:
        db.close()


def start_scheduler() -> None:
    global _scheduler
    if not settings.SCHEDULER_ENABLED:
        return
    if _scheduler is not None and _scheduler.running:
        return

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        _run_reconciliation_job,
        trigger="interval",
        seconds=settings.RECONCILIATION_INTERVAL_SECONDS,
        id="reconcile_pending_transfers",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "Started background scheduler (reconciliation every %ds).",
        settings.RECONCILIATION_INTERVAL_SECONDS,
    )


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        if _scheduler.running:
            _scheduler.shutdown(wait=False)
        _scheduler = None
