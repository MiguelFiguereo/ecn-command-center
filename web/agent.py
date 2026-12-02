#!/usr/bin/env python3
"""Ecosuite node agent, phase 0: connects OUT to the web platform and runs the Modbus scans it asks for.

Standard library only. Needs ecosuite.py (the Modbus engine) and maps/ next to it or one folder up.

    python3 agent.py --server https://commandcenter.example.com --token <token shown when the node was added>
    (or the same in a JSON file: {"server": "...", "token": "..."} passed with --config)

What it will do: poll the server, and when a "scan" job comes, run the engine's scan on a serial port that THIS node
lists, or on a TCP address, and report progress. It never runs shell commands and never writes to a device in phase 0.
"""
import argparse, json, os, platform, re, socket, sys, threading, time, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.dirname(HERE)):
    if os.path.exists(os.path.join(p, "ecosuite.py")):
        sys.path.insert(0, p)
        break
import ecosuite as eng  # noqa: E402

VERSION = "0.1"
POLL_TIMEOUT = 40       # a bit more than the server's long poll
IP_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}$")


class Agent:
    def __init__(self, server: str, token: str):
        self.server, self.token = server.rstrip("/"), token

    # ---- HTTP
    def call(self, path: str, body: dict, timeout: float = 15):
        req = urllib.request.Request(self.server + path, json.dumps(body, default=str).encode(),
                                     {"Content-Type": "application/json", "Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")

    def hello(self) -> dict:
        return {"hostname": socket.gethostname(), "version": VERSION, "python": platform.python_version(),
                "ports": eng.ports(), "maps": self.map_names()}

    def map_names(self) -> list:
        return [m["name"] for m in self.load_maps()]

    def load_maps(self) -> list:
        out = []
        mdir = os.path.join(eng.HERE, "maps")
        for f in sorted(os.listdir(mdir)) if os.path.isdir(mdir) else []:
            if f.endswith(".csv"):
                try:
                    out.append(eng.load_map(os.path.join(mdir, f)))
                except (OSError, ValueError):
                    pass
        return out

    # ---- jobs
    def build_cfg(self, p: dict, stop: threading.Event) -> dict:
        """Scan parameters from the server -> engine config. The server is not trusted: ports and ranges are checked here."""
        lo, hi = int(p["lo"]), int(p["hi"])
        if not (1 <= lo <= hi <= 249):
            raise ValueError("bad address range")
        if p.get("mode") == "tcp":
            ip, tp = str(p.get("ip", "")), int(p["tcp_port"])
            if not IP_RE.match(ip) or not 0 < tp < 65536:
                raise ValueError("bad TCP target")
            port, baud = f"{ip}:{tp}", eng.TCP
        else:
            port, baud = str(p.get("port", "")), int(p["baud"])
            if port not in eng.ports():  # only ports this node itself lists
                raise ValueError(f"{port} is not a serial port of this node")
            if baud not in eng.BAUDS:
                raise ValueError("unsupported baud rate")
        maps = self.load_maps()
        wanted = str(p.get("map") or "auto")
        if wanted != "auto":
            maps = [m for m in maps if m["name"] == wanted]
            if not maps:
                raise ValueError(f"map '{wanted}' not found on this node")
        return {"port": port, "baud": baud, "fc": 3, "reg": 0, "n": 1, "lo": lo, "hi": hi,
                "timeout": max(20, int(p["timeout_ms"])) / 1000, "maps": maps, "force": wanted != "auto", "stop": stop}

    def run_scan(self, job: dict) -> None:
        jid, stop = job["id"], threading.Event()
        try:
            cfg = self.build_cfg(job["params"], stop)
        except (KeyError, ValueError, TypeError) as e:
            return self.report(jid, {"state": "failed", "error": str(e)})
        st = {"running": True, "devices": [], "cur": cfg["lo"], "lo": cfg["lo"], "total": cfg["hi"] - cfg["lo"] + 1, "msg": "", "cfg": cfg}
        t = threading.Thread(target=eng.scan, args=(cfg, st), daemon=True)
        t.start()
        last = None
        while True:
            alive = t.is_alive()
            snap = self.snapshot(st)
            if snap != last or not alive:
                last = snap
                body = {"progress": {k: st[k] for k in ("cur", "lo", "total", "msg")}, "devices": json.loads(json.dumps(st["devices"], default=str))}
                if not alive:
                    msg = st["msg"]
                    body["state"] = "failed" if msg.startswith(("Cannot", "I/O")) else "cancelled" if stop.is_set() else "done"
                    body["error"] = msg if body["state"] == "failed" else ""
                try:
                    if self.report(jid, body).get("cancel"):
                        stop.set()
                except (urllib.error.URLError, OSError):
                    pass  # the server may be briefly unreachable: the next report carries everything again
            if not alive:
                return
            time.sleep(1)

    @staticmethod
    def snapshot(st):
        return (st["cur"], st["msg"], tuple((d["addr"], d["kind"], d["map"], d["serial"], len(d["readings"]),
                                              tuple(str(r["value"]) for r in d["readings"])) for d in list(st["devices"])))

    def report(self, jid: int, body: dict) -> dict:
        return self.call(f"/agent/jobs/{jid}/progress", body)

    # ---- main loop
    def run(self) -> None:
        delay = 1
        while True:
            try:
                r = self.call("/agent/poll", self.hello(), POLL_TIMEOUT)
                delay = 1
                job = r.get("job")
                if job and job.get("type") == "scan":
                    self.run_scan(job)
                elif job:
                    self.report(job["id"], {"state": "failed", "error": f"unknown job type {job.get('type')}"})
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    sys.exit("The server does not know this token. Add the node again in the web UI and use the new token.")
                print(f"server answered {e.code}; retrying in {delay}s", file=sys.stderr)
                time.sleep(delay)
                delay = min(delay * 2, 60)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                print(f"cannot reach the server ({e}); retrying in {delay}s", file=sys.stderr)
                time.sleep(delay)
                delay = min(delay * 2, 60)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--server")
    ap.add_argument("--token")
    ap.add_argument("--config", help="JSON file with server and token")
    a = ap.parse_args()
    cfg = {}
    if a.config:
        with open(a.config) as f:
            cfg = json.load(f)
    server, token = a.server or cfg.get("server") or os.environ.get("ECOSUITE_SERVER"), a.token or cfg.get("token") or os.environ.get("ECOSUITE_TOKEN")
    if not server or not token:
        sys.exit("Give --server and --token (or --config file, or ECOSUITE_SERVER / ECOSUITE_TOKEN)")
    host = server.split("//", 1)[-1].split("/")[0].split(":")[0]
    if server.startswith("http://") and host not in ("localhost", "127.0.0.1", "::1"):
        print("WARNING: plain http:// to a remote server sends the token in clear text. Put the server behind HTTPS.", file=sys.stderr)
    print(f"ecosuite agent {VERSION} -> {server}")
    Agent(server, token).run()


if __name__ == "__main__":
    main()
