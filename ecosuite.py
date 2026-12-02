#!/usr/bin/env python3
"""Ecosuite engine: Modbus RTU/TCP, CSV register maps and SolarNode import/export (stdlib only).

The user interface is ecosuite_app.py (Textual); this module has no UI.
Usage: ecosuite.py --selftest
"""
import csv, glob, io, os, re, select, socket, struct, sys, termios, time

HERE = os.path.dirname(os.path.abspath(__file__))
BAUDS = [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
TYPES = [("Holding (FC03)", 3), ("Input (FC04)", 4), ("Coil (FC01)", 1), ("Discrete (FC02)", 2)]
EXC = {1: "illegal function", 2: "illegal address", 3: "illegal value", 4: "device failure", 6: "busy"}
FCS = {"holding": 3, "input": 4, "coil": 1, "discrete": 2}
WORDS = {"u16": 1, "s16": 1, "u32": 2, "s32": 2, "f32": 2, "bool": 1, "hex": 1, "ascii": 1}
STRUCT = {"u16": ">H", "s16": ">h", "u32": ">I", "s32": ">i", "f32": ">f"}


# ---------------------------------------------------------------- Modbus RTU
def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def with_crc(pdu):
    return pdu + struct.pack("<H", crc16(pdu))


def request(addr, fc, reg, n):
    return with_crc(struct.pack(">BBHH", addr, fc, reg, n))


TCP = 0  # baud value that means "Modbus TCP": `path` is then "host:port"


def open_port(path, baud):
    if baud == TCP:
        host, port = path.rsplit(":", 1)
        s = socket.create_connection((host, int(port)), timeout=3)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return s.detach()  # a plain fd, so os.read/os.write/os.close work as for a serial port
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    a = termios.tcgetattr(fd)
    a[0] = a[1] = a[3] = 0
    a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # 8N1
    a[4] = a[5] = getattr(termios, f"B{baud}")
    a[6][termios.VMIN] = a[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    return fd


MIN_GAP = 0.08  # the sensor drops a request sent <~50 ms after the previous one (measured: 10/24 vs 24/24 replies)
_last_io = 0.0


_txid = 0


def exchange_tcp(fd, frame, timeout):
    """Same contract as exchange(): takes/returns RTU frames (with CRC); MBAP framing stays inside."""
    global _txid
    _txid = (_txid + 1) & 0xFFFF
    try:
        while select.select([fd], [], [], 0)[0] and os.read(fd, 4096):
            pass  # drop late replies from earlier requests
    except OSError:
        return b""
    os.write(fd, struct.pack(">HHH", _txid, 0, len(frame) - 2) + frame[:-2])
    buf, end = b"", time.monotonic() + timeout
    while time.monotonic() < end:
        if select.select([fd], [], [], 0.005)[0]:
            chunk = os.read(fd, 256)
            if not chunk:
                return b""  # peer closed
            buf += chunk
        while len(buf) >= 6:
            ln = struct.unpack(">H", buf[4:6])[0]
            if len(buf) < 6 + ln:
                break
            if buf[:2] == struct.pack(">H", _txid):
                return with_crc(buf[6:6 + ln])
            buf = buf[6 + ln:]  # reply to an older request
    return b""


def exchange(fd, frame, baud, timeout, want=None):
    """Send a frame, collect the reply until `want` bytes or an inter-frame silence."""
    global _last_io
    time.sleep(max(0.0, MIN_GAP - (time.monotonic() - _last_io)))
    if baud == TCP:
        buf = exchange_tcp(fd, frame, timeout)
        _last_io = time.monotonic()
        return buf
    termios.tcflush(fd, termios.TCIOFLUSH)
    os.write(fd, frame)
    buf, last, end, gap = b"", None, time.monotonic() + timeout, 38.5 / baud + 0.03  # FTDI latency timer batches bytes up to 16 ms apart
    while time.monotonic() < end:
        if select.select([fd], [], [], 0.005)[0]:
            buf += os.read(fd, 256)
            last = time.monotonic()
            if want and len(buf) >= want:
                break
        elif last and time.monotonic() - last > gap:
            break
    _last_io = time.monotonic()
    return buf


def valid(buf, addr):
    return len(buf) >= 5 and buf[0] == addr and struct.unpack("<H", buf[-2:])[0] == crc16(buf[:-2])


def transact(fd, baud, addr, fc, reg, n, timeout):
    """-> ('ok', data) | ('exc', code) | ('bad', None) | (None, None) on silence."""
    want = 5 + (2 * n if fc in (3, 4) else (n + 7) // 8)
    buf = exchange(fd, request(addr, fc, reg, n), baud, timeout, want)
    if not buf:
        return None, None
    if not valid(buf, addr):
        return "bad", None
    if buf[1] == fc | 0x80:
        return "exc", buf[2]
    return ("ok", buf[3:-2]) if buf[1] == fc and buf[2] == len(buf) - 5 else ("bad", None)


def parse_device_id(buf, addr):
    """Objects of a FC 0x2B/0x0E reply -> {object_id: text}; {} if not a valid reply."""
    if not valid(buf, addr) or buf[1] != 0x2B or len(buf) < 10:
        return {}
    out, pos = {}, 8
    for _ in range(buf[7]):
        if pos + 2 > len(buf) - 2:
            break
        oid, ln = buf[pos], buf[pos + 1]
        out[oid] = buf[pos + 2:pos + 2 + ln].decode("latin-1").strip("\x00 ")
        pos += 2 + ln
    return out


def read_device_id(fd, baud, addr, timeout):
    """Standard Modbus identification: 0 vendor, 1 product code, 2 revision, 4 product, 5 model."""
    out = {}
    for code, first in ((1, 0), (2, 3)):
        out.update(parse_device_id(exchange(fd, with_crc(bytes([addr, 0x2B, 0x0E, code, first])), baud, timeout), addr))
    return out


# ---------------------------------------------------------------- CSV maps
def load_map(path):
    meta, body = {}, []
    with open(path, encoding="utf-8-sig") as f:
        for ln in f:
            if ln.startswith("#"):
                k, _, v = ln[1:].partition(":")
                if v:
                    meta[k.strip().lower()] = v.strip()
            elif ln.strip():
                body.append(ln)
    base, rows = os.path.basename(path), []
    for i, r in enumerate(csv.DictReader(body), 1):
        try:
            t, dt = r["type"].strip().lower(), (r.get("datatype") or "u16").strip().lower()
            if t not in FCS or dt not in WORDS:
                raise ValueError(f"unknown type/datatype {t}/{dt}")
            num = lambda k: float(r[k]) if (r.get(k) or "").strip() else None
            acc = (r.get("access") or "R").strip().upper()
            if acc not in ("R", "RW"):
                raise ValueError(f"access must be R or RW, got '{acc}'")
            if acc == "RW" and t in ("input", "discrete"):
                raise ValueError(f"{t} is read-only by protocol, access must be R")
            rows.append({"name": r["name"].strip(), "fc": FCS[t], "reg": int(r["register"], 0), "access": acc,
                         "n": int(r.get("count") or WORDS[dt]), "dt": dt, "scale": num("scale") or 1.0,
                         "unit": (r.get("unit") or "").strip(), "role": (r.get("role") or "").strip().lower(),
                         "min": num("min"), "max": num("max"), "desc": (r.get("description") or "").strip(),
                         "enum": dict(p.split("=", 1) for p in r["enum"].split(";")) if (r.get("enum") or "").strip() else {}})
        except (KeyError, ValueError, AttributeError) as e:
            raise ValueError(f"{base} row {i}: {e}")
    if not rows:
        raise ValueError(f"{base}: no rows")
    return {"name": meta.get("name") or os.path.splitext(base)[0], "meta": meta, "rows": rows}


TYPE_NAMES = list(FCS)
DTYPES = list(WORDS)
CSV_COLS = "name,register,type,datatype,count,scale,unit,access,role,min,max,enum,description".split(",")


SN_PREFIX = "net.solarnetwork.node.datum.modbus."
SN_TYPE = {"s16": "i16", "s32": "i32"}  # SolarNode's ModbusDataType keys for signed ints (verified: s16 is rejected by the node)
SN_CONN = {"tcp": "net.solarnetwork.node.io.modbus.tcp", "rtu": "net.solarnetwork.node.io.modbus"}  # connection component PIDs
# functionCode is the register type: 1 coil, 2 discrete input, 3 holding (default), 4 input (verified in the node UI)


def is_solarnode_export(text):
    return text.lstrip("\ufeff").splitlines()[:1] == ["key,type,value,flags,modified,note"]


def solarnode_to_maps(text):
    """SolarNode settings export (CSV) -> [(file_name, map_csv_text)], one per modbus device that has propConfigs.
    shortcut: the export has no units, and wordOrderKey is only noted, not applied."""
    inst = {}  # instance -> {setting: value}; "#key" rows are defaults, real rows win
    for r in sorted(csv.DictReader(text.lstrip("\ufeff").splitlines()), key=lambda r: not r["key"].startswith("#")):
        key = r["key"].lstrip("#")
        if key.startswith(SN_PREFIX) and key != SN_PREFIX + "FACTORY" and r["type"].startswith("jobService.datumDataSource."):
            inst.setdefault(key[len(SN_PREFIX):], {})[r["type"][len("jobService.datumDataSource."):]] = r["value"]
    out = []
    for name, c in inst.items():
        rows = []
        for i in range(int(c.get("propConfigsCount") or 0)):
            g = lambda k, d="": c.get(f"propConfigs[{i}].{k}") or d
            dt = g("dataTypeKey", "u16").lower()
            dt = {v: k for k, v in SN_TYPE.items()}.get(dt, dt)
            if not g("address").strip() or dt not in WORDS:
                raise ValueError(f"{name}: propConfigs[{i}] ({g('name', '?')}) has no address or an unsupported type '{dt}'")
            rows.append([g("name", f"prop{i}"), g("address"), {v: k for k, v in FCS.items()}.get(int(g("functionCode", "3")), "holding"),
                         dt, "", g("unitMultiplier", "1"), "", "R", "", "", "", "", f"SolarNode propConfigs[{i}] {g('datumPropertyTypeKey', 'i')}"])
        if not rows:
            continue
        label = c.get("sourceId") or name
        buf = io.StringIO()
        net = c.get("modbusNetwork.propertyFilters['uid']", "?")  # not inline: f-strings before Python 3.12 allow no backslash/quote reuse
        buf.write(f"# name: {label}\n# brand: SolarNode import\n# model: {name}\n#\n"
                  f"# Imported from a SolarNode settings export. Unit id {c.get('unitId', '?')}, network {net}.\n"
                  f"# Word order '{c.get('wordOrderKey') or 'm'}' (this scanner reads 32-bit values most-significant word first). Units are not in the export.\n")
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(CSV_COLS)
        w.writerows(rows)
        out.append(("solarnode_" + re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("_") + ".csv", buf.getvalue()))
    if not out:
        raise ValueError("No Modbus device with propConfigs found in this SolarNode export")
    return out


def solarnode_export(items, network, conn=None):
    """[(device, map)] -> SolarNode settings export CSV text (same layout SolarNode writes), one modbus datum source
    per device. `conn` also writes the connection component `network` that they use: ("tcp", host, port) or ("rtu", serial_port, baud).
    Exported registers: numeric, read-only, no role (so not address/baud/serial/corrections).
    shortcut: the instance id/sourceId is Brand_Model_Addr and `network` is typed by the user (the node's Modbus
    port UID is not discoverable from the scan)."""
    now, rows, used, base = time.strftime("%Y-%m-%d %H:%M:%S"), [], set(), SN_PREFIX
    for dev, m in items:
        label = re.sub(r"[^A-Za-z0-9_-]+", "_", "_".join(x for x in (dev["brand"], dev["model"]) or [m["name"]] if x) or m["name"]).strip("_")
        sid = f"{label}_{dev['addr']}"
        props = [r for r in m["rows"] if r["access"] == "R" and not r["role"] and r["dt"] in STRUCT]
        if not props:
            raise ValueError(f"{sid}: the map '{m['name']}' has no numeric read-only registers to export")
        if sid in used:
            raise ValueError(f"{sid}: two devices would get the same source id")
        used.add(sid)
        cfg = {"unitId": dev["addr"], "modbusNetwork.propertyFilters['uid']": network, "sourceId": sid, "propConfigsCount": len(props)}
        for i, r in enumerate(props):
            cfg.update({f"propConfigs[{i}].address": r["reg"], f"propConfigs[{i}].dataTypeKey": SN_TYPE.get(r["dt"], r["dt"]),
                        f"propConfigs[{i}].decimalScale": -1, f"propConfigs[{i}].name": r["name"],
                        f"propConfigs[{i}].unitMultiplier": f"{r['scale']:g}"})
            if r["fc"] != 3:
                cfg[f"propConfigs[{i}].functionCode"] = r["fc"]
        rows += [[base + sid, "jobService.datumDataSource." + k, v, "", now, ""] for k, v in sorted(cfg.items())]
        rows.append([base + "FACTORY", sid, sid, "", now, ""])
    if conn:  # defaults are not written, as SolarNode does (port 502; serial 8N1)
        if conn[0] == "tcp":
            pre, kv = SN_CONN["tcp"], [("host", conn[1]), ("uid", network)] + ([("port", conn[2])] if int(conn[2]) != 502 else [])
        else:
            pre, kv = SN_CONN["rtu"], [("serialParams.baudRate", conn[2]), ("serialParams.portName", conn[1]), ("uid", network)]
        rows = [[pre + "." + network, k, v, "", now, ""] for k, v in kv] + [[pre + ".FACTORY", network, network, "", now, ""]] + rows
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["key", "type", "value", "flags", "modified", "note"])
    w.writerows(rows)
    return buf.getvalue()


def _node_login(base, user, password, timeout=20):
    """-> (read(url)->str, csrf(html)->str, opener) for a logged-in node web UI. Raises ValueError / OSError."""
    import http.cookiejar, urllib.parse, urllib.request
    base = base.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise ValueError("The node URL must start with http:// or https://")
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    read = lambda u: op.open(base + u, timeout=timeout).read().decode("utf-8-sig", "replace")
    token = lambda html: (re.search(r'name="_csrf" value="([^"]+)"', html) or [None, ""])[1]
    form = urllib.parse.urlencode({"username": user, "password": password, "_csrf": token(read("/login.do"))}).encode()
    if "login_error" in op.open(urllib.request.Request(base + "/login", form), timeout=timeout).url:
        raise ValueError("Login failed: check the user name and password")
    return read, token, op


def solarnode_find_conn(settings_csv, link):
    """The node's connection component that matches `link` by parameters, ignoring its name:
    ("tcp", host, port) or ("rtu", serial_port, baud). -> (uid or None, set of every connection uid on the node).
    shortcut: a missing baudRate/port row is read as the SolarNode defaults 9600 / 502 (assumed, not verified)."""
    rows = [r for r in list(csv.reader(io.StringIO(settings_csv)))[1:] if r]
    uids, found = set(), None
    for kind, pid in SN_CONN.items():
        for f in [r for r in rows if r[0] == pid + ".FACTORY"]:
            uids.add(f[1])
            p = {r[1]: r[2] for r in rows if r[0] == pid + "." + f[1]}
            same = (kind == "tcp" == link[0] and p.get("host") == link[1] and int(p.get("port") or 502) == int(link[2])) or \
                   (kind == "rtu" == link[0] and p.get("serialParams.portName") == link[1] and int(p.get("serialParams.baudRate") or 9600) == int(link[2]))
            found = found or (f[1] if same else None)
    return found, uids


def solarnode_lookup(base, user, password, link, timeout=20):
    """Log in and look for an existing connection matching `link` (see solarnode_find_conn)."""
    read, _token, _op = _node_login(base, user, password, timeout)
    return solarnode_find_conn(read("/a/settings/export"), link)


def solarnode_send(base, user, password, text, timeout=20, restart=False):
    """Log in to a node's web UI and import `text` (settings CSV). Never loses settings: the node's current export is
    downloaded first, our rows replace the rows with the same (key, type), and the merged file is what gets imported.
    The node only applies imported components after a restart (verified), so restart=True restarts the SolarNode
    application (not the device) through its UI, after which the web UI is down for about a minute.
    A connection component (TCP/serial) that already exists is not overwritten.
    -> (the node's settings CSV from before the import, notes about connections left alone). Raises ValueError or OSError.
    shortcut: needs the node UI reachable over http(s); a self-signed https certificate is not accepted."""
    import urllib.parse, urllib.request, uuid
    read, token, op = _node_login(base, user, password, timeout)
    base = base.strip().rstrip("/")
    tok = token(read("/a/settings/backups"))
    before = read("/a/settings/export")
    if not tok or not before.startswith("key,type,value"):
        raise ValueError("Could not read the node's settings (is this a SolarNode?)")
    new = list(csv.reader(io.StringIO(text)))[1:]
    old = [r for r in list(csv.reader(io.StringIO(before)))[1:] if r]
    notes = []
    for pid in SN_CONN.values():  # a connection that exists is left exactly as the node has it
        for r in [r for r in new if r[0] == pid + ".FACTORY"]:
            if (r[0], r[1]) in {(o[0], o[1]) for o in old}:
                key = pid + "." + r[1]
                have = {o[1]: o[2] for o in old if o[0] == key and not o[0].startswith("#")}
                want = {n[1]: n[2] for n in new if n[0] == key}
                diff = [f"{k}: node {have.get(k, 'default')}, scan {v}" for k, v in want.items() if k != "uid" and have.get(k) != v]
                notes.append(f"connection {r[1]} already exists, left unchanged" + (f" ({'; '.join(diff)})" if diff else ""))
                new = [n for n in new if n[0] not in (key, r[0]) or (n[0] == r[0] and n[1] != r[1])]
    mine = {(r[0], r[1]) for r in new}
    kept = [r for r in old if (r[0], r[1]) not in mine]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["key", "type", "value", "flags", "modified", "note"])
    w.writerows(kept + new)
    b = uuid.uuid4().hex
    part = lambda name, val, extra="": (f'--{b}\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n'
                                        + ('Content-Type: text/csv\r\n' if extra else '') + f'\r\n{val}\r\n').encode()
    body = part("_csrf", tok) + part("file", buf.getvalue(), '; filename="ecosuite.csv"') + f"--{b}--\r\n".encode()
    op.open(urllib.request.Request(base + "/a/settings/import", body, {"Content-Type": "multipart/form-data; boundary=" + b}),
            timeout=timeout)
    if restart:
        op.open(urllib.request.Request(base + "/a/home/restart", urllib.parse.urlencode(
            {"_csrf": token(read("/a/settings/backups")), "reboot": "false"}).encode()), timeout=timeout)
    return before, notes


def manual_map(rows):
    """Table rows from the manual form -> a map dict; blank-register rows are skipped."""
    out = []
    for i, r in enumerate(rows, 1):
        if not r["reg"].strip():
            continue
        t, dt = TYPE_NAMES[r["type"]], DTYPES[r["dt"]]
        try:
            if r["acc"] and t in ("input", "discrete"):
                raise ValueError(f"{t} is read-only by protocol")
            out.append({"name": r["name"].strip() or f"reg {r['reg'].strip()}", "fc": FCS[t], "reg": int(r["reg"], 0) & 0xFFFF,
                        "access": "RW" if r["acc"] else "R",
                        "n": int(r["n"] or WORDS[dt]), "dt": dt, "scale": float(r["scale"] or 1), "unit": r["unit"].strip(),
                        "role": "", "min": None, "max": None, "desc": "", "enum": {}})
        except ValueError as e:
            raise ValueError(f"manual row {i}: {e}")
    if not out:
        raise ValueError("manual table has no registers")
    return {"name": "Manual", "meta": {}, "rows": out}


def save_map_csv(m, path):
    names = {v: k for k, v in FCS.items()}
    with open(path, "w", newline="") as fh:
        fh.write(f"# name: {m['name']}\n")
        w = csv.writer(fh)
        w.writerow(CSV_COLS)
        for r in m["rows"]:
            w.writerow([r["name"], f"0x{r['reg']:04X}", names[r["fc"]], r["dt"], r["n"], f"{r['scale']:g}", r["unit"],
                        r["access"], r["role"], "" if r["min"] is None else r["min"], "" if r["max"] is None else r["max"],
                        ";".join(f"{k}={v}" for k, v in r["enum"].items()), r["desc"]])


def decode_value(r, data):
    dt = r["dt"]
    if dt == "ascii":
        return data.decode("latin-1").strip("\x00 ")
    if dt == "hex":
        return data.hex().upper()
    if dt == "bool":
        return bool(data[0] & 1)
    v = struct.unpack(STRUCT[dt], data[:struct.calcsize(STRUCT[dt])])[0]
    return round(v * r["scale"], 6) if r["scale"] != 1 else v


def read_row(fd, baud, addr, r, timeout):
    rd = {"name": r["name"], "unit": r["unit"], "role": r["role"], "desc": r["desc"], "value": None, "err": "", "row": r}
    kind, val = transact(fd, baud, addr, r["fc"], r["reg"], r["n"], timeout)
    if kind == "ok":
        try:
            v = decode_value(r, val)
        except (struct.error, IndexError):
            v, rd["err"] = None, "short reply"
        if v is not None:
            if type(v) in (int, float) and ((r["min"] is not None and v < r["min"]) or (r["max"] is not None and v > r["max"])):
                rd["err"] = f"out of range {r['min']:g}..{r['max']:g}"
            rd["value"] = r["enum"].get(str(v), v) if r["enum"] else v
    else:
        rd["err"] = f"exception {val:02X} {EXC.get(val, '')}".strip() if kind == "exc" else "bad reply" if kind else "no reply"
    return rd


def read_map(fd, baud, addr, m, timeout, force=False):
    """Read every row of the map. None when the first (probe) row fails: not this map (unless forced)."""
    out = []
    for i, r in enumerate(m["rows"]):
        rd = read_row(fd, baud, addr, r, timeout)
        if i == 0 and rd["err"] and not force:
            return None
        out.append(rd)
    return out


def encode_value(r, text):
    """What the user typed (in the row's unit) -> raw register bytes. ValueError says what is wrong."""
    text = text.strip()
    inv = {lbl.lower(): k for k, lbl in r["enum"].items()}
    text = inv.get(text.lower(), text)  # an enum label is accepted in place of its raw number
    dt = r["dt"]
    if dt == "ascii":
        if len(text) > 2 * r["n"]:
            raise ValueError(f"max {2 * r['n']} characters")
        return text.encode("latin-1").ljust(2 * r["n"], b"\0")
    if dt == "hex":
        data = bytes.fromhex(text)
        if len(data) != 2 * r["n"]:
            raise ValueError(f"need exactly {2 * r['n']} bytes of hex")
        return data
    if dt == "bool":
        if text.lower() not in ("0", "1", "true", "false", "on", "off"):
            raise ValueError("use 0/1, on/off or true/false")
        on = text.lower() in ("1", "true", "on")
        return bytes([on]) if r["fc"] == 1 else struct.pack(">H", on)
    v = float(text)
    if (r["min"] is not None and v < r["min"]) or (r["max"] is not None and v > r["max"]):
        raise ValueError(f"outside allowed range {r['min']}..{r['max']}")
    try:
        return struct.pack(STRUCT[dt], v if dt == "f32" else round(v / r["scale"]))
    except struct.error:
        raise ValueError(f"does not fit in {dt}")


def write_request(addr, r, data):
    if r["fc"] == 1:  # coil
        return with_crc(struct.pack(">BBHH", addr, 5, r["reg"], 0xFF00 if data[0] else 0))
    if len(data) == 2:
        return with_crc(struct.pack(">BBH", addr, 6, r["reg"]) + data)
    return with_crc(struct.pack(">BBHHB", addr, 16, r["reg"], len(data) // 2, len(data)) + data)


def write_value(fd, baud, addr, r, data, timeout=0.5, reply_addr=None):
    """-> '' on success, else the reason it failed. reply_addr: who answers (differs when the address itself is written)."""
    buf = exchange(fd, write_request(addr, r, data), baud, timeout, want=8)
    if not buf:
        return "no reply"
    if not valid(buf, addr if reply_addr is None else reply_addr):
        return "bad reply"
    return f"exception {buf[2]:02X} {EXC.get(buf[2], '')}".strip() if buf[1] & 0x80 else ""


def fmt(rd, fahr):
    """-> (value text, unit text), converting C<->F to the user's preferred scale."""
    v, u = rd["value"], rd["unit"]
    if v is None:
        return "—", u
    if type(v) in (int, float):
        if u == "C" and fahr:
            v, u = v * 9 / 5 + 32, "F"
        elif u == "F" and not fahr:
            v, u = (v - 32) * 5 / 9, "C"
        v = f"{round(v, 2):g}"
    return str(v), "°" + u if u in ("C", "F") else u


# ---------------------------------------------------------------- scanning
def probe_text(fc, data, n):
    if fc in (3, 4):
        return "  ".join(f"{w:04X}={w - 65536 * (w > 32767)}" for w in struct.unpack(f">{len(data) // 2}H", data)[:n])
    return "".join(f"{b:08b}"[::-1] for b in data)[:n]


def identify(fd, cfg, dev):
    """Fill dev from the standard device id and the first map that reads OK. -> True when a map matched."""
    addr, tmo = dev["addr"], max(cfg["timeout"], 0.3)
    info = read_device_id(fd, cfg["baud"], addr, tmo)
    if info:
        dev.update(brand=info.get(0, ""), model=info.get(5) or info.get(4) or info.get(1, ""), fw=info.get(2, ""), src="Modbus FC43")
    for m in cfg["maps"]:
        if cfg["stop"].is_set():
            return False
        rd = read_map(fd, cfg["baud"], addr, m, tmo, cfg["force"])
        if rd is None:
            continue
        dev.update(map=m["name"], readings=rd, src=(dev["src"] + " + " if dev["src"] else "") + "CSV map")
        for k in ("brand", "model"):
            dev[k] = dev[k] or m["meta"].get(k, "")
        for r in rd:
            key = {"firmware": "fw"}.get(r["role"], r["role"])
            if key in ("brand", "model", "serial", "fw") and r["value"] not in (None, "") and not r["err"]:
                dev[key] = str(r["value"])
        return True
    return False


def refresh_device(cfg, dev):
    """Read one already-found device again with cfg's maps (cfg: port, baud, timeout, maps, force, stop).
    dev is updated in place only when a map matches. -> "" on success, else a readable reason."""
    try:
        fd = open_port(cfg["port"], cfg["baud"])
    except (OSError, termios.error) as e:
        return f"Cannot open {cfg['port']}: {e}"
    try:
        if not identify(fd, cfg, dev):
            return "no map matched or the device did not answer"
    except OSError as e:
        return f"I/O error: {e}"
    finally:
        os.close(fd)
    return ""


def scan(cfg, st):
    """Thread body. Appends devices to st['devices'] as they answer, then identifies each."""
    try:
        fd = open_port(cfg["port"], cfg["baud"])
    except (OSError, termios.error) as e:
        st["msg"], st["running"] = f"Cannot open {cfg['port']}: {e}", False
        return
    # with maps, the probe is each map's first register; otherwise the manual probe fields
    probes = list(dict.fromkeys((m["rows"][0]["fc"], m["rows"][0]["reg"], m["rows"][0]["n"]) for m in cfg["maps"])) \
        or [(cfg["fc"], cfg["reg"], cfg["n"])]
    try:
        for addr in range(cfg["lo"], cfg["hi"] + 1):
            if cfg["stop"].is_set():
                st["msg"] = "Scan stopped"
                break
            st["cur"] = addr
            for fc, reg, n in probes:
                kind, val = transact(fd, cfg["baud"], addr, fc, reg, n, cfg["timeout"])
                if kind is not None:
                    break
            if kind is None:
                continue
            dev = {"addr": addr, "kind": kind, "probe": "", "brand": "", "model": "", "serial": "",
                   "fw": "", "map": "", "src": "", "readings": []}
            if kind == "ok":
                dev["probe"] = probe_text(fc, val, n)
            elif kind == "exc":
                dev["probe"] = f"exception {val:02X} {EXC.get(val, '')}"
            else:
                dev["probe"] = "garbled reply / CRC error"
            st["devices"].append(dev)
            if kind != "bad":
                identify(fd, cfg, dev)
        else:
            st["msg"] = f"Scan complete: {len(st['devices'])} device(s)"
    except OSError as e:
        st["msg"] = f"I/O error: {e}"
    finally:
        os.close(fd)
        st["running"] = False


# ---------------------------------------------------------------- TUI
def ports():
    """Serial ports, most useful first: the board's /dev/ttyRS* (RS-232/RS-485), the /dev/ttyIFM_RSx_* aliases, then USB/ACM/AMA.
    Several names for the same device (a symlink and its ttyUSBn) are listed once, under the first name."""
    out, seen = [], set()
    for pat in ("ttyRS*", "ttyIFM_RSx_*", "ttyUSB_*", "ttyUSB*", "ttyACM*", "ttyAMA*"):
        for p in sorted(glob.glob("/dev/" + pat)):
            real = os.path.realpath(p)
            if real not in seen:
                seen.add(real)
                out.append(p)
    return out or ["/dev/ttyUSB_1"]


# ---------------------------------------------------------------- scan report
DEVICE_COLS = ["address", "status", "brand", "model", "serial", "firmware", "map", "connection", "probe", "registers"]
REGISTER_COLS = ["register", "name", "value", "unit", "access", "error", "description"]


def _csv(cols, rows):
    out = io.StringIO()
    w = csv.DictWriter(out, cols, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def scan_report(devices, cfg=None):
    """-> {file name: csv text}: devices.csv (one row per device) and device_<address>.csv (one row per register)
    for every device that has readings."""
    cfg = cfg or {}
    conn = "" if not cfg.get("port") else f"{cfg['port']} (TCP)" if cfg.get("baud") == TCP else f"{cfg['port']} @ {cfg.get('baud')} baud"
    files, rows = {}, []
    for d in devices:
        rows.append({"address": d["addr"], "status": d["kind"], "brand": d["brand"], "model": d["model"], "serial": d["serial"],
                     "firmware": d["fw"], "map": d["map"], "connection": conn, "probe": d["probe"], "registers": len(d["readings"])})
        if d["readings"]:
            files[f"device_{d['addr']}.csv"] = _csv(REGISTER_COLS, [
                {"register": (rd.get("row") or {}).get("reg"), "name": rd["name"], "value": rd["value"], "unit": rd["unit"],
                 "access": (rd.get("row") or {}).get("access", ""), "error": rd["err"], "description": rd["desc"]}
                for rd in d["readings"]])
    return {"devices.csv": _csv(DEVICE_COLS, rows), **files}


# ---------------------------------------------------------------- self-check
def selftest():
    # frames taken from thermistor_modbus_map.pdf
    assert request(1, 3, 0, 2) == bytes([1, 3, 0, 0, 0, 2, 0xC4, 0x0B])
    assert request(1, 6, 0x07D0, 2) == bytes([1, 6, 7, 0xD0, 0, 2, 0x08, 0x86])
    assert request(0xFF, 3, 0x07D0, 1) == bytes([0xFF, 3, 7, 0xD0, 0, 1, 0x91, 0x59])
    assert crc16(bytes([1, 3, 4, 1, 0xE6, 0xFF, 0x9F])) == 0xA01B
    # CSV map + decoding: PDF examples FF9F -> -9.7 C, 01E6 -> 48.6 %RH
    m = load_map(os.path.join(HERE, "maps", "thermistor_rs485.csv"))
    hum, tmp = m["rows"][0], m["rows"][1]
    assert decode_value(hum, bytes([1, 0xE6])) == 48.6 and decode_value(tmp, bytes([0xFF, 0x9F])) == -9.7
    rd = {"value": 25.0, "unit": "C", "err": ""}
    assert fmt(rd, False) == ("25", "°C") and fmt(rd, True) == ("77", "°F")
    assert m["rows"][3]["enum"]["2"] == "9600"
    # access + writes: encode/frames match the PDF examples
    sid, baud = m["rows"][2], m["rows"][3]
    assert sid["access"] == "RW" and hum["access"] == "R"
    assert write_request(1, sid, encode_value(sid, "2")) == bytes([1, 6, 7, 0xD0, 0, 2, 0x08, 0x86])   # "set slave ID=2"
    assert write_request(1, baud, encode_value(baud, "9600")) == bytes([1, 6, 7, 0xD1, 0, 2, 0x59, 0x46])  # label -> raw 2
    assert encode_value(tmp, "-9.7") == bytes([0xFF, 0x9F])
    for bad, row in (("300", sid), ("abc", sid), ("99999", tmp)):  # over max / not a number / does not fit s16
        try:
            encode_value(row, bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    coil = dict(sid, fc=1, dt="bool", n=1, reg=5)
    assert write_request(1, coil, encode_value(coil, "on"))[:6] == bytes([1, 5, 0, 5, 0xFF, 0])
    wide = dict(sid, dt="u32", n=2, scale=1.0, min=None, max=None)
    assert write_request(1, wide, encode_value(wide, "65536"))[:11] == bytes([1, 16, 7, 0xD0, 0, 2, 4, 0, 1, 0, 0])
    # SM7820B manual: every example frame, built from the CSV
    sm = {r["name"]: r for r in load_map(os.path.join(HERE, "maps", "sonbest_sm7820b.csv"))["rows"]}
    assert request(0xFA, 3, 0x66, 1) == bytes.fromhex("FA0300660001719E")                              # general address 250
    assert request(1, 3, 0x67, 1) == bytes.fromhex("0103006700 0135D5".replace(" ", ""))             # read baud code
    assert write_request(1, sm["device_address"], encode_value(sm["device_address"], "2")) == bytes.fromhex("01060066 0002E814".replace(" ", ""))
    assert write_request(1, sm["baud_rate"], encode_value(sm["baud_rate"], "38400")) == bytes.fromhex("0106006700 05F816".replace(" ", ""))
    assert write_request(1, sm["temp_correction"], encode_value(sm["temp_correction"], "1")) == bytes.fromhex("0106006B0064F9FD")  # +100
    assert encode_value(sm["temp_correction"], "-1") == bytes.fromhex("FF9C")                          # -100, manual's example
    assert with_crc(bytes.fromhex("0206006600 02".replace(" ", ""))) == bytes.fromhex("020600660002E827")  # reply from the NEW address
    assert decode_value(sm["temperature"], bytes.fromhex("0079")) == 1.21                              # manual: 121/100
    assert sm["device_address"]["role"] == "address" and sm["baud_rate"]["enum"]["3"] == "9600"
    try:
        encode_value(sm["device_address"], "250")  # manual range is 1~249
        raise AssertionError("250")
    except ValueError:
        pass
    blank = {"name": "", "reg": "", "type": 0, "dt": 0, "n": "", "scale": "", "unit": "", "acc": 0}
    try:
        manual_map([dict(blank, reg="1", type=1, acc=1)])  # input registers cannot be RW
        raise AssertionError("input RW")
    except ValueError:
        pass
    # manual form -> map -> CSV -> map round trip
    mm = manual_map([dict(blank, name="temp", reg="0x01", dt=1, scale="0.1", unit="C", acc=1), dict(blank), dict(blank, reg="0x7D0", type=1)])
    assert [r["reg"] for r in mm["rows"]] == [1, 0x7D0] and mm["rows"][0]["scale"] == 0.1 and mm["rows"][1]["fc"] == 4
    assert [r["access"] for r in mm["rows"]] == ["RW", "R"]
    p = "/tmp/ecosuite_selftest.csv"
    save_map_csv(mm, p)
    assert load_map(p)["rows"] == mm["rows"]
    os.remove(p)
    # FC43 reply: vendor "ACME", model "T1" (object 5)
    body = bytes([1, 0x2B, 0x0E, 1, 1, 0, 0, 2, 0, 4]) + b"ACME" + bytes([5, 2]) + b"T1"
    assert parse_device_id(with_crc(body), 1) == {0: "ACME", 5: "T1"}
    print("selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        sys.exit("ecosuite.py is the Modbus/SolarNode engine. Run the app with: python3 ecosuite_app.py   (or --selftest here)")
