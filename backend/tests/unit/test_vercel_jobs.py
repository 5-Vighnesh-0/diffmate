import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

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
    """The dedupe key (held by REVIEW), the compare-and-delete script, and aclose."""

    def __init__(self, world):
        self.world = world

    async def eval(self, script, numkeys, key, value):
        assert script == vercel_jobs.RELEASE_IF_OURS
        if self.world.keys.get(key) == value:
            del self.world.keys[key]
            return 1
        return 0

    async def aclose(self):
        self.world.closed.append("redis")
        if self.world.broken_close:
            raise ConnectionError("already gone")


@pytest.fixture
def world(monkeypatch):
    """run_job with GitHub, Postgres, Redis and the jobs faked. `world.effect` is what the job
    does; `world.setup_error` makes startup fail."""
    w = SimpleNamespace(
        calls=[],
        keys={KEY: REVIEW.job_id},
        closed=[],
        effect=None,
        setup_error=None,
        broken_close=False,
    )

    async def startup(ctx):
        if w.setup_error:
            raise w.setup_error
        ctx["settings"] = SimpleNamespace(redis_url="redis://unused")

    async def shutdown(ctx):
        w.closed.append("shutdown")

    async def create_pool(settings, **kwargs):
        return FakeRedis(w)

    async def job(name, ctx, *args):
        w.calls.append((name, ctx["job_try"], args))
        if w.effect:
            await w.effect()

    monkeypatch.setattr(vercel_jobs, "startup", startup)
    monkeypatch.setattr(vercel_jobs, "shutdown", shutdown)
    monkeypatch.setattr(vercel_jobs, "create_pool", create_pool)
    monkeypatch.setattr(vercel_jobs, "review_pr", lambda c, *a: job("review_pr", c, *a))
    monkeypatch.setattr(vercel_jobs, "answer_reply", lambda c, *a: job("answer_reply", c, *a))
    return w


def message(job, delivery_count=1):
    metadata = MessageMetadata(
        message_id="m1",
        delivery_count=delivery_count,
        created_at=datetime.now(UTC),
        topic="diffmate-jobs",
        consumer_group=SanitizedName("jobs"),
    )
    return Message(payload=job, metadata=metadata)


def fails(error):
    async def effect():
        raise error

    return effect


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


async def test_a_finished_review_releases_its_key_and_closes_everything(world):
    await vercel_jobs.run_job(message(REVIEW, delivery_count=2))

    assert world.calls == [("review_pr", 2, ("o/r", 7, SHA, 42))]  # delivery_count = job_try
    assert world.keys == {}
    assert sorted(world.closed) == ["redis", "shutdown"]


async def test_a_job_does_not_release_a_key_a_newer_job_holds(world):
    world.keys[KEY] = "f" * 32  # the key expired and a new event queued this commit again

    await vercel_jobs.run_job(message(REVIEW))

    assert world.keys == {KEY: "f" * 32}


async def test_a_reply_job_goes_to_answer_reply(world):
    await vercel_jobs.run_job(message(REPLY))

    assert world.calls == [
        ("answer_reply", 1, ("o/r", 7, 42, 100, "this is fine", "@@ -1 +1 @@", 5))
    ]


async def test_an_arq_retry_becomes_retry_after_with_the_same_delay_and_keeps_the_key(world):
    world.effect = fails(Retry(defer=20))

    with pytest.raises(RetryAfter) as exc:
        await vercel_jobs.run_job(message(REVIEW, delivery_count=2))

    assert exc.value.timeout_seconds == 20
    assert KEY in world.keys


async def test_a_failing_close_neither_skips_shutdown_nor_masks_retry_after(world):
    world.effect = fails(Retry(defer=10))
    world.broken_close = True

    with pytest.raises(RetryAfter):
        await vercel_jobs.run_job(message(REVIEW))

    assert sorted(world.closed) == ["redis", "shutdown"]


@pytest.mark.parametrize("job", [REVIEW, REPLY])
async def test_any_other_job_error_is_not_retried_as_with_arq(world, job):
    # VM-4: a retry would run the AI again (quota) or answer a reply twice.
    world.effect = fails(ConnectionError("db down"))

    await vercel_jobs.run_job(message(job, delivery_count=1))  # returns: acked

    assert len(world.calls) == 1
    assert world.keys == ({} if job is REVIEW else {KEY: REVIEW.job_id})


async def test_the_hard_stop_cancels_the_job_acks_and_releases_the_key(world, monkeypatch):
    cancelled = []

    async def hangs():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)  # review_pr saves the run as failed here
            raise

    world.effect = hangs
    monkeypatch.setattr(vercel_jobs, "HARD_STOP_SECONDS", 0.05)

    await vercel_jobs.run_job(message(REVIEW))  # returns: the delivery is acked, not retried

    assert cancelled == [True]
    assert world.keys == {}


async def test_the_hard_stop_counts_from_the_start_of_the_delivery(world, monkeypatch):
    seen = []

    async def slow_startup(ctx):
        await asyncio.sleep(0.2)
        ctx["settings"] = SimpleNamespace(redis_url="redis://unused")

    async def hangs():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen.append(asyncio.get_running_loop().time())
            raise

    monkeypatch.setattr(vercel_jobs, "startup", slow_startup)
    monkeypatch.setattr(vercel_jobs, "HARD_STOP_SECONDS", 0.3)
    world.effect = hangs
    started = asyncio.get_running_loop().time()

    await vercel_jobs.run_job(message(REVIEW))

    assert seen and seen[0] - started < 0.45  # 0.3 s from delivery, not 0.3 s after setup


def test_the_hard_stop_leaves_time_before_vercels_300_second_kill():
    assert vercel_jobs.HARD_STOP_SECONDS == 270


async def test_a_setup_failure_is_retried_and_keeps_the_key(world):
    world.setup_error = RuntimeError("GITHUB_APP_ID must be set")

    with pytest.raises(RuntimeError):
        await vercel_jobs.run_job(message(REVIEW, delivery_count=2))

    assert world.calls == []
    assert KEY in world.keys
    assert world.closed == ["shutdown"]


async def test_a_setup_failure_on_the_last_attempt_releases_the_key(world):
    world.setup_error = RuntimeError("GITHUB_APP_ID must be set")

    with pytest.raises(RuntimeError):
        await vercel_jobs.run_job(message(REVIEW, delivery_count=3))

    assert world.keys == {}
    assert sorted(world.closed) == ["redis", "shutdown"]  # a pool opened just to release it


async def test_a_sent_job_reaches_the_subscriber_once(world):
    async with embedded_queue_service() as service:
        await service.get_async_client().send(diffmate_jobs, REVIEW)
        async with asyncio.timeout(10):
            while not world.calls:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)  # time for a wrong second delivery to show up

    assert world.calls == [("review_pr", 1, ("o/r", 7, SHA, 42))]
