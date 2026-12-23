"""QUEUE_BACKEND=vercel end to end: signed webhook -> dedupe SET NX (real Redis) -> send to the
SDK's embedded Vercel queue -> subscriber -> review_pr (real Postgres) -> PR comment.
GitHub and the LLM are faked as in test_pipeline.py. The queue runs on a manual clock, so
retries happen only when a test moves it forward."""

import asyncio
import functools
import hashlib
import hmac
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import select
from vercel.queue.embedded import embedded_queue_service

from app.agent.budget import Budget
from app.api.deps import get_redis
from app.core.config import get_settings
from app.db.models import Finding, Run
from app.queue import jobs, vercel_jobs, worker
from app.queue.worker import STOPPED_EARLY
from tests.integration.test_pipeline import SHA, FakeLLM, fake_github, finding, tarball

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
SECRET = b"test-webhook-secret"  # matches tests/conftest.py
SHA2 = "b" * 40
KEY = f"review:o/r:7:{SHA}"


def pr_event(sha=SHA, action="opened"):
    return {
        "action": action,
        "number": 7,
        "pull_request": {"head": {"sha": sha}},
        "repository": {"full_name": "o/r", "private": False},
        "installation": {"id": 42},
    }


async def webhook(client, payload, delivery):
    body = json.dumps(payload).encode()
    headers = {
        "X-GitHub-Event": "pull_request",
        "X-GitHub-Delivery": delivery,
        "X-Hub-Signature-256": "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest(),
        "Content-Type": "application/json",
    }
    return await client.post("/webhooks/github", content=body, headers=headers)


async def until(predicate, seconds=30.0):
    # Wall clock, not asyncio.timeout: one test moves the event loop's clock.
    give_up = time.monotonic() + seconds
    while not await predicate():
        assert time.monotonic() < give_up, "timed out waiting for the queue"
        await asyncio.sleep(0.02)


class FakeClock:
    """One clock for the review deadline (worker + Budget) and, when asked, the event loop."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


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


@pytest.fixture
async def stack(app, client, sessionmaker, pool, monkeypatch):
    """The whole Vercel path with fakes only at the edges (GitHub, LLM)."""
    world = SimpleNamespace(
        llm=None,
        reviews=[],
        fail_pulls=0,  # GET /pulls/7 answers 502 this many times
        refuse_review=False,  # POST /pulls/7/reviews answers 422 (not retryable)
        deliveries=[],  # job_try seen by each delivery
        settings=SimpleNamespace(
            redis_url=TEST_REDIS_URL,
            llm_model="gemini-3.8-flash",
            llm_daily_request_cap=100,
            llm_requests_per_minute=0,
            llm_timeout_seconds=45,
            review_deadline_seconds=240,
            agent_max_steps=8,
            agent_max_tokens=60_000,
            confidence_threshold=0.7,
            strict_confidence_threshold=0.9,
            comment_cap=5,
        ),
    )

    def github():
        inner = fake_github(world.reviews)._transport.handler

        def handler(request):
            if request.url.path == "/repos/o/r/pulls/7" and world.fail_pulls > 0:
                world.fail_pulls -= 1
                return httpx.Response(502, json={})
            if (
                world.refuse_review
                and request.method == "POST"
                and request.url.path.endswith("/pulls/7/reviews")
            ):
                return httpx.Response(422, json={"message": "Unprocessable Entity"})
            if request.url.path.startswith("/repos/o/r/tarball/"):  # any commit
                return httpx.Response(200, content=tarball())
            return inner(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://x")

    async def startup(ctx):
        world.deliveries.append(ctx["job_try"])
        ctx |= {
            "settings": world.settings,
            "http": github(),
            "app_jwt": lambda: "jwt",
            "db": sessionmaker,
            "llm": world.llm,
        }

    monkeypatch.setattr(vercel_jobs, "startup", startup)
    monkeypatch.setattr(get_settings(), "queue_backend", "vercel")
    app.dependency_overrides[get_redis] = lambda: pool

    # The service's task group must be entered and left in one task; pytest-asyncio runs fixture
    # setup and teardown in different tasks, so it lives in its own task here.
    started, stop = asyncio.Event(), asyncio.Event()

    async def serve():
        async with embedded_queue_service(manual_clock=True) as service:
            world.service = service
            started.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    await started.wait()
    service = world.service
    queue = service.get_async_client()
    monkeypatch.setattr(jobs, "send", queue.send)
    world.pool = pool
    world.client = client
    world.sessionmaker = sessionmaker

    def messages():
        return list(service.server.state.by_id.values())

    async def settled(n=1):
        """n messages sent and every one acknowledged (no retry pending)."""
        m = messages()
        return len(m) == n and all(x.acknowledged for x in m)

    async def advance(seconds):
        service.server.shift(seconds)
        service.dispatcher.wake()

    world.messages, world.settled, world.advance = messages, settled, advance
    yield world
    stop.set()
    await task


async def runs(sessionmaker):
    async with sessionmaker() as s:
        return (await s.execute(select(Run).order_by(Run.id))).scalars().all()


def reviewing_llm():
    return FakeLLM([("submit_findings", {"findings": [finding(2, 0.9)]})])


async def test_webhook_to_pr_comment_through_the_queue(stack):
    stack.llm = reviewing_llm()

    r = await webhook(stack.client, pr_event(), "d-1")

    assert (r.status_code, r.json()) == (202, {"status": "queued"})
    await until(stack.settled)
    assert stack.deliveries == [1]
    assert len(stack.reviews) == 1
    assert [(c["path"], c["line"]) for c in stack.reviews[0]["comments"]] == [("calc.py", 2)]
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("done", None)
    assert await stack.pool.get(KEY) is None  # released when the job ended


async def test_duplicate_deliveries_queue_once_and_a_late_redelivery_posts_nothing(stack):
    stack.llm = FakeLLM([("submit_findings", {"findings": [finding(2, 0.9)]})] * 2)
    first = await webhook(stack.client, pr_event(), "d-1")
    same_body = await webhook(stack.client, pr_event(), "d-2")  # replay key (signature)
    assert first.status_code == 202
    assert same_body.json() == {"status": "duplicate"}
    await until(stack.settled)

    # The key was released when the job ended, so a later event queues the commit again:
    # at-least-once is safe because claim_run refuses a done commit.
    reopened = await webhook(stack.client, pr_event(action="reopened"), "d-3")
    assert reopened.status_code == 202
    await until(lambda: stack.settled(2))

    assert stack.deliveries == [1, 1]
    assert len(stack.reviews) == 1
    assert stack.llm.calls == 1
    assert [r.status for r in await runs(stack.sessionmaker)] == ["done"]


async def test_dedupe_key_blocks_a_second_message_while_the_first_is_queued(stack, pool):
    # Hold the subscriber: the LLM waits until released, so the job is mid-run.
    gate = asyncio.Event()

    class SlowLLM(FakeLLM):
        async def step(self, *args):
            await gate.wait()
            return await super().step(*args)

    stack.llm = SlowLLM([("submit_findings", {"findings": []})])
    assert (await webhook(stack.client, pr_event(), "d-1")).status_code == 202
    await until(lambda: _true(stack.deliveries))

    again = await webhook(stack.client, pr_event(action="synchronize"), "d-2")

    assert (again.status_code, again.json()) == (200, {"status": "duplicate"})
    assert len(stack.messages()) == 1
    assert 3500 < await pool.ttl(KEY) <= 3600
    gate.set()
    await until(stack.settled)
    assert await pool.get(KEY) is None


async def _true(value):
    return bool(value)


async def test_send_failure_is_503_and_releases_both_keys(stack, monkeypatch, pool):
    async def down(topic, payload):
        raise httpx.ConnectError("queue down")

    monkeypatch.setattr(jobs, "send", down)

    r = await webhook(stack.client, pr_event(), "d-1")

    assert r.status_code == 503
    assert await pool.keys("review:*") == []
    assert await pool.keys("webhook:*") == []


async def test_github_hiccup_is_retried_after_the_backoff_and_posts_once(stack, pool):
    stack.llm = reviewing_llm()
    stack.fail_pulls = 1

    await webhook(stack.client, pr_event(), "d-1")
    await until(lambda: _true(stack.deliveries))
    await asyncio.sleep(0.3)

    # RetryAfter(10): not redelivered before the backoff, and the key stays (still queued).
    assert stack.deliveries == [1]
    assert await pool.get(KEY) is not None
    await stack.advance(9)
    await asyncio.sleep(0.3)
    assert stack.deliveries == [1]

    await stack.advance(2)
    await until(stack.settled)

    assert stack.deliveries == [1, 2]
    assert len(stack.reviews) == 1
    assert [r.status for r in await runs(stack.sessionmaker)] == ["done"]
    assert await pool.get(KEY) is None


async def test_third_failed_attempt_releases_the_key_and_stops(stack, pool):
    stack.llm = reviewing_llm()
    stack.fail_pulls = 99

    await webhook(stack.client, pr_event(), "d-1")
    await until(lambda: _true(stack.deliveries))
    await stack.advance(11)  # 5 * 2**1
    await until(lambda: _true(len(stack.deliveries) == 2))
    await stack.advance(21)  # 5 * 2**2
    await until(stack.settled)
    await stack.advance(3600)
    await asyncio.sleep(0.3)

    assert stack.deliveries == [1, 2, 3]  # max_attempts=3, then acked
    assert stack.reviews == []
    assert await pool.get(KEY) is None
    # the commit can be queued again by a new event
    stack.fail_pulls = 0
    again = await webhook(stack.client, pr_event(action="reopened"), "d-2")
    assert again.status_code == 202


async def test_hard_stop_at_285_seconds_on_a_fake_clock(stack, pool, monkeypatch):
    loop = asyncio.get_running_loop()
    real = loop.time
    jumped = [0.0]
    # Real time plus jumps, so other sleeps still end; asyncio.timeout reads loop.time().
    monkeypatch.setattr(loop, "time", lambda: real() + jumped[0])
    cancelled = []

    class HangingLLM(FakeLLM):
        async def step(self, *args):
            # The LLM's own timeout is off in this fake: it hangs until the hard stop.
            jumped[0] += vercel_jobs.HARD_STOP_SECONDS + 1
            try:
                await asyncio.sleep(10_000)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    stack.llm = HangingLLM([])
    # The deadline would stop the loop long before; switch it off to reach the hard stop.
    stack.settings.review_deadline_seconds = 10_000

    await webhook(stack.client, pr_event(), "d-1")
    await until(stack.settled)
    await stack.advance(3600)
    await asyncio.sleep(0.3)

    assert vercel_jobs.HARD_STOP_SECONDS == 285
    assert len(cancelled) == 1
    assert stack.deliveries == [1]  # acked, not retried
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("failed", "Cancelled")
    assert await pool.get(KEY) is None
    assert stack.reviews == []


async def test_deadline_posts_partial_findings_labelled_stopped_early(stack, monkeypatch):
    clock = FakeClock(1_000.0)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=clock, time=time.time))
    monkeypatch.setattr(worker, "Budget", functools.partial(Budget, clock=clock))

    class SlowLLM(FakeLLM):
        async def step(self, *args):
            clock.now += 80  # each call takes 80 s of the 240 s budget
            return await super().step(*args)

    stack.llm = SlowLLM(
        [
            ("read_file", {"path": "calc.py"}),  # ends at 80 s
            ("read_file", {"path": "calc.py"}),  # ends at 160 s; 80 s left < 2 x 45
            ("submit_findings", {"findings": [finding(2, 0.9)]}),  # forced last call
        ]
    )

    await webhook(stack.client, pr_event(), "d-1")
    await until(stack.settled)

    assert stack.llm.calls == 3
    assert len(stack.reviews) == 1  # partial findings are posted
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("done", STOPPED_EARLY["deadline"])
    async with stack.sessionmaker() as s:
        assert (await s.execute(select(Finding.status))).scalars().all() == ["posted"]


async def test_two_shas_for_one_pr_are_both_queued_and_reviewed_in_turn(stack, pool):
    stack.llm = FakeLLM([("submit_findings", {"findings": [finding(2, 0.9)]})] * 2)

    a = await webhook(stack.client, pr_event(SHA), "d-1")
    b = await webhook(stack.client, pr_event(SHA2, action="synchronize"), "d-2")

    assert (a.status_code, b.status_code) == (202, 202)
    await until(lambda: stack.settled(2))
    assert sorted(r.commit_sha for r in await runs(stack.sessionmaker)) == [SHA, SHA2]
    assert all(r.status == "done" for r in await runs(stack.sessionmaker))
    assert await pool.keys("review:*") == []


@pytest.mark.xfail(
    strict=True, reason="BUG: Redis down at the replay-key SET gives 500, not 503 (also on arq)"
)
async def test_redis_down_at_webhook_time_is_not_a_500(app, client, monkeypatch):
    class DownRedis:
        async def set(self, *a, **k):
            raise ConnectionError("redis down")

        async def delete(self, *a, **k):
            raise ConnectionError("redis down")

    monkeypatch.setattr(get_settings(), "queue_backend", "vercel")
    app.dependency_overrides[get_redis] = lambda: DownRedis()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await webhook(c, pr_event(), "d-1")

    # Spec VM-3: 503 when the job cannot be queued, so GitHub's redelivery can work.
    assert r.status_code == 503


async def test_a_malformed_message_never_reaches_review_pr(stack, monkeypatch):
    seen = []

    async def review_pr(ctx, *args):
        seen.append(args)

    monkeypatch.setattr(vercel_jobs, "review_pr", review_pr)
    bad = {"kind": "review", "repo": "o/r", "pr": 7, "sha": SHA + "\n", "installation_id": 1}
    await stack.service.get_async_client().send("diffmate-jobs", bad)
    await asyncio.sleep(0.5)
    for _ in range(3):  # past every retry delay
        await stack.advance(120)
        await asyncio.sleep(0.3)

    assert seen == []
    assert all(m.acknowledged for m in stack.messages())  # given up, not redelivered forever


@pytest.mark.xfail(
    strict=True, reason="BUG: non-Retry errors are redelivered on Vercel; the AI runs 3 times"
)
async def test_a_non_retryable_github_error_is_not_retried_and_spends_ai_quota_once(stack, pool):
    # VM-4: "Other failures are not retried (quota), as today". arq retries only on Retry, so a
    # 422 from GitHub ends the job after one AI pass. On Vercel the error is re-raised, the queue
    # delivers it again, claim_run re-opens the failed run and the AI runs again, 3 times.
    stack.llm = FakeLLM([("submit_findings", {"findings": [finding(2, 0.9)]})] * 3)
    stack.refuse_review = True

    await webhook(stack.client, pr_event(), "d-1")
    await until(lambda: _true(stack.deliveries))
    for _ in range(3):  # move past any retry delay (SDK default 60 s)
        await asyncio.sleep(0.3)
        await stack.advance(120)
    await until(stack.settled)

    assert stack.llm.calls == 1  # actual: 3
    assert stack.deliveries == [1]  # actual: [1, 2, 3]
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error) == ("failed", "HTTPStatusError")
    assert await pool.get(KEY) is None


async def test_a_deadline_shorter_than_one_llm_timeout_ends_done_and_stopped_early(stack):
    stack.llm = reviewing_llm()
    stack.settings.review_deadline_seconds = 20  # the spec's preview check 6

    await webhook(stack.client, pr_event(), "d-1")
    await until(stack.settled)

    assert stack.llm.calls == 0
    assert stack.reviews == []
    [run] = await runs(stack.sessionmaker)
    assert (run.status, run.error, run.llm_requests) == ("done", STOPPED_EARLY["deadline"], 0)
