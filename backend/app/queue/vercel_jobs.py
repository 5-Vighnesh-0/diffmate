"""Vercel Queues subscriber (QUEUE_BACKEND=vercel): runs the arq worker's jobs on Vercel.

Listed under [[tool.vercel.subscribers]] in pyproject.toml; Vercel builds it into a private,
queue-triggered function. Delivery is at least once: claim_run and the review marker make a
repeat harmless."""

import asyncio
import logging

from arq import Retry
from arq.connections import RedisSettings, create_pool
from vercel.queue import Message, RetryAfter, subscribe

from app.queue.jobs import Job, ReplyJob, ReviewJob, diffmate_jobs, review_job_id
from app.queue.worker import MAX_TRIES, answer_reply, review_pr, shutdown, startup

log = logging.getLogger(__name__)

# Vercel Hobby kills a function at 300 s, and bills a timed-out delivery for all of it.
HARD_STOP_SECONDS = 285


async def handle(ctx: dict, job: ReviewJob | ReplyJob) -> None:
    """Run one job under the hard stop. Returning acks the delivery; raising retries it."""
    key = review_job_id(job.repo, job.pr, job.sha) if isinstance(job, ReviewJob) else None
    limit = asyncio.timeout(HARD_STOP_SECONDS)
    try:
        async with limit:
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
    except Retry as e:  # GitHub hiccup: same backoff as arq; the key stays (still queued)
        raise RetryAfter((e.defer_score or 0) // 1000) from e
    except Exception as e:
        if isinstance(e, TimeoutError) and limit.expired():
            # review_pr saved the run as failed. No retry: it would most likely time out again.
            log.error(
                "%s job %s#%s hit the %s s hard stop", job.kind, job.repo, job.pr, HARD_STOP_SECONDS
            )
        elif key is None:
            # Never retried, as with arq's max_tries=1: a retry could answer twice.
            log.exception("reply job %s#%s failed", job.repo, job.pr)
            return
        elif ctx["job_try"] < MAX_TRIES:
            raise  # the queue delivers it again; the key stays
        else:
            await ctx["redis"].delete(key)
            raise
    if key:
        await ctx["redis"].delete(key)  # ended for good: a new event may queue this commit again


@subscribe(topic=diffmate_jobs, consumer_group="jobs", max_concurrency=1, max_attempts=MAX_TRIES)
async def run_job(message: Message[Job]) -> None:
    # Built per delivery, not per instance: the clients are tied to the event loop, and how the
    # runtime reuses loops between deliveries is not documented. Setup is milliseconds.
    ctx: dict = {"job_try": message.metadata.delivery_count}
    try:
        await startup(ctx)
        ctx["redis"] = await create_pool(RedisSettings.from_dsn(ctx["settings"].redis_url))
        await handle(ctx, message.payload)
    finally:
        if redis := ctx.get("redis"):
            await redis.aclose()
        await shutdown(ctx)
