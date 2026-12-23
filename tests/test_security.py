"""Security regression tests (audit 2026-12-08). Run: python tests/test_security.py (needs fastapi + httpx2)."""
import os, sys, tempfile
os.environ["SPLITARR_DATA"] = tempfile.mkdtemp()
os.environ["SPLITARR_ALLOWED_HOSTS"] = "split.example.org"
os.environ["SPLITARR_WORKER_TOKEN"] = "testtoken" * 4
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
from fastapi.testclient import TestClient
import splitarr as s
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)
for u, want in [("https://www.youtube.com/watch?v=x", True), ("https://youtu.be/x", True), ("https://music.youtube.com/watch?v=x", True),
                ("http://127.0.0.1:9911/a.mp3", False), ("https://evilyoutube.com/x", False), ("https://youtube.com.evil.org/x", False),
                ("http://mydrive:8080/", False), ("file:///etc/passwd", False), ("https://user@youtube.com@10.0.0.1/", False)]:
    check(f"site_allowed {u} == {want}", s.site_allowed(u) == want)
c = TestClient(s.app)
H = {"X-Splitarr": "1"}
# 0.4.0: the page needs a login; this client creates it (first visitor) and stays signed in
PW = "correct horse battery"
check("first visitor creates the login", c.post("/api/setup", json={"user": "admin", "password": PW, "password2": PW}, headers={**H, "host": "localhost"}).status_code == 200)
check("GET under evil host -> 421", c.get("/api/jobs", headers={"host": "evil.example"}).status_code == 421)
check("GET under allowed name -> 200", c.get("/api/jobs", headers={"host": "split.example.org"}).status_code == 200)
check("GET under IP -> 200", c.get("/api/jobs", headers={"host": "203.0.113.5:8790"}).status_code == 200)
check("POST without X-Splitarr -> 403", c.post("/api/jobs", json={"url": "https://youtu.be/x"}, headers={"host": "localhost"}).status_code == 403)
check("upload without X-Splitarr -> 403", c.post("/api/upload", files={"file": ("a.mp3", b"x")}, headers={"host": "localhost"}).status_code == 403)
check("internal URL refused -> 400", c.post("/api/jobs", json={"url": "http://127.0.0.1:9/a.mp3"}, headers={**H, "host": "localhost"}).status_code == 400)
check("worker route without token -> 401", c.post("/api/worker/next", headers={"host": "evil.example"}).status_code == 401)
check("worker route bad token -> 401", c.post("/api/worker/next", headers={"X-Worker-Token": "nope"}).status_code == 401)
s.MAX_ACTIVE = 0
check("queue full -> 429", c.post("/api/jobs", json={"url": "https://youtu.be/x"}, headers={**H, "host": "localhost"}).status_code == 429)
check("no /openapi.json", c.get("/openapi.json", headers={"host": "localhost"}).status_code == 404)
check("non-ASCII worker token -> 401 (not 500)", c.post("/api/worker/next", headers={"X-Worker-Token": "tést".encode("utf-8")}).status_code == 401)
check("huge Content-Length refused -> 413", c.post("/api/upload", content=b"x", headers={**H, "host": "localhost", "content-length": str(10**12)}).status_code in (413,))
# lease fencing: a late answer from an old attempt is refused
s.MAX_ACTIVE = 25
W = {"X-Worker-Token": "testtoken" * 4}
jid = s.new_job("url", "https://youtu.be/x", "mp3", "t")["id"]
s.update(jid, status="ready")
a1 = c.post("/api/worker/next", headers={**W, "X-Worker-Device": "PC<script>"}).json()["job"]
check("claim returns attempt 1", a1 and a1["id"] == jid and a1["attempt"] == 1)
check("worker device name is cleaned", s.worker_seen["device"] == "PCscript")
s.update(jid, status="ready", lease=None)           # lease ran out
a2 = c.post("/api/worker/next", headers=W).json()["job"]
check("re-claim returns attempt 2", a2["attempt"] == 2)
check("stale attempt-1 result -> 409", c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": 1, "saved_vocals": "x"}).status_code == 409)
# Lead B (audit 2026-12-09): a stale worker that leaves the attempt out must be refused too
for route, data in (("progress", {"stage": "s"}), ("result", {"saved_vocals": "x"}), ("fail", {"error": "e"})):
    check(f"{route} without attempt refused", c.post(f"/api/worker/jobs/{jid}/{route}", headers=W, data=data).status_code in (409, 422)
          and s.jobs[jid]["status"] == "splitting")
check("input without attempt refused", c.get(f"/api/worker/jobs/{jid}/input", headers=W).status_code in (409, 422))
check("bad device value ignored", c.post(f"/api/worker/jobs/{jid}/progress", headers=W, data={"attempt": 2, "stage": "s", "device": "<img>"}).status_code == 200 and s.jobs[jid]["device"] in (None, "gpu", "cpu"))
check("current attempt-2 result -> 200", c.post(f"/api/worker/jobs/{jid}/result", headers=W, data={"attempt": 2, "saved_vocals": "Songs/a.mp3"}).status_code == 200)
# Antigravity audit 2026-12-09
check("chunked body refused before it is read -> 411",
      c.post("/api/login", content=iter([b"x" * 1024] * 4), headers={**H, "host": "localhost"}).status_code == 411)
gone = s.new_job("url", "https://youtu.be/x", "mp3", "t")["id"]
with s.lock:
    s.jobs.pop(gone)             # deleted between the queue and prep()
try:
    s.prep(gone); check("prep() of a job deleted meanwhile returns quietly", True)
except Exception as e:
    check(f"prep() of a job deleted meanwhile returns quietly ({e!r})", False)
# Codex audit 2026-12-13: without the worker token nothing of a worker request's body is read (it was parsed first)
import asyncio
def raw(path, headers, body=b"", method="POST"):
    """One request straight into the app: (status, how often the app asked for the body)."""
    sent, reads = [], []
    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": body, "more_body": False}
    async def send(m):
        sent.append(m)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "client": ("192.0.2.7", 1), "server": ("x", 80),
             "headers": [(b"host", b"split.example.org"), (b"content-type", b"application/x-www-form-urlencoded")]
                        + [(k.encode(), str(v).encode()) for k, v in headers.items()]}
    asyncio.run(s.app(scope, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start"), len(reads)
for route in ("progress", "result", "fail"):
    for tok in ({}, {"x-worker-token": "nope"}):
        got = raw(f"/api/worker/jobs/{jid}/{route}", {**tok, "content-length": 200 << 20})
        check(f"{route} without a valid token -> 401 before the body is read {tok}", got == (401, 0))
check("worker request over 64 KB -> 413 before the body is read",
      raw(f"/api/worker/jobs/{jid}/fail", {"x-worker-token": "testtoken" * 4, "content-length": 70_000}) == (413, 0))
here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy")
lock_ps = open(os.path.join(here, "lock-folder.ps1"), encoding="utf-8").read()
setup_ps = open(os.path.join(here, "setup-env.ps1"), encoding="utf-8").read()
check("installer takes ownership of the folder and never follows links", "SetOwner($admins)" in lock_ps and "takeown /" not in lock_ps
      and lock_ps.count("ReparsePoint") >= 3)
check("installer moves a folder it did not lock aside, never deletes it", "AreAccessRulesProtected" in setup_ps
      and "Remove-Item -Recurse -Force $root" not in setup_ps
      and setup_ps.index("Rename-Item -LiteralPath $root") < setup_ps.index("venv\\Scripts\\python.exe"))
_py = [x for x in setup_ps.splitlines() if "& $py" in x or "python.exe' " in x]
check("the elevated setup runs every python isolated and clears the user's own settings", len(_py) == 3 and all(" -I " in x for x in _py)
      and "pip --isolated" in setup_ps and "'PYTHON*'" in setup_ps and "HTTPS_PROXY" in setup_ps)
_cmd = open(os.path.join(here, "serve-worker.cmd"), encoding="utf-8").read()
check("worker.env can only set SPLITARR_ settings, and the worker account can only read it", 'findstr /r /b /c:"SPLITARR_' in _cmd
      and "python.exe -E -s " in _cmd and "$Account, 'Read', 'Allow'" in lock_ps)
task_ps = open(os.path.join(here, "install-task.ps1"), encoding="utf-8").read()
check("installer knows Administrators and SYSTEM by SID, never by a translated name", "S-1-5-32-544" in setup_ps
      and "BUILTIN" not in setup_ps and "'Administrators:F'" not in task_ps and "'SYSTEM:F'" not in task_ps)
# 0.4.3: every download is fixed to a version (and a checksum where the source allows it)
import re
top = os.path.join(here, "..")
docker = open(os.path.join(top, "Dockerfile"), encoding="utf-8").read()
check("every base image is pinned by digest", all("@sha256:" in x for x in re.findall(r"(?:FROM |--from=)(\S+)", docker)))
check("the image installs only hash-checked packages", "--require-hashes" in docker)
reqs = re.split(r"\n(?=[a-z])", open(os.path.join(top, "requirements.txt"), encoding="utf-8").read())
check("requirements.txt: every package has a version and a hash",
      all("==" in r and "--hash=sha256:" in r for r in reqs if re.match(r"[a-z]", r)) and len(reqs) > 10)
pins = [x for x in open(os.path.join(here, "worker-constraints.txt"), encoding="utf-8").read().splitlines() if x and x[0] != "#"]
check("worker constraints: exact versions only", len(pins) > 40 and all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][\w.]*", x) for x in pins))
check("worker setup: every pip install uses the pinned versions",
      all("-c $pins" in x for x in setup_ps.splitlines() if "Invoke-Pip install" in x) and "-m pip install" not in setup_ps)
check("worker setup: downloads only through the checksum check, nothing called latest",
      setup_ps.count("Invoke-WebRequest") == 1 and "Get-FileHash" in setup_ps and "latest" not in setup_ps.lower())

# ---- 0.4.5: standards round
import base64 as _b64, asyncio as _aio
def raw_get(path, cookie=None):
    """Straight into the app: the test client would tidy ".." out of the path before sending it."""
    got = {}
    async def send(m):
        if m["type"] == "http.response.start":
            got.update(status=m["status"], headers={k.decode().lower(): x.decode() for k, x in m["headers"]})
    async def receive():
        first = not got.get("asked"); got["asked"] = True
        return {"type": "http.request", "body": b"", "more_body": False} if first else {"type": "http.disconnect"}
    hdrs = [(b"host", b"localhost")] + ([(b"cookie", f"{s.COOKIE}={cookie}".encode())] if cookie else [])
    _aio.run(s.app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
                    "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": hdrs,
                    "client": ("203.0.113.9", 1), "server": ("localhost", 80)}, receive, send))
    return got
check("a cookie with a non-ASCII signature is refused, not an error (401)",
      raw_get("/api/jobs", _b64.urlsafe_b64encode("admin|9999999999|\u00e9\u00e9".encode()).decode())["status"] == 401)
_need = ("x-frame-options", "x-content-type-options", "referrer-policy", "content-security-policy")
check("protection headers on every answer (page, sign-in, refusals)", all(all(h in raw_get(p)["headers"] for h in _need)
      for p in ("/login", "/style.css", "/api/jobs", "/api/worker/next", "/fonts/../index.html")))
check("/fonts/../ is refused without a login", all(raw_get(p)["status"] == 400 for p in ("/fonts/../index.html", "/fonts/../history.html", "//index.html")))
check("the worker token is gone from the environment", "SPLITARR_WORKER_TOKEN" not in os.environ)
_short = __import__("subprocess").run([sys.executable, "-c", "import splitarr"], cwd=os.path.join(here, "..", "app"), capture_output=True, text=True,
                                      env={**os.environ, "SPLITARR_WORKER_TOKEN": "short", "SPLITARR_DATA": tempfile.mkdtemp()})
check("a worker token under 32 characters stops the start", _short.returncode != 0 and "at least 32" in _short.stderr)
check("uploads wait in the data folder, not in /tmp", tempfile.gettempdir() == str(s.DATA / "tmp"))
s.MAX_ACTIVE = 25
_j = s.new_job("url", "https://youtu.be/x", "mp3", "t")["id"]
s.update(_j, status="ready", attempt=3)     # what a server restart leaves behind while the worker is splitting
check("restart: the same worker goes on", c.post(f"/api/worker/jobs/{_j}/progress", headers=W, data={"stage": "x", "attempt": 3}).status_code == 200
      and s.jobs[_j]["status"] == "splitting")
s.update(_j, status="ready", attempt=0)
check("a song nobody has claimed can't be reported on", c.post(f"/api/worker/jobs/{_j}/progress", headers=W, data={"stage": "x", "attempt": 0}).status_code == 409)
s.update(_j, status="splitting")
check("a song being split can't be deleted", c.delete(f"/api/jobs/{_j}", headers={**H, "host": "localhost"}).status_code == 409 and _j in s.jobs)
_mb, s.MAX_UPLOAD_MB = s.MAX_UPLOAD_MB, 0
check("a refused upload leaves no file", c.post("/api/upload", files={"file": ("a.mp3", b"x" * 100)}, headers={**H, "host": "localhost"}).status_code == 413
      and not list(s.JOBS.glob(".upload-*")))
s.MAX_UPLOAD_MB = _mb
import shutil as _sh, subprocess as _sp
if _sh.which("ffmpeg"):
    _d = s.job_dir(_j)
    _sp.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", str(_d / "private.wav")], check=True)
    (_d / "source.mp3").write_text("ffconcat version 1.0\nfile private.wav\n")
    try:
        s.to_wav(_j, _d / "source.mp3"); _got = "read it"
    except RuntimeError:
        _got = "refused"
    check("a playlist named .mp3 can't read another file", _got == "refused")
    for _x, _o in (("mp3", []), ("flac", []), ("m4a", []), ("webm", ["-c:a", "libopus"]), ("ogg", []), ("wma", []), ("aac", [])):
        _sp.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", *_o, str(_d / f"ok.{_x}")], check=True)
        check(f"a real .{_x} still works", s.to_wav(_j, _d / f"ok.{_x}").stat().st_size > 1000)
    _mm, s.MAX_MINUTES = s.MAX_MINUTES, 0.05   # 3 seconds (+ 5 allowed)
    for _sec, _want in ((7, True), (30, False)):
        _sp.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=d={_sec}", str(_d / "long.mp3")], check=True)
        try:
            _secs = s.to_wav(_j, _d / "long.mp3").stat().st_size / s.WAV_BYTES_PER_SECOND; _msg = ""
        except RuntimeError as e:
            _secs, _msg = 0, str(e)
        check("a song just within the limit is kept whole" if _want else "a song over the limit is refused, not cut off",
              abs(_secs - 7) < 0.2 if _want else "longer than" in _msg)
    s.MAX_MINUTES = _mm
else:
    print("SKIP playlist checks (no ffmpeg here; they run in the Docker image)")
(s.DATA / "tmp" / "left").write_bytes(b"x"); (s.JOBS / ".upload-old.mp3").write_bytes(b"x")
_r = __import__("subprocess").run([sys.executable, "-c", "import splitarr"], cwd=os.path.dirname(s.__file__), capture_output=True, text=True,
                                  env={**os.environ, "SPLITARR_DATA": str(s.DATA)})
check("leftovers of a cut-off upload are removed at start", _r.returncode == 0 and not (s.DATA / "tmp" / "left").exists() and not list(s.JOBS.glob(".upload-*")))

# ---- 0.4.7: findings shared with Scribe-YT
check("job id with a line break is refused", not s.JOB_ID.match("a" * 12 + "\n") and s.JOB_ID.match("a" * 12))
for _h, _want in (("localhost", True), ("localhost:8790", True), ("[::1]:8790", True), ("192.0.2.9:80", True), ("split.example.org", True),
                  ("[::1", False), ("[::1]evil.example", False), ("localhost:evil", False), ("localhost:80:80", False), ("", False),
                  ("split.example.org\n", True), ("evil.example", False)):
    check(f"host {_h!r} -> {_want}", s.host_ok(_h) == _want)
_k = s.new_job("url", "https://youtu.be/x", "mp3", "t")["id"]
(s.job_dir(_k) / "input.wav").write_bytes(b"x")
for _n in range(1, s.MAX_ATTEMPTS + 1):
    s.update(_k, status="splitting", attempt=_n, lease=1.0)      # the worker went silent long ago
    s.housekeeping()
    check(f"silent worker, attempt {_n}", s.jobs[_k]["status"] == ("ready" if _n < s.MAX_ATTEMPTS else "failed"))
check("the failed song's audio is gone, its record stays", sorted(x.name for x in s.job_dir(_k).iterdir()) == ["job.json"])
_m = s.new_job("url", "https://youtu.be/x", "mp3", "t")["id"]
s.update(_m, status="splitting", attempt=1, lease=1.0)
_real = s.lock
class _Late:       # the result arrives between housekeeping's first look and its lock
    n = 0
    def __enter__(self):
        _Late.n += 1
        if _Late.n == 2:
            s.jobs[_m].update(status="done", lease=None)
        return _real.__enter__()
    def __exit__(self, *a):
        return _real.__exit__(*a)
s.lock = _Late(); s.housekeeping(); s.lock = _real
check("housekeeping never takes back a finished song", s.jobs[_m]["status"] == "done")
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
