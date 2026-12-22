r"""Splitarr GPU worker: asks the Splitarr server for songs, splits them, saves the two tracks.

Runs at boot on the GPU PC. Settings (environment, set in serve-worker.cmd / worker.env):
  SPLITARR_URL            server address, must be https://, e.g. https://split.example.org
  SPLITARR_WORKER_TOKEN   shared secret (same as the server's)
  SPLITARR_SAVE_DIR       where finished tracks go, e.g. C:\MyDrive\Songs (the MyDrive app syncs them)
  SPLITARR_MODEL, SPLITARR_GPU_MIN_FREE_MB, SPLITARR_GPU_WAIT_SECONDS, SPLITARR_SPLIT_TIMEOUT
Only outgoing connections; nothing listens on this PC.

Started by serve-worker.cmd (boot task). Reads and writes: work\<job id> (temporary), models\, SPLITARR_SAVE_DIR.
Runs: separate.py (the split), ffmpeg.exe, nvidia-smi. Not trusted: the songs, and the server's answers as far as they
name files on this PC (id, title and format are checked in run_job).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

# --- Settings
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("SPLITARR_ROOT", HERE.parent))
WORK = ROOT / "work"
MODELS = ROOT / "models"
URL = os.environ.get("SPLITARR_URL", "").rstrip("/")
TOKEN = os.environ.get("SPLITARR_WORKER_TOKEN", "")
MODEL = os.environ.get("SPLITARR_MODEL", "model_bs_roformer_ep_317_sdr_12.9755.ckpt")
GPU_MIN_FREE_MB = int(os.environ.get("SPLITARR_GPU_MIN_FREE_MB", "4000"))
GPU_WAIT_SECONDS = int(os.environ.get("SPLITARR_GPU_WAIT_SECONDS", "180"))
SAVE_DIR = Path(os.environ.get("SPLITARR_SAVE_DIR", r"C:\MyDrive\Songs"))
SPLIT_TIMEOUT = int(os.environ.get("SPLITARR_SPLIT_TIMEOUT", "10800"))
HEARTBEAT_SECONDS = 300
KEEP_FAILED_DAYS = int(os.environ.get("SPLITARR_KEEP_FAILED_DAYS", "7"))  # 0 = keep for ever
FFMPEG = str(ROOT / "tools" / "ffmpeg.exe")
# Same formats as the server (app/splitarr.py).
FORMATS = {"mp3": ["-c:a", "libmp3lame", "-b:a", "320k"], "wav": ["-c:a", "pcm_s16le"], "flac": ["-c:a", "flac"]}
# Job ids become folder names and titles become file names, so both are checked here again.
JOB_ID = re.compile(r"^[a-f0-9]{12}$")
BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
H = {"X-Worker-Token": TOKEN, "X-Worker-Device": socket.gethostname()}


# --- Small helpers
def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def api(method: str, path: str, **kw) -> requests.Response:
    """Every call carries the token: HTTPS only (checked in main), and never follow a redirect somewhere else
    (untested)."""
    kw.setdefault("timeout", 60)
    return requests.request(method, f"{URL}{path}", headers=H, allow_redirects=False, **kw)


# Free graphics memory in MB. 0 when nvidia-smi fails, which sends the song to the processor in the end.
def gpu_free_mb() -> int:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=15, env=child_env()).stdout
        return int(out.strip().splitlines()[0])
    except Exception:
        return 0


# Environment for child processes (ffmpeg, nvidia-smi, separate.py): an allow-list, so nothing else set on the PC (other
# apps' keys, the worker token) reaches programs that parse files from the internet (Claude audit 2026-12-09: it was a
# deny-list of SPLITARR_* only). Windows system names + the GPU/model-cache names torch reads.
CHILD_ENV_KEYS = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "TMPDIR", "HOME",
                  "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "ALLUSERSPROFILE",
                  "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMW6432",
                  "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "OS",
                  "USERNAME", "COMPUTERNAME", "TZ", "LANG", "LC_ALL", "LC_CTYPE", "XDG_CACHE_HOME", "NVIDIA_VISIBLE_DEVICES",
                  "NVIDIA_DRIVER_CAPABILITIES", "HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE")  # no HF_ prefix: HF_TOKEN
CHILD_ENV_PREFIXES = ("CUDA_", "TORCH_", "PYTORCH_")


def child_env(cpu: bool = False) -> dict:
    """Environment for child processes: only CHILD_ENV_KEYS / CHILD_ENV_PREFIXES, never the worker token.
    cpu=True hides the graphics card. Proven: tests/test_worker.py "child env is an allow-list" and
    "a real child process can't see the token"."""
    env = {k: v for k, v in os.environ.items()
           if (k.upper() in CHILD_ENV_KEYS or k.upper().startswith(CHILD_ENV_PREFIXES)) and not k.startswith("SPLITARR_")}
    if cpu:
        env["CUDA_VISIBLE_DEVICES"] = ""
    return env


def progress(job: dict, stage: str, device: str = "") -> bool:
    """Report a stage and renew the lease. False = the server no longer gives us this job."""
    try:
        r = api("POST", f"/api/worker/jobs/{job['id']}/progress", timeout=30,
                data={"stage": stage, "device": device, "attempt": job["attempt"]})
        if r.status_code == 409:
            return False
        r.raise_for_status()
    except requests.RequestException as e:
        log(f"progress {job['id']}: {e}")
    return True


# Other programs share the graphics card: wait up to GPU_WAIT_SECONDS for free memory, then use the processor.
def pick_device(job: dict) -> str:
    deadline = time.time() + GPU_WAIT_SECONDS
    while gpu_free_mb() < GPU_MIN_FREE_MB:
        if time.time() >= deadline:
            return "cpu"
        progress(job, "Waiting for the graphics card (it is busy)")
        time.sleep(15)
    return "gpu"


# --- Splitting and saving
# WAV from the splitter -> the format the user asked for. Raises when ffmpeg fails.
def convert(stem: str, dest: Path, fmt: str) -> None:
    subprocess.run([FFMPEG, "-nostdin", "-y", "-loglevel", "error", "-protocol_whitelist", "file", "-i", stem,
                    *FORMATS[fmt], str(dest)], check=True, capture_output=True, timeout=900, env=child_env())


def place(src: Path) -> Path:
    """Put a finished file into the save folder. Never overwrites (adds (2), (3)...), and the synced
    folder never sees a half-written file: it is copied under a temporary name first, then renamed.
    Proven: tests/test_worker.py "place never overwrites"."""
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    for n in range(1, 100):
        dest = SAVE_DIR / (src.name if n == 1 else f"{src.stem} ({n}){src.suffix}")
        if dest.exists():
            continue
        tmp = SAVE_DIR / f".{dest.name}.splitarr-partial"
        shutil.copyfile(src, tmp)
        try:
            os.rename(tmp, dest)  # on Windows rename refuses an existing target: no clobber
        except FileExistsError:
            os.remove(tmp)
            continue
        src.unlink(missing_ok=True)
        return dest
    raise RuntimeError("Too many files with that name in the save folder.")


def split(job: dict, d: Path, device: str) -> dict:
    """Run separate.py with a time limit, renewing the lease while it works."""
    log_file = (d / "separate.log").open("w", encoding="utf-8", errors="replace")
    # to files, not pipes: a full pipe would block the child, and the log stays for a failed song
    out_file = (d / "separate.out").open("w", encoding="utf-8", errors="replace")
    p = subprocess.Popen([sys.executable, str(HERE / "separate.py"), "--input", str(d / "input.wav"),
                          "--outdir", str(d / "stems"), "--model", MODEL, "--models-dir", str(MODELS)],
                         stdout=out_file, stderr=log_file, env=child_env(device == "cpu"), cwd=str(d))
    start = last_beat = time.time()
    try:
        while p.poll() is None:
            time.sleep(5)
            now = time.time()
            if now - start > SPLIT_TIMEOUT:
                raise RuntimeError(f"splitting took longer than {SPLIT_TIMEOUT // 60} minutes")
            if now - last_beat > HEARTBEAT_SECONDS:
                last_beat = now
                if not progress(job, "Splitting vocals" + (" (CPU, slower)" if device == "cpu" else ""), device):
                    raise RuntimeError("the server gave this song to someone else")
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(30)
        log_file.close()
        out_file.close()
    out = (d / "separate.out").read_text(encoding="utf-8", errors="replace")
    try:
        # the last line is the answer; libraries may print other lines before it
        res = json.loads((out.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        res = {}
    if p.returncode != 0 or "vocals" not in res:
        tail = ((d / "separate.log").read_text(encoding="utf-8", errors="replace").strip().splitlines() or ["unknown error"])[-1]
        raise RuntimeError(res.get("error") or tail)
    return res


# --- One song from claim to report. Every error ends in a fail report; the server's lease covers the rest.
def run_job(job: dict) -> None:
    jid, fmt = str(job.get("id")), job.get("format", "mp3")
    # the server is trusted (token), but its answers still name files on this PC: check them
    title = BAD_NAME.sub("", str(job.get("title") or "")).strip().strip(".")[:120] or "song"
    if not JOB_ID.match(jid) or fmt not in FORMATS or not isinstance(job.get("attempt"), int):
        log(f"server sent an invalid job: {job!r}")
        return
    d = WORK / jid
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    try:
        progress(job, "Sending audio to the GPU PC")
        with api("GET", f"/api/worker/jobs/{jid}/input", params={"attempt": job["attempt"]},
                 stream=True, timeout=120) as r:
            r.raise_for_status()
            with (d / "input.wav").open("wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    fh.write(chunk)
        device = pick_device(job)
        progress(job, "Splitting vocals" + (" (GPU busy, using CPU: slower)" if device == "cpu" else ""), device)
        res = split(job, d, device)
        dev = res.get("device", device)
        # last check before anything lands in the save folder: a song handed to someone else must not be saved twice
        if not progress(job, "Saving to MyDrive", dev):
            raise RuntimeError("the server gave this song to someone else")
        out = {}
        for part, label in (("vocals", "Voice"), ("instrumental", "Instrumental")):
            tmp = d / f"{title} - {label}.{fmt}"
            convert(res[part], tmp, fmt)
            out[part] = place(tmp)
        rel = {k: f"{SAVE_DIR.name}/{v.name}" for k, v in out.items()}
        api("POST", f"/api/worker/jobs/{jid}/result",
            data={"device": dev, "attempt": job["attempt"], "saved_vocals": rel["vocals"],
                  "saved_instrumental": rel["instrumental"]}).raise_for_status()
        log(f"{jid} done on {dev}: {out['vocals']}")
        shutil.rmtree(d, ignore_errors=True)  # keep the folder (with separate.log) only when it failed
    except Exception as e:
        log(f"{jid} failed: {e}")
        try:
            api("POST", f"/api/worker/jobs/{jid}/fail", timeout=30, data={"error": str(e)[:400], "attempt": job["attempt"]})
        except requests.RequestException:
            pass


def clean_work() -> None:
    """Remove the work folders of songs that failed more than KEEP_FAILED_DAYS ago (they hold the whole song as
    WAV). Runs only between songs, and only touches real folders named like a job.
    Proven: tests/test_worker.py "newer failed song folder, other folders and files stay" and
    "a link in the work folder never leads the cleanup outside"."""
    if KEEP_FAILED_DAYS <= 0:
        return
    for d in WORK.iterdir():
        try:
            if JOB_ID.match(d.name) and d.is_dir() and not d.is_symlink() and not d.is_junction() \
                    and time.time() - d.stat().st_mtime > KEEP_FAILED_DAYS * 86400:
                shutil.rmtree(d)
                log(f"removed the work folder of failed song {d.name}")
        except OSError as e:  # e.g. a file open in a player: next time
            log(f"could not remove {d}: {e}")


# --- Main loop: ask for a song every 5 seconds, wait longer (up to 2 minutes) while the server can't be reached.
# Refuses to start with a plain http address: the token would travel readable.
# Proven: tests/test_worker.py "plain http server address refused".
def main() -> None:
    if not URL.startswith("https://") or not TOKEN:
        sys.exit("SPLITARR_URL must be an https:// address and SPLITARR_WORKER_TOKEN must be set (worker.env).")
    WORK.mkdir(parents=True, exist_ok=True)
    MODELS.mkdir(parents=True, exist_ok=True)
    log(f"Splitarr worker on {socket.gethostname()} -> {URL}")
    backoff = 5
    next_clean = 0.0
    while True:
        try:
            if time.time() >= next_clean:
                next_clean = time.time() + 86400
                clean_work()
            r = api("POST", "/api/worker/next", timeout=30)
            r.raise_for_status()
            job = r.json().get("job")
            backoff = 5
            if job:
                log(f"job {job.get('id')}: {job.get('title')}")
                run_job(job)
                continue
        except (requests.RequestException, ValueError) as e:
            log(f"server not reachable: {e}")
            backoff = min(backoff * 2, 120)
            time.sleep(backoff)
            continue
        except Exception as e:  # never let one bad answer stop the worker
            log(f"unexpected error: {e}")
            time.sleep(30)
            continue
        time.sleep(5)


if __name__ == "__main__":
    main()
