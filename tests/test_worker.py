"""Worker safety tests (audit 2026-12-08). Run: python tests/test_worker.py (needs requests)."""
import os, sys, tempfile, subprocess
from pathlib import Path
tmp = Path(tempfile.mkdtemp())
os.environ.update(SPLITARR_URL="https://split.example.org", SPLITARR_WORKER_TOKEN="secret-token",
                  SPLITARR_ROOT=str(tmp), SPLITARR_SAVE_DIR=str(tmp / "Songs"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "worker"))
import worker as w
ok = True
def check(name, cond):
    global ok; ok &= bool(cond); print(("PASS" if cond else "FAIL"), name)
env = w.child_env()
check("child env has no worker token", "SPLITARR_WORKER_TOKEN" not in env and "secret-token" not in env.values())
os.environ["OTHER_APP_API_KEY"] = "other-secret"   # Claude audit 2026-12-09: anything else on the PC stays out too
check("child env is an allow-list", "OTHER_APP_API_KEY" not in w.child_env() and "PATH" in {k.upper() for k in w.child_env()})
check("cpu child env hides GPU", w.child_env(True).get("CUDA_VISIBLE_DEVICES") == "")
out = subprocess.run([sys.executable, "-c", "import os;print(os.environ.get('SPLITARR_WORKER_TOKEN'))"], env=w.child_env(), capture_output=True, text=True).stdout.strip()
check("a real child process can't see the token", out == "None")
os.environ.update(HF_TOKEN="hf-secret", HF_HOME="cache")   # Codex audit 2026-12-13
check("child env has the model cache folder but no HF_TOKEN", w.child_env().get("HF_HOME") == "cache" and "HF_TOKEN" not in w.child_env())
# 0.4.3: folders of failed songs are removed after KEEP_FAILED_DAYS
import time
def scratch(name, days, kind="dir"):
    p = w.WORK / name
    p.mkdir(parents=True) if kind == "dir" else p.write_bytes(b"x")
    if kind == "dir": (p / "input.wav").write_bytes(b"x")
    os.utime(p, (time.time() - days * 86400,) * 2); return p
old, new = scratch("aaaaaaaaaaa1", 8), scratch("aaaaaaaaaaa2", 6)
other, loose = scratch("my-notes", 99), scratch("aaaaaaaaaaa3", 99, "file")
w.clean_work()
check("old failed song folder removed", not old.exists())
check("newer failed song folder, other folders and files stay", new.exists() and other.exists() and loose.exists())
outside = tmp / "outside"; outside.mkdir(); (outside / "keep.txt").write_bytes(b"x")
link = w.WORK / "aaaaaaaaaaa4"
try:
    if os.name == "nt":
        import _winapi; _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    os.utime(outside, (time.time() - 99 * 86400,) * 2)
    w.clean_work()
    check("a link in the work folder never leads the cleanup outside", (outside / "keep.txt").exists())
except OSError as e:
    check(f"could not make a link ({e})", False)
w.KEEP_FAILED_DAYS = 0; scratch("aaaaaaaaaaa5", 99); w.clean_work()
check("0 days = keep for ever", (w.WORK / "aaaaaaaaaaa5").exists())
a = tmp / "a"; a.mkdir(); f = a / "Song - Voice.mp3"; f.write_bytes(b"one")
p1 = w.place(f); f.write_bytes(b"two"); p2 = w.place(f)
check("place never overwrites", p1.read_bytes() == b"one" and p2.name == "Song - Voice (2).mp3" and p2.read_bytes() == b"two")
check("no partial files left in save folder", not list((tmp / "Songs").glob("*.splitarr-partial")))
# 0.4.6: a saved song is never reported as failed and never saved twice
import requests
class Answer:
    def __init__(self, code): self.status_code = code
    def raise_for_status(self):
        if self.status_code >= 400: raise requests.HTTPError(str(self.status_code))
    def iter_content(self, n): return [b"x"]
    def __enter__(self): return self
    def __exit__(self, *a): pass
songs, keep = tmp / "Songs", (w.api, w.progress, w.split, w.convert, w.pick_device)
calls, codes = [], []
def fake_api(method, path, **kw):
    calls.append(path.rsplit("/", 1)[1])
    return Answer(codes.pop(0) if calls[-1] == "result" and codes else 200)
w.api, w.progress, w.pick_device = fake_api, (lambda *a, **k: True), (lambda j: "gpu")
w.time.sleep = lambda s: None
w.split = lambda job, d, dev: {"vocals": "v", "instrumental": "i"}
w.convert = lambda stem, dest, fmt: dest.write_bytes(stem.encode())
def run(jid, title, *answers, attempt=1):
    calls.clear(); codes[:] = answers + (502,) * 9 * (502 in answers[-1:])
    w.run_job({"id": jid, "title": title, "format": "mp3", "attempt": attempt})
    return sorted(p.name for p in songs.glob(title + "*"))
pair = ["One - Instrumental.mp3", "One - Voice.mp3"]
check("a failed result report is tried again", run("bbbbbbbbbbb1", "One", 502, 200) == pair and calls == ["input", "result", "result"]
      and not (w.WORK / "bbbbbbbbbbb1").exists())
check("server gone after saving: never reported as failed", len(run("bbbbbbbbbbb2", "Two", 502)) == 2 and "fail" not in calls
      and (w.WORK / "bbbbbbbbbbb2" / "saved.json").exists())
check("saved marker: handed out again = only reported, no second copy", len(run("bbbbbbbbbbb2", "Two", 200, attempt=2)) == 2
      and calls == ["result"] and not (w.WORK / "bbbbbbbbbbb2").exists())
run("bbbbbbbbbbb3", "Three", 502); (songs / "Three - Voice.mp3").unlink()
check("saved marker ignored when a file is gone: the song is made again", "input" in (run("bbbbbbbbbbb3", "Three", 200), calls)[1])
run("bbbbbbbbbbb6", "Six", 502)
calls.clear(); codes[:] = [502]; w.resend_reports()
check("report that still fails: kept for later", calls == ["result"] and (w.WORK / "bbbbbbbbbbb6" / "saved.json").exists())
calls.clear(); codes[:] = []; w.resend_reports()
check("report that never arrived is sent before asking for work", calls == ["result"] and not (w.WORK / "bbbbbbbbbbb6").exists())
check("song deleted meanwhile (409): done, not failed", len(run("bbbbbbbbbbb7", "Seven", 409)) == 2 and calls == ["input", "result"])
evil = w.WORK / "bbbbbbbbbbb4"; evil.mkdir(); (tmp / "x").write_bytes(b"x")
(evil / "saved.json").write_text('{"files": {"vocals": "../x", "instrumental": "../x"}}')
check("saved marker can't point outside the save folder", w.already_saved(evil) is None)
def second_fails(stem, dest, fmt):
    if stem == "i": raise RuntimeError("disk full")
    dest.write_bytes(b"v")
w.convert = second_fails
check("a failed conversion leaves no lone Voice file", run("bbbbbbbbbbb5", "Five") == [] and calls[-1] == "fail")
w.api, w.progress, w.split, w.convert, w.pick_device = keep
check("signs of life come faster than the page's 60 seconds", w.HEARTBEAT_SECONDS <= 30)
sent = []
w.progress = lambda *a, **k: True
w.api = lambda *a, **k: sent.append(a) or (_ for _ in ()).throw(RuntimeError("stop"))
w.run_job({"id": "../../evil", "title": "x", "format": "mp3", "attempt": 1})
check("bad job id refused before touching disk", not (tmp / "evil").exists() and sent == [])
w.run_job({"id": "aaaaaaaaaaaa", "title": "x", "format": "exe", "attempt": 1})
check("bad format refused", sent == [])
check("title cleaning strips path parts", w.BAD_NAME.sub("", r'..\..\C:/x<>|?*"') == "....Cx")
r = subprocess.run([sys.executable, "-c", "import worker; worker.main()"], cwd=os.path.dirname(w.__file__),
                   env={**os.environ, "SPLITARR_URL": "http://split.example.org"}, capture_output=True, text=True, timeout=30)
check("plain http server address refused", r.returncode != 0 and "https" in (r.stderr + r.stdout))
print("ALL PASS" if ok else "SOME FAILED"); sys.exit(0 if ok else 1)
