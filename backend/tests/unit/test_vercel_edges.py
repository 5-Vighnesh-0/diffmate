"""Edge cases of the Vercel move (VM-3, VM-4, VM-5) beyond the developers' own tests."""

import pytest
from pydantic import TypeAdapter, ValidationError

from app.agent.budget import Budget
from app.agent.loop import run_agent
from app.core.config import Settings
from app.queue.jobs import Job, ReplyJob, ReviewJob
from tests.unit.test_loop import GOOD, FakeLLM, cap, tools  # noqa: F401 - tools is a fixture

SHA = "a" * 40


def frozen(seconds_left, timeout=45.0):
    return Budget(deadline=1_000.0 + seconds_left, llm_timeout=timeout, clock=lambda: 1_000.0)


async def test_a_deadline_shorter_than_one_llm_timeout_makes_no_call(tools):  # noqa: F811
    llm = FakeLLM([("submit_findings", {"findings": [GOOD]})])

    result = await run_agent(llm, tools, "ctx", frozen(20), cap())

    assert (llm.calls, result.stop_reason, result.findings) == ([], "deadline", [])
    assert result.llm_requests == 0


async def test_a_deadline_stop_does_not_spend_the_daily_ai_cap(tools):  # noqa: F811
    # VM-5: "stop with deadline and no new call". The daily cap counts AI requests
    # (LLM_DAILY_REQUEST_CAP=200 on Vercel), so a request that is never made must not count.
    c = cap()
    llm = FakeLLM([("submit_findings", {"findings": [GOOD]})])

    await run_agent(llm, tools, "ctx", frozen(20), c)

    assert llm.calls == []
    assert c.redis.counts == {}  # actual: {"llm:requests:<model>:<day>": 1}


def test_review_deadline_and_llm_timeout_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("REVIEW_DEADLINE_SECONDS", "20")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "7.5")
    monkeypatch.setenv("QUEUE_BACKEND", "vercel")

    s = Settings(database_url="x", redis_url="y")

    assert (s.review_deadline_seconds, s.llm_timeout_seconds, s.queue_backend) == (
        20,
        7.5,
        "vercel",
    )


def test_a_non_numeric_deadline_is_refused_at_startup(monkeypatch):
    monkeypatch.setenv("REVIEW_DEADLINE_SECONDS", "four minutes")

    with pytest.raises(ValidationError):
        Settings(database_url="x", redis_url="y")


REVIEW = {"kind": "review", "repo": "o/r", "pr": 7, "sha": SHA, "installation_id": 1}
REPLY = ReplyJob(
    repo="o/r",
    pr=7,
    installation_id=1,
    root_id=1,
    reply_id=2,
    body="b",
    diff_hunk="d",
    user_id=3,
).model_dump()


@pytest.mark.parametrize(
    "bad",
    [
        {**REVIEW, "sha": SHA + "\n"},  # "$" must not allow a trailing newline
        {**REVIEW, "sha": "A" * 40},  # GitHub SHAs are lower-case hex
        {**REVIEW, "sha": "a" * 39},
        {**REVIEW, "repo": "o/r/x"},
        {**REVIEW, "repo": "o/r\n"},
        {**REVIEW, "repo": "o r/x"},
        {**REVIEW, "pr": "7; drop"},
        {**REVIEW, "pr": 0},
        {**REVIEW, "installation_id": -1},
        {**REVIEW, "job_id": "../x"},
        {**REPLY, "root_id": 0},
        {**REPLY, "reply_id": -5},
        {**REPLY, "user_id": 0},
        {**REPLY, "diff_hunk": "x" * 4001},
        {**REPLY, "body": "x" * 2001},
        {**REPLY, "repo": "o"},
        {**REPLY, "kind": "review"},  # a reply payload with the review kind
    ],
)
def test_the_job_payload_refuses(bad):
    with pytest.raises(ValidationError):
        TypeAdapter(Job).validate_python(bad)


def test_the_webhooks_largest_reply_still_fits_the_job():
    # The webhook cuts body to 2000 and diff_hunk to 4000 characters; multi-byte text too.
    job = ReplyJob(**{**REPLY, "body": "é" * 2000, "diff_hunk": "漢" * 4000})

    assert TypeAdapter(Job).validate_json(job.model_dump_json()) == job


def test_a_review_round_trips_through_json_unchanged():
    job = ReviewJob(**{k: v for k, v in REVIEW.items() if k != "kind"})

    assert TypeAdapter(Job).validate_json(job.model_dump_json()) == job
