from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from vercel.queue import Topic, send

from app.core.config import get_settings

REVIEW_TTL_SECONDS = 3600  # released when the job ends for good, so a failed commit can re-queue
REPLY_TTL_SECONDS = 24 * 3600  # never released: one answer per reply
REPO_NAME = r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"  # same rule as the webhook


def review_job_id(repo: str, pr: int, sha: str) -> str:
    return f"review:{repo}:{pr}:{sha}"


class ReviewJob(BaseModel):
    kind: Literal["review"] = "review"
    repo: str = Field(pattern=REPO_NAME)
    pr: int = Field(gt=0)
    installation_id: int = Field(gt=0)
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    # Stored as the dedupe key's value: a job releases the key only while it is still its own.
    job_id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[0-9a-f]{32}$")


class ReplyJob(BaseModel):
    kind: Literal["reply"] = "reply"
    repo: str = Field(pattern=REPO_NAME)
    pr: int = Field(gt=0)
    installation_id: int = Field(gt=0)
    root_id: int = Field(gt=0)
    reply_id: int = Field(gt=0)
    body: str = Field(max_length=2000)
    diff_hunk: str = Field(max_length=4000)
    user_id: int = Field(gt=0)


# One Vercel Queues message. The subscriber validates it again on receipt.
Job = Annotated[ReviewJob | ReplyJob, Field(discriminator="kind")]
diffmate_jobs = Topic[Job]("diffmate-jobs")


async def _publish(redis, key: str, value: str, ttl: int, job: ReviewJob | ReplyJob) -> bool:
    """Vercel Queues has no job-ID dedupe of its own: a SET NX on the same key replaces arq's."""
    if not await redis.set(key, value, nx=True, ex=ttl):
        return False
    try:
        await send(diffmate_jobs, job)
    except BaseException:
        await redis.delete(key)  # so GitHub's redelivery can queue it again
        raise
    return True


async def enqueue_review(pool, *, repo: str, pr: int, sha: str, installation_id: int) -> bool:
    """Queue one review per commit. False = this commit is already queued or running."""
    if get_settings().queue_backend == "vercel":
        job = ReviewJob(repo=repo, pr=pr, sha=sha, installation_id=installation_id)
        key = review_job_id(repo, pr, sha)
        return await _publish(pool, key, job.job_id, REVIEW_TTL_SECONDS, job)
    # arq refuses a second job with the same ID.
    job = await pool.enqueue_job(
        "review_pr", repo, pr, sha, installation_id, _job_id=review_job_id(repo, pr, sha)
    )
    return job is not None


async def enqueue_reply(
    pool,
    *,
    repo: str,
    pr: int,
    installation_id: int,
    root_id: int,
    reply_id: int,
    body: str,
    diff_hunk: str,
    user_id: int,
) -> bool:
    """Queue one answer per reply comment (the reply's id is the job ID)."""
    if get_settings().queue_backend == "vercel":
        job = ReplyJob(
            repo=repo,
            pr=pr,
            installation_id=installation_id,
            root_id=root_id,
            reply_id=reply_id,
            body=body,
            diff_hunk=diff_hunk,
            user_id=user_id,
        )
        return await _publish(pool, f"reply:{repo}:{reply_id}", "1", REPLY_TTL_SECONDS, job)
    job = await pool.enqueue_job(
        "answer_reply",
        repo,
        pr,
        installation_id,
        root_id,
        body,
        diff_hunk,
        user_id,
        _job_id=f"reply:{repo}:{reply_id}",
    )
    return job is not None
