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
