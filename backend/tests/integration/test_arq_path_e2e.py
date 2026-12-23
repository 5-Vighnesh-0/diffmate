"""Regression (VM-2, VM-15): with QUEUE_BACKEND unset, a signed webhook still goes through a real
arq worker (real Redis, real Postgres) to one PR comment. GitHub and the LLM are faked."""

import os

import pytest
from arq import Worker, create_pool
from arq.connections import RedisSettings
from sqlalchemy import select

from app.api.deps import get_redis
from app.core.config import get_settings
from app.db.models import Run
from app.queue.worker import JOB_TIMEOUT_SECONDS, WorkerSettings
from tests.integration.test_pipeline import SHA, FakeLLM, ctx, finding
from tests.integration.test_vercel_queue_e2e import pr_event, webhook

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture
async def pool():
    try:
        p = await create_pool(RedisSettings.from_dsn(TEST_REDIS_URL), retry=0)
    except Exception:
        pytest.skip("Redis not running; set TEST_REDIS_URL")
    await p.flushdb()
    yield p
    await p.flushdb()
    await p.aclose()


async def test_the_arq_path_still_reviews_a_commit_once(
    app, client, sessionmaker, pool, monkeypatch
):
    monkeypatch.setattr(get_settings(), "queue_backend", "arq")  # what render.yaml/compose get
    app.dependency_overrides[get_redis] = lambda: pool
    llm = FakeLLM([("submit_findings", {"findings": [finding(2, 0.9)]})] * 2)
    reviews = []

    async def startup(c):
        c |= ctx(sessionmaker, llm, reviews)
        c["redis"] = pool  # the arq worker's own pool, as in production

    first = await webhook(client, pr_event(), "d-1")
    dup = await webhook(client, pr_event(action="reopened"), "d-2")
    assert (first.status_code, dup.json()) == (202, {"status": "duplicate"})
    assert await pool.keys("review:*") == []  # arq's job id, not a SET NX key

    worker = Worker(
        functions=WorkerSettings.functions,
        redis_pool=pool,
        burst=True,
        on_startup=startup,
        job_timeout=WorkerSettings.job_timeout,
        max_jobs=WorkerSettings.max_jobs,
        keep_result=WorkerSettings.keep_result,
        poll_delay=0.05,
    )
    await worker.main()

    assert (worker.jobs_complete, worker.jobs_failed, worker.jobs_retried) == (1, 0, 0)
    assert len(reviews) == 1 and llm.calls == 1
    async with sessionmaker() as s:
        [run] = (await s.execute(select(Run))).scalars().all()
    assert (run.commit_sha, run.status) == (SHA, "done")
    assert WorkerSettings.job_timeout == JOB_TIMEOUT_SECONDS == 300
