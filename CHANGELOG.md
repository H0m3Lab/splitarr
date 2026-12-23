# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.7] - 2026-12-23

### Security
- Worker setup on the GPU PC: Python and pip ran as administrator with the settings of the signed-in user, who could use them to
  run code as administrator. They run isolated now, and proxy, certificate and temp settings are cleared first.
- `worker.env` is read-only for the worker account and can only hold `SPLITARR_` settings.
- The setup no longer follows links when it locks `C:\Splitarr`. A folder it did not make is moved aside instead of deleted.
- Stricter checks of the host name and of job ids.

**Existing worker PCs:** copy `deploy\serve-worker.cmd` to `C:\Splitarr\` and run `deploy\lock-folder.ps1` and then `deploy\restart.ps1` in
Windows PowerShell as administrator. Changing `worker.env` needs an administrator from now on.
Other settings in it (such as `CUDA_VISIBLE_DEVICES`) no longer count: set those for the whole PC.

### Fixed
- A song whose worker keeps going silent fails after `SPLITARR_MAX_ATTEMPTS` (3) tries instead of going round for ever.
- A result that arrives just as the worker's time runs out is no longer thrown away.

## [0.4.6] - 2026-12-22

### Fixed
- An uploaded song longer than `SPLITARR_MAX_MINUTES` was cut off at the limit and still reported as done. It is refused now,
  with the reason on the page.
- The GPU PC showed as offline during most of a split.
- When the server could not be told that a song was saved, the song was reported as failed or split again, which saved a
  second copy ("(2)"). The worker now tries again, and remembers saved songs until the server knows.
- When the second file could not be converted, the first one was already in the save folder. Both are converted first.
- Worker setup on a Windows in another language: running `setup-env.ps1` again would have removed an existing
  `C:\Splitarr`, and `install-task.ps1` could not protect the token file.

**Update the worker too** (`worker\worker.py`, then `deploy\restart.ps1`): most of these fixes are in it.

## [0.4.5] - 2026-12-22

### Security
- An uploaded "audio" file that was really a play list could make ffmpeg read another audio file from the server's data
  folder. ffmpeg may now open only real audio and video formats.
- The history page's file could be fetched without signing in by writing `/fonts/../` in the address. It holds no songs or
  settings, only the page itself; such addresses are now refused.
- Every answer carries browser protections (no framing by other sites, no content from other sites, no address leaks).
- Behind a proxy that adds to `X-Forwarded-Proto`, the value the proxy added counts, not the one the visitor sent.
- The worker token is removed from the server's environment once read, and must be at least 32 characters. **The server
  does not start with a shorter one**: make one with `openssl rand -hex 32` and set it on the worker PC too.
- A session cookie with a non-ASCII signature gave an error page (500). It is refused like any other wrong cookie.

### Fixed
- After a server restart (or a short silence) the worker goes on with its song; its work was thrown away and done again.
- Deleting a song at the moment the worker claimed it could remove a song being split.
- A download is given up after 30 minutes, so it no longer holds up the songs behind it for ever.
- An upload that failed (disk full, browser closed) left its file behind. Large uploads wait in the data folder now, not in
  `/tmp`.

### Changed
- The Compose example runs the container locked down: read-only file system, no Linux capabilities, no new privileges,
  logs capped at 30 MB. **If you copy these lines into your own compose file, copy all of them**: `read_only` needs the
  `tmpfs: [/tmp]` line. Keep the data folder writable for user 99:100.
- The Docker health check no longer goes through a proxy set for the container, and reads the whole answer.

### Docs
- Plain-English code comments, section by section.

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
