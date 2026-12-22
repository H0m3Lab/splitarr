# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Docs
- Plain-English code comments, section by section (no code changes).

## [0.4.4] - 2026-12-16

### Added
- App logo: browser tab icon, iPhone home-screen icon, and the logo beside the name on the main and sign-in pages.

## [0.4.3] - 2026-12-14

### Security
- Worker API: the progress, result and failure requests were read in full (up to 305 MB) before the worker token was
  checked. The token is now checked first, and these requests may be at most 64 KB. (Codex weekly audit 2026-12-13.)
- Worker: `HF_TOKEN`, if set on the PC, was handed to the child programs. Only `HF_HOME`, `HF_HUB_CACHE` and
  `HF_HUB_OFFLINE` are now.
- Downloads have fixed versions: server packages by checksum (`requirements.txt`, made from `requirements.in`),
  base images by digest, worker packages by version (`deploy/worker-constraints.txt`), ffmpeg and deno by version and
  SHA-256. `setup-env.ps1` stops when a download or a pip step fails. (The server's ffmpeg still comes from Debian.)
- `restart.ps1` checks a process's start time and holds on to it before stopping it, and ignores processes that only
  carry the number of an old parent, so it can't stop another program that got a reused process number. It no longer
  starts a second worker when the old one could not be stopped.

### Added
- The worker removes the work folders of failed songs after `SPLITARR_KEEP_FAILED_DAYS` (default 7, 0 = never); they
  hold the whole song and were kept for ever.

### Fixed
- `setup-env.ps1` said "DONE" when PyTorch could not load (Visual C++ Redistributable missing on a clean Windows). It
  now stops and says what to install.

### Changed
- Rebuilding the image no longer brings a newer yt-dlp by itself. README, "Updating the pinned versions", has the
  command for when YouTube changes.

## [0.4.2] - 2026-12-09

### Security
- The worker gave its child programs (ffmpeg, nvidia-smi, the separator) every environment variable except
  `SPLITARR_*`, so other apps' keys set on the PC reached programs that parse files from the internet. It is now an
  allow-list (system names plus `CUDA_*`, `TORCH_*`, `PYTORCH_*`, `HF_*`).
- CI test packages are pinned (`httpx2`, `requests`). (Claude weekly audit 2026-12-09.)

## [0.4.1] - 2026-12-09

### Security
- Requests with a chunked body are refused (411). Their size could not be checked up front, so an anonymous
  300 MB login request was read into memory whole.
- Worker installer: Administrators now take ownership of `C:\Splitarr`, and a folder an earlier run did not lock is
  removed and set up again, so programs planted there by another account are never run elevated.

### Fixed
- A song deleted at the moment it was about to be prepared could stop the preparing thread for good; the step now
  happens under the lock and the loop survives any single failure.

## [0.4.0] - 2026-12-09

### Added
- Built-in login. The first person to open the page creates the admin login (user name + password of at least
  12 characters); everyone after that gets a sign-in page. "Sign out" on both pages signs out every browser.
  `python splitarr.py reset-login` (in Docker: `docker exec splitarr python splitarr.py reset-login`) removes the
  login, so the next visitor creates a new one. The login is kept in `/data/login.json`.
- Setting `SPLITARR_TRUSTED_PROXIES`: the https reverse proxy's address, so the sign-in cookie is marked Secure.

### Security
- The web API had no authentication: the `X-Splitarr` header is only a CSRF guard, so any client on the network
  that could reach the server (under an IP address or an allowed name) could list every song, add songs, upload
  files, run songs again and remove them (which deletes their folder). Every page and `/api/*` route now needs the
  login (password stored only as a PBKDF2-SHA256 hash, constant-time compares, HMAC-signed session cookie that is
  HttpOnly, SameSite=Strict and Secure over HTTPS, 10 failed sign-ins per 15 minutes per address, sign-in forms
  limited to 64 KB). The host check and the `X-Splitarr` header stay. Public on purpose: the sign-in page, its
  style sheet and fonts, and `/api/status`, which now shows only the version unless signed in. `/api/worker/*`
  keeps its worker token. Regression tests: `tests/test_login.py`.
- The cookie's Secure flag believed `X-Forwarded-Proto` from any client. It is now believed only from the new
  setting `SPLITARR_TRUSTED_PROXIES` (IP addresses or networks, default none; junk entries are refused with a
  log line), and the Docker image starts uvicorn with `--no-proxy-headers`, so the address checked is the real
  connecting one. Splitarr has no Origin/Referer check (its CSRF guard is the `X-Splitarr` header), so nothing
  else depended on the scheme. Found by a Codex review; proven with a failing test first.
- Worker answers could skip the attempt fencing: progress, input, result and fail checked the attempt number only
  when one was sent, so a late answer from a claim whose lease had run out could leave it out and still finish,
  fail or delete the input of the current claim. The attempt number is now required on all four (the worker
  always sends it). Regression test in `tests/test_security.py`.
  The login and attempt-number leads were found by a Codex read-only audit (2026-12-09), proven with failing
  tests before the fix.

## [0.3.1] - 2026-12-08

### Security
- The worker folder `C:\Splitarr` inherited the rights of `C:\`, so any signed-in account, and service accounts such as
  other apps' workers, could change `python.exe`, `ffmpeg.exe` or `serve-worker.cmd`, which then ran as the worker
  account (and during the elevated setup). New `deploy/lock-folder.ps1`, called by `setup-env.ps1` and
  `install-task.ps1`: a fresh rule list (Administrators + SYSTEM full, Users read/run), planted entries inside reset,
  and the worker account may write only to `work\`, `models\` and `worker.log`. Tested on Windows: before, LOCAL
  SERVICE could change every file; after, nothing, and it can't read `worker.env`. Server code is unchanged.
  Found by Codebrief's weekly AI audit.

## [0.3.0] - 2026-12-08

First public release (0.1 and 0.2 were private test builds).

### Added
- Web page: paste a YouTube link or upload a song, pick MP3, WAV or FLAC. The page shows only songs in
  progress; a finished song shows where it was saved.
- History page: date, song, link, saved paths or error, time taken; Run again and Remove.
- Always-on server (Docker) plus a Windows GPU worker that polls it: no inbound port on the worker PC.
- Worker splits with audio-separator (BS-RoFormer), waits for a busy GPU and falls back to the CPU,
  and saves "<Song> - Voice" / "<Song> - Instrumental" into a synced folder without ever overwriting.
- Songs wait in line while the worker PC is off; a lease returns a song to the queue if the worker vanishes.
- Song names from YouTube's track field, or the title without "(Official Video)"-style noise.

### Security
Full audit before the first public release (Claude + an independent Codex pass), see
`docs/security-audit-2026-12-08.md`. Fixed, each with a regression test in `tests/`:
- A pasted link could make the server fetch internal addresses (SSRF through yt-dlp's generic extractor).
  Links must now point to `SPLITARR_ALLOWED_SITES` (default youtube.com, youtu.be) and only the YouTube
  extractors run.
- No CSRF / DNS-rebinding protection: the page now answers only under an IP, `localhost` or
  `SPLITARR_ALLOWED_HOSTS`, and every change needs the `X-Splitarr: 1` header (forces a CORS preflight).
- Worker device names were put into the page unescaped; device values are now cleaned and escaped.
- The worker token was passed to the splitter and ffmpeg child processes; children now get an environment
  without any `SPLITARR_*` value.
- The worker accepted `http://` and followed redirects while sending its token; it now requires https and
  never follows redirects.
- A late answer from a worker whose lease had expired could finish a re-assigned song; claims now carry an
  attempt number and old attempts are refused. Long splits renew the lease every 5 minutes.
- No time limits on ffmpeg / splitting, no queue limit, live streams and unknown-length videos accepted,
  uploads decoded without a length cap, request size checked only after parsing: all limited now
  (`SPLITARR_MAX_ACTIVE`, `SPLITARR_FFMPEG_TIMEOUT`, `SPLITARR_SPLIT_TIMEOUT`, `-t`, Content-Length check).
- ffmpeg now runs with `-protocol_whitelist file` (a crafted "audio" playlist can't open URLs).
- A non-ASCII worker token caused a 500 instead of 401; `/openapi.json` was public; uvicorn trusted
  forwarded headers from anyone. All fixed.
- Files are copied into the synced folder under a temporary name and renamed, so a sync client never sees
  half a file (also when the save folder is on another drive).

[Unreleased]: https://github.com/H0m3Lab/splitarr/compare/v0.4.3...HEAD
[0.4.3]: https://github.com/H0m3Lab/splitarr/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/H0m3Lab/splitarr/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/H0m3Lab/splitarr/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/H0m3Lab/splitarr/compare/v0.3.1...v0.4.0
[0.3.1]: https://github.com/H0m3Lab/splitarr/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/H0m3Lab/splitarr/releases/tag/v0.3.0
