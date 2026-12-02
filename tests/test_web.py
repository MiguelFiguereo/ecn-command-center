#!/usr/bin/env python3
"""End-to-end test of the web platform (phase 0): server + agent + a simulated Modbus sensor on a pty.

Run: python3 tests/test_web.py        (no hardware, no network beyond localhost)
"""
import io, json, os, pty, struct, sys, tempfile, threading, time, urllib.error, urllib.request, zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "web")]
import ecosuite as eng  # noqa: E402

master, slave = pty.openpty()
REGS = {0: 3376, 1: 6106, 0x64: 7820, 0x65: 2, 0x66: 1, 0x67: 3, 0x68: 1, 0x69: 1, 0x6B: 0, 0x6C: 0}


def serve():  # a minimal Modbus slave at address 1 answering FC03 reads
    while True:
        try:
            fr = os.read(master, 256)
        except OSError:
            return
        if len(fr) < 8 or fr[0] != 1 or fr[1] != 3 or eng.crc16(fr[:-2]) != struct.unpack("<H", fr[-2:])[0]:
            continue
        reg, n = struct.unpack(">HH", fr[2:6])
        os.write(master, eng.with_crc(bytes([1, 3, 2 * n]) + b"".join(struct.pack(">H", REGS.get(reg + i, 0)) for i in range(n))))


threading.Thread(target=serve, daemon=True).start()
PORT_NAME = os.ttyname(slave)
eng.ports = lambda: [PORT_NAME]
import server as srv_mod  # noqa: E402
import agent as agent_mod  # noqa: E402

srv = srv_mod.make_server("127.0.0.1", 0, os.path.join(tempfile.mkdtemp(), "t.db"), admin_password="test-pw")
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"
cookie = ""


def req(method, path, body=None, auth=True, ctype="application/json", token=None):
    headers = {"Content-Type": ctype} if body is not None else {}
    if auth and cookie:
        headers["Cookie"] = cookie
    if token:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.Request(BASE + path, json.dumps(body).encode() if body is not None else None, headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if "json" in resp.headers.get("Content-Type", "") else raw), resp
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw[:1] == b"{" else raw), e


def wait(cond, secs=40, what="condition"):
    t = time.time()
    while time.time() - t < secs:
        v = cond()
        if v:
            return v
        time.sleep(0.3)
    raise AssertionError("timeout waiting for " + what)


# --- the browser side needs a login; a wrong password and an anonymous call are refused
assert req("GET", "/api/nodes", auth=False)[0] == 401
assert req("POST", "/api/login", {"password": "nope"}, auth=False)[0] == 401
st, _, resp = req("POST", "/api/login", {"password": "test-pw"}, auth=False)
assert st == 200
cookie = resp.headers["Set-Cookie"].split(";")[0]
sc = resp.headers["Set-Cookie"]
assert "HttpOnly" in sc and "SameSite=Strict" in sc, sc
assert req("GET", "/")[0] == 200 and req("GET", "/static/app.js")[0] == 200 and req("GET", "/static/../server.py")[0] == 404

# --- nodes
assert req("POST", "/api/nodes", {"name": "bad/name"})[0] == 400
st, node, _ = req("POST", "/api/nodes", {"name": "node one"})
assert st == 201 and len(node["token"]) > 30
assert req("POST", "/api/nodes", {"name": "node one"})[0] == 400, "duplicate names are refused"
assert "token" not in json.dumps(req("GET", "/api/nodes")[1]), "tokens are never listed again"
assert req("POST", "/api/nodes", {"name": "x"}, ctype="text/plain")[0] == 415, "non-JSON posts are refused"

# --- agent: a wrong token is refused, the right one connects
try:
    agent_mod.Agent(BASE, "wrong").call("/agent/poll", {})
    raise AssertionError("wrong token accepted")
except urllib.error.HTTPError as e:
    assert e.code == 401
threading.Thread(target=agent_mod.Agent(BASE, node["token"]).run, daemon=True).start()
n = wait(lambda: next((x for x in req("GET", "/api/nodes")[1] if x["online"]), None), what="node online")
assert n["info"]["ports"] == [PORT_NAME] and any("Sonbest" in m for m in n["info"]["maps"]), n["info"]

# --- job validation happens on the server
J = f"/api/nodes/{node['id']}/jobs"
good = {"mode": "rtu", "port": PORT_NAME, "baud": 9600, "lo": 1, "hi": 3, "timeout_ms": 150, "map": "auto"}
for bad in ({**good, "port": "/etc/passwd"}, {**good, "port": "/dev/../etc/passwd"}, {**good, "port": "/dev/a/b/c/d"}, {**good, "lo": 9, "hi": 2}, {**good, "baud": 123}, {**good, "hi": 1000}, {**good, "mode": "x"}):
    assert req("POST", J, {"type": "scan", "params": bad})[0] == 400, bad
assert req("POST", J, {"type": "shell", "params": {}})[0] == 400

# --- a scan runs on the agent and the results come back
r0 = req("POST", J, {"type": "scan", "params": good}); assert r0[0] == 201, r0[:2]; jid = r0[1]["id"]
assert req("POST", J, {"type": "scan", "params": good})[0] == 400, "one active job per node"
job = wait(lambda: (lambda j: j if j["state"] in ("done", "failed", "cancelled") else None)(req("GET", f"/api/jobs/{jid}")[1]), what="scan done")
assert job["state"] == "done", job
assert job["count"] == 1 and "Sonbest" in job["devices"][0]["brand"] and len(job["devices"][0]["readings"]) == 10, job["devices"]
assert job["devices"][0]["readings"][0]["name"] == "temperature" and job["devices"][0]["readings"][0]["value"] == 33.76
st, raw, _ = req("GET", f"/api/jobs/{jid}/export.zip")
names = zipfile.ZipFile(io.BytesIO(raw)).namelist()
assert st == 200 and f"scan_{jid}/devices.csv" in names and f"scan_{jid}/device_1.csv" in names, names

# --- a scan can be cancelled while it runs
jid2 = req("POST", J, {"type": "scan", "params": {**good, "hi": 249}})[1]["id"]
wait(lambda: req("GET", f"/api/jobs/{jid2}")[1]["state"] == "running", what="second scan running")
time.sleep(1.2)
assert req("POST", f"/api/jobs/{jid2}/cancel", {})[1]["ok"]
j2 = wait(lambda: (lambda j: j if j["state"] in ("done", "failed", "cancelled") else None)(req("GET", f"/api/jobs/{jid2}")[1]), what="cancel")
assert j2["state"] == "cancelled" and j2["progress"]["cur"] < 249, j2

# --- the agent does not trust the server: a port the node does not list is refused by the agent itself
jid3 = req("POST", J, {"type": "scan", "params": {**good, "port": "/dev/ttyZZ9"}})[1]["id"]
j3 = wait(lambda: (lambda j: j if j["state"] in ("done", "failed") else None)(req("GET", f"/api/jobs/{jid3}")[1]), what="refused scan")
assert j3["state"] == "failed" and "not a serial port of this node" in j3["error"], j3

# --- history, and removing the node
assert [j["id"] for j in req("GET", J)[1]][:3] == [jid3, jid2, jid]
assert req("DELETE", f"/api/nodes/{node['id']}")[0] == 200
assert req("GET", "/api/nodes")[1] == [] and req("GET", f"/api/jobs/{jid}")[0] == 404
assert req("POST", "/agent/poll", {}, token=node["token"])[0] == 401, "a removed node's token stops working"
assert req("POST", "/api/logout", {})[0] == 200
print("web platform test ok")
