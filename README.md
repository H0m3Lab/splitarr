<p align="center"><img src="app/static/logo.svg" alt="Splitarr logo" width="120"></p>

# Splitarr

Paste a YouTube link (or upload a song) and get **Voice** and **Instrumental** as two files, saved into a
folder your sync app already watches (OneDrive, Nextcloud, Syncthing...), so they show up on your other PCs
by themselves.

Two parts:

- **Server** (`app/`, Docker, always on): the web page, the queue, the download (yt-dlp + deno) and the
  decode to WAV.
- **GPU worker** (`worker/`, a Windows PC with an NVIDIA GPU): asks the server for songs, splits them with
  [python-audio-separator](https://github.com/nomadkaraoke/python-audio-separator) (BS-RoFormer,
  `model_bs_roformer_ep_317_sdr_12.9755.ckpt`), converts to MP3/WAV/FLAC, puts the two files into
  `SPLITARR_SAVE_DIR` and reports the saved paths. It only makes outgoing connections.

The main page shows the songs in progress; when one finishes it tells you where it was saved. The History
page lists every song with its link, result and time taken, with **Run again** and **Remove**.

When the worker PC is off, songs wait ("Waiting for <PC>") and finish when it is back. If the GPU is busy
(less than `SPLITARR_GPU_MIN_FREE_MB` free), the worker waits `SPLITARR_GPU_WAIT_SECONDS`, then splits that
song on the CPU. The server keeps no audio, only the history (`SPLITARR_KEEP_DAYS`).

Only download what you have the right to. Respect YouTube's terms and the artists' rights.

## Install

### Server (Docker)

```sh
cp docker-compose.example.yml docker-compose.yml   # set SPLITARR_ALLOWED_HOSTS + the data path
cp .env.example .env                               # SPLITARR_WORKER_TOKEN=$(openssl rand -hex 32)
mkdir -p data && sudo chown 99:100 data             # or your data path; the app runs as user 99, group 100
docker network create apps                         # skip if it exists; your reverse proxy joins it too
docker compose up -d --build
```

Put it behind your reverse proxy with HTTPS (container port 8790; the worker refuses plain `http://`), and open the page under a
name listed in `SPLITARR_ALLOWED_HOSTS`. Open it right away: the first visitor creates the admin login.

### GPU worker (Windows, as admin)

Run the scripts in Windows PowerShell (not PowerShell 7). Needs an NVIDIA card with a current driver, Python 3.12 for all users (`C:\Program Files\Python312`) and the
Microsoft Visual C++ Redistributable (x64).

1. `deploy\setup-env.ps1`: locks `C:\Splitarr` (only Administrators + SYSTEM may change it, see
   `deploy\lock-folder.ps1`), then venv, CUDA torch, audio-separator, ffmpeg, deno. Keep `lock-folder.ps1` and
   `worker-constraints.txt` next to it. Every package and download has a fixed version.
2. Copy `worker\` to `C:\Splitarr\worker`, and `deploy\serve-worker.cmd` + `deploy\restart.ps1` to `C:\Splitarr\`.
3. Copy `deploy\worker.env.example` to `C:\Splitarr\worker.env`: server URL, the same token, and optionally
   `SPLITARR_SAVE_DIR` (default `C:\MyDrive\Songs`). Save it as plain text without a BOM; only `SPLITARR_` lines count.
4. `deploy\install-task.ps1 [-User <account>]`: boot task "Splitarr Worker", and locks `worker.env`: that
   account may read it, only SYSTEM and Administrators may change it. The account may write only to `work\`, `models\` and `worker.log`.

Already installed before 0.3.1? Run `powershell -ExecutionPolicy Bypass -File deploy\lock-folder.ps1 -Account <PC>\<user>`
once as admin. On a PC that other people (or services) use, also delete `C:\Splitarr\venv` and `tools` and run
`setup-env.ps1` again: until now anyone signed in could change them.

If setup finds a `C:\Splitarr` it does not trust, it moves it to `C:\Splitarr.untrusted-<date>` and starts over; `worker.env` can be
copied back from there.

Update the worker: copy the new files (step 2), run `deploy\lock-folder.ps1` as admin, then `C:\Splitarr\restart.ps1` (it stops only Splitarr's own
Python processes). The model downloads itself on the first song.

## Settings

| Server | Default | Worker | Default |
|---|---|---|---|
| SPLITARR_WORKER_TOKEN | (required) | SPLITARR_URL | (required, https) |
| SPLITARR_ALLOWED_HOSTS | (none: only IPs + localhost) | SPLITARR_WORKER_TOKEN | (required) |
| SPLITARR_ALLOWED_SITES | youtube.com,youtu.be | SPLITARR_SAVE_DIR | C:\MyDrive\Songs |
| SPLITARR_WORKER_NAME | the GPU PC | SPLITARR_MODEL | BS-RoFormer ep317 |
| SPLITARR_MAX_MINUTES | 30 | SPLITARR_GPU_MIN_FREE_MB | 4000 |
| SPLITARR_MAX_UPLOAD_MB | 300 | SPLITARR_GPU_WAIT_SECONDS | 180 |
| SPLITARR_MAX_ACTIVE | 25 | SPLITARR_SPLIT_TIMEOUT | 10800 |
| SPLITARR_FFMPEG_TIMEOUT | 900 | SPLITARR_KEEP_FAILED_DAYS | 7 (0 = for ever) |
| SPLITARR_LEASE_SECONDS | 2700 | | |
| SPLITARR_MAX_ATTEMPTS | 3 | | |
| SPLITARR_KEEP_DAYS | 365 | | |
| SPLITARR_TRUSTED_PROXIES | (none) | | |

## Security model

The page has its own login. **The first person to open it creates the admin login**, so open it yourself right
after the first start. After that everyone gets a sign-in page; "Sign out" signs out every browser.

- Forgot the password? `docker exec splitarr python splitarr.py reset-login` removes the login (songs and history
  stay); the next person to open the page creates a new one, so open it right away.
- The password is stored only as a PBKDF2 hash in `/data/login.json`. Sessions last 30 days. Ten wrong
  sign-ins lock that address out for 15 minutes (behind a reverse proxy everyone shares the proxy's address:
  open the page by IP meanwhile).
- Outside the login: the sign-in page, `/api/status` (version only, for health checks) and the worker API.
- Behind an https reverse proxy, set `SPLITARR_TRUSTED_PROXIES` to the proxy's IP address or network
  (`192.0.2.10`, `198.51.100.0/24`, comma-separated) so its `X-Forwarded-Proto` is believed and the sign-in cookie
  is marked Secure. From any other address that header is ignored; the container log names an address that sent
  it. Empty (default) = ignored from everyone.

- The page answers only under an IP address, `localhost` or a name in `SPLITARR_ALLOWED_HOSTS`
  (anything else gets "Unknown host name", which stops DNS rebinding).
- Every change (add, upload, run again, remove) needs the `X-Splitarr: 1` header, which the page sends and
  a foreign web page can't (CSRF).
- Links are accepted only for `SPLITARR_ALLOWED_SITES`, and only yt-dlp's YouTube extractors run, so the
  server never fetches other addresses (SSRF).
- The worker API (`/api/worker/*`) needs `SPLITARR_WORKER_TOKEN`; the worker talks HTTPS only, never follows
  redirects, and its child processes never see the token.

Audit reports are in `docs/`. Tests: `python tests/test_login.py`, `python tests/test_security.py` and
`python tests/test_worker.py`.

## Troubleshooting

- **Locked out or forgot the password**: `docker exec splitarr python splitarr.py reset-login`, then open the page
  and create the login again.
- **"Unknown host name"**: add the name you open the page under to `SPLITARR_ALLOWED_HOSTS`.
- **"Only YouTube links can be split"**: the link's site is not in `SPLITARR_ALLOWED_SITES`.
- **YouTube downloads fail**: YouTube changed and yt-dlp needs an update. Install the newest Splitarr release, or
  update yt-dlp yourself: see "Updating the pinned versions".
- **Songs stay "Waiting for <PC>"**: the worker PC is off or asleep; otherwise read `C:\Splitarr\worker.log`.
- **A song failed**: the History page shows the error; the details are in
  `C:\Splitarr\work\<id>\separate.log` on the worker (kept only for failed songs, for
  `SPLITARR_KEEP_FAILED_DAYS`).
- **Worker exits at once**: `SPLITARR_URL` must start with `https://` and the token must be set.

## Updating the pinned versions

Server packages are fixed in `requirements.txt` (version + checksum), so a rebuild never pulls in something new by
itself. To get the newest yt-dlp, run this next to the Dockerfile and rebuild with `docker compose up -d --build`:

```sh
docker run --rm -v "$PWD:/w" -w /w python:3.12-slim sh -c "pip install -q uv && uv pip compile --universal \
  --python-version 3.12 --generate-hashes -P yt-dlp -P yt-dlp-ejs requirements.in -o requirements.txt"
```

Use `--upgrade` in place of the two `-P` options to update everything. The base images are fixed by digest in the
`Dockerfile` (`docker buildx imagetools inspect python:3.12-slim` shows the current one); take the new one now and
then for system security fixes. The worker's versions are in `deploy/worker-constraints.txt`.

## Releases and contributing

Versions follow [Semantic Versioning](https://semver.org/); see [CHANGELOG.md](CHANGELOG.md) and the GitHub
releases. Contributions follow the H0m3Lab
[contributing guide](https://github.com/H0m3Lab/.github/blob/main/CONTRIBUTING.md); report security issues
privately through GitHub's "Report a vulnerability".

## License

[MIT](LICENSE)
