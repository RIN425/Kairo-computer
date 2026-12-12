#!/usr/bin/env python3
"""Kairo's computer: a small worker that Kairo (on the phone) controls. It runs inside a GitHub Codespace (devcontainer) and publishes its tunnel URL to status.json.

Every /api call needs the X-Kairo-Key header. The key itself is generated on the machine
at first boot and stored in ~/.kairo/secret (mode 600); only its sha256 is kept in ~/.kairo/key.sha256.
Live previews: /view/<share>/<port>/ sets a cookie, then the whole site of that port is shown.
"""
import base64, hashlib, hmac, http.client, json, os, shutil, signal, subprocess, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SECRET = os.environ.get("KAIRO_SECRET", "")          # tests; in the codespace only the hash is known


def _key_hash():
    if SECRET:
        return hashlib.sha256(SECRET.encode()).hexdigest()
    # prefer the per-machine secret in ~/.kairo (never committed)
    for path in (os.path.expanduser("~/.kairo/key.sha256"), os.path.join(HERE, "key.sha256")):
        try:
            v = open(path).read().strip().lower()
            if v:
                return v
        except OSError:
            pass
    return ""


KEY_HASH = _key_hash()
def _share():
    """Live-preview share token. Uses its own per-machine secret so that it
    cannot be derived from a published key hash."""
    v = os.environ.get("KAIRO_SHARE", "")
    if v:
        return v
    try:
        v = open(os.path.expanduser("~/.kairo/share")).read().strip()
        if v:
            return v
    except OSError:
        pass
    return hashlib.sha256(("share:" + KEY_HASH).encode()).hexdigest()[:24] if KEY_HASH else ""


SHARE = _share()
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "")
HOME = os.path.expanduser("~")
JOB_DIR = os.path.join(HOME, ".kairo", "jobs")
# the repo folder (/workspaces/<repo>) keeps its files when the codespace stops
WORK = os.environ.get("KAIRO_WORK") or (os.path.dirname(HERE) if os.path.isdir(os.path.join(os.path.dirname(HERE), ".git")) else os.path.join(HOME, "work"))
PORT = int(os.environ.get("PORT", "7860"))
STARTED = time.time()
LAST_CALL = [time.time()]
VERSION = 2
os.makedirs(WORK, exist_ok=True)
os.makedirs(JOB_DIR, exist_ok=True)

JOBS = {}
JOB_LOCK = threading.Lock()
KEEP = 400_000          # bytes of output kept per job (the newest part)
MAX_RUNNING_JOBS = 8
MAX_JOB_TIMEOUT = 21_600
MAX_SAVED_JOBS = 60


def saved_job_path(job_id):
    return os.path.join(JOB_DIR, "%d.json" % job_id)


def saved_job(job_id):
    try:
        with open(saved_job_path(job_id)) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


def recent_saved_jobs(limit=20):
    paths = []
    for entry in os.scandir(JOB_DIR):
        if entry.is_file() and entry.name.endswith(".json") and entry.name[:-5].isdigit():
            paths.append((int(entry.name[:-5]), entry.path))
    records = []
    for _, path in sorted(paths)[-limit:]:
        with open(path) as fh:
            records.append(json.load(fh))
    return records


def next_job_id():
    ids = []
    for entry in os.scandir(JOB_DIR):
        if entry.name.endswith(".json") and entry.name[:-5].isdigit():
            ids.append(int(entry.name[:-5]))
    return max(ids, default=0) + 1


NEXT = [next_job_id()]


def mask(t):
    if len(GH_TOKEN) >= 8 and GH_TOKEN in t:
        t = t.replace(GH_TOKEN, "***")
    if len(SECRET) >= 8 and SECRET in t:
        t = t.replace(SECRET, "***")
    for k in ("GITHUB_TOKEN", "GH_TOKEN", "KAIRO_PAT"):
        v = os.environ.get(k, "")
        if len(v) >= 8 and v in t:
            t = t.replace(v, "***")
    return t


def path_of(p):
    p = (p or "").strip()
    if not p:
        return WORK
    p = os.path.expanduser(p)
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(WORK, p))


class Job:
    def __init__(self, cmd, cwd, timeout):
        self.id = NEXT[0]; NEXT[0] += 1
        self.cmd, self.cwd, self.timeout = cmd, cwd, timeout
        self.buf = bytearray(); self.total = 0; self.lock = threading.Lock()
        self.start = time.time(); self.end = None; self.exit = None; self.killed = None
        env = dict(os.environ)
        for k in ("KAIRO_SECRET", "KAIRO_SHARE", "GITHUB_TOKEN", "GH_TOKEN", "KAIRO_PAT"):
            env.pop(k, None)
        env["TERM"] = "dumb"; env["CI"] = "1"; env["PYTHONUNBUFFERED"] = "1"
        self.p = subprocess.Popen(["bash", "-lc", cmd], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, start_new_session=True, env=env)
        threading.Thread(target=self._read, daemon=True).start()
        if timeout and timeout > 0:
            threading.Thread(target=self._watch, daemon=True).start()

    def _read(self):
        while True:
            b = self.p.stdout.read1(65536) if hasattr(self.p.stdout, "read1") else self.p.stdout.read(4096)
            if not b:
                break
            with self.lock:
                self.buf += b; self.total += len(b)
                if len(self.buf) > KEEP:
                    del self.buf[:len(self.buf) - KEEP]
        self.exit = self.p.wait(); self.end = time.time()
        self.persist()

    def _watch(self):
        while self.end is None:
            if time.time() - self.start > self.timeout:
                self.stop("time limit of %d s" % self.timeout); return
            time.sleep(1)

    def stop(self, why="stopped"):
        if self.end is not None:
            return
        self.killed = why
        try:
            os.killpg(self.p.pid, signal.SIGTERM); time.sleep(1.5)
            if self.p.poll() is None:
                os.killpg(self.p.pid, signal.SIGKILL)
        except Exception:
            pass

    def wait(self, secs):
        t = time.time() + max(0, secs)
        while self.end is None and time.time() < t:
            time.sleep(0.2)

    def view(self, tail=12000):
        with self.lock:
            out = bytes(self.buf).decode("utf-8", "replace")
        cut = len(out) > tail
        if cut:
            out = out[-tail:]
        return {"id": self.id, "cmd": mask(self.cmd)[:300], "done": self.end is not None, "exit": self.exit,
                "secs": round((self.end or time.time()) - self.start, 1), "out": mask(out), "out_cut": cut,
                "out_total": self.total, "stopped": self.killed}

    def persist(self):
        path = saved_job_path(self.id)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.view(KEEP), fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        paths = []
        for entry in os.scandir(JOB_DIR):
            if entry.is_file() and entry.name.endswith(".json") and entry.name[:-5].isdigit():
                paths.append((int(entry.name[:-5]), entry.path))
        for _, old_path in sorted(paths)[:-MAX_SAVED_JOBS]:
            os.remove(old_path)


def meminfo():
    m = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1); m[k] = int(v.split()[0]) * 1024
    except Exception:
        pass
    return m


def has(cmd):
    return shutil.which(cmd) is not None


def info():
    m = meminfo(); du = shutil.disk_usage(HOME)
    with JOB_LOCK:
        running = [j.view(300) for j in JOBS.values() if j.end is None]
    return {"ok": True, "version": VERSION, "cpu": os.cpu_count(), "ram_total": m.get("MemTotal"), "ram_free": m.get("MemAvailable"),
            "disk_total": du.total, "disk_free": du.free, "uptime": int(time.time() - STARTED), "work": WORK,
            "github": repo_name(), "running_jobs": running, "idle": int(time.time() - LAST_CALL[0]),
            "codespace": os.environ.get("CODESPACE_NAME", ""),
            "tools": [t for t in ("git", "python3", "pip", "node", "npm", "ffmpeg", "convert", "magick", "sox", "blender", "libreoffice", "gcc", "java", "zip", "jq", "yt-dlp") if has(t)]}


def git(args, cwd=WORK, timeout=180):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, mask((p.stdout or "") + (p.stderr or "")).strip()


def repo_name():
    if GH_TOKEN and GH_REPO:
        return GH_REPO
    if os.path.isdir(os.path.join(WORK, ".git")):
        c, u = git(["remote", "get-url", "origin"], timeout=20)
        if c == 0 and "github.com" in u:
            return u.strip().split("github.com")[-1].lstrip(":/").replace(".git", "")
    return ""


def big_files():
    big = []
    for root, dirs, files in os.walk(WORK):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv", "venv")]
        for f in files:
            fp = os.path.join(root, f)
            try:
                if os.path.getsize(fp) > 50 * 1024 * 1024:
                    big.append(os.path.relpath(fp, WORK))
            except OSError:
                pass
    excl = os.path.join(WORK, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(excl), exist_ok=True)
    with open(excl, "w") as fh:
        fh.write("node_modules/\n__pycache__/\n.venv/\nvenv/\n" + "".join("/" + b + "\n" for b in big))
    return big


def save_codespace(message):
    """In the codespace the repo is already cloned and git can push (GitHub's own credentials)."""
    log = []
    c, b = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], timeout=20)
    branch = b.strip().split("/", 1)[-1] if c == 0 and b.strip() else "main"
    big = big_files()
    git(["add", "-A"])
    c, out = git(["-c", "user.name=Kairo", "-c", "user.email=kairo@users.noreply.github.com", "commit", "-m", message or "Kairo: save work"])
    log.append(out[-600:])
    if c != 0 and "nothing to commit" not in out and "nothing added" not in out:
        return {"ok": False, "repo": repo_name(), "log": out[-1200:]}
    git(["-c", "user.name=Kairo", "-c", "user.email=kairo@users.noreply.github.com", "pull", "--no-rebase", "--no-edit", "-X", "ours", "origin", branch], timeout=300)
    c, out = git(["push", "origin", "HEAD:" + branch], timeout=300)
    log.append(out[-800:])
    r = {"ok": c == 0, "repo": repo_name(), "log": "\n".join(x for x in log if x)}
    if big:
        r["not_saved_over_50mb"] = big[:20]
    return r


def save(message):
    if not (GH_TOKEN and GH_REPO):
        if os.path.isdir(os.path.join(WORK, ".git")):
            return save_codespace(message)
        return {"ok": False, "error": "No GitHub repo connected (add a GitHub token in Kairo Settings > Kairo's computer)."}
    url = os.environ.get("KAIRO_GIT_URL") or "https://x-access-token:%s@github.com/%s.git" % (GH_TOKEN, GH_REPO)
    log = []
    if not os.path.isdir(os.path.join(WORK, ".git")):
        git(["init", "-b", "main"]); git(["remote", "add", "origin", url])
        if git(["fetch", "-q", "origin", "main"], timeout=300)[0] == 0:
            # build on what is already saved there (no merge) and never delete saved files that just aren't here
            git(["reset", "-q", "FETCH_HEAD"])
            c0, gone = git(["ls-files", "--deleted"])
            for f in [x for x in gone.splitlines() if x.strip()][:5000]:
                git(["checkout", "-q", "FETCH_HEAD", "--", f])
    else:
        git(["remote", "set-url", "origin", url])
    # GitHub refuses files over 100 MB: big ones stay on the computer only
    big = []
    excl = os.path.join(WORK, ".git", "info", "exclude")
    os.makedirs(os.path.dirname(excl), exist_ok=True)
    for root, dirs, files in os.walk(WORK):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".venv", "venv")]
        for f in files:
            fp = os.path.join(root, f)
            try:
                if os.path.getsize(fp) > 50 * 1024 * 1024:
                    big.append(os.path.relpath(fp, WORK))
            except OSError:
                pass
    with open(excl, "w") as fh:
        fh.write("node_modules/\n__pycache__/\n.venv/\nvenv/\n" + "".join("/" + b + "\n" for b in big))
    git(["add", "-A"])
    c, out = git(["-c", "user.name=Kairo", "-c", "user.email=kairo@users.noreply.github.com", "commit", "-m", message or "Kairo: save work"])
    log.append(out[-600:])
    if c != 0 and "nothing to commit" not in out and "nothing added" not in out:
        return {"ok": False, "repo": GH_REPO, "log": out[-1200:]}
    c, out = git(["push", "-u", "origin", "HEAD:main"], timeout=300)
    if c != 0:
        git(["-c", "user.name=Kairo", "-c", "user.email=kairo@users.noreply.github.com", "pull", "--no-rebase", "--no-edit",
             "--allow-unrelated-histories", "-X", "ours", "origin", "main"], timeout=300)
        c, out = git(["push", "-u", "origin", "HEAD:main"], timeout=300)
    log.append(out[-800:])
    r = {"ok": c == 0, "repo": GH_REPO, "log": "\n".join(x for x in log if x)}
    if big:
        r["not_saved_over_50mb"] = big[:20]
    return r


def sig(port):
    return hmac.new(SHARE.encode(), str(port).encode(), hashlib.sha256).hexdigest()[:20]


def port_open(port):
    import socket
    s = socket.socket(); s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", int(port))); return True
    except Exception:
        return False
    finally:
        s.close()


HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"}

STATUS_PAGE = b"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Kairo's computer</title>
<body style="background:#0b0b0e;color:#ddd;font:16px system-ui;display:grid;place-items:center;height:100vh;margin:0">
<div style="text-align:center"><div style="font-size:42px">&#128421;&#65039;</div><h2>Kairo's computer is running</h2>
<p style="color:#888">It only takes orders from Kairo on its owner's phone.</p></div>"""


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Kairo"

    def log_message(self, *a):
        pass

    # ---------- helpers ----------
    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b""

    def authed(self):
        k = self.headers.get("X-Kairo-Key", "")
        return bool(KEY_HASH) and bool(k) and hmac.compare_digest(hashlib.sha256(k.encode()).hexdigest(), KEY_HASH)

    def cookie_port(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "kairo_view" and "." in v:
                port, s = v.split(".", 1)
                if port.isdigit() and SHARE and hmac.compare_digest(s, sig(port)):
                    return int(port)
        return None

    # ---------- routing ----------
    def do_GET(self): self.route()
    def do_POST(self): self.route()
    def do_PUT(self): self.route()
    def do_DELETE(self): self.route()
    def do_PATCH(self): self.route()
    def do_HEAD(self): self.route()
    def do_OPTIONS(self): self.route()

    def route(self):
        u = urllib.parse.urlsplit(self.path)
        try:
            if u.path.startswith("/api/"):
                if not self.authed():
                    return self.send(401, {"ok": False, "error": "wrong key"})
                LAST_CALL[0] = time.time()
                return self.api(u.path[5:], urllib.parse.parse_qs(u.query))
            if u.path.startswith("/view/"):
                return self.view(u)
            port = self.cookie_port()
            if port:
                return self.proxy(port)
            return self.send(200, STATUS_PAGE, "text/html; charset=utf-8")
        except BrokenPipeError:
            pass
        except Exception as e:
            try:
                self.send(500, {"ok": False, "error": mask("%s: %s" % (type(e).__name__, e))})
            except Exception:
                pass

    def view(self, u):
        parts = u.path.split("/")      # ['', 'view', share, port, ...rest]
        if len(parts) >= 3 and parts[2] == "off":
            return self.send(302, b"", extra={"Location": "/", "Set-Cookie": "kairo_view=; Path=/; Max-Age=0"})
        if len(parts) < 4 or not SHARE or not hmac.compare_digest(parts[2], SHARE) or not parts[3].isdigit():
            return self.send(404, b"not found", "text/plain")
        port = int(parts[3])
        rest = "/" + "/".join(parts[4:]) + (("?" + u.query) if u.query else "")
        return self.send(302, b"", extra={"Location": rest,
                                          "Set-Cookie": "kairo_view=%d.%s; Path=/; Max-Age=604800; SameSite=Lax; Secure; HttpOnly" % (port, sig(port))})

    def proxy(self, port):
        data = self.body()
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = "127.0.0.1:%d" % port
        headers["X-Forwarded-Proto"] = "https"
        try:
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
            c.request(self.command, self.path, body=data or None, headers=headers)
            r = c.getresponse()
        except Exception:
            return self.send(502, ("Nothing is running on port %d of Kairo's computer right now. Ask Kairo to start it again. "
                                   "(Open /view/off to leave the preview.)" % port).encode(), "text/plain; charset=utf-8")
        body = r.read()
        self.send_response(r.status, r.reason)
        for k, v in r.getheaders():
            if k.lower() not in HOP and k.lower() not in ("x-frame-options",):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        c.close()

    def api(self, name, q):
        if name == "info":
            return self.send(200, info())
        if name == "upload":                       # raw bytes, ?path=...&append=1
            p = path_of((q.get("path") or [""])[0])
            os.makedirs(os.path.dirname(p) or WORK, exist_ok=True)
            n = int(self.headers.get("Content-Length") or 0)
            with open(p, "ab" if (q.get("append") or ["0"])[0] == "1" else "wb") as fh:
                left = n
                while left > 0:
                    b = self.rfile.read(min(1 << 20, left))
                    if not b:
                        break
                    fh.write(b); left -= len(b)
            return self.send(200, {"ok": True, "path": p, "size": os.path.getsize(p)})
        if name == "download":
            p = path_of((q.get("path") or [""])[0])
            if not os.path.isfile(p):
                return self.send(404, {"ok": False, "error": "no such file: " + p})
            size = os.path.getsize(p)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(p, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile, 1 << 20)
            return
        a = {}
        raw = self.body()
        if raw:
            a = json.loads(raw.decode("utf-8"))
        if name == "run":
            cwd = path_of(a.get("cwd"))
            if not os.path.isdir(cwd):
                return self.send(200, {"ok": False, "error": "folder not found: " + cwd})
            timeout = int(a.get("timeout", 1800))
            if timeout < 1 or timeout > MAX_JOB_TIMEOUT:
                return self.send(400, {"ok": False, "error": "timeout must be between 1 and %d seconds" % MAX_JOB_TIMEOUT})
            with JOB_LOCK:
                if sum(j.end is None for j in JOBS.values()) >= MAX_RUNNING_JOBS:
                    return self.send(429, {"ok": False, "error": "too many running jobs; wait for one to finish"})
                j = Job(a.get("cmd", ""), cwd, timeout)
                JOBS[j.id] = j
                if len(JOBS) > 60:
                    for k in sorted(JOBS)[:len(JOBS) - 60]:
                        if JOBS[k].end is not None:
                            del JOBS[k]
            j.wait(min(55, float(a.get("wait", 40))))
            result = dict(j.view(int(a.get("tail", 12000))), ok=True)
            if not result["done"]:
                result["poll"] = "/api/job"
            return self.send(200, result)
        if name == "job":
            if not a.get("id"):
                with JOB_LOCK:
                    jobs = {record["id"]: record for record in recent_saved_jobs()}
                    jobs.update({j.id: j.view(400) for j in JOBS.values()})
                    return self.send(200, {"ok": True, "jobs": [jobs[k] for k in sorted(jobs)[-20:]]})
            j = JOBS.get(int(a["id"]))
            if not j:
                record = saved_job(int(a["id"]))
                if record:
                    return self.send(200, dict(record, ok=True))
                return self.send(200, {"ok": False, "error": "no job %s (it may have been interrupted or expired)" % a["id"]})
            if a.get("stop"):
                j.stop("stopped by Kairo"); j.wait(3)
            else:
                j.wait(min(55, float(a.get("wait", 40))))
            return self.send(200, dict(j.view(int(a.get("tail", 12000))), ok=True))
        if name == "read":
            p = path_of(a.get("path"))
            if os.path.isdir(p):
                return self.send(200, {"ok": False, "error": "that is a folder; use list"})
            if not os.path.isfile(p):
                return self.send(200, {"ok": False, "error": "no such file: " + p})
            size = os.path.getsize(p); off = int(a.get("offset", 0)); mx = int(a.get("max", 60000))
            with open(p, "rb") as fh:
                fh.seek(off); b = fh.read(mx)
            try:
                txt = b.decode("utf-8")
            except UnicodeDecodeError:
                if b"\x00" in b[:4096]:
                    return self.send(200, {"ok": True, "path": p, "size": size, "binary": True})
                txt = b.decode("utf-8", "replace")
            return self.send(200, {"ok": True, "path": p, "size": size, "text": mask(txt), "more": off + len(b) < size})
        if name == "write":
            p = path_of(a.get("path"))
            os.makedirs(os.path.dirname(p) or WORK, exist_ok=True)
            data = base64.b64decode(a["b64"]) if "b64" in a else a.get("text", "").encode("utf-8")
            with open(p, "ab" if a.get("append") else "wb") as fh:
                fh.write(data)
            return self.send(200, {"ok": True, "path": p, "size": os.path.getsize(p)})
        if name == "list":
            p = path_of(a.get("path"))
            if not os.path.isdir(p):
                return self.send(200, {"ok": False, "error": "no such folder: " + p})
            items = []
            for e in sorted(os.scandir(p), key=lambda e: (not e.is_dir(), e.name.lower()))[:400]:
                try:
                    items.append({"name": e.name + ("/" if e.is_dir() else ""), "size": 0 if e.is_dir() else e.stat().st_size})
                except OSError:
                    pass
            return self.send(200, {"ok": True, "path": p, "items": items})
        if name == "save":
            return self.send(200, save(a.get("message")))
        if name == "preview":
            port = int(a.get("port", 0))
            return self.send(200, {"ok": True, "port": port, "listening": port_open(port), "path": "/view/%s/%d/" % (SHARE, port)})
        return self.send(404, {"ok": False, "error": "unknown api " + name})


if __name__ == "__main__":
    srv = ThreadingHTTPServer((os.environ.get("KAIRO_BIND", "127.0.0.1"), PORT), H)
    srv.daemon_threads = True
    print("Kairo's computer listening on", PORT, flush=True)
    srv.serve_forever()
