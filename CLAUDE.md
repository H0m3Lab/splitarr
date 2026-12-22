# CLAUDE.md: Splitarr

Guide for AI coding agents (and humans) working on this repository. Organization rules:
https://github.com/H0m3Lab/.github/blob/main/STANDARDS.md

## Purpose

Paste a YouTube link (or upload a song) and get the voice and the instrumental as two files, saved into a
folder a sync app already watches (so they appear on every PC). For one household on a home network.

## Architecture

Two programs that talk over HTTPS; the worker only makes outgoing calls.

- **Server** `app/splitarr.py` (FastAPI, Docker, always on): web page + JSON API, job queue, download with
  yt-dlp, decode to WAV with ffmpeg. Jobs are JSON files in `/data/jobs/<id>/job.json`. Threads:
  `prep_loop` (download + decode), `housekeeping_loop` (lease expiry, history expiry).
- **Worker** `worker/worker.py` (Windows PC with an NVIDIA GPU, boot task): polls `/api/worker/next`,
  downloads `input.wav`, runs `worker/separate.py` (audio-separator) in a child process, converts with
  ffmpeg, moves the two files into `SPLITARR_SAVE_DIR`, reports the saved paths.

Job states: `queued` → `prep` → `ready` → `splitting` (claimed, lease + attempt number) → `done` / `failed`.

## Stack

- Python 3.12; FastAPI + uvicorn, yt-dlp (+ deno for YouTube JS), ffmpeg; worker: requests, torch (CUDA),
  audio-separator
- Storage: JSON files per job, no database; no audio kept on the server
- Packaging: Docker (`Dockerfile`), Compose example `docker-compose.example.yml`; worker scripts in `deploy/`

## Repository layout

```
app/splitarr.py           server: routes, guard middleware, queue, download/decode
app/static/               index.html (running songs), history.html, login.html (sign in / setup), style.css, fonts
worker/worker.py          GPU worker loop (claim, split, save, report)
worker/separate.py        child process: audio-separator, prints one JSON line
deploy/setup-env.ps1      worker PC: venv, CUDA torch, packages, ffmpeg, deno
deploy/install-task.ps1   worker PC: boot task + token file ACL
deploy/lock-folder.ps1    worker PC: folder ACL (admins change, worker writes work/models/log only)
deploy/serve-worker.cmd   started by the task; reads C:\Splitarr\worker.env
deploy/restart.ps1        restart the worker (only Splitarr's own processes)
deploy/worker-constraints.txt  exact package versions for the worker PC
requirements.in / .txt    server packages / the same locked with versions + hashes (README: how to update)
tests/                    test_login.py + test_security.py (server), test_worker.py (worker)
docs/                     security audit reports
```

## Commands

| Task | Command |
|---|---|
| Install (server deps) | `pip install --require-hashes -r requirements.txt` |
| Test | `pip install httpx2==2.18.1 requests==2.34.2 && python tests/test_login.py && python tests/test_security.py && python tests/test_worker.py` |
| Lint | `ruff check --select E9,F63,F7,F82,F401,F841 .` |
| Run locally | `cd app && SPLITARR_DATA=./data SPLITARR_WORKER_TOKEN=$(openssl rand -hex 32) uvicorn splitarr:app --port 8790` |
| Docker image | `docker build -t splitarr:local .` |

CI (`.github/workflows/ci.yml`) runs compile, ruff, the test files, docker build and gitleaks. Keep it green.

## Configuration

Environment variables are documented in the README settings table, `.env.example` and
`deploy/worker.env.example`. When you add or change one: update them, give it a safe default, and add a
CHANGELOG line.

## Conventions

- The container runs read-only without capabilities (`docker-compose.example.yml`): write only to `/data`; `/tmp` is small
  memory. `guard()` puts the browser protections on every answer; `checked()` holds the checks.
- Plain-language user messages; every failure of a song ends in `failed` with a readable error.
- Each queue loop catches everything per job; one bad song never stops a thread.
- Child processes get `child_env()` (no `SPLITARR_*` values) and a timeout.
- Keep dependencies few; ask before adding one. Every download is pinned: server packages by hash, base images by
  digest, worker packages by version, ffmpeg/deno by version + SHA-256. The model file is checked by
  audio-separator itself (SHA-256 list in its package; 0.49.1 checks existing files too).
- The worker removes work folders of failed songs after `SPLITARR_KEEP_FAILED_DAYS` (`clean_work`).

## Data safety (do not break)

- The worker never overwrites a file in the save folder (adds `(2)`, `(3)`...) and never makes a
  half-written file visible there (copy to a hidden temp name, then rename).
- Removing a song from History never touches the saved files.
- `deploy/restart.ps1` must only stop Splitarr's own processes: other apps on the same PC run worker scripts too.

## Security

- Built-in login (0.4.0): the first visitor creates it (`/data/login.json`, PBKDF2 hash), signed session cookie,
  attempt limit, `python splitarr.py reset-login`. The guard middleware in `app/splitarr.py` checks, before any
  handler: host (IP, `localhost` or `SPLITARR_ALLOWED_HOSTS`), `X-Splitarr: 1` on every non-GET, size limits,
  then the login. `X-Forwarded-Proto` counts only from `SPLITARR_TRUSTED_PROXIES` (`scheme()`; uvicorn runs
  with `--no-proxy-headers`, so `request.client.host` is the real peer). No Origin/Referer check exists (CSRF
  guard = the header). Links only for `SPLITARR_ALLOWED_SITES` with YouTube-only extractors (no SSRF).
  Keep `tests/test_login.py` and `tests/test_security.py` passing.
- Routes: public (host check, header on POST): GET `/login`, `/setup`, `/style.css`, `/fonts/*`, `/api/status`
  (version only unless signed in), POST `/api/setup` (only while no login exists), `/api/login`. Login + host +
  header: every page, GET `/api/jobs`, POST `/api/jobs`, `/api/upload`, `/api/jobs/{id}/rerun`, `/api/logout`,
  DELETE `/api/jobs/{id}`. `/api/worker/*`: worker token (constant-time compare, in the guard before any body is
  read, max 64 KB) + required attempt number (fencing). No `/docs` or `/openapi.json`.
- Never hardcode credentials or private values (real IPs, host names, domains, keys, names). Use
  placeholders like `example.com` / `192.0.2.10` in code, tests, and docs.

## Releases

Semantic versioning. Version lives in `VERSION` in `app/splitarr.py`. Steps: CHANGELOG `[Unreleased]` →
new version section, bump version, commit, tag `vX.Y.Z`, GitHub release with the changelog section as notes.
Before a minor release (`vX.Y.0`) a different model audits the whole repo (H0m3Lab AUDIT.md).
