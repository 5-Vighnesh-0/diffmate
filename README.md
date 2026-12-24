# DiffMate

An AI reviewer for GitHub pull requests. It reads each change and leaves at most five inline comments, only where it finds a likely bug or security problem. It never changes your code, and it runs entirely on free tiers: $0.

**Live:** [diffmate-nine.vercel.app](https://diffmate-nine.vercel.app) · **[Install the GitHub App](https://github.com/apps/diffmate-vighnesh/installations/new)** (public repositories only) · [![CI](https://github.com/5-Vighnesh-0/diffmate/actions/workflows/ci.yml/badge.svg)](https://github.com/5-Vighnesh-0/diffmate/actions/workflows/ci.yml)

## Results at a glance

Measured on 60 pull requests from 10 open-source projects, each with a known answer. 12 were held back from all tuning. Numbers are for DiffMate as it runs now, with the second look (measured 2026-10-28).

| | Held-out set (12 PRs) | Tuning set (48 PRs) |
| --- | --- | --- |
| Comments that were right (precision) | **100%** | 100% |
| Bugs found (recall) | **60%** | 68% |
| False alarms per pull request | **0.00** | 0.00 |
| Cost per review | $0 (≈ $0.007 at paid prices) | $0 (≈ $0.006) |

When DiffMate comments, it has been right every time so far. It still misses some bugs (40% on the held-out set), and says so. Full tables below.

**Second look (2026-10-28):** when the first pass posts nothing, DiffMate now takes one focused second look (off-by-one, empty input, wrong operator, unsafe shell or SQL, unhandled errors). It raised recall from 30% to **60%** on the held-out set and from 55% to 68% on the tuning set, still with 100% precision and no false alarms, for about twice the AI requests on reviews that find nothing at first. Both runs reused the first-pass answers recorded on 2026-10-21 and re-checked only the cases where the first pass posted nothing.

**Real-world check (2026-10-28):** on a 30-PR slice of GitHub's [ReviewBench](https://github.com/review-bench/ReviewBench) (real pull requests, a seeded random sample of its Python and TypeScript PRs), DiffMate found **3 of 303** known issues (**1%**); both of the notes it posted were correct. My own benchmark uses small files with one planted bug each, so it overstates what DiffMate catches on real, large pull requests. Matching here is by file and line, an approximation of ReviewBench's AI-judged scoring, so it is not comparable with its leaderboard. Results: `benchmark/results/reviewbench-gemini-3.5-flash-lite.jsonl`.

## How it works

```mermaid
flowchart LR
  GH[GitHub pull request] -->|signed webhook| API[FastAPI on Vercel]
  API -->|one job per commit| Q[(Vercel Queues)]
  Q --> W[Review worker]
  W --> L[ruff and ESLint hints]
  W --> A[Agent: read-only tools, step and token caps]
  A --> G[Gemini Flash Lite, free tier]
  W -->|at most 5 inline comments| GH
  W --> DB[(Postgres on Neon)]
  U[Browser] --> API
  API -->|landing page and dashboard| U
  API --> DB
```

1. A GitHub App sends a webhook when a pull request is opened or updated. The API checks its signature, ignores replays, and queues one job per commit.
2. The worker downloads that commit and gives the AI four read-only tools: read a file, search the repository, view part of the diff, and find related tests. Hard caps: 8 steps, 60k tokens, and a daily request limit.
3. Findings are filtered (only on changed lines, confidence 70% or more, or 90% for kinds of notes the repo's votes marked mostly not useful; no duplicates; at most 5) and posted as one review. When DiffMate is 95% sure and knows the fix, the comment includes a GitHub suggestion the author can commit in one click; DiffMate itself never changes code. Reply to one of its notes and it answers in the thread: it explains why it stands by the note, or agrees it was wrong, strikes the note through, and counts that as a Not useful vote. On the landing page you can also run any of the recorded examples for real: it opens a pull request in a public sandbox repo and you watch DiffMate review it.
4. The dashboard shows every review in plain language, each note with Useful / Not useful buttons, and the AI's steps. Your votes become your own accuracy score.

## What is in it

- **The reviewer:** an agent loop on the Gemini Interactions API with function calling, stateless requests, and a forced final submit.
- **Security:** HMAC webhook checks with replay protection, GitHub App tokens scoped to one repository, read-only tools confined to the checkout, untrusted PR text wrapped and defused against prompt injection (8 of 8 planted attacks resisted), GitHub login with PKCE and CSRF tokens, per-user authorization, rate limits, strict CSP. Every control has a test.
- **The benchmark:** 60 offline cases (35 planted bugs, 15 real bug fixes undone, 10 bug-free changes), a resumable runner, and a scorer that compares three setups. `make bench`.
- **The frontend:** a scroll-driven landing page where your scroll moves a real recorded pull request through DiffMate, event by event with timestamps, until the comment lands on the bug; and a dashboard written for people new to code review.
- **Tests:** 241 backend tests (unit, security, integration on real Postgres and Redis) and frontend tests, run in CI with pip-audit, pnpm audit, and gitleaks on the full history.

## Benchmark

Three setups on the same cases: linters alone, the AI alone, and the AI with DiffMate's filters.

Held-out set (with the second look; before it: 30% recall):

<!-- bench:holdout -->
| Setup | Precision | Recall | FP / PR | Est. cost / PR | p50 | p95 |
| --- | --- | --- | --- | --- | --- | --- |
| 1. Linter only | 67% | 20% | 0.08 | $0.0000 | 0.1 s | 1.4 s |
| 2. Agent only | 100% | 60% | 0.00 | $0.0066 | 92.1 s | 203.7 s |
| 3. Agent + filtering | 100% | 60% | 0.00 | $0.0066 | 92.1 s | 203.7 s |

12 cases (holdout), `gemini-3.5-flash-lite+look-again`, case set `2fe57354e31e`, 115 requests. Cost is estimated at list price; the free tier costs $0.
<!-- /bench:holdout -->

The linters' 20% on the held-out set is really 10%: one of their two hits was an unrelated warning that happened to land within 3 lines of a bug.

Tuning set (with the second look; before it: 55% recall):

<!-- bench:dev -->
| Setup | Precision | Recall | FP / PR | Est. cost / PR | p50 | p95 |
| --- | --- | --- | --- | --- | --- | --- |
| 1. Linter only | 17% | 2% | 0.10 | $0.0000 | 0.2 s | 2.4 s |
| 2. Agent only | 100% | 68% | 0.00 | $0.0061 | 106.8 s | 248.8 s |
| 3. Agent + filtering | 100% | 68% | 0.00 | $0.0061 | 106.8 s | 248.8 s |

48 cases (dev), `gemini-3.5-flash-lite+look-again`, case set `2fe57354e31e`, 457 requests. Cost is estimated at list price; the free tier costs $0.
<!-- /bench:dev -->

What the numbers taught: the first run found 27% of bugs because the AI sometimes used all its steps without answering. Forcing a final submit doubled recall to 55%. Setups 2 and 3 match because the model posts few, confident findings, so the filter had nothing to remove.

## Limits, honestly

- It still misses bugs: 40% of the held-out ones. Divide-by-zero mistakes are a consistent blind spot for the free model.
- It runs on Gemini's free tier, where Google may use what it receives to improve its products, so it reviews public repositories only. Pull requests in private repositories are ignored.
- One free daily AI limit (about 20 to 40 reviews a day; reviews that find nothing at first take a second look) is shared by everyone using this deployment.
- Each review must finish within the free host's 5-minute limit. A very large pull request may get a partial review, and the dashboard says it stopped early.
- The hosted version gives the AI no ESLint hints for TypeScript (no Node.js on the free host); ruff hints for Python are expected to run (checked on the preview).

## Run it yourself

Prerequisites: Docker, Python 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 22 with pnpm.

```bash
cp .env.example .env    # fill in your own values (the comments in .env.example say where each comes from)
docker compose up       # Postgres, Redis, API, worker, frontend on 127.0.0.1
```

```bash
make test        # backend and frontend tests
make lint        # ruff and the frontend type check
make bench       # benchmark, tuning set (needs a free Gemini API key in .env)
make injection   # live prompt-injection suite
```

Hosting for $0 with no card: Vercel Hobby, Upstash Redis and Neon. `docker compose` and Render (`render.yaml`) still work with the arq queue.

## Tech stack

Python 3.12, FastAPI, SQLAlchemy 2 with Alembic, arq on Redis or Vercel Queues, Postgres, Gemini (`google-genai`), TypeScript, React 19, Vite, Motion, Vitest, Docker, GitHub Actions. Hosted on Vercel Hobby (free) with Upstash Redis and Neon Postgres (free).

## Contributing

DiffMate is a solo portfolio project, but fixes and ideas are welcome.

1. Open an issue first for anything bigger than a small fix.
2. Branch from `main` (`feat/...`, `fix/...`), write tests first for backend logic, and keep the change small.
3. Run `make lint` and `make test` before opening a pull request.
4. Never commit `.env` or any secret. No new dependency without a reason in the pull request.
5. Frontend: animate only `transform` and `opacity`, and keep the reduced-motion layout working.

## Security

Please report vulnerabilities privately through GitHub's **Report a vulnerability** button on this repository's Security tab, not in a public issue.

## License

[MIT](LICENSE). The benchmark cases contain excerpts of other open-source projects, which stay under their own licenses: [benchmark/cases/THIRD_PARTY.md](benchmark/cases/THIRD_PARTY.md).
