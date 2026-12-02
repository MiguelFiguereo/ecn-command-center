#!/usr/bin/env python3
"""Ecosuite web platform, phase 0: nodes connect to this server and run Modbus scans on request.

Standard library only (http.server + sqlite3). Run:  python3 web/server.py [--host 127.0.0.1] [--port 8080]

Two kinds of clients:
  * the browser (cookie session, /api/...): log in, add nodes, start a scan, read the devices found;
  * the node agents (bearer token, /agent/...): they call out to this server, so the nodes need no open port.
    An agent long-polls /agent/poll; when a job is queued for it, the poll returns it, and the agent reports
    progress (and the devices found so far) to /agent/jobs/<id>/progress.

Phase 0 is read-only: the only job type is "scan". Put it behind a TLS reverse proxy before exposing it.
"""
import argparse, hashlib, hmac, io, json, os, re, secrets, sqlite3, sys, threading, time, zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import ecosuite as eng  # noqa: E402  (the Modbus engine: only its constants and the report writer are used here)

ONLINE_SECS = 45        # a node is "online" if it polled within this time
POLL_SECS = 25          # long-poll length
QUEUE_TTL = 120         # a job nobody picked up in this time expires (a scan must not start by surprise later)
SESSION_SECS = 12 * 3600
MAX_BODY = 8 * 1024 * 1024
FINAL = ("done", "failed", "cancelled", "expired")


# ------------------------------------------------------------------ storage
class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS nodes (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, token_hash TEXT UNIQUE NOT NULL,
                created REAL, last_seen REAL, info TEXT DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, node_id INTEGER NOT NULL, type TEXT NOT NULL, params TEXT NOT NULL,
                state TEXT NOT NULL, cancel INTEGER DEFAULT 0, created REAL, started REAL, finished REAL,
                progress TEXT DEFAULT '{}', devices TEXT DEFAULT '[]', error TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS jobs_node ON jobs (node_id, id);
        """)

    def q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def meta(self, k, make=None):
        with self.lock:
            r = self.one("SELECT v FROM meta WHERE k=?", k)
            if r:
                return r["v"]
            if make is None:
                return None
            v = make()
            self.db.execute("INSERT INTO meta VALUES (?,?)", (k, v))
            return v

    def set_meta(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))


def hash_token(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


def hash_password(pw: str, salt: bytes = None) -> str:
    salt = salt or os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def check_password(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split(":")
        return hmac.compare_digest(hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex(), h)
    except ValueError:
        return False


# ------------------------------------------------------------------ the app
class App:
    def __init__(self, db_path, admin_password=None):
        self.store = Store(db_path)
        self.cv = threading.Condition()  # signalled when a job is queued or cancelled
        self.stopping = False
        self.secret = bytes.fromhex(self.store.meta("secret", lambda: secrets.token_hex(32)))
        pw = admin_password or os.environ.get("ECOSUITE_ADMIN_PASSWORD")
        if pw:
            self.store.set_meta("admin", hash_password(pw))
            self.generated = None
        elif not self.store.meta("admin"):
            self.generated = secrets.token_urlsafe(12)  # first run: shown once on the console
            self.store.set_meta("admin", hash_password(self.generated))
        else:
            self.generated = None
        self.fails = {}  # ip -> (count, last time): slows down password guessing

    # ---- sessions: "<expiry>.<hmac>" in a cookie
    def make_session(self) -> str:
        exp = str(int(time.time()) + SESSION_SECS)
        return exp + "." + hmac.new(self.secret, exp.encode(), "sha256").hexdigest()

    def valid_session(self, cookie: str) -> bool:
        try:
            exp, sig = cookie.split(".")
            return int(exp) > time.time() and hmac.compare_digest(sig, hmac.new(self.secret, exp.encode(), "sha256").hexdigest())
        except (ValueError, AttributeError):
            return False

    def login(self, ip: str, pw: str) -> bool:
        n, last = self.fails.get(ip, (0, 0))
        if n >= 5 and time.time() - last < min(300, 2 ** n):
            return False
        ok = check_password(pw, self.store.meta("admin") or "")
        self.fails[ip] = (0, 0) if ok else (n + 1, time.time())
        return ok

    # ---- nodes
    def node_by_token(self, tok: str):
        return self.store.one("SELECT * FROM nodes WHERE token_hash=?", hash_token(tok)) if tok else None

    def add_node(self, name: str):
        tok = secrets.token_urlsafe(32)
        with self.store.lock:
            self.store.db.execute("INSERT INTO nodes (name, token_hash, created) VALUES (?,?,?)", (name, hash_token(tok), time.time()))
            nid = self.store.one("SELECT id FROM nodes WHERE name=?", name)["id"]
        return nid, tok

    def node_view(self, r) -> dict:
        return {"id": r["id"], "name": r["name"], "online": bool(r["last_seen"]) and time.time() - r["last_seen"] < ONLINE_SECS,
                "last_seen": r["last_seen"], "info": json.loads(r["info"] or "{}")}

    # ---- jobs
    def create_scan(self, node_id: int, params: dict) -> int:
        with self.store.lock:
            self.store.db.execute("INSERT INTO jobs (node_id, type, params, state, created) VALUES (?,?,?,?,?)",
                                  (node_id, "scan", json.dumps(params), "queued", time.time()))
            jid = self.store.one("SELECT last_insert_rowid() AS i")["i"]
        with self.cv:
            self.cv.notify_all()
        return jid

    def claim(self, node_id: int):
        """Next queued job of this node -> running. Old queued jobs expire instead of starting late."""
        with self.store.lock:
            self.store.db.execute("UPDATE jobs SET state='expired', finished=? WHERE node_id=? AND state='queued' AND created<?",
                                  (time.time(), node_id, time.time() - QUEUE_TTL))
            r = self.store.one("SELECT * FROM jobs WHERE node_id=? AND state='queued' ORDER BY id LIMIT 1", node_id)
            if not r:
                return None
            self.store.db.execute("UPDATE jobs SET state='running', started=? WHERE id=?", (time.time(), r["id"]))
            return {"id": r["id"], "type": r["type"], "params": json.loads(r["params"])}

    def job_view(self, r, devices=True) -> dict:
        out = {"id": r["id"], "node_id": r["node_id"], "type": r["type"], "params": json.loads(r["params"]), "state": r["state"],
               "cancel": bool(r["cancel"]), "created": r["created"], "started": r["started"], "finished": r["finished"],
               "progress": json.loads(r["progress"] or "{}"), "error": r["error"], "count": len(json.loads(r["devices"] or "[]"))}
        if devices:
            out["devices"] = json.loads(r["devices"] or "[]")
        return out

    def cancel(self, jid: int) -> bool:
        with self.store.lock:
            r = self.store.one("SELECT state FROM jobs WHERE id=?", jid)
            if not r or r["state"] in FINAL:
                return False
            if r["state"] == "queued":
                self.store.db.execute("UPDATE jobs SET state='cancelled', finished=? WHERE id=?", (time.time(), jid))
            else:
                self.store.db.execute("UPDATE jobs SET cancel=1 WHERE id=?", (jid,))
        return True

    def progress(self, node_id: int, jid: int, body: dict) -> dict:
        with self.store.lock:
            r = self.store.one("SELECT * FROM jobs WHERE id=? AND node_id=?", jid, node_id)
            if not r:
                raise KeyError
            if r["state"] in FINAL:
                return {"cancel": True}
            state = body.get("state")
            new_state = state if state in ("done", "failed", "cancelled") else "running"
            if r["cancel"] and new_state == "done":
                new_state = "cancelled"
            progress = json.dumps(body.get("progress") or {})
            devices = json.dumps(body["devices"]) if isinstance(body.get("devices"), list) else r["devices"]
            self.store.db.execute("UPDATE jobs SET state=?, progress=?, devices=?, error=?, finished=? WHERE id=?",
                                  (new_state, progress, devices, str(body.get("error") or "")[:500],
                                   time.time() if new_state in FINAL else None, jid))
            return {"cancel": bool(r["cancel"])}


# ------------------------------------------------------------------ validation of what the browser asks for
IP_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")
SEG_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


def valid_port(p: str) -> bool:
    """/dev/ttyUSB0, /dev/ttyIFM_RSx_0_0, /dev/serial/by-id/usb-... : up to 3 plain segments under /dev, never '..'."""
    segs = p[5:].split("/") if p.startswith("/dev/") else []
    return 1 <= len(segs) <= 3 and all(SEG_RE.match(x) and set(x) != {"."} for x in segs)


def clean_scan(p: dict) -> dict:
    """-> the scan parameters, checked; ValueError with a readable message otherwise."""
    def num(k, lo, hi):
        try:
            v = int(p[k])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{k} must be a number")
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        return v
    mode = p.get("mode", "rtu")
    if mode not in ("rtu", "tcp"):
        raise ValueError("mode must be rtu or tcp")
    out = {"mode": mode, "lo": num("lo", 1, 249), "hi": num("hi", 1, 249), "timeout_ms": num("timeout_ms", 20, 5000),
           "map": str(p.get("map") or "auto")[:120]}
    if out["lo"] > out["hi"]:
        raise ValueError("lo must not be greater than hi")
    if mode == "rtu":
        port = str(p.get("port") or "")
        if not valid_port(port):
            raise ValueError("port must look like /dev/ttyUSB0")
        out.update(port=port, baud=num("baud", 1200, 115200))
        if out["baud"] not in eng.BAUDS:
            raise ValueError("unsupported baud rate")
    else:
        ip = str(p.get("ip") or "")
        if not IP_RE.match(ip):
            raise ValueError("ip must be an address or host name")
        out.update(ip=ip, tcp_port=num("tcp_port", 1, 65535))
    return out


# ------------------------------------------------------------------ HTTP
STATIC = {"app.js": "text/javascript", "style.css": "text/css", "index.html": "text/html; charset=utf-8"}


class Handler(BaseHTTPRequestHandler):
    server_version = "EcosuiteWeb"
    protocol_version = "HTTP/1.1"
    app: App = None

    def log_message(self, fmt, *args):
        if os.environ.get("ECOSUITE_WEB_LOG"):
            super().log_message(fmt, *args)

    # ---- helpers
    def send(self, status, body=b"", ctype="application/json", headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, default=str).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b""
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ValueError("body is not JSON")
        if not isinstance(data, dict):
            raise ValueError("body must be a JSON object")
        return data

    def session_ok(self) -> bool:
        c = SimpleCookie(self.headers.get("Cookie") or "")
        return "session" in c and self.app.valid_session(c["session"].value)

    def bearer(self):
        h = self.headers.get("Authorization") or ""
        return self.app.node_by_token(h[7:].strip()) if h.startswith("Bearer ") else None

    def route(self, method):
        path = self.path.split("?")[0]
        try:
            if path == "/" and method == "GET":
                return self.static("index.html")
            if path.startswith("/static/") and method == "GET":
                return self.static(os.path.basename(path))
            if path.startswith("/agent/"):
                return self.agent(method, path)
            if path == "/api/login" and method == "POST":
                return self.login()
            if path.startswith("/api/"):
                if not self.session_ok():
                    return self.send(401, {"error": "login required"})
                if method != "GET" and "application/json" not in (self.headers.get("Content-Type") or "") and method != "DELETE":
                    return self.send(415, {"error": "JSON only"})  # a plain form post from another site cannot get through
                return self.api(method, path)
            self.send(404, {"error": "not found"})
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except KeyError:
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never leak a traceback to the client
            sys.stderr.write(f"error on {method} {path}: {e!r}\n")
            self.send(500, {"error": "internal error"})

    do_GET = lambda self: self.route("GET")  # noqa: E731
    do_POST = lambda self: self.route("POST")  # noqa: E731
    do_DELETE = lambda self: self.route("DELETE")  # noqa: E731

    def static(self, name):
        if name not in STATIC:
            raise KeyError
        with open(os.path.join(HERE, "static", name), "rb") as f:
            self.send(200, f.read(), STATIC[name])

    # ---- browser API
    def login(self):
        ip = self.client_address[0]
        if not self.app.login(ip, str(self.body().get("password") or "")):
            time.sleep(0.5)
            return self.send(401, {"error": "wrong password"})
        self.send(200, {"ok": True}, headers=[("Set-Cookie", f"session={self.app.make_session()}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_SECS}")])

    def api(self, method, path):
        a, parts = self.app, path.strip("/").split("/")[1:]
        if parts == ["logout"] and method == "POST":
            return self.send(200, {"ok": True}, headers=[("Set-Cookie", "session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")])
        if parts == ["nodes"]:
            if method == "GET":
                return self.send(200, [a.node_view(r) for r in a.store.q("SELECT * FROM nodes ORDER BY name")])
            if method == "POST":
                name = str(self.body().get("name") or "").strip()
                if not re.match(r"^[A-Za-z0-9_. \-]{1,60}$", name):
                    raise ValueError("name: 1-60 letters, digits, space, . _ -")
                try:
                    nid, tok = a.add_node(name)
                except sqlite3.IntegrityError:
                    raise ValueError("a node with that name already exists")
                return self.send(201, {"id": nid, "name": name, "token": tok})  # the token is shown once and never stored in clear
        if len(parts) >= 2 and parts[0] == "nodes" and parts[1].isdigit():
            nid = int(parts[1])
            node = a.store.one("SELECT * FROM nodes WHERE id=?", nid)
            if not node:
                raise KeyError
            if len(parts) == 2 and method == "DELETE":
                with a.store.lock:
                    a.store.db.execute("DELETE FROM jobs WHERE node_id=?", (nid,))
                    a.store.db.execute("DELETE FROM nodes WHERE id=?", (nid,))
                return self.send(200, {"ok": True})
            if parts[2:] == ["jobs"]:
                if method == "GET":
                    return self.send(200, [a.job_view(r, devices=False) for r in a.store.q("SELECT * FROM jobs WHERE node_id=? ORDER BY id DESC LIMIT 20", nid)])
                if method == "POST":
                    b = self.body()
                    if b.get("type") != "scan":
                        raise ValueError("unknown job type")
                    running = a.store.one("SELECT id FROM jobs WHERE node_id=? AND state IN ('queued','running')", nid)
                    if running:
                        raise ValueError(f"job {running['id']} is still active on this node")
                    return self.send(201, {"id": a.create_scan(nid, clean_scan(b.get("params") or {}))})
        if len(parts) >= 2 and parts[0] == "jobs" and parts[1].isdigit():
            jid = int(parts[1])
            r = a.store.one("SELECT * FROM jobs WHERE id=?", jid)
            if not r:
                raise KeyError
            if len(parts) == 2 and method == "GET":
                return self.send(200, a.job_view(r))
            if parts[2:] == ["cancel"] and method == "POST":
                return self.send(200, {"ok": a.cancel(jid)})
            if parts[2:] == ["export.zip"] and method == "GET":
                return self.export(r)
        raise KeyError

    def export(self, r):
        view, p = self.app.job_view(r), json.loads(r["params"])
        cfg = {"port": p.get("port") or f"{p.get('ip')}:{p.get('tcp_port')}", "baud": p.get("baud") if p["mode"] == "rtu" else eng.TCP}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for name, text in eng.scan_report(view["devices"], cfg).items():
                z.writestr(f"scan_{r['id']}/{name}", text)
        self.send(200, buf.getvalue(), "application/zip", [("Content-Disposition", f'attachment; filename="scan_{r["id"]}.zip"')])

    # ---- agent API
    def agent(self, method, path):
        a = self.app
        node = self.bearer()
        if not node:
            return self.send(401, {"error": "unknown token"})
        if method != "POST":
            raise KeyError
        if path == "/agent/poll":
            b = self.body()
            info = {k: b.get(k) for k in ("hostname", "version", "ports", "maps") if k in b}
            with a.store.lock:
                a.store.db.execute("UPDATE nodes SET last_seen=?, info=? WHERE id=?", (time.time(), json.dumps(info)[:20000], node["id"]))
            deadline = time.time() + POLL_SECS
            while True:
                job = a.claim(node["id"])
                if job or a.stopping or time.time() >= deadline:
                    return self.send(200, {"job": job} if job else {})
                with a.cv:
                    a.cv.wait(timeout=min(2.0, max(0.1, deadline - time.time())))
        m = re.match(r"^/agent/jobs/(\d+)/progress$", path)
        if m:
            return self.send(200, a.progress(node["id"], int(m[1]), self.body()))
        raise KeyError


def make_server(host, port, db_path, admin_password=None):
    app = App(db_path, admin_password)
    handler = type("H", (Handler,), {"app": app})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    srv.app = app
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1; use a TLS reverse proxy in front)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--db", default=os.path.join(HERE, "data", "ecosuite-web.db"))
    args = ap.parse_args()
    os.makedirs(os.path.dirname(args.db), exist_ok=True)
    srv = make_server(args.host, args.port, args.db)
    if srv.app.generated:
        print(f"First run: the admin password is  {srv.app.generated}  (shown once; set ECOSUITE_ADMIN_PASSWORD to choose another)", flush=True)
    print(f"Ecosuite web on http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.app.stopping = True


if __name__ == "__main__":
    main()
