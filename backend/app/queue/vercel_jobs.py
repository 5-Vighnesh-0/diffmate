"""Vercel Queues subscriber (QUEUE_BACKEND=vercel): runs the arq worker's jobs on Vercel.

Listed under [[tool.vercel.subscribers]] in pyproject.toml; Vercel builds it into a private,
queue-triggered function. Delivery is at least once: claim_run and the review marker make a
repeat harmless. As with arq, only GitHub hiccups (arq's Retry) are retried."""

import asyncio
import logging

from arq import Retry
from arq.connections import RedisSettings, create_pool
from vercel.queue import Message, RetryAfter, subscribe

from app.core.config import get_settings
from app.queue.jobs import Job, ReplyJob, ReviewJob, diffmate_jobs, review_job_id
from app.queue.worker import MAX_TRIES, answer_reply, review_pr, shutdown, startup

log = logging.getLogger(__name__)

# Vercel Hobby kills a function at 300 s and bills a timed-out delivery for all of it. Counted
# from the start of the delivery; the review deadline (240 s) plus posting ends before it.
HARD_STOP_SECONDS = 270
# Deletes a review's dedupe key only while it holds this job's id: a newer job may own it.
RELEASE_IF_OURS = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"
)


async def _run(ctx: dict, job: ReviewJob | ReplyJob) -> None:
    if isinstance(job, ReviewJob):
        await review_pr(ctx, job.repo, job.pr, job.sha, job.installation_id)
    else:
        await answer_reply(
            ctx,
            job.repo,
            job.pr,
            job.installation_id,
            job.root_id,
            job.body,
            job.diff_hunk,
            job.user_id,
        )


async def _release(ctx: dict, job: ReviewJob | ReplyJob) -> None:
    """The job ended for good: a new event may queue this commit again. Best effort: if it
    fails, the key still expires within an hour."""
    if not isinstance(job, ReviewJob):
        return  # reply keys are never released: one answer per reply
    try:
        if "redis" not in ctx:  # setup failed before the pool was made
            url = (ctx.get("settings") or get_settings()).redis_url
            ctx["redis"] = await create_pool(RedisSettings.from_dsn(url), retry=0)
        key = review_job_id(job.repo, job.pr, job.sha)
        await ctx["redis"].eval(RELEASE_IF_OURS, 1, key, job.job_id)
    except Exception:
        log.warning("could not release the dedupe key of %s#%s", job.repo, job.pr, exc_info=True)


async def _close(ctx: dict) -> None:
    # Never raises: a failed close must not skip shutdown or hide a RetryAfter.
    if redis := ctx.get("redis"):
        try:
            await redis.aclose()
        except Exception:
            log.warning("could not close the Redis pool", exc_info=True)
    await shutdown(ctx)


@subscribe(topic=diffmate_jobs, consumer_group="jobs", max_concurrency=1, max_attempts=MAX_TRIES)
async def run_job(message: Message[Job]) -> None:
    """Returning acks the delivery; raising makes the queue deliver it again.

    Clients are built per delivery, not per instance: they are tied to the event loop, and how
    the runtime reuses loops between deliveries is not documented. Setup is milliseconds."""
    job = message.payload
    ctx: dict = {"job_try": message.metadata.delivery_count}
    limit = asyncio.timeout(HARD_STOP_SECONDS)
    ready = False
    try:
        try:
            async with limit:
                await startup(ctx)
                ctx["redis"] = await create_pool(RedisSettings.from_dsn(ctx["settings"].redis_url))
                ready = True
                await _run(ctx, job)
        except Retry as e:  # GitHub hiccup: arq's backoff; the key stays (still queued)
            raise RetryAfter((e.defer_score or 0) // 1000) from e
        except Exception as e:
            if not ready:
                # Setup failed before the job ran, so no AI quota was spent: try again.
                if ctx["job_try"] >= MAX_TRIES:
                    await _release(ctx, job)
                raise
            if isinstance(e, TimeoutError) and limit.expired():
                # review_pr saved the run as failed. No retry: it would likely time out again.
                log.error("%s job %s#%s hit the hard stop", job.kind, job.repo, job.pr)
            else:
                # Not retried, as with arq (VM-4): a retry would run the AI again or answer twice.
                # review_pr already saved its run as failed.
                log.exception("%s job %s#%s failed", job.kind, job.repo, job.pr)
        await _release(ctx, job)
    finally:
        await _close(ctx)
