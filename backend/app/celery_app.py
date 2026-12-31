"""Celery application.

Reliability settings matter for the kill-a-worker demo:
- acks_late: a page job is acknowledged only after it finishes, so a worker that dies
  mid-page leaves the message unacknowledged.
- visibility_timeout: Redis hands unacknowledged messages to another worker after this
  many seconds (kept just above the hard task time limit).
- prefetch_multiplier=1: a worker holds at most one job it is not yet running, so work
  spreads evenly when workers are added.
"""

from celery import Celery
from celery.signals import celeryd_init

from .config import REDIS_URL
from .workspace import protect_secrets

PRIORITIES = list(range(10))  # 0 is served first

celery_app = Celery("a11ypilot", broker=REDIS_URL, backend=None, include=["app.tasks"])
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    # Redis keeps one list per priority step and workers read the lists in order (tasks.priority).
    # Look for jobs of dead workers every 10 s; by default it is every 100 s, so recovery took up to 2 minutes.
    broker_transport_options={"visibility_timeout": 40, "unacked_restore_throttle": 1, "priority_steps": PRIORITIES},
    task_soft_time_limit=30,
    task_time_limit=35,
    task_default_queue="pages",
    broker_connection_retry_on_startup=True,
    worker_hijack_root_logger=False,
    task_routes={"remediate": {"queue": "remediate"}},
    beat_schedule={"reap-stale-pages": {"task": "reap_stale_pages", "schedule": 30.0}},
)


@celeryd_init.connect
def _protect_secrets(**_) -> None:
    # Before the pool and the scheduler fork, so every worker process inherits it.
    protect_secrets()
