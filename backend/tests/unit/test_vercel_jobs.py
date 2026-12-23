import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import pytest
from arq import Retry
from pydantic import TypeAdapter, ValidationError
from vercel.queue import Message, MessageMetadata, RetryAfter, SanitizedName, get_subscriptions
from vercel.queue.embedded import embedded_queue_service

from app.queue import vercel_jobs
from app.queue.jobs import Job, ReplyJob, ReviewJob, diffmate_jobs

SHA = "a" * 40
KEY = f"review:o/r:7:{SHA}"
REVIEW = ReviewJob(repo="o/r", pr=7, sha=SHA, installation_id=42)
REPLY = ReplyJob(
    repo="o/r",
    pr=7,
    installation_id=42,
    root_id=100,
    reply_id=300,
    body="this is fine",
    diff_hunk="@@ -1 +1 @@",
    user_id=5,
)


class FakeRedis:
    def __init__(self):
        self.keys = {KEY: "1"}

    async def delete(self, key):
        self.keys.pop(key, None)


def ctx(job_try=1):
    return {"job_try": job_try, "redis": FakeRedis()}


@pytest.fixture
def calls(monkeypatch):
    """Fake review_pr and answer_reply; `calls.effect` decides what the review does."""

    class Calls(list):
        effect: Callable[[], Awaitable[None]] | None = None

    seen = Calls()

    async def review_pr(ctx, *args):
        seen.append(("review_pr", ctx["job_try"], args))
        if seen.effect:
            await seen.effect()

    async def answer_reply(ctx, *args):
        seen.append(("answer_reply", ctx["job_try"], args))
        if seen.effect:
            await seen.effect()

    monkeypatch.setattr(vercel_jobs, "review_pr", review_pr)
    monkeypatch.setattr(vercel_jobs, "answer_reply", answer_reply)
    return seen


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "deploy", "repo": "o/r", "pr": 7, "sha": SHA, "installation_id": 1},
        {"kind": "review", "repo": "o/r", "pr": 7, "sha": "not-a-sha", "installation_id": 1},
        {"kind": "review", "repo": "o/r", "pr": 7, "installation_id": 1},  # no SHA
        {"kind": "review", "repo": "a/../../b", "pr": 7, "sha": SHA, "installation_id": 1},
        {"kind": "reply", "repo": "o/r", "pr": 7, "installation_id": 1, "root_id": 1},
        {**REPLY.model_dump(), "body": "x" * 2001},
    ],
)
def test_the_payload_is_validated_again_on_receipt(bad):
    with pytest.raises(ValidationError):
        TypeAdapter(Job).validate_python(bad)


def test_one_subscriber_runs_jobs_one_at_a_time_with_three_attempts():
    [sub] = [s for s in get_subscriptions() if s.topic == "diffmate-jobs"]

    assert (sub.consumer_group, sub.max_concurrency, sub.max_attempts) == ("jobs", 1, 3)


async def test_a_finished_review_releases_its_dedupe_key(calls):
    c = ctx()

    await vercel_jobs.handle(c, REVIEW)

    assert calls == [("review_pr", 1, ("o/r", 7, SHA, 42))]
    assert c["redis"].keys == {}


async def test_a_reply_job_goes_to_answer_reply(calls):
    await vercel_jobs.handle(ctx(), REPLY)

    assert calls == [("answer_reply", 1, ("o/r", 7, 42, 100, "this is fine", "@@ -1 +1 @@", 5))]


async def test_an_arq_retry_becomes_retry_after_with_the_same_delay_and_keeps_the_key(calls):
    async def github_hiccup():
        raise Retry(defer=20)

    calls.effect = github_hiccup
    c = ctx(job_try=2)

    with pytest.raises(RetryAfter) as exc:
        await vercel_jobs.handle(c, REVIEW)

    assert exc.value.timeout_seconds == 20
    assert KEY in c["redis"].keys


async def test_the_hard_stop_cancels_the_job_acks_and_releases_the_key(calls, monkeypatch):
    cancelled = []

    async def hangs():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)  # review_pr saves the run as failed here
            raise

    calls.effect = hangs
    monkeypatch.setattr(vercel_jobs, "HARD_STOP_SECONDS", 0.05)
    c = ctx()

    await vercel_jobs.handle(c, REVIEW)  # returns: the delivery is acked, not retried

    assert cancelled == [True]
    assert c["redis"].keys == {}


async def test_an_error_before_the_last_attempt_is_retried_and_keeps_the_key(calls):
    async def db_down():
        raise ConnectionError("db down")

    calls.effect = db_down
    c = ctx(job_try=2)

    with pytest.raises(ConnectionError):
        await vercel_jobs.handle(c, REVIEW)

    assert KEY in c["redis"].keys


async def test_an_error_on_the_last_attempt_releases_the_key(calls):
    async def db_down():
        raise ConnectionError("db down")

    calls.effect = db_down
    c = ctx(job_try=3)

    with pytest.raises(ConnectionError):
        await vercel_jobs.handle(c, REVIEW)

    assert c["redis"].keys == {}


async def test_a_failed_reply_is_not_retried(calls):
    # As with arq (max_tries=1): a retry could post a second answer and spend more AI quota.
    async def github_down():
        raise ConnectionError("github down")

    calls.effect = github_down

    await vercel_jobs.handle(ctx(job_try=1), REPLY)

    assert len(calls) == 1


@pytest.fixture
def no_services(monkeypatch):
    """run_job without real GitHub, Postgres or Redis."""
    closed = []

    async def startup(ctx):
        ctx["settings"] = type("S", (), {"redis_url": "redis://unused"})()

    async def shutdown(ctx):
        closed.append("shutdown")

    class Pool(FakeRedis):
        async def aclose(self):
            closed.append("redis")

    async def create_pool(settings):
        return Pool()

    monkeypatch.setattr(vercel_jobs, "startup", startup)
    monkeypatch.setattr(vercel_jobs, "shutdown", shutdown)
    monkeypatch.setattr(vercel_jobs, "create_pool", create_pool)
    return closed


async def test_delivery_count_is_the_job_try_and_everything_is_closed(calls, no_services):
    metadata = MessageMetadata(
        message_id="m1",
        delivery_count=2,
        created_at=datetime.now(UTC),
        topic="diffmate-jobs",
        consumer_group=SanitizedName("jobs"),
    )

    await vercel_jobs.run_job(Message(payload=REVIEW, metadata=metadata))

    assert calls == [("review_pr", 2, ("o/r", 7, SHA, 42))]
    assert sorted(no_services) == ["redis", "shutdown"]


async def test_a_sent_job_reaches_the_subscriber_once(calls, no_services):
    async with embedded_queue_service() as service:
        await service.get_async_client().send(diffmate_jobs, REVIEW)
        async with asyncio.timeout(10):
            while not calls:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # time for a wrong second delivery to show up

    assert calls == [("review_pr", 1, ("o/r", 7, SHA, 42))]
