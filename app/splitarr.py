"""Splitarr server: paste a YouTube link (or upload a song), get Voice + Instrumental in MyDrive.

Runs all the time (Docker on the main server). The heavy splitting is done by a GPU worker PC that
polls this server (worker/worker.py). Flow of one song:
  queued    -> server downloads (yt-dlp) and decodes to WAV           (prep thread)
  ready     -> waiting for the worker PC
  splitting -> a worker claimed it (lease; back to ready if the worker vanishes)
  done      -> the worker converted and saved the two files into its synced folder (only the paths come back)
  failed

How it fits together
  Called by: browsers (web page + JSON API) and the GPU worker (/api/worker/*). uvicorn runs this file.
  Reads and writes: only /data (jobs/<id>/job.json, the song while it is being prepared, login.json).
  Talks to: YouTube, through yt-dlp.
  Runs: ffmpeg (decode); yt-dlp itself starts deno for YouTube's JavaScript, and ffmpeg for some formats.
  Not trusted: everything a browser sends, uploaded files, and all that comes from YouTube (titles, audio).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import ipaddress
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# --- Settings: read from the environment once, at start. README has the table.
VERSION = "0.4.7"
APP_DIR = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SPLITARR_DATA", "/data"))
JOBS = DATA / "jobs"
# read once, then removed from the environment, so no program started from here (ffmpeg, deno) can see it
WORKER_TOKEN = os.environ.pop("SPLITARR_WORKER_TOKEN", "")
if WORKER_TOKEN and len(WORKER_TOKEN) < 32:
    sys.exit("SPLITARR_WORKER_TOKEN must be at least 32 characters (make one with: openssl rand -hex 32).")
WORKER_NAME = os.environ.get("SPLITARR_WORKER_NAME", "the GPU PC")
MAX_MINUTES = int(os.environ.get("SPLITARR_MAX_MINUTES", "30"))
MAX_UPLOAD_MB = int(os.environ.get("SPLITARR_MAX_UPLOAD_MB", "300"))
LEASE_SECONDS = int(os.environ.get("SPLITARR_LEASE_SECONDS", "2700"))
# How often a song is handed out again after the worker went silent; then it fails instead of going round for ever.
MAX_ATTEMPTS = int(os.environ.get("SPLITARR_MAX_ATTEMPTS", "3"))
KEEP_DAYS = int(os.environ.get("SPLITARR_KEEP_DAYS", "365"))  # history records only; no audio is kept
FFMPEG = os.environ.get("SPLITARR_FFMPEG", "ffmpeg")
# Formats ffmpeg may open (demuxer names). Playlist formats (hls, concat...) would read other files on this server.
INPUT_FORMATS = "mp3,wav,flac,ogg,mov,mp4,m4a,matroska,webm,aac,asf"
DOWNLOAD_SECONDS = 1800   # a download that takes longer is given up, so it can't hold up the songs behind it
FFMPEG_TIMEOUT = int(os.environ.get("SPLITARR_FFMPEG_TIMEOUT", "900"))
MAX_ACTIVE = int(os.environ.get("SPLITARR_MAX_ACTIVE", "25"))
# Sites a pasted link may point to (exact name or a sub-domain of it). Anything else is refused, so a
# pasted link can never make the server fetch internal addresses.
ALLOWED_SITES = [h.strip().lower() for h in os.environ.get("SPLITARR_ALLOWED_SITES", "youtube.com,youtu.be").split(",") if h.strip()]
# Names the web page answers under (besides IP addresses and localhost): stops DNS rebinding.
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("SPLITARR_ALLOWED_HOSTS", "").split(",") if h.strip()}
# Reverse proxies (IPs or networks, comma-separated) whose X-Forwarded-Proto header is believed. Default none:
# any client can send that header, so from anyone else it is ignored. Parsed by parse_networks() below.
TRUSTED_PROXIES_RAW = os.environ.get("SPLITARR_TRUSTED_PROXIES", "")
# Output format -> ffmpeg options. The keys are also the only formats a job may ask for. worker.py has its own copy.
FORMATS = {"mp3": ["-c:a", "libmp3lame", "-b:a", "320k"], "wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"]}
# Job ids are made here (12 hex digits) and used as folder names, so anything else is refused.
# \Z, not $: $ also accepts a line break at the end. Proven: tests/test_security.py "job id with a line break".
JOB_ID = re.compile(r"^[a-f0-9]{12}\Z")
# Bracketed video noise cut from titles, such as "(Official Video)" or "[Lyrics]".
NOISE = re.compile(r"\s*[\(\[][^\)\]]*\b(official|lyrics?|lyric video|audio|video|visuali[sz]er|hd|4k|mv)\b[^\)\]]*[\)\]]", re.I)

# --- Shared state. `jobs` is the list in memory, job.json on disk is the copy that survives a restart.
# `lock` guards both. prep_q holds the ids waiting for download. worker_seen = the GPU PC's last call.
JOBS.mkdir(parents=True, exist_ok=True)
# Large uploads wait here while they come in. Python would use /tmp, which is small memory in a locked-down container.
UPLOAD_TMP = DATA / "tmp"
UPLOAD_TMP.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(UPLOAD_TMP)
for _left in UPLOAD_TMP.iterdir():   # uploads cut off by a crash. Proven: "leftovers of a cut-off upload are removed at start"
    if _left.is_file():
        _left.unlink(missing_ok=True)
jobs: dict[str, dict] = {}
lock = threading.Lock()
prep_q: "queue.Queue[str]" = queue.Queue()
worker_seen = {"at": 0.0, "device": None}


# ---------- storage ----------
def job_dir(jid: str) -> Path:
    return JOBS / jid


# Write job.json under a temporary name first: a crash never leaves a half-written record.
def save(job: dict) -> None:
    p = job_dir(job["id"]) / "job.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1), encoding="utf-8")
    tmp.replace(p)


# Change some fields and save. Does nothing when the job was deleted meanwhile.
def update(jid: str, **kw) -> None:
    with lock:
        job = jobs.get(jid)
        if job:
            job.update(kw)
            save(job)


# At start: read every job folder back in. Unreadable records are skipped. A half-done download starts again, and a
# song the worker held goes back to 'ready'; if that worker reports again before anyone else claims it, it goes on (claimed()).
def load_jobs() -> None:
    for p in JOBS.glob(".upload-*"):   # uploads cut off by a stop: never a song yet
        p.unlink(missing_ok=True)
    for d in sorted(JOBS.iterdir()):
        f = d / "job.json"
        if not (d.is_dir() and JOB_ID.match(d.name) and f.exists()):
            continue
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        jobs[job["id"]] = job
        st = job["status"]
        if st in ("queued", "prep"):
            job.update(status="queued", stage="Waiting in line")
            prep_q.put(job["id"])
        elif st == "splitting":
            job.update(status="ready", stage=f"Waiting for {WORKER_NAME}", lease=None)
        save(job)


# Create the job's folder and record and put it in line. source_file (uploads) is moved into the folder.
def new_job(kind: str, source: str, fmt: str, title: str, source_file: Path | None = None) -> dict:
    jid = uuid.uuid4().hex[:12]
    job_dir(jid).mkdir(parents=True)
    if source_file:
        source_file.replace(job_dir(jid) / f"source{source_file.suffix}")
    job = {"id": jid, "kind": kind, "source": source, "format": fmt, "title": title,
           "status": "queued", "stage": "Waiting in line", "error": None, "files": {}, "saved": {},
           "device": None, "lease": None, "created": time.time(), "started": None, "finished": None}
    with lock:
        jobs[jid] = job
        save(job)
    prep_q.put(jid)
    return job


# End a job as failed: remove its audio, keep the record so the page can show why.
def fail_locked(job: dict, msg: str) -> None:
    """The caller holds the lock, so a check right before it still holds."""
    clear_audio(job["id"])
    job.update(status="failed", stage="Failed", error=msg[:500], finished=time.time(), lease=None)
    save(job)


# The same for callers that do not hold the lock.
def fail(jid: str, msg: str) -> None:
    with lock:
        job = jobs.get(jid)
        if job:
            fail_locked(job, msg)


# Everything in the job's folder except its record.
def clear_audio(jid: str) -> None:
    d = job_dir(jid)
    if d.exists():
        for f in d.iterdir():
            if f.name not in ("job.json", "job.tmp"):
                try:
                    f.unlink(missing_ok=True)
                except OSError as e:   # the song is finished all the same
                    print(f"{jid}: could not remove {f.name}: {e}", flush=True)


# ---------- prep: download + decode ----------
def song_name(info: dict) -> str:
    """'Song Name': YouTube Music's track field, else the title without channel/video noise."""
    name = info.get("track") or info.get("title") or "song"
    name = re.split(r"\s+[|•]\s+", name)[0]
    return NOISE.sub("", name).strip() or "song"


# A title as part of a Windows file name: no path or reserved characters, at most 120 characters. The worker cleans
# it again on its side.
def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip().strip(".")
    return (s or "song")[:120]


# Stops a pasted link from making the server fetch other addresses (internal ones too): the host must be an allowed
# site or a real sub-domain of it. Proven: tests/test_security.py "site_allowed ..." cases.
def site_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    return any(host == s or host.endswith("." + s) for s in ALLOWED_SITES)


# Fetch the best audio of one video into the job folder; returns the file. Playlists, live streams, videos without
# a known length and videos that are too long raise a message for the page.
def download(jid: str, url: str) -> Path:
    import yt_dlp

    d = job_dir(jid)
    deadline = time.time() + DOWNLOAD_SECONDS

    def too_slow(_: dict) -> None:   # yt-dlp calls this for every piece it receives
        if time.time() > deadline:
            raise ValueError(f"The download took longer than {DOWNLOAD_SECONDS // 60} minutes.")

    opts = {"format": "bestaudio/best", "outtmpl": str(d / "source.%(ext)s"), "noplaylist": True,
            "socket_timeout": 30, "progress_hooks": [too_slow],
            "quiet": True, "no_warnings": True, "max_filesize": MAX_UPLOAD_MB << 20,
            # never the generic extractor: it would fetch any address a page points to
            "allowed_extractors": ["youtube", "youtube:.*"]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        # details first, so a refused video is never downloaded
        info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            raise ValueError("That link is a playlist. Paste the link of one video.")
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise ValueError("Live streams can't be split. Paste the link of a normal video.")
        if not info.get("duration") or info["duration"] > MAX_MINUTES * 60:
            raise ValueError(f"Video length unknown or longer than {MAX_MINUTES} minutes.")
        update(jid, title=song_name(info))
        ydl.process_info(info)
    # yt-dlp picks the extension; .part and .ytdl are its unfinished files
    src = next((p for p in d.glob("source.*") if p.suffix not in (".part", ".ytdl")), None)
    if not src:
        raise RuntimeError("Download finished but no audio file was found.")
    return src


# A song may run this many seconds over MAX_MINUTES: the length YouTube states is rounded.
LENGTH_SLACK = 5
WAV_BYTES_PER_SECOND = 44100 * 2 * 2   # what to_wav() writes: 44.1 kHz, stereo, 16 bit


def to_wav(jid: str, src: Path) -> Path:
    """The splitter only reads WAV reliably; YouTube gives webm/m4a. Decode once. A song over MAX_MINUTES is refused,
    never cut off: the decoded length counts, because an uploaded file can state any length or none.
    Proven: tests/test_security.py "a song over the limit is refused, not cut off"."""
    limit = MAX_MINUTES * 60 + LENGTH_SLACK
    dest = job_dir(jid) / "input.wav"
    # A crafted "audio" file (playlist) can't make ffmpeg open URLs (-protocol_whitelist) or other files on this server
    # (-format_whitelist). Proven: tests/test_security.py "a playlist named .mp3 can't read another file".
    p = subprocess.run([FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-format_whitelist", INPUT_FORMATS,
                        "-protocol_whitelist", "file",
                        "-i", str(src), "-t", str(limit + 1), "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(dest)],
                       capture_output=True, text=True, timeout=FFMPEG_TIMEOUT, env={"PATH": os.environ.get("PATH", "")})
    if p.returncode != 0 or not dest.exists():
        raise RuntimeError("Could not read that audio: " + (p.stderr.strip().splitlines() or ["unknown error"])[-1])
    if dest.stat().st_size > limit * WAV_BYTES_PER_SECOND:
        raise RuntimeError(f"This song is longer than {MAX_MINUTES} minutes, so it was not split.")
    src.unlink(missing_ok=True)
    return dest


def take_for_prep(jid: str) -> dict | None:
    """The job, moved to 'prep' in one step under the lock; None if it was deleted (or taken) meanwhile."""
    with lock:
        job = jobs.get(jid)
        if not job or job["status"] not in ("queued", "prep"):
            return None
        job.update(status="prep", started=time.time())   # delete_job() refuses 'prep' from here on
        save(job)
    return job


# Everything the server does for one song: download (or take the upload), decode, hand over to the worker.
def prep(jid: str) -> None:
    job = take_for_prep(jid)
    if job is None:
        return
    try:
        if job["kind"] == "url":
            update(jid, stage="Downloading audio")
            src = download(jid, job["source"])
        else:
            src = next(job_dir(jid).glob("source.*"))
        update(jid, stage="Preparing audio")
        to_wav(jid, src)
        update(jid, status="ready", stage=f"Waiting for {WORKER_NAME}")
    except Exception as e:  # every failure goes to the page, the thread keeps running
        fail(jid, str(e).replace("ERROR: ", "").strip() or e.__class__.__name__)


# --- Background threads (started at the end of this file)
# One song at a time: a long download holds up the ones behind it.
def prep_loop() -> None:
    while True:
        jid = prep_q.get()
        try:            # one bad job (or a job deleted at the wrong moment) must never stop all preparing
            prep(jid)
        except Exception as e:
            print(f"prep {jid}: {e!r}", flush=True)


def housekeeping_loop() -> None:
    while True:
        time.sleep(60)
        try:
            housekeeping()
        except Exception as e:  # never let one bad job folder stop the cleanup for good
            print(f"housekeeping: {e}", flush=True)


# Every minute: take a song back from a worker whose lease ran out (failed after MAX_ATTEMPTS), and drop history older than KEEP_DAYS.
# Only the server's own record goes, never the files the worker saved.
def housekeeping() -> None:
    now = time.time()
    with lock:
        items = list(jobs.values())
    for j in items:
        if j["status"] == "splitting" and j.get("lease") and j["lease"] < now:
            with lock:   # look again: a sign of life may have renewed the lease meanwhile, or the result came in
                if j["status"] == "splitting" and j.get("lease") and j["lease"] < time.time():
                    if int(j.get("attempt") or 0) >= MAX_ATTEMPTS:
                        fail_locked(j, f"{WORKER_NAME} stopped answering {MAX_ATTEMPTS} times while working on this song. If it was only offline, the files may be saved already. "
                                       + ("Use Run again in History to try once more." if j["kind"] == "url" else "Upload the file to try once more."))
                    else:
                        j.update(status="ready", stage=f"Waiting for {WORKER_NAME} (it stopped answering)", lease=None)
                        save(j)
        if j["status"] in ("done", "failed") and j.get("finished") and now - j["finished"] > KEEP_DAYS * 86400:
            with lock:
                jobs.pop(j["id"], None)
            shutil.rmtree(job_dir(j["id"]), ignore_errors=True)


# ---------- web login ----------
# 0.4.0: the first person to open the page creates the admin login (user + password); everyone after that gets
# a sign-in page. The password is kept only as a PBKDF2 hash in /data/login.json; a signed cookie keeps you
# signed in. `python splitarr.py reset-login` removes it, so the next visitor creates a new one.
# Outside the login on purpose: /login, /setup, the style sheet and fonts (the sign-in page needs them),
# /api/status (health check; only the version unless signed in) and /api/worker/* (worker token instead).
LOGIN_FILE = DATA / "login.json"
PBKDF2_ITER = 600_000
SESSION_DAYS = 30
COOKIE = "splitarr_session"
USER_RE = re.compile(r"[A-Za-z0-9._@-]{1,64}")
MIN_PW = 12
MAX_FAILS, FAIL_WINDOW = 10, 900
MAX_SMALL_BODY = 64 * 1024  # sign-in and worker requests
fails: dict[str, tuple[int, float]] = {}  # client address -> (sign-in attempts, time of the first one)
fails_lock = threading.Lock()


# PBKDF2 with a random salt. Stored as algorithm$iterations$salt$hash, so the iteration count can be raised later.
# Proven: tests/test_login.py "password stored only as PBKDF2 hash".
def hash_pw(pw: str, salt: bytes | None = None, iterations: int = PBKDF2_ITER) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


# Hash the typed password with the stored salt and compare in constant time.
def check_pw(pw: str, stored: str) -> bool:
    try:
        algo, iterations, salt, _ = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt), int(iterations)), stored)
    except ValueError:
        return False


def get_login() -> dict | None:
    """{user, pw_hash, session_key} or None while nobody has set up the login yet. A damaged file raises
    (fails closed: nobody can sign in or create a new login until `reset-login`)."""
    try:
        return json.loads(LOGIN_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def write_private(path: Path, data: dict) -> None:
    """Write a 0600 file under a temporary name (only the app's own user can read the hash)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def create_login(user: str, pw: str) -> str | None:
    """Save the first login and return its session key, or None if someone already set one. The complete file
    is hard-linked into place, which fails if login.json exists: the first one wins, and nobody ever reads a
    half-written file."""
    key = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    write_private(tmp, {"user": user, "pw_hash": hash_pw(pw), "session_key": key, "created": time.time()})
    try:
        os.link(tmp, LOGIN_FILE)
        return key
    except FileExistsError:
        return None
    finally:
        tmp.unlink(missing_ok=True)


def end_all_sessions() -> None:
    """New session key: every signed-in browser (and any copied cookie) has to sign in again."""
    login = get_login()
    if not login:
        return
    login["session_key"] = secrets.token_hex(32)
    tmp = DATA / f".login-{uuid.uuid4().hex}.tmp"
    write_private(tmp, login)
    tmp.replace(LOGIN_FILE)


# Forget the login. Old cookies stop working too, because the key that signed them is gone.
def reset_login() -> None:
    LOGIN_FILE.unlink(missing_ok=True)


# Cookie value: base64 of "user|expiry|signature". The user can read it but not change it.
def make_session(user: str, key: str, days: int = SESSION_DAYS) -> str:
    msg = f"{user}|{int(time.time()) + days * 86400}"
    sig = hmac.new(bytes.fromhex(key), msg.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{msg}|{sig}".encode()).decode()


def session_ok(value: str | None, login: dict | None) -> bool:
    """True if the cookie was signed with the current login's key, is for its user and has not expired."""
    if not value or not login:
        return False
    try:
        user, exp, sig = base64.urlsafe_b64decode(value.encode()).decode().rsplit("|", 2)
        want = hmac.new(bytes.fromhex(login["session_key"]), f"{user}|{exp}".encode(), hashlib.sha256).hexdigest()
        # as bytes: comparing text raises an error on other than plain ASCII, and the cookie is the visitor's to change
        return hmac.compare_digest(sig.encode(), want.encode()) and user == login["user"] and int(exp) > time.time()
    except (ValueError, UnicodeDecodeError, KeyError):
        return False


def take_attempt(addr: str) -> bool:
    """Check the limit and count this sign-in attempt in one step (under the lock, before the password check),
    so parallel attempts cannot pass the limit. False = over the limit. A successful sign-in clears the count.
    Behind a reverse proxy every client shares the proxy's address, so ten wrong guesses lock everyone out for
    15 minutes (accepted: open Splitarr by IP address meanwhile)."""
    with fails_lock:
        n, first = fails.get(addr, (0, 0.0))
        if time.time() - first > FAIL_WINDOW:
            n, first = 0, time.time()
        if n >= MAX_FAILS:
            return False
        fails[addr] = (n + 1, first)
        return True


def parse_networks(raw: str) -> list:
    """"192.0.2.10, 198.51.100.0/24" -> [ip_network]. Anything that is not an IP address or network is
    refused (left out, with a warning in the log), so a typo never trusts more than intended."""
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            print(f"SPLITARR_TRUSTED_PROXIES: {part!r} is not an IP address or network, ignored", flush=True)
    return out


TRUSTED_PROXIES = parse_networks(TRUSTED_PROXIES_RAW)
warned_proxies: set[str] = set()


def peer_trusted(addr: str) -> bool:
    """True when the TCP peer is in SPLITARR_TRUSTED_PROXIES (an IPv4-mapped IPv6 address counts as IPv4)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in n for n in TRUSTED_PROXIES)


def scheme(request: Request) -> str:
    """How the browser reached the page. "https" when uvicorn itself serves TLS, or when the request came from a
    SPLITARR_TRUSTED_PROXIES address that says so in X-Forwarded-Proto. From any other client that header is
    ignored (logged once per address, so a missing proxy entry is easy to find). Proven: tests/test_login.py."""
    if request.url.scheme == "https":
        return "https"
    # the last value: the nearest proxy adds it, anything before it came from the visitor
    vals = request.headers.getlist("x-forwarded-proto")
    proto = vals[-1].split(",")[-1].strip().lower() if vals else ""
    peer = request.client.host if request.client else ""
    if proto in ("http", "https") and peer_trusted(peer):
        return proto
    if proto == "https" and peer not in warned_proxies:
        warned_proxies.add(peer)
        print(f"web: {peer} says the page is https (X-Forwarded-Proto) but is not in SPLITARR_TRUSTED_PROXIES; "
              "ignored. If it is your reverse proxy, add its address to SPLITARR_TRUSTED_PROXIES", flush=True)
    return "http"


# The paths that work without a login. Keep this list short; every other path needs the session cookie.
def is_public(path: str) -> bool:
    return path in ("/login", "/setup", "/api/login", "/api/setup", "/api/status", "/style.css",
                    "/logo.svg", "/apple-touch-icon.png") \
        or path.startswith("/fonts/")


# ---------- web ----------
# No /docs or /openapi.json: they would show the API without a login.
# Proven: tests/test_security.py "no /openapi.json".
app = FastAPI(title="Splitarr", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


# Host header -> may the page answer under this name? The port is dropped; [::1]:8790 style IPv6 is understood.
# Stops DNS rebinding. Proven: tests/test_security.py "GET under evil host -> 421".
HOST_V6 = re.compile(r"\[([0-9a-f:.]+)\](?::\d{1,5})?\Z")
HOST_NAME = re.compile(r"([a-z0-9._-]+)(?::\d{1,5})?\Z")


def host_ok(host_header: str) -> bool:
    host = host_header.strip().lower()
    m = HOST_V6.match(host)
    if m:
        try:
            ipaddress.IPv6Address(m.group(1))
            return True
        except ValueError:
            return False
    m = HOST_NAME.match(host)
    if not m:
        return False
    name = m.group(1)
    if name == "localhost" or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.IPv4Address(name)
        return True
    except ValueError:
        return False


def headers(resp):
    """Browser protections on every answer: pages can't be framed by other sites, types aren't guessed, links don't leak
    the address, nothing loads from other sites. Inline scripts are allowed because the pages carry their own.
    Proven: tests/test_security.py "protection headers on every answer"."""
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                               "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                                               "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return resp


@app.middleware("http")
async def guard(request: Request, call_next):
    return headers(await checked(request, call_next))


async def checked(request: Request, call_next):
    """Checks every request before any handler runs, in this order:
    0. addresses with "..", "//" or "\\" are refused;
    1. the page answers only under an IP, localhost or SPLITARR_ALLOWED_HOSTS (DNS rebinding: a foreign page
       can neither use it nor claim the first login);
    2. every change needs the X-Splitarr header, which a foreign web page can't send without a CORS preflight
       that this app never allows (CSRF);
    3. size limits (uploads; 64 KB for the sign-in forms);
    4. the login: everything except the few public paths needs a valid session cookie.
    The worker API skips 1, 2 and 4: it has its own token, checked here first (so nobody else can make the server
    read a body) and again in each worker route. Its requests are short forms: at most 64 KB."""
    path = request.scope["path"]   # decoded, as the static files see it
    request.state.signed_in = False
    # "/fonts/../index.html": is_public() would see /fonts/, the static files would serve index.html.
    # Proven: tests/test_security.py "/fonts/../ is refused".
    if "\\" in path or any(seg in (".", "..") for seg in path.split("/")) or "//" in path:
        return JSONResponse({"detail": "Bad path."}, status_code=400)
    worker = path.startswith("/api/worker/")
    if worker:
        try:
            worker_auth(request.headers.get("x-worker-token"))
        except HTTPException as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status_code)
    else:
        if not host_ok(request.headers.get("host", "")):
            return JSONResponse({"detail": "Unknown host name. Add it to SPLITARR_ALLOWED_HOSTS."}, status_code=421)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-splitarr") != "1":
            return JSONResponse({"detail": "Missing X-Splitarr header."}, status_code=403)
    # A chunked body has no length to check up front and would be read whole before any limit applies (an anonymous
    # 300 MB login body took 600 MB of memory, 2026-12-09). Browsers and the worker always send Content-Length.
    if "transfer-encoding" in request.headers:
        return JSONResponse({"detail": "Send a Content-Length (chunked bodies are not accepted)."}, status_code=411)
    limit = MAX_SMALL_BODY if worker or path in ("/api/login", "/api/setup") else (MAX_UPLOAD_MB + 5) << 20
    try:
        size = int(request.headers.get("content-length") or 0)
        too_big = size < 0 or size > limit
    except ValueError:
        too_big = True
    if too_big:
        return JSONResponse({"detail": "Request is too large."}, status_code=413)
    if worker:
        return await call_next(request)
    login = get_login()
    request.state.signed_in = session_ok(request.cookies.get(COOKIE), login)
    if request.state.signed_in or is_public(path):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Sign in first."}, status_code=401)
    return RedirectResponse("/setup" if login is None else "/login", status_code=303)


# --- Checks shared by the job routes
class UrlJob(BaseModel):
    url: str
    format: str = "mp3"


# Keeps the queue at MAX_ACTIVE songs. Proven: tests/test_security.py "queue full -> 429".
def check_capacity() -> None:
    with lock:
        active = sum(1 for j in jobs.values() if j["status"] in ("queued", "prep", "ready", "splitting"))
    if active >= MAX_ACTIVE:
        raise HTTPException(429, f"{active} songs are already waiting. Try again when some are done.")


def check_format(fmt: str) -> str:
    if fmt not in FORMATS:
        raise HTTPException(400, "Format must be mp3, wav or flac.")
    return fmt


# A job as the page sees it, without the lease time.
def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k != "lease"}


@app.get("/api/status")
def status(request: Request):
    """Public health check: only the version unless signed in (the worker's name may be a person's name)."""
    if not request.state.signed_in:
        return {"version": VERSION}
    online = time.time() - worker_seen["at"] < 60
    return {"version": VERSION, "worker": {"name": WORKER_NAME, "online": online, "device": worker_seen["device"]}}


# ---------- sign-in routes ----------
class Credentials(BaseModel):
    user: str = ""
    password: str = ""
    password2: str = ""


# Set (or with max_age 0, clear) the session cookie. HttpOnly: page scripts can't read it. SameSite=strict: other
# sites can't use it. Proven: tests/test_login.py "cookie HttpOnly + SameSite=strict".
def session_cookie(response: JSONResponse, request: Request, value: str, max_age: int) -> None:
    # Secure when the page came over https (directly, or through a trusted https reverse proxy): the browser
    # then never sends the cookie over plain http
    secure = scheme(request) == "https"
    response.set_cookie(COOKIE, value, max_age=max_age, path="/", httponly=True, samesite="strict", secure=secure)


@app.get("/login")
@app.get("/setup")
def login_page(request: Request):
    """One page for both: it reads the address to know which form to show."""
    want = "/setup" if get_login() is None else "/login"
    if request.url.path != want:
        return RedirectResponse(want, status_code=303)
    return FileResponse(APP_DIR / "static" / "login.html")


@app.post("/api/setup")
def setup(body: Credentials, request: Request):
    """Create the one admin login. Only while none exists; the first one wins."""
    if get_login() is not None:
        raise HTTPException(409, "A login already exists. Sign in instead.")
    user = body.user.strip()
    if not USER_RE.fullmatch(user):
        raise HTTPException(400, "User name: 1-64 letters, digits, dot, dash, underscore or @.")
    if len(body.password) < MIN_PW:
        raise HTTPException(400, f"The password needs at least {MIN_PW} characters.")
    if body.password != body.password2:
        raise HTTPException(400, "The two passwords are different.")
    key = create_login(user, body.password)
    if not key:
        raise HTTPException(409, "A login already exists. Sign in instead.")  # someone else was a moment faster
    print(f"web login created for user {user}", flush=True)
    r = JSONResponse({"ok": True})
    session_cookie(r, request, make_session(user, key), SESSION_DAYS * 86400)
    return r


# Sign in. The attempt is counted before the password is checked. Proven: tests/test_login.py
# "11th attempt blocked even with the right password -> 429".
@app.post("/api/login")
def login(body: Credentials, request: Request):
    current = get_login()
    if current is None:
        raise HTTPException(409, "No login exists yet. Open the page to create one.")
    addr = request.client.host if request.client else "?"
    if not take_attempt(addr):
        raise HTTPException(429, "Too many failed sign-ins. Wait 15 minutes.")
    # both compares always run (& not and): the answer time does not tell whether the user name was right
    if hmac.compare_digest(body.user.strip().encode(), current["user"].encode()) & check_pw(body.password, current["pw_hash"]):
        with fails_lock:
            fails.pop(addr, None)
        r = JSONResponse({"ok": True})
        session_cookie(r, request, make_session(current["user"], current["session_key"]), SESSION_DAYS * 86400)
        return r
    print(f"web sign-in failed from {addr}", flush=True)
    raise HTTPException(401, "Wrong user name or password.")


@app.post("/api/logout")
def logout(request: Request):
    """Signs out every browser (new session key), not only this one. Needs a signed-in browser (middleware)."""
    end_all_sessions()
    r = JSONResponse({"ok": True})
    session_cookie(r, request, "", 0)
    return r


# ---------- song routes (login needed, checked in guard) ----------
# All songs, newest first. The page and the History page both read this.
@app.get("/api/jobs")
def list_jobs():
    with lock:
        return [public(j) for j in sorted(jobs.values(), key=lambda j: j["created"], reverse=True)]


# Add a YouTube link. The real title replaces "Fetching title" once the details are read.
@app.post("/api/jobs")
def add_url(body: UrlJob):
    url = body.url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "Paste a full link that starts with https://")
    if not site_allowed(url):
        raise HTTPException(400, "Only YouTube links can be split (" + ", ".join(ALLOWED_SITES) + ").")
    check_capacity()
    return public(new_job("url", url, check_format(body.format), "Fetching title…"))


# Add an uploaded song. The framework has already received the whole form (into the temp folder when it is over 1 MB)
# before this runs; here it is copied to the data folder. The extension is only a first filter: ffmpeg decides
# whether it really is audio.
@app.post("/api/upload")
async def add_upload(file: UploadFile = File(...), format: str = Form("mp3")):
    fmt = check_format(format)
    check_capacity()
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".mp4", ".wma"):
        raise HTTPException(400, "Upload an audio file (mp3, wav, flac, m4a, ogg, opus…).")
    tmp = JOBS / f".upload-{uuid.uuid4().hex}{ext}"
    size = 0
    try:
        with tmp.open("wb") as fh:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > MAX_UPLOAD_MB << 20:
                    raise HTTPException(413, f"File is larger than {MAX_UPLOAD_MB} MB.")
                fh.write(chunk)
        return public(new_job("upload", file.filename, fmt, Path(file.filename).stem, source_file=tmp))
    finally:   # too large, disk full or the browser went away: no half file stays (a good one was moved already)
        tmp.unlink(missing_ok=True)


# Find a job by id, or 404. The pattern check keeps "../" out of folder names.
def get_job(jid: str) -> dict:
    if not JOB_ID.match(jid) or jid not in jobs:
        raise HTTPException(404, "No such job.")
    return jobs[jid]


# Run again = a new job with the same link and format. The link is checked again: the allowed sites may have changed.
@app.post("/api/jobs/{jid}/rerun")
def rerun(jid: str):
    job = get_job(jid)
    if job["kind"] != "url":
        raise HTTPException(409, "Uploaded songs are not kept. Upload the file again.")
    if job["status"] not in ("done", "failed"):
        raise HTTPException(409, "This song is still being worked on.")
    if not site_allowed(job["source"]):
        raise HTTPException(400, "Only YouTube links can be split.")
    check_capacity()
    return public(new_job("url", job["source"], job["format"], "Fetching title…"))


# Cancel a waiting song or remove a history entry. The files the worker saved are never touched.
@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    get_job(jid)
    with lock:   # check and remove in one step: the worker may be claiming it right now
        job = jobs.get(jid)
        if job and job["status"] in ("prep", "splitting"):
            raise HTTPException(409, "This song is being worked on. Delete it when it is finished.")
        jobs.pop(jid, None)
    shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# ---------- worker API (GPU PC) ----------
def claimed(jid: str, attempt: int) -> dict:
    """The job, if this worker still holds it: same attempt and still splitting (fences late answers
    from a claim that was handed out again since; a run-out lease alone does not end it). Every claim-scoped route requires the attempt number, so
    a late answer can't skip the fence by leaving it out. The caller holds the lock and makes its change before letting go,
    so the lease can't run out or the job finish in between."""
    job = get_job(jid)
    # The server restarted, or the lease ran out moments ago, and nobody else took the song: it is still this worker's.
    # Without this the work would be thrown away and done again. Proven: "restart: the same worker goes on".
    if job["status"] == "ready" and attempt > 0 and attempt == job.get("attempt"):
        job.update(status="splitting", lease=time.time() + LEASE_SECONDS)
        save(job)
    if job["status"] != "splitting" or attempt != job.get("attempt"):
        raise HTTPException(409, "Job is no longer assigned.")
    return job


# The worker's shared secret. No token set on the server = nobody gets in. Compared in constant time.
# Proven: tests/test_security.py "worker route bad token -> 401".
def worker_auth(token: str | None) -> None:
    if not WORKER_TOKEN or not token or not secrets.compare_digest(token.encode("utf-8", "replace"), WORKER_TOKEN.encode()):
        raise HTTPException(401, "Bad worker token.")


# The worker asks for work every few seconds; this also shows it is online. Hands out the oldest ready song with a
# lease and a new attempt number.
@app.post("/api/worker/next")
def worker_next(x_worker_token: str | None = Header(None), x_worker_device: str | None = Header(None)):
    worker_auth(x_worker_token)
    # the PC's name is shown on the page: only plain characters are kept
    worker_seen.update(at=time.time(), device=re.sub(r"[^A-Za-z0-9._-]", "", x_worker_device or "")[:40] or None)
    with lock:
        ready = sorted((j for j in jobs.values() if j["status"] == "ready"), key=lambda j: j["created"])
        if not ready:
            return {"job": None}
        job = ready[0]
        attempt = int(job.get("attempt") or 0) + 1
        job.update(status="splitting", stage=f"Splitting on {WORKER_NAME}", lease=time.time() + LEASE_SECONDS,
                   attempt=attempt)
        save(job)
    return {"job": {"id": job["id"], "title": safe_name(job["title"]), "format": job["format"], "attempt": attempt}}


# A sign of life with a line for the page. Renews the lease.
@app.post("/api/worker/jobs/{jid}/progress")
def worker_progress(jid: str, stage: str = Form(...), device: str = Form(""), attempt: int = Form(...),
                    x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    with lock:
        job = claimed(jid, attempt)
        job.update(stage=stage[:120], device=device if device in ("gpu", "cpu") else job.get("device"),
                   lease=time.time() + LEASE_SECONDS)
        save(job)
    return {"ok": True}


# The decoded song, sent only to the worker that holds it.
@app.get("/api/worker/jobs/{jid}/input")
def worker_input(jid: str, attempt: int, x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    with lock:
        claimed(jid, attempt)
    return FileResponse(job_dir(jid) / "input.wav", filename="input.wav")


@app.post("/api/worker/jobs/{jid}/result")
def worker_result(jid: str, saved_vocals: str = Form(""), saved_instrumental: str = Form(""),
                  device: str = Form(""), attempt: int = Form(...), x_worker_token: str | None = Header(None)):
    """The worker saved both files into its synced MyDrive folder; only the paths come back."""
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    saved = {k: v for k, v in (("vocals", saved_vocals), ("instrumental", saved_instrumental)) if v}
    with lock:   # checked and finished in one step
        job = claimed(jid, attempt)
        job.update(status="done", stage="Saved to MyDrive" if saved else "Done", saved=saved,
                   device=device if device in ("gpu", "cpu") else job.get("device"), lease=None, finished=time.time())
        save(job)
        clear_audio(jid)   # only after "done" is on disk: a crash in between must not lose the input of an unfinished song
    return {"ok": True}


# The worker gave up on this song; its message goes to the page.
@app.post("/api/worker/jobs/{jid}/fail")
def worker_fail(jid: str, error: str = Form(...), attempt: int = Form(...),
                x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    with lock:
        fail_locked(claimed(jid, attempt), f"Splitting failed on {WORKER_NAME}: {error}")
    return {"ok": True}


# ---------- command line ----------
# `python splitarr.py reset-login` (in Docker: docker exec splitarr python splitarr.py reset-login) removes the
# web login; the next person to open the page creates a new one. The server itself runs under uvicorn.
if __name__ == "__main__":
    if sys.argv[1:] == ["reset-login"]:
        reset_login()
        print("Web login removed. The next person to open the page creates a new one.")
        sys.exit(0)
    sys.exit("Usage: python splitarr.py reset-login   (the server runs with: uvicorn splitarr:app)")

# ---------- start (uvicorn imports this file) ----------
# The static files are mounted last, so they never hide an API route.
load_jobs()
for target in (prep_loop, housekeeping_loop):
    threading.Thread(target=target, daemon=True, name=target.__name__).start()
app.mount("/", StaticFiles(directory=APP_DIR / "static", html=True), name="static")
