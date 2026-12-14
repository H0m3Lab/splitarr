"""Security regression tests (audit 2026-12-08). Run: python tests/test_security.py (needs fastapi + httpx2)."""
import os, sys, tempfile
os.environ["SPLITARR_DATA"] = tempfile.mkdtemp()
os.environ["SPLITARR_ALLOWED_HOSTS"] = "split.example.org"
os.environ["SPLITARR_WORKER_TOKEN"] = "testtoken"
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
W = {"X-Worker-Token": "testtoken"}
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
      raw(f"/api/worker/jobs/{jid}/fail", {"x-worker-token": "testtoken", "content-length": 70_000}) == (413, 0))
here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy")
lock_ps = open(os.path.join(here, "lock-folder.ps1"), encoding="utf-8").read()
setup_ps = open(os.path.join(here, "setup-env.ps1"), encoding="utf-8").read()
check("installer takes ownership of the folder", "takeown /A /R" in lock_ps and "SetOwner(" in lock_ps)
check("installer starts over in a folder it did not lock", "AreAccessRulesProtected" in setup_ps
      and setup_ps.index("Remove-Item -Recurse -Force $root") < setup_ps.index("venv\\Scripts\\python.exe"))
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
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
