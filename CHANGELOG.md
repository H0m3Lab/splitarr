# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

[Unreleased]: https://github.com/H0m3Lab/splitarr/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/H0m3Lab/splitarr/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/H0m3Lab/splitarr/releases/tag/v0.3.0
