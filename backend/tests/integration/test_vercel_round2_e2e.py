"""Round-2 re-test of the Vercel path on the embedded queue with real Redis and Postgres: the hard
stop counts from delivery start, the dedupe key is released only by its owner, no codeload token
reaches the logs, the rate limiter fails closed on a real dead Redis, and positive IDs."""

import asyncio
import logging

import httpx
import pytest
from pydantic import ValidationError
from redis.asyncio import Redis

from app.api.deps import get_redis
from app.core.config import Settings, get_settings
from app.queue import vercel_jobs
from tests.integration import test_vercel_queue_e2e as e2e
from tests.integration.test_pipeline import FakeLLM, finding
from tests.integration.test_vercel_queue_e2e import KEY, _true, pr_event, runs, until, webhook

pool, stack = e2e.pool, e2e.stack  # the round-1 fixtures

DEAD_REDIS = "redis://:s3cr3t-pw@127.0.0.1:1/0"  # nothing listens on port 1


async def test_the_hard_stop_counts_from_the_start_of_the_delivery(stack, pool, monkeypatch):
    loop = asyncio.get_running_loop()
    real = loop.time
    jumped = [0.0]
    monkeypatch.setattr(loop, "time", lambda: real() + jumped[0])
    stack.settings.review_deadline_seconds = 240
    first_startup = vercel_jobs.startup

    async def slow_startup(ctx):
        await first_startup(ctx)
        jumped[0] += 260  # a slow cold start: 260 s gone before review_pr begins

    monkeypatch.setattr(vercel_jobs, "startup", slow_startup)
    cancelled = []

    class LLM(FakeLLM):
        async def step(self, *args):
            jumped[0] += 11  # 271 s since the delivery started, only 11 s into the review
            try:
                await asyncio.sleep(10_000)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    stack.llm = LLM([])

    await webhook(stack.client, pr_event(), "d-1")
    await until(stack.settled)
    await stack.advance(3600)
    await asyncio.sleep(0.3)

    assert vercel_jobs.HARD_STOP_SECONDS == 270
    assert cancelled == [True]
    assert stack.deliveries == [1]
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("failed", "Cancelled")
    assert await pool.get(KEY) is None


async def test_a_finished_job_leaves_a_newer_jobs_key_alone(stack, pool):
    gate = asyncio.Event()

    class SlowLLM(FakeLLM):
        async def step(self, *args):
            await gate.wait()
            return await super().step(*args)

    stack.llm = SlowLLM([("submit_findings", {"findings": [finding(2, 0.9)]})])
    await webhook(stack.client, pr_event(), "d-1")
    await until(lambda: _true(stack.deliveries))
    ours = await pool.get(KEY)
    assert len(ours) == 32  # the job's own uuid4 hex, not "1"
    # The key expires mid-run and a newer job claims it (what a 1 h TTL lapse would do).
    await pool.set(KEY, "f" * 32, ex=3600)

    gate.set()
    await until(stack.settled)

    assert await pool.get(KEY) == b"f" * 32  # not ours: left in place
    assert len(stack.reviews) == 1


async def test_a_codeload_404_puts_no_token_in_the_error_or_the_logs(stack, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    # As setup_logging() does in production: httpx's INFO lines carry full request URLs.
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.WARNING)
    stack.llm = FakeLLM([("submit_findings", {"findings": []})])
    first_startup = vercel_jobs.startup

    async def startup(ctx):
        await first_startup(ctx)
        inner = ctx["http"]._transport.handler

        def handler(request):
            if "/tarball/" in request.url.path:
                return httpx.Response(
                    302,
                    headers={
                        "location": "https://codeload.github.com/o/r/legacy.tar.gz/x?token=TKN123"
                    },
                )
            if request.url.host == "codeload.github.com":
                return httpx.Response(404)
            return inner(request)

        ctx["http"] = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://x"
        )

    monkeypatch.setattr(vercel_jobs, "startup", startup)

    await webhook(stack.client, pr_event(), "d-1")
    await until(stack.settled)

    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("failed", "HTTPStatusError")
    assert stack.deliveries == [1]  # a 404 is not retried
    assert "tarball download failed: HTTP 404" in caplog.text
    assert "TKN123" not in caplog.text
    assert "token=" not in caplog.text


async def test_a_real_dead_redis_gives_503_and_no_password_in_the_logs(app, client, caplog):
    caplog.set_level(logging.DEBUG)
    dead = Redis.from_url(DEAD_REDIS)  # lazy: fails on first command, like a pool after outage
    app.dependency_overrides[get_redis] = lambda: dead
    try:
        health = await client.get("/health")
        hook = await webhook(client, pr_event(), "d-1")
    finally:
        await dead.aclose()

    assert health.status_code == 503
    assert hook.status_code == 503
    assert "s3cr3t-pw" not in caplog.text


def test_vercel_settings_refuse_a_wrong_header_or_queue_from_the_environment(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("QUEUE_BACKEND", "vercel")
    for header in ["cf-connecting-ip", "x-forwarded-for", ""]:
        monkeypatch.setenv("CLIENT_IP_HEADER", header)
        with pytest.raises(ValidationError, match="CLIENT_IP_HEADER"):
            Settings(database_url="x", redis_url="y")
    monkeypatch.setenv("CLIENT_IP_HEADER", "X-Real-IP")
    assert Settings(database_url="x", redis_url="y").queue_backend == "vercel"
    monkeypatch.delenv("QUEUE_BACKEND")
    with pytest.raises(ValidationError, match="QUEUE_BACKEND"):
        Settings(database_url="x", redis_url="y")


def test_the_review_deadline_env_is_bounded(monkeypatch):
    for bad in ["0", "-5", "241"]:
        monkeypatch.setenv("REVIEW_DEADLINE_SECONDS", bad)
        with pytest.raises(ValidationError):
            Settings(database_url="x", redis_url="y")
    monkeypatch.setenv("REVIEW_DEADLINE_SECONDS", "240")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings(database_url="x", redis_url="y")


@pytest.mark.xfail(strict=True, reason="BUG: a non-positive id is a 503 (retry), not a 400")
@pytest.mark.parametrize(
    "change",
    [{"number": 0}, {"number": -7}, {"installation": {"id": 0}}],
)
async def test_a_non_positive_id_in_a_signed_webhook_is_a_bad_payload(stack, pool, change):
    r = await webhook(stack.client, {**pr_event(), **change}, "d-1")

    # A 503 tells GitHub to try again; the same payload can never succeed, so 400 is right.
    assert r.status_code == 400
    assert stack.messages() == []
    assert get_settings().queue_backend == "vercel"
