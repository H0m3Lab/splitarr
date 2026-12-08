"""Splitarr server: paste a YouTube link (or upload a song), get Voice + Instrumental in MyDrive.

Runs all the time (Docker on the main server). The heavy splitting is done by a GPU worker PC that
polls this server (worker/worker.py). Flow of one song:
  queued    -> server downloads (yt-dlp) and decodes to WAV           (prep thread)
  ready     -> waiting for the worker PC
  splitting -> a worker claimed it (lease; back to ready if the worker vanishes)
  done      -> the worker converted and saved the two files into its synced folder (only the paths come back)
  failed
"""
from __future__ import annotations

import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
import ipaddress
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

VERSION = "0.3.0"
APP_DIR = Path(__file__).resolve().parent
DATA = Path(os.environ.get("SPLITARR_DATA", "/data"))
JOBS = DATA / "jobs"
WORKER_TOKEN = os.environ.get("SPLITARR_WORKER_TOKEN", "")
WORKER_NAME = os.environ.get("SPLITARR_WORKER_NAME", "the GPU PC")
MAX_MINUTES = int(os.environ.get("SPLITARR_MAX_MINUTES", "30"))
MAX_UPLOAD_MB = int(os.environ.get("SPLITARR_MAX_UPLOAD_MB", "300"))
LEASE_SECONDS = int(os.environ.get("SPLITARR_LEASE_SECONDS", "2700"))
KEEP_DAYS = int(os.environ.get("SPLITARR_KEEP_DAYS", "365"))  # history records only; no audio is kept
FFMPEG = os.environ.get("SPLITARR_FFMPEG", "ffmpeg")
FFMPEG_TIMEOUT = int(os.environ.get("SPLITARR_FFMPEG_TIMEOUT", "900"))
MAX_ACTIVE = int(os.environ.get("SPLITARR_MAX_ACTIVE", "25"))
# Sites a pasted link may point to (exact name or a sub-domain of it). Anything else is refused, so a
# pasted link can never make the server fetch internal addresses.
ALLOWED_SITES = [h.strip().lower() for h in os.environ.get("SPLITARR_ALLOWED_SITES", "youtube.com,youtu.be").split(",") if h.strip()]
# Names the web page answers under (besides IP addresses and localhost): stops DNS rebinding.
ALLOWED_HOSTS = {h.strip().lower() for h in os.environ.get("SPLITARR_ALLOWED_HOSTS", "").split(",") if h.strip()}
FORMATS = {"mp3": ["-c:a", "libmp3lame", "-b:a", "320k"], "wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"]}
JOB_ID = re.compile(r"^[a-f0-9]{12}$")
NOISE = re.compile(r"\s*[\(\[][^\)\]]*\b(official|lyrics?|lyric video|audio|video|visuali[sz]er|hd|4k|mv)\b[^\)\]]*[\)\]]", re.I)

JOBS.mkdir(parents=True, exist_ok=True)
jobs: dict[str, dict] = {}
lock = threading.Lock()
prep_q: "queue.Queue[str]" = queue.Queue()
worker_seen = {"at": 0.0, "device": None}


# ---------- storage ----------
def job_dir(jid: str) -> Path:
    return JOBS / jid


def save(job: dict) -> None:
    p = job_dir(job["id"]) / "job.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1), encoding="utf-8")
    tmp.replace(p)


def update(jid: str, **kw) -> None:
    with lock:
        job = jobs.get(jid)
        if job:
            job.update(kw)
            save(job)


def load_jobs() -> None:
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


def fail(jid: str, msg: str) -> None:
    d = job_dir(jid)
    if d.exists():
        for f in d.iterdir():
            if f.name != "job.json":
                f.unlink(missing_ok=True)
    update(jid, status="failed", stage="Failed", error=msg[:500], finished=time.time(), lease=None)


# ---------- prep: download + decode ----------
def song_name(info: dict) -> str:
    """'Song Name': YouTube Music's track field, else the title without channel/video noise."""
    name = info.get("track") or info.get("title") or "song"
    name = re.split(r"\s+[|•]\s+", name)[0]
    return NOISE.sub("", name).strip() or "song"


def safe_name(s: str) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s).strip().strip(".")
    return (s or "song")[:120]


def site_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    return any(host == s or host.endswith("." + s) for s in ALLOWED_SITES)


def download(jid: str, url: str) -> Path:
    import yt_dlp

    d = job_dir(jid)
    opts = {"format": "bestaudio/best", "outtmpl": str(d / "source.%(ext)s"), "noplaylist": True,
            "quiet": True, "no_warnings": True, "max_filesize": MAX_UPLOAD_MB << 20,
            # never the generic extractor: it would fetch any address a page points to
            "allowed_extractors": ["youtube", "youtube:.*"]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            raise ValueError("That link is a playlist. Paste the link of one video.")
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise ValueError("Live streams can't be split. Paste the link of a normal video.")
        if not info.get("duration") or info["duration"] > MAX_MINUTES * 60:
            raise ValueError(f"Video length unknown or longer than {MAX_MINUTES} minutes.")
        update(jid, title=song_name(info))
        ydl.process_info(info)
    src = next((p for p in d.glob("source.*") if p.suffix not in (".part", ".ytdl")), None)
    if not src:
        raise RuntimeError("Download finished but no audio file was found.")
    return src


def to_wav(jid: str, src: Path) -> Path:
    """The splitter only reads WAV reliably; YouTube gives webm/m4a. Decode once."""
    dest = job_dir(jid) / "input.wav"
    # -protocol_whitelist file: a crafted "audio" file (playlist) can't make ffmpeg open URLs
    p = subprocess.run([FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-protocol_whitelist", "file",
                        "-i", str(src), "-t", str(MAX_MINUTES * 60), "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", str(dest)],
                       capture_output=True, text=True, timeout=FFMPEG_TIMEOUT, env={"PATH": os.environ.get("PATH", "")})
    if p.returncode != 0 or not dest.exists():
        raise RuntimeError("Could not read that audio: " + (p.stderr.strip().splitlines() or ["unknown error"])[-1])
    src.unlink(missing_ok=True)
    return dest


def prep(jid: str) -> None:
    job = jobs[jid]
    update(jid, status="prep", started=time.time())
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


def prep_loop() -> None:
    while True:
        jid = prep_q.get()
        if jid in jobs and jobs[jid]["status"] in ("queued", "prep"):
            prep(jid)


def housekeeping_loop() -> None:
    while True:
        time.sleep(60)
        try:
            housekeeping()
        except Exception as e:  # never let one bad job folder stop the cleanup for good
            print(f"housekeeping: {e}", flush=True)


def housekeeping() -> None:
    now = time.time()
    with lock:
        items = list(jobs.values())
    for j in items:
        if j["status"] == "splitting" and j.get("lease") and j["lease"] < now:
            update(j["id"], status="ready", stage=f"Waiting for {WORKER_NAME} (it stopped answering)", lease=None)
        if j["status"] in ("done", "failed") and j.get("finished") and now - j["finished"] > KEEP_DAYS * 86400:
            with lock:
                jobs.pop(j["id"], None)
            shutil.rmtree(job_dir(j["id"]), ignore_errors=True)


# ---------- web ----------
app = FastAPI(title="Splitarr", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


def host_ok(host_header: str) -> bool:
    host = host_header.strip().lower()
    if host.startswith("["):
        host = host[1:host.find("]")] if "]" in host else host
    else:
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if host in ("localhost",) or host in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


@app.middleware("http")
async def guard(request: Request, call_next):
    """No login: so the page only answers under an IP, localhost or SPLITARR_ALLOWED_HOSTS (DNS rebinding),
    and every change needs the X-Splitarr header, which a foreign web page can't send without a CORS
    preflight that this app never allows (CSRF). The worker API has its own token instead."""
    path = request.url.path
    if not path.startswith("/api/worker/"):
        if not host_ok(request.headers.get("host", "")):
            return JSONResponse({"detail": "Unknown host name. Add it to SPLITARR_ALLOWED_HOSTS."}, status_code=421)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-splitarr") != "1":
            return JSONResponse({"detail": "Missing X-Splitarr header."}, status_code=403)
    try:
        too_big = int(request.headers.get("content-length") or 0) > (MAX_UPLOAD_MB + 5) << 20
    except ValueError:
        too_big = True
    if too_big:
        return JSONResponse({"detail": f"Request is larger than {MAX_UPLOAD_MB} MB."}, status_code=413)
    return await call_next(request)


class UrlJob(BaseModel):
    url: str
    format: str = "mp3"


def check_capacity() -> None:
    with lock:
        active = sum(1 for j in jobs.values() if j["status"] in ("queued", "prep", "ready", "splitting"))
    if active >= MAX_ACTIVE:
        raise HTTPException(429, f"{active} songs are already waiting. Try again when some are done.")


def check_format(fmt: str) -> str:
    if fmt not in FORMATS:
        raise HTTPException(400, "Format must be mp3, wav or flac.")
    return fmt


def public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k != "lease"}


@app.get("/api/status")
def status():
    online = time.time() - worker_seen["at"] < 60
    return {"version": VERSION, "worker": {"name": WORKER_NAME, "online": online, "device": worker_seen["device"]}}


@app.get("/api/jobs")
def list_jobs():
    with lock:
        return [public(j) for j in sorted(jobs.values(), key=lambda j: j["created"], reverse=True)]


@app.post("/api/jobs")
def add_url(body: UrlJob):
    url = body.url.strip()
    if not re.match(r"^https?://", url):
        raise HTTPException(400, "Paste a full link that starts with https://")
    if not site_allowed(url):
        raise HTTPException(400, "Only YouTube links can be split (" + ", ".join(ALLOWED_SITES) + ").")
    check_capacity()
    return public(new_job("url", url, check_format(body.format), "Fetching title…"))


@app.post("/api/upload")
async def add_upload(file: UploadFile = File(...), format: str = Form("mp3")):
    fmt = check_format(format)
    check_capacity()
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".mp4", ".wma"):
        raise HTTPException(400, "Upload an audio file (mp3, wav, flac, m4a, ogg, opus…).")
    tmp = JOBS / f".upload-{uuid.uuid4().hex}{ext}"
    size = 0
    with tmp.open("wb") as fh:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > MAX_UPLOAD_MB << 20:
                fh.close()
                tmp.unlink(missing_ok=True)
                raise HTTPException(413, f"File is larger than {MAX_UPLOAD_MB} MB.")
            fh.write(chunk)
    return public(new_job("upload", file.filename, fmt, Path(file.filename).stem, source_file=tmp))


def get_job(jid: str) -> dict:
    if not JOB_ID.match(jid) or jid not in jobs:
        raise HTTPException(404, "No such job.")
    return jobs[jid]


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


@app.delete("/api/jobs/{jid}")
def delete_job(jid: str):
    job = get_job(jid)
    if job["status"] in ("prep", "splitting"):
        raise HTTPException(409, "This song is being worked on. Delete it when it is finished.")
    with lock:
        jobs.pop(jid, None)
    shutil.rmtree(job_dir(jid), ignore_errors=True)
    return {"ok": True}


# ---------- worker API (GPU PC) ----------
def claimed(jid: str, attempt: int | None) -> dict:
    """The job, if this worker still holds it: same attempt and still splitting (fences late answers
    from a claim whose lease already ran out)."""
    job = get_job(jid)
    if job["status"] != "splitting" or (attempt is not None and attempt != job.get("attempt")):
        raise HTTPException(409, "Job is no longer assigned.")
    return job


def worker_auth(token: str | None) -> None:
    if not WORKER_TOKEN or not token or not secrets.compare_digest(token.encode("utf-8", "replace"), WORKER_TOKEN.encode()):
        raise HTTPException(401, "Bad worker token.")


@app.post("/api/worker/next")
def worker_next(x_worker_token: str | None = Header(None), x_worker_device: str | None = Header(None)):
    worker_auth(x_worker_token)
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


@app.post("/api/worker/jobs/{jid}/progress")
def worker_progress(jid: str, stage: str = Form(...), device: str = Form(""), attempt: int | None = Form(None),
                    x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    job = claimed(jid, attempt)
    update(jid, stage=stage[:120], device=device if device in ("gpu", "cpu") else job.get("device"),
           lease=time.time() + LEASE_SECONDS)
    return {"ok": True}


@app.get("/api/worker/jobs/{jid}/input")
def worker_input(jid: str, attempt: int | None = None, x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    claimed(jid, attempt)
    return FileResponse(job_dir(jid) / "input.wav", filename="input.wav")


@app.post("/api/worker/jobs/{jid}/result")
def worker_result(jid: str, saved_vocals: str = Form(""), saved_instrumental: str = Form(""),
                  device: str = Form(""), attempt: int | None = Form(None), x_worker_token: str | None = Header(None)):
    """The worker saved both files into its synced MyDrive folder; only the paths come back."""
    worker_auth(x_worker_token)
    worker_seen["at"] = time.time()
    job = claimed(jid, attempt)
    for f in job_dir(jid).iterdir():
        if f.name != "job.json":
            f.unlink(missing_ok=True)
    saved = {k: v for k, v in (("vocals", saved_vocals), ("instrumental", saved_instrumental)) if v}
    update(jid, status="done", stage="Saved to MyDrive" if saved else "Done", saved=saved,
           device=device if device in ("gpu", "cpu") else job.get("device"), lease=None, finished=time.time())
    return {"ok": True}


@app.post("/api/worker/jobs/{jid}/fail")
def worker_fail(jid: str, error: str = Form(...), attempt: int | None = Form(None),
                x_worker_token: str | None = Header(None)):
    worker_auth(x_worker_token)
    claimed(jid, attempt)
    fail(jid, f"Splitting failed on {WORKER_NAME}: {error}")
    return {"ok": True}


load_jobs()
for target in (prep_loop, housekeeping_loop):
    threading.Thread(target=target, daemon=True, name=target.__name__).start()
app.mount("/", StaticFiles(directory=APP_DIR / "static", html=True), name="static")
