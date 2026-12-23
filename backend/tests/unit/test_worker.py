import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from arq import Retry

from app.agent.loop import AgentResult
from app.agent.schemas import Finding
from app.github.diff import PrFile, PullInfo
from app.queue import worker
from app.queue.jobs import enqueue_review, review_job_id
from app.queue.worker import JOB_TIMEOUT_SECONDS, STOPPED_EARLY, review_pr

SHA = "a" * 40


def test_review_job_id_is_unique_per_repo_pr_and_commit():
    assert review_job_id("o/r", 7, SHA) == f"review:o/r:7:{SHA}"


async def test_enqueue_review_reports_duplicate_when_arq_refuses_the_job():
    class Pool:
        async def enqueue_job(self, *args, _job_id=None):
            return None  # what arq returns when a job with this ID already exists

    assert await enqueue_review(Pool(), repo="o/r", pr=7, sha=SHA, installation_id=1) is False


def github(comment_status=200, comment_error=None):
    """Fake GitHub: the token exchange works; every later call (starting with the PR
    details request) fails with the given status or error."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "inst-token"})
        if comment_error:
            raise comment_error
        return httpx.Response(comment_status, json={})

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.github.com"
    )
    return http, []


def ctx(http, job_try=1):
    return {"http": http, "app_jwt": lambda: "app-jwt", "job_try": job_try}


@pytest.mark.parametrize("status", [429, 500, 502])
async def test_github_server_errors_and_rate_limits_retry_with_backoff(status):
    http, _ = github(comment_status=status)

    with pytest.raises(Retry) as exc:
        await review_pr(ctx(http, job_try=2), "o/r", 7, SHA, 42)

    assert exc.value.defer_score == 20_000  # 5 s * 2**job_try, in ms


async def test_network_errors_retry():
    http, _ = github(comment_error=httpx.ConnectError("down"))

    with pytest.raises(Retry):
        await review_pr(ctx(http), "o/r", 7, SHA, 42)


async def test_client_errors_fail_without_retry():
    http, _ = github(comment_status=404)

    with pytest.raises(httpx.HTTPStatusError):
        await review_pr(ctx(http), "o/r", 7, SHA, 42)


async def test_last_try_raises_the_real_error_instead_of_a_wasted_retry():
    http, _ = github(comment_status=502)

    with pytest.raises(httpx.HTTPStatusError):
        await review_pr(ctx(http, job_try=3), "o/r", 7, SHA, 42)


@pytest.mark.parametrize("headers", [{"x-ratelimit-remaining": "0"}, {"retry-after": "60"}])
async def test_github_403_rate_limit_retries(headers):
    def handler(request):
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "t"})
        return httpx.Response(403, headers=headers, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://x")

    with pytest.raises(Retry):
        await review_pr(ctx(http), "o/r", 7, SHA, 42)


async def test_plain_403_fails_without_retry():
    http, _ = github(comment_status=403)

    with pytest.raises(httpx.HTTPStatusError):
        await review_pr(ctx(http), "o/r", 7, SHA, 42)


async def test_startup_error_is_not_masked_by_shutdown():
    from app.queue.worker import shutdown

    await shutdown({})  # startup failed before creating the http client: must not raise


def test_a_run_stuck_in_running_is_reclaimed_after_vercels_300_second_limit():
    assert JOB_TIMEOUT_SECONDS == 300


GOOD = Finding(
    file="a.py", line=3, category="bug", severity="high", confidence=0.9, explanation="off by one"
)
INFO = PullInfo("t", "b", 1, False)


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def scalar(self, query):
        return 1  # the run's repo id


@pytest.fixture
def review(monkeypatch, tmp_path):
    """_review with GitHub, the DB and the agent faked; run_agent plays back `results`."""
    seen = SimpleNamespace(budgets=[], posted=[], saved=None, results=[])

    async def run_agent(llm, tools, context, budget, cap):
        seen.budgets.append(budget)
        stop_reason, findings = seen.results.pop(0)
        return AgentResult(findings, 0, [], budget, stop_reason, 1)

    async def post_review(http, token, repo, pr, sha, findings):
        seen.posted.append(findings)
        return None

    async def save_result(
        db, run_id, status, model="", result=None, statuses=(), error=None, comment_ids=None
    ):
        seen.saved = (status, error)

    async def files(*args):
        return [PrFile("a.py", "modified", "", {3})]

    async def nothing(*args):
        return {}

    async def no_hints(*args):
        return []

    async def checkout(*args):
        return Path(tmp_path)

    for name, fake in [
        ("run_agent", run_agent),
        ("post_review", post_review),
        ("save_result", save_result),
        ("get_pr_files", files),
        ("stricter_categories", nothing),
        ("run_linters", no_hints),
        ("checkout", checkout),
    ]:
        monkeypatch.setattr(worker, name, fake)
    settings = SimpleNamespace(
        llm_model="m",
        llm_daily_request_cap=100,
        llm_requests_per_minute=0,
        llm_timeout_seconds=45,
        review_deadline_seconds=225,
        agent_max_steps=8,
        agent_max_tokens=60_000,
        confidence_threshold=0.7,
        strict_confidence_threshold=0.9,
        comment_cap=5,
    )
    ctx = {"http": None, "settings": settings, "llm": object(), "db": FakeSession, "redis": None}

    async def run(results, seconds_ago=0.0):
        seen.results = list(results)
        started = time.monotonic() - seconds_ago
        await worker._review(ctx, "tok", 1, "o/r", 7, SHA, INFO, started)
        return seen

    return run


async def test_each_agent_pass_gets_the_review_deadline_and_llm_timeout(review):
    before = time.monotonic()
    seen = await review([("submitted", [GOOD])])

    budget = seen.budgets[0]
    assert budget.llm_timeout == 45
    assert before + 225 - 1 < budget.deadline <= time.monotonic() + 225


async def test_a_deadline_stop_posts_its_findings_and_says_it_stopped_early(review):
    seen = await review([("deadline", [GOOD])])

    assert seen.posted == [[GOOD]]
    assert seen.saved == ("done", STOPPED_EARLY["deadline"])
    assert "time limit" in STOPPED_EARLY["deadline"]


async def test_a_clean_first_pass_gets_a_second_look_when_time_allows(review):
    seen = await review([("submitted", []), ("submitted", [])])

    assert len(seen.budgets) == 2
    assert seen.saved == ("done", None)


async def test_the_second_look_is_skipped_near_the_deadline(review):
    # 225 s deadline, started 145 s ago: 80 s left, less than two 45 s LLM timeouts.
    seen = await review([("submitted", [])], seconds_ago=145)

    assert len(seen.budgets) == 1
    assert seen.saved == ("done", None)


async def test_shutdown_closes_the_gemini_client_even_if_another_close_fails():
    from app.agent.llm import GeminiLLM
    from app.queue.worker import shutdown

    closed = []
    llm = GeminiLLM("fake-test-key", "m")

    async def aclose():
        closed.append("gemini")

    llm.client.aio.aclose = aclose

    class BrokenHttp:
        async def aclose(self):
            raise RuntimeError("already closed")

    class Engine:
        async def dispose(self):
            closed.append("engine")

    await shutdown({"http": BrokenHttp(), "llm": llm, "engine": Engine()})

    assert sorted(closed) == ["engine", "gemini"]
