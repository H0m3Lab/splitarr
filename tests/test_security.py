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
here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy")
lock_ps = open(os.path.join(here, "lock-folder.ps1"), encoding="utf-8").read()
setup_ps = open(os.path.join(here, "setup-env.ps1"), encoding="utf-8").read()
check("installer takes ownership of the folder", "takeown /A /R" in lock_ps and "SetOwner(" in lock_ps)
check("installer starts over in a folder it did not lock", "AreAccessRulesProtected" in setup_ps
      and setup_ps.index("Remove-Item -Recurse -Force $root") < setup_ps.index("venv\\Scripts\\python.exe"))
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
