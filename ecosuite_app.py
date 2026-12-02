#!/usr/bin/env python3
"""Ecosuite: ECN Command Center - Textual UI (MVP).

The Modbus engine (scan, maps, decoding) lives in ecosuite.py; this file only draws and drives it.
Textual and its dependencies are vendored in ./vendor (pure Python), so nothing needs installing.

Usage: python3 ecosuite_app.py
"""
import csv, glob, io, json, os, re, shutil, struct, subprocess, sys, tempfile, termios, threading, time, urllib.request

# Over SSH, COLORTERM is usually not forwarded and Textual falls back to 256 colours, which mangles our palette
os.environ.setdefault("COLORTERM", "truecolor")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "vendor")]

import ecosuite as eng  # noqa: E402
from rich.text import Text  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402
from textual.binding import Binding  # noqa: E402
from textual.theme import BUILTIN_THEMES, Theme  # noqa: E402
from textual.screen import ModalScreen  # noqa: E402
from textual.containers import Horizontal, Vertical, VerticalScroll  # noqa: E402
from textual.widgets.selection_list import Selection  # noqa: E402
from textual.widgets.option_list import Option  # noqa: E402
from textual.widgets import Button, Checkbox, DataTable, Footer, Header, Input, Label, OptionList, RichLog, Select, SelectionList, Static, TabbedContent, TabPane, TextArea  # noqa: E402


def _dotenv() -> dict:
    """KEY=value lines of .env next to this file (the node's permanent UI login lives there, chmod 600)."""
    try:
        with open(os.path.join(HERE, ".env")) as f:
            return dict(l.strip().split("=", 1) for l in f if "=" in l and not l.lstrip().startswith("#"))
    except OSError:
        return {}


LOG = os.path.join(os.environ.get("SOLARNODE_LOGDIR", "/run/solarnode/log"), "solarnode.log")


def _tail(path: str, n: int = 200) -> list:
    """Last n lines of a text file (reads the last 256 KB only)."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 262144))
        return f.read().decode("utf-8", "replace").splitlines()[-n:]


def _entry(l: str):
    """(level, component) when the line starts a log entry ("date time LEVEL component; message"), else None."""
    parts = l.split(None, 3)
    if len(parts) > 3 and parts[0][:2] == "20":
        return parts[2], parts[3].split(";", 1)[0]
    return None


def _ui_component(logger: str, comps: list) -> str:
    """UI name ("Modbus Device") of a log entry's logger ('.node.datum.modbus.ModbusDatumDataSource', cut on the left by the node's log format).
    comps = [(uid, title)] as listed by the node's Components page; the longest matching package wins, otherwise "Other"."""
    pkg = logger.rsplit(".", 1)[0].lstrip(".") if "." in logger else ""
    best, blen = "Other", 0
    for uid, title in comps:
        segs = uid.split(".")
        for k in range(len(segs), 0, -1):  # a suffix of the uid, or the uid as the start of the logger's package
            tail = ".".join(segs[-k:])
            if pkg == tail or pkg.startswith(tail + ".") or uid.endswith(pkg) and pkg:
                if k > blen:
                    best, blen = title, k
                break
    return best


def _load_ui_components(env: dict) -> list:
    """[(uid, title)] of the components the node's UI lists on /a/settings."""
    read, _t, _o = eng._node_login(env.get("SOLARNODE_UI_URL", "http://127.0.0.1:8080"), env.get("SOLARNODE_UI_USER", ""), env.get("SOLARNODE_UI_PASSWORD", ""))
    html = read("/a/settings")
    return re.findall(r"<!--\s*([\w.]+)\s*-->.*?<strong>([^<]+)</strong>", html, re.S)


def _filter_log(lines: list, level: str = "ALL", comp: str = "ALL", name=lambda c: c) -> list:
    """Keep the entries of one level (WARN also matches WARNING) and/or component; continuation lines (stack traces) follow their entry."""
    want = {"WARN": ("WARN", "WARNING")}.get(level, (level,))
    out, keep = [], False
    for l in lines:
        e = _entry(l)
        if e:
            keep = (level == "ALL" or e[0] in want) and (comp == "ALL" or name(e[1]) == comp)
        if keep:
            out.append(l)
    return out


def node_info() -> str:
    """Local facts about the node this app runs on, as markup. Every probe fails soft to '?'."""
    def run(*a):
        try:
            return subprocess.run(a, capture_output=True, text=True, timeout=3).stdout.strip() or "?"
        except (OSError, subprocess.SubprocessError):
            return "?"
    st = run("systemctl", "is-active", "solarnode")
    up = float(open("/proc/uptime").read().split()[0]) / 3600 if os.path.exists("/proc/uptime") else 0
    mem = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")} if os.path.exists("/proc/meminfo") else {}
    du = shutil.disk_usage("/")
    try:
        ident = json.load(open("/etc/solarnode/identity.json"))
    except (OSError, ValueError):
        ident = {}
    nid = ident.get("nodeId") or ident.get("node_id") or ("associated" if os.path.exists("/etc/solarnode/identity.json") else "[yellow]not associated[/]")
    last = {}  # newest upload per source, from the log tail
    try:
        for l in _tail(LOG, 2000):
            m = re.search(r"Uploaded datum.*?sourceId=([^,]+),ts=([^,}]+)", l)
            if m:
                last[m[1]] = m[2]
    except OSError:
        pass
    rows = "\n".join(f"  {k:<32} {v}" for k, v in sorted(last.items())) or "  [dim]none in the recent log[/]"
    return (f"[b]SolarNode service[/]  {'[green]' if st == 'active' else '[red]'}{st}[/]\n[b]Node ID[/]  {nid}\n"
            f"[b]Address[/]  {run('hostname', '-I').split()[0] if run('hostname', '-I') != '?' else '?'}\n[b]Uptime[/]  {up:.1f} h\n"
            f"[b]Memory[/]  {(mem.get('MemTotal', 0) - mem.get('MemAvailable', 0)) // 1024} / {mem.get('MemTotal', 0) // 1024} MB\n"
            f"[b]Disk /[/]  {du.used // 2**20} / {du.total // 2**20} MB ({du.used * 100 // du.total}%)\n\n"
            f"[b]Last upload per source[/]\n{rows}")


MIN_W, MIN_H = 60, 18  # below this the layout cannot work: show a message instead of a broken screen
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
HELP = """[b]Keyboard[/b]

  [b]s[/]         start a scan
  [b]a[/]         Actions menu with every action and its key
  [b]r[/]         re-read the selected device (scan tab) / reload the view
  [b]c[/]         create a custom map (fields or pasted CSV)
  [b]x[/]         save the scan: a folder in exports/ with devices.csv + one CSV per device
  [b]Esc[/]       stop the scan / close this help
  [b]Tab[/]       next field        [b]Shift+Tab[/] previous
  [b]↑ ↓[/]       move in a table   [b]Enter[/] open a list
  [b]?[/]         this help
  [b]q[/]         quit

[b]Mouse[/] works everywhere (click buttons, rows and lists).

[b]Nothing found?[/] Run the app on the node (SSH), then check
the port, baud rate, A/B wiring and sensor power."""


class HelpScreen(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Close"), ("question_mark", "dismiss", "Close"), ("q", "dismiss", "Close")]
    DEFAULT_CSS = """
    HelpScreen { align: center middle; }
    HelpScreen > Static { width: 70; height: auto; padding: 1 3; background: $panel; border: round $primary; }
    """

    def compose(self) -> ComposeResult:
        yield Static(HELP + "\n\n[dim]Press Esc to close[/]")


def perform_write(cfg, dev, rd, data):
    """Write one RW register and read it back. -> dict(err, new, switched, new_addr). Runs in a worker thread."""
    r = rd["row"]
    new_addr = struct.unpack(">H", data)[0] if r["role"] == "address" else dev["addr"]
    try:
        fd = eng.open_port(cfg["port"], cfg["baud"])
        try:
            err = eng.write_value(fd, cfg["baud"], dev["addr"], r, data, reply_addr=new_addr)
            if r["role"] == "baud" and err in ("", "no reply", "bad reply"):  # the device may switch speed before it answers
                return {"err": "", "new": None, "switched": True, "new_addr": new_addr}
            if r["role"] == "address" and err in ("no reply", "bad reply"):
                err = ""  # the ack may come from the old or the new address (or be lost): verify by reading it back instead
                time.sleep(0.3)
            new = eng.read_row(fd, cfg["baud"], new_addr, r, 0.5) if not err else None
            if new and new["err"] and r["role"] == "address":
                err = f"written, but nothing answers at address {new_addr} ({new['err']})"
        finally:
            os.close(fd)
    except (OSError, termios.error) as e:
        return {"err": str(e), "new": None, "switched": False, "new_addr": new_addr}
    return {"err": err, "new": new, "switched": False, "new_addr": new_addr}


def probe_address(cfg, addr, reg):
    """Does anything already answer at this Modbus address? -> 'free', 'taken' or 'garbled' (something replied but unreadable)."""
    fd = eng.open_port(cfg["port"], cfg["baud"])
    try:
        for _ in range(2):  # one retry: a single lost frame must not make a busy address look free
            kind, _val = eng.transact(fd, cfg["baud"], addr, 3, reg, 1, max(cfg.get("timeout", 0.3), 0.3))
            if kind in ("ok", "exc"):
                return "taken"
            if kind == "bad":
                return "garbled"
    finally:
        os.close(fd)
    return "free"


GH_DIR = re.compile(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.*?))?)?/?$")


def list_github_csvs(url):
    """GitHub repo/folder URL -> sorted [(path, raw_url)] of every .csv below it, or None if `url` is not a folder.
    shortcut: the branch is the first segment after /tree/ (a branch name with a slash is not supported), and the
    unauthenticated API allows ~60 calls/hour."""
    m = GH_DIR.match(url.strip())
    if not m:
        return None
    user, repo, ref, sub = m[1], m[2], m[3] or "HEAD", (m[4] or "").strip("/")
    with urllib.request.urlopen(f"https://api.github.com/repos/{user}/{repo}/git/trees/{ref}?recursive=1", timeout=10) as resp:
        tree = json.loads(resp.read(8 * 1024 * 1024))["tree"]
    pre = sub + "/" if sub else ""
    return sorted((t["path"], f"https://raw.githubusercontent.com/{user}/{repo}/{ref}/{t['path']}")
                  for t in tree if t["type"] == "blob" and t["path"].lower().endswith(".csv") and t["path"].startswith(pre))


def save_map(name, raw):
    """Validate a map (bytes) and save it as maps/<name>. -> the loaded map. ValueError if invalid or the file exists."""
    dest = os.path.join(HERE, "maps", name)
    if os.path.exists(dest):
        raise ValueError(f"maps/{name} already exists; rename or delete it first")
    with tempfile.TemporaryDirectory() as d:  # validate before it touches maps/
        tmp = os.path.join(d, name)
        with open(tmp, "wb") as f:
            f.write(raw)
        try:
            mp = eng.load_map(tmp)
        except (ValueError, UnicodeDecodeError, csv.Error) as e:
            raise ValueError(f"Not a valid map: {e}")
        with open(dest, "wb") as f:
            f.write(raw)
    return mp


def fetch_map(src):
    """Get a CSV from a URL (GitHub 'blob' links become raw ones) or a local path, validate it, save it in maps/.
    Accepts an Ecosuite map or a SolarNode settings export (detected by its header; one map per device).
    -> (maps, skipped_file_names). Raises ValueError/OSError with a readable message."""
    src = src.strip()
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/blob/(.+)$", src)
    if m:
        src = f"https://raw.githubusercontent.com/{m[1]}/{m[2]}"
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(src.split("?")[0]))
    if not name.lower().endswith(".csv"):
        raise ValueError("The link or path must point to a .csv file (for GitHub, open the file and copy its link)")
    if src.startswith(("https://", "http://")):
        with urllib.request.urlopen(src, timeout=10) as resp:
            raw = resp.read(256 * 1024 + 1)
    else:
        with open(os.path.expanduser(src), "rb") as f:
            raw = f.read(256 * 1024 + 1)
    if len(raw) > 256 * 1024:
        raise ValueError("File too large for a map (over 256 KB)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Not a valid map: the file is not UTF-8 text")
    if not eng.is_solarnode_export(text):
        return [save_map(name, raw)], []
    maps, skipped = [], []
    for fname, body in eng.solarnode_to_maps(text):
        if os.path.exists(os.path.join(HERE, "maps", fname)):
            skipped.append(fname)
        else:
            maps.append(save_map(fname, body.encode()))
    if not maps:
        raise ValueError("Already imported: " + ", ".join(skipped) + " (rename or delete them first)")
    return maps, skipped


class ImportScreen(ModalScreen):
    """Ask for a URL, download + validate a CSV map. Dismisses with the new map (or None)."""
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ImportScreen { align: center middle; }
    ImportScreen #box { width: 80; height: auto; padding: 1 2; background: $panel; border: round $primary; }
    ImportScreen #title { text-style: bold; color: $primary; }
    ImportScreen #search, ImportScreen #list { display: none; margin-top: 1; }
    ImportScreen #list { height: 12; }
    ImportScreen.browse #search, ImportScreen.browse #list { display: block; }
    ImportScreen #msg { height: auto; margin-top: 1; }
    ImportScreen #msg.error { color: $error; }
    ImportScreen #buttons { height: auto; margin-top: 1; }
    ImportScreen Button { width: 1fr; margin-right: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static("Import a Modbus map (CSV)", id="title")
            yield Static("[dim]Paste a link or a local path to a .csv: an Ecosuite map or a SolarNode settings export (one map per device), or a GitHub repo/folder to search. It is checked, then saved in maps/.[/]")
            yield Input(placeholder="https://github.com/user/repo/blob/main/device.csv · /path/to/export.csv · repo link", id="url")
            yield Input(placeholder="Search maps…", id="search")
            yield OptionList(id="list")
            yield Static("", id="msg")
            with Horizontal(id="buttons"):
                yield Button("Download", id="ok", variant="success")
                yield Button("Cancel", id="cancel", variant="error")

    def on_mount(self) -> None:
        self.query_one("#url").focus()

    def _say(self, text: str, error: bool = False) -> None:
        msg = self.query_one("#msg", Static)
        msg.update(("✗ " if error else "") + text)
        msg.set_class(error, "error")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search":
            lst = self.query_one("#list", OptionList)
            if lst.option_count:
                self._download(lst.get_option_at_index(lst.highlighted or 0).id)
        else:
            self._go()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search":
            self._show(event.value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._download(event.option_id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._go() if event.button.id == "ok" else self.action_cancel()

    def _show(self, query: str) -> None:
        words = query.lower().split()
        lst = self.query_one("#list", OptionList)
        lst.clear_options()
        hits = [(p, u) for p, u in self.files if all(w in p.lower() for w in words)]
        lst.add_options([Option(p, id=u) for p, u in hits])
        if hits:
            lst.highlighted = 0
        self._say(f"{len(hits)} of {len(self.files)} maps. Enter or click to download.")

    def _download(self, url: str) -> None:
        self.query_one("#ok", Button).disabled = True
        self._say("Downloading…")
        threading.Thread(target=self._work, args=(url,), daemon=True).start()

    def _go(self) -> None:
        url = self.query_one("#url", Input).value
        if not url.strip():
            return self._say("Paste a URL first.", error=True)
        self.query_one("#ok", Button).disabled = True
        self._say("Downloading…")
        threading.Thread(target=self._work, args=(url,), daemon=True).start()

    def _work(self, url: str) -> None:
        files = mp = None
        try:
            files = list_github_csvs(url)
            if files is None:
                mp = fetch_map(url)
            err = "" if files != [] else "No .csv files found there."
        except (ValueError, KeyError, OSError) as e:  # OSError covers URLError/HTTPError/timeouts
            err = str(e)
        self.app.call_from_thread(self._done, mp, err, files)

    def _done(self, mp, err: str, files=None) -> None:
        self.query_one("#ok", Button).disabled = False
        if err:
            return self._say(err, error=True)
        if files:  # a folder: switch to the search list
            self.files = files
            self.add_class("browse")
            self.query_one("#search", Input).value = ""
            self.query_one("#search", Input).focus()
            return self._show("")
        self.dismiss(mp)


class ExportScreen(ModalScreen):
    """Pick which scanned devices to export as a SolarNode settings CSV, then save it or send it to a node.
    The connection is matched on the node by its parameters (port + speed, or IP + port); only when none matches
    is a name for a new one asked. Dismisses with a message to show (or None)."""
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ExportScreen { align: center middle; }
    ExportScreen #box { width: 80; height: auto; max-height: 100%; padding: 1 2; background: $panel; border: round $primary; }
    ExportScreen #title { text-style: bold; color: $primary; }
    ExportScreen #list { height: auto; max-height: 10; margin-top: 1; }
    ExportScreen Label { color: $text-muted; margin-top: 1; }
    ExportScreen #msg { height: auto; margin-top: 1; }
    ExportScreen #msg.error { color: $error; }
    ExportScreen #buttons { height: auto; margin-top: 1; }
    ExportScreen Button { width: 1fr; margin-right: 1; }
    """

    def __init__(self, items, link, conn=None):
        super().__init__()
        self.items, self.link, self.conn = items, link, conn or {}  # items: [(label, dev, map)]; link: ("tcp", host, port) | ("rtu", path, baud)
        self.asking = False  # the new-connection name field is showing

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="box"):
            yield Static("Export to SolarNode", id="title")
            yield Static("[dim]Space toggles a device. Only numeric read-only registers of each device's map are exported.[/]")
            yield SelectionList(*[Selection(lbl, i, True) for i, (lbl, _d, _m) in enumerate(self.items)], id="list")
            yield Static(f"[b]Connection[/] {self.link_text()}", id="link")
            yield Label("Name for the new connection", id="netlabel")
            yield Input("", id="net")
            yield Label("Node web UI (to send): URL, user and password")
            yield Input(self.conn.get("url", "http://127.0.0.1:8080"), placeholder="http://192.0.2.10:8080", id="url")
            yield Input(self.conn.get("user", ""), placeholder="user", id="user")
            yield Input(self.conn.get("pw", ""), placeholder="password", password=True, id="pw")
            yield Checkbox("Restart SolarNode after sending (needed to apply it; the node's web UI is down ~1 min)", True, id="restart")
            yield Static("", id="msg")
            with Horizontal(id="buttons"):
                yield Button("Send to node", id="send", variant="success")
                yield Button("Save file", id="save")
                yield Button("Cancel", id="cancel", variant="error")

    def link_text(self) -> str:
        k, a, b = self.link
        return f"{a}:{b} (Modbus TCP)" if k == "tcp" else f"{a} @ {b} baud (serial)"

    def on_mount(self) -> None:
        self.query_one("#list").focus()
        for i in ("netlabel", "net"):
            self.query_one(f"#{i}").display = False

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        {"send": lambda: self._start(True), "save": lambda: self._start(False)}.get(event.button.id, self.action_cancel)()

    def _say(self, text: str, error: bool = False) -> None:
        msg = self.query_one("#msg", Static)
        msg.update(("✗ " if error else "") + text)
        msg.set_class(error, "error")

    def _busy(self, on: bool) -> None:
        for b in ("send", "save"):
            self.query_one(f"#{b}", Button).disabled = on

    def _ask_name(self, taken) -> None:
        """No connection on the node matches: show the name field, pre-filled with a free suggestion."""
        pre = "ModbusTCP" + self.link[1].split(".")[-1] if self.link[0] == "tcp" else "ModbusRTU"
        sug, n = (pre, 1) if self.link[0] == "tcp" else (pre + "1", 1)
        while sug in taken:
            n += 1
            sug = f"{pre}{n}"
        if not self.asking:
            self.asking = True
            self.query_one("#net", Input).value = sug
            for i in ("netlabel", "net"):
                self.query_one(f"#{i}").display = True
            self.query_one("#net").focus()
        self._say("No connection on the node has this port and speed. Choose a name for the new one, then press the button again."
                  if self.link[0] == "rtu" else
                  "No connection on the node has this IP and port. Choose a name for the new one, then press the button again.")

    def _start(self, send: bool) -> None:
        chosen = [(self.items[i][1], self.items[i][2]) for i in self.query_one("#list", SelectionList).selected]
        url, user, pw = (self.query_one(f"#{i}", Input).value for i in ("url", "user", "pw"))
        if not chosen:
            return self._say("Select at least one device.", error=True)
        if send and not (url.strip() and user.strip() and pw):
            return self._say("Enter the node URL, user and password.", error=True)
        self._busy(True)
        self._say("Checking the node's connections…" if send else "")
        args = (send, chosen, url, user, pw, self.query_one("#restart", Checkbox).value, self.query_one("#net", Input).value.strip())
        threading.Thread(target=self._look, args=args, daemon=True).start()

    def _look(self, send, chosen, url, user, pw, restart, name) -> None:
        try:
            uid, taken = eng.solarnode_lookup(url, user, pw, self.link) if send else (None, set())
            err = ""
        except (ValueError, OSError) as e:
            uid, taken, err = None, set(), str(e)
        self.app.call_from_thread(self._looked, err, uid, taken, send, chosen, url, user, pw, restart, name)

    def _looked(self, err, uid, taken, send, chosen, url, user, pw, restart, name) -> None:
        if err:
            self._busy(False)
            return self._say(err, error=True)
        if uid:  # an equal connection exists: its name is used, nothing is created
            return self._finish(send, chosen, uid, None, f"Using the node's existing connection {uid}.", url, user, pw, restart)
        if not self.asking or not name:
            self._busy(False)
            return self._ask_name(taken)
        if name in taken:
            self._busy(False)
            return self._say(f"A connection named {name} already exists on the node with other parameters. Choose another name.", error=True)
        self._finish(send, chosen, name, self.link, f"Creating connection {name}.", url, user, pw, restart)

    def _finish(self, send, chosen, net, link, said, url, user, pw, restart) -> None:
        try:
            text = eng.solarnode_export(chosen, net, link)
            os.makedirs(os.path.join(HERE, "exports"), exist_ok=True)
            path = os.path.join(HERE, "exports", time.strftime("solarnode_export_%Y%m%d_%H%M%S.csv"))
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except (ValueError, OSError) as e:
            self._busy(False)
            return self._say(str(e), error=True)
        if not send:
            return self.dismiss(f"Exported to {path}. {said}")
        self.conn.update(url=url, user=user)  # remembered for this session; the password is only ever read from .env, never written
        self._say(said + " Sending…")
        threading.Thread(target=self._send, args=(url, user, pw, text, path, len(chosen), restart, said), daemon=True).start()

    def _send(self, url, user, pw, text, path, n, restart, said) -> None:
        try:
            before, notes = eng.solarnode_send(url, user, pw, text, restart=restart)
            with open(path.replace("solarnode_export_", "node_before_"), "w", encoding="utf-8") as f:
                f.write(before)  # what the node had before this import
            err = ""
        except (ValueError, OSError) as e:
            before, notes, err = "", [], str(e)
        self.app.call_from_thread(self._sent, err, path, n, notes, restart, said)

    def _sent(self, err, path, n, notes, restart, said) -> None:
        if err:
            self._busy(False)
            return self._say(err, error=True)
        self.dismiss(f"Sent {n} device(s) to the node. {said} Its previous settings are saved next to {path}. "
                     + ("SolarNode is restarting." if restart else "Restart SolarNode to apply.") + "".join(f" Note: {x}." for x in notes))


class EditScreen(ModalScreen):
    """Edit one RW register in two steps (edit -> review -> write) so nothing is written by accident."""
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    EditScreen { align: center middle; }
    EditScreen #box { width: 72; height: auto; max-height: 100%; padding: 1 2; background: $panel; border: round $primary; }
    EditScreen #title { text-style: bold; color: $primary; }
    EditScreen #info { margin: 1 0; }
    EditScreen #msg { height: auto; margin-top: 1; }
    EditScreen #msg.error { color: $error; }
    EditScreen #buttons { height: auto; margin-top: 1; }
    EditScreen Button { width: 1fr; margin-right: 1; }
    """

    def __init__(self, rd, dev, cfg):
        super().__init__()
        self.rd, self.dev, self.cfg, self.stage, self.data, self.text = rd, dev, cfg, "edit", None, ""

    def compose(self) -> ComposeResult:
        r, rd = self.rd["row"], self.rd
        rng = f"   range {r['min']:g}..{r['max']:g}" if r["min"] is not None and r["max"] is not None else ""
        with Vertical(id="box"):
            yield Static(f"Edit {rd['name']}", id="title")
            yield Static(f"[b]Now[/] {eng.fmt(rd, False)[0]} {eng.fmt(rd, False)[1]}   [b]Register[/] {r['reg']}  [b]Type[/] {r['dt']}{rng}\n[dim]{rd['desc']}[/]", id="info")
            if r["enum"]:
                labels = list(r["enum"].values())
                yield Select([(f"{lbl}  (code {k})", lbl) for k, lbl in r["enum"].items()],
                             value=rd["value"] if rd["value"] in labels else labels[0], allow_blank=False, id="value")
            else:
                yield Input("" if rd["value"] is None else eng.fmt(rd, False)[0], id="value")
            yield Static("", id="msg")
            with Horizontal(id="buttons"):
                yield Button("Review", id="ok", variant="success")
                yield Button("Cancel", id="cancel", variant="error")

    def on_mount(self) -> None:
        self.query_one("#value").focus()

    def _say(self, text: str, error: bool = False) -> None:
        msg = self.query_one("#msg", Static)
        msg.update(("✗ " if error else "") + text)
        msg.set_class(error, "error")

    def action_cancel(self) -> None:
        if self.stage in ("busy", "checking"):
            return
        self.dismiss(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._next()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "ok":
            self._next()
        elif self.stage == "confirm":  # "Back"
            self._set_stage("edit")
        else:
            self.action_cancel()

    def _set_stage(self, stage: str) -> None:
        self.stage = stage
        self.query_one("#value").display = stage == "edit"
        self.query_one("#info").display = stage == "edit"
        self.query_one("#ok", Button).label = {"edit": "Review", "confirm": "Write now", "busy": "Writing…", "checking": "Checking…"}[stage]
        self.query_one("#cancel", Button).label = "Back" if stage == "confirm" else "Cancel"
        self.query_one("#ok", Button).disabled = self.query_one("#cancel", Button).disabled = stage in ("busy", "checking")
        if stage == "edit":
            self._say("")

    def _next(self) -> None:
        r, d = self.rd["row"], self.dev
        if self.stage == "edit":
            self.text = str(self.query_one("#value").value)
            try:
                self.data = eng.encode_value(r, self.text)
            except ValueError as e:
                return self._say(str(e), error=True)
            if r["role"] == "address":
                new = struct.unpack(">H", self.data)[0]
                if new == d["addr"]:
                    return self._say(f"{new} is already this device's address.", error=True)
                self.new_addr = new
                self._set_stage("checking")
                self._say(f"Checking that address {new} is free on the bus…")
                return self.app.run_worker(self._check_address, thread=True)
            self._review("")
        elif self.stage == "confirm":
            self._set_stage("busy")
            self._say("Writing…")
            self.app.run_worker(self._write, thread=True)

    def _check_address(self) -> None:
        try:
            res = probe_address(self.cfg, self.new_addr, self.rd["row"]["reg"])
        except (OSError, termios.error) as e:
            res = f"error {e}"
        self.app.call_from_thread(self._checked, res)

    def _checked(self, res: str) -> None:
        known = any(x["addr"] == self.new_addr and x is not self.dev for x in self.app.st["devices"])
        warn = "\n[b $warning]! The device will answer on its NEW address afterwards.[/]"
        self.conflict = res in ("taken", "garbled") or known
        if res in ("taken", "garbled") or known:
            warn += (f"\n[b $error]✗ Address {self.new_addr} is ALREADY IN USE" + (" (seen in the last scan)" if known and res == "free" else "")
                     + ". Two devices on one address will corrupt every reply on the bus. Cancel, or write only if you are sure.[/]")
        elif res.startswith("error"):
            warn += f"\n[b $warning]! Could not check whether {self.new_addr} is free ({res[6:]}).[/]"
        else:
            warn += f"\n[b $success]✓ Nothing answers at address {self.new_addr}.[/]"
        self._review(warn)
        if self.conflict:
            self.query_one("#ok", Button).label = "Write anyway"

    def _review(self, extra: str) -> None:
        r, d = self.rd["row"], self.dev
        if r["role"] == "baud":
            extra = "\n[b $warning]! The device will stop answering at the current speed; the port baud is switched to match.[/]"
        self._set_stage("confirm")
        self._say(f"[b]Write {self.rd['name']} = {self.text}[/]\nraw 0x{self.data.hex()} → register {r['reg']} of device {d['addr']} "
                  f"on {self.cfg['port']}{' (TCP)' if self.cfg['baud'] == eng.TCP else ' @ ' + str(self.cfg['baud']) + ' baud'}{extra}")

    def _write(self) -> None:
        result = perform_write(self.cfg, self.dev, self.rd, self.data)
        self.app.call_from_thread(self._done, result)

    def _done(self, result) -> None:
        if result["err"]:
            self._set_stage("edit")
            return self._say(f"Write failed: {result['err']}", error=True)  # stay open so nothing typed is lost
        self.dismiss({**result, "data": self.data})


CSV_TEMPLATE = ("# name: My device\n" + ",".join(eng.CSV_COLS) + "\n"
                "temperature,0x0000,input,s16,1,0.1,C,R,,-40,125,,Probe row: the first row must read OK on the right device\n"
                "slave_id,0x07D0,holding,u16,1,1,,RW,,1,254,,Writable register\n")


class CustomMapScreen(ModalScreen):
    """Create a Modbus map by filling in registers, or by pasting a CSV. Saves it in maps/ and dismisses with the new map (or None)."""
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CustomMapScreen { align: center middle; }
    CustomMapScreen #box { width: 108; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; background: $panel; border: round $primary; }
    CustomMapScreen #title { text-style: bold; color: $primary; }
    CustomMapScreen Label { color: $text-muted; }
    CustomMapScreen #mapname { margin-bottom: 1; }
    CustomMapScreen TabbedContent { height: 24; }
    CustomMapScreen TabPane { padding: 1 0 0 0; }
    CustomMapScreen .frow { height: auto; margin-bottom: 1; }
    CustomMapScreen .frow > Vertical { height: auto; padding-right: 2; }
    CustomMapScreen #rows { height: 1fr; border: round $surface-lighten-2; }
    CustomMapScreen #csv { height: 1fr; }
    CustomMapScreen .actions { height: auto; margin-top: 1; }
    CustomMapScreen #msg { height: auto; margin-top: 1; }
    CustomMapScreen #msg.error { color: $error; }
    CustomMapScreen Button { width: 1fr; margin-right: 1; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.rows: list = []  # dicts keyed by eng.CSV_COLS, all strings

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static("Custom Modbus map", id="title")
            yield Label("Map name")
            yield Input(placeholder="e.g. Acme PM-100 energy meter", id="mapname")
            with TabbedContent(id="mtabs"):
                with TabPane("Fields", id="fields_pane"):
                    with Horizontal(classes="frow"):
                        with Vertical():
                            yield Label("Register name")
                            yield Input(placeholder="temperature", id="f_name")
                        with Vertical():
                            yield Label("Register (dec or 0x)")
                            yield Input(placeholder="0x0001", id="f_reg")
                        with Vertical():
                            yield Label("Type")
                            yield Select([(t, t) for t in eng.TYPE_NAMES], value="holding", allow_blank=False, id="f_type")
                        with Vertical():
                            yield Label("Datatype")
                            yield Select([(t, t) for t in eng.DTYPES], value="u16", allow_blank=False, id="f_dt")
                    with Horizontal(classes="frow"):
                        with Vertical():
                            yield Label("Count (opt.)")
                            yield Input(placeholder="auto", id="f_count")
                        with Vertical():
                            yield Label("Scale")
                            yield Input("1", id="f_scale")
                        with Vertical():
                            yield Label("Unit")
                            yield Input(placeholder="C, V, W…", id="f_unit")
                        with Vertical():
                            yield Label("Access")
                            yield Select([("R", "R"), ("RW", "RW")], value="R", allow_blank=False, id="f_acc")
                        with Vertical():
                            yield Label("Description")
                            yield Input(id="f_desc")
                    with Horizontal(classes="actions"):
                        yield Button("Add register", id="add", variant="success")
                        yield Button("Remove selected", id="remove")
                        yield Button("Move up", id="up")
                    yield DataTable(id="rows")
                with TabPane("Paste CSV", id="csv_pane"):
                    yield TextArea(id="csv")
                    with Horizontal(classes="actions"):
                        yield Button("Insert example", id="template")
            yield Static("[dim]The FIRST register is the probe: a device only matches the map if it reads OK. Role, min/max and enum columns are available in the CSV.[/]", id="hint")
            yield Static("", id="msg")
            with Horizontal(classes="actions"):
                yield Button("Save map", id="save", variant="success")
                yield Button("Cancel", id="cancel", variant="error")

    def on_mount(self) -> None:
        t = self.query_one("#rows", DataTable)
        t.cursor_type, t.zebra_stripes = "row", True
        t.add_columns("Name", "Register", "Type", "Datatype", "Count", "Scale", "Unit", "Access")
        self.query_one("#mapname").focus()

    def _say(self, text: str, error: bool = False) -> None:
        msg = self.query_one("#msg", Static)
        msg.update(("✗ " if error else "") + text)
        msg.set_class(error, "error")

    def action_cancel(self) -> None:
        self.dismiss(None)

    # ---- rows <-> csv
    def _refresh_rows(self) -> None:
        t = self.query_one("#rows", DataTable)
        t.clear()
        for r in self.rows:
            t.add_row(*(r[c] for c in ("name", "register", "type", "datatype", "count", "scale", "unit", "access")))

    def _rows_to_text(self) -> str:
        out = io.StringIO()
        name = self.query_one("#mapname", Input).value.strip()
        if name:
            out.write(f"# name: {name}\n")
        w = csv.writer(out, lineterminator="\n")
        w.writerow(eng.CSV_COLS)
        for r in self.rows:
            w.writerow([r[c] for c in eng.CSV_COLS])
        return out.getvalue()

    def _text_to_rows(self, text: str) -> None:
        body, name = [], ""
        for ln in text.splitlines():
            if ln.lstrip().startswith("#"):
                k, _, v = ln.lstrip()[1:].partition(":")
                if k.strip().lower() == "name" and v.strip():
                    name = v.strip()
            elif ln.strip():
                body.append(ln)
        rd = csv.DictReader(body)
        if not rd.fieldnames or "register" not in [c.strip().lower() for c in rd.fieldnames]:
            raise ValueError("the CSV needs a header row with at least: name,register,type")
        rows = [{c: (r.get(c) or "").strip() for c in eng.CSV_COLS} for r in rd]
        self.rows = rows
        if name and not self.query_one("#mapname", Input).value.strip():
            self.query_one("#mapname", Input).value = name

    def on_tabbed_content_tab_activated(self, event) -> None:
        event.stop()
        ta = self.query_one("#csv", TextArea)
        if event.pane.id == "csv_pane":
            if self.rows:
                ta.text = self._rows_to_text()
        elif ta.text.strip():
            try:
                self._text_to_rows(ta.text)
                self._refresh_rows()
            except ValueError as e:
                self._say(f"The CSV was not loaded into the fields: {e}", error=True)

    # ---- buttons
    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        {"add": self._add, "remove": self._remove, "up": self._up, "template": self._template,
         "save": self._save}.get(event.button.id, self.action_cancel)()

    def _template(self) -> None:
        self.query_one("#csv", TextArea).text = CSV_TEMPLATE

    def _add(self) -> None:
        q = lambda i: self.query_one(i, Input).value.strip()
        try:
            reg = int(q("#f_reg"), 0)
            if not 0 <= reg <= 0xFFFF:
                raise ValueError
        except ValueError:
            return self._say("Register must be a number between 0 and 65535 (e.g. 1 or 0x0001).", error=True)
        typ, dt, acc = (self.query_one(i, Select).value for i in ("#f_type", "#f_dt", "#f_acc"))
        if acc == "RW" and typ in ("input", "discrete"):
            return self._say(f"{typ} registers are read-only by protocol: Access must be R.", error=True)
        try:
            float(q("#f_scale") or "1")
            int(q("#f_count") or "1")
        except ValueError:
            return self._say("Scale and Count must be numbers.", error=True)
        self.rows.append({"name": q("#f_name") or f"reg {reg}", "register": f"0x{reg:04X}", "type": typ, "datatype": dt,
                          "count": q("#f_count"), "scale": q("#f_scale") or "1", "unit": q("#f_unit"), "access": acc,
                          "role": "", "min": "", "max": "", "enum": "", "description": q("#f_desc")})
        for i in ("#f_name", "#f_reg", "#f_count", "#f_unit", "#f_desc"):
            self.query_one(i, Input).value = ""
        self._refresh_rows()
        self._say(f"{len(self.rows)} register(s).")
        self.query_one("#f_name").focus()

    def _remove(self) -> None:
        t = self.query_one("#rows", DataTable)
        if self.rows and 0 <= t.cursor_row < len(self.rows):
            del self.rows[t.cursor_row]
            self._refresh_rows()

    def _up(self) -> None:
        t = self.query_one("#rows", DataTable)
        i = t.cursor_row
        if 0 < i < len(self.rows):
            self.rows[i - 1], self.rows[i] = self.rows[i], self.rows[i - 1]
            self._refresh_rows()
            t.move_cursor(row=i - 1)

    def _save(self) -> None:
        name = self.query_one("#mapname", Input).value.strip()
        if self.query_one("#mtabs", TabbedContent).active == "csv_pane":
            text = self.query_one("#csv", TextArea).text
            if not text.strip():
                return self._say("Paste a CSV first (or press Insert example).", error=True)
            m = re.search(r"^#\s*name\s*:\s*(.+)$", text, re.M | re.I)
            if m:
                name = name or m[1].strip()
            elif name:
                text = f"# name: {name}\n" + text
        else:
            if not self.rows:
                return self._say("Add at least one register.", error=True)
            text = self._rows_to_text()
        if not name:
            return self._say("Give the map a name.", error=True)
        fname = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_").lower() + ".csv"
        try:
            mp = save_map(fname, text.encode("utf-8"))
        except ValueError as e:
            return self._say(str(e), error=True)
        self.dismiss(mp)


ACTIONS = [  # (label, key, action) shown in the Actions menu
    ("Scan", "s", "scan"), ("Stop scan", "esc", "stop"),
    ("Import map from URL…", "i", "import"), ("Create custom map…", "c", "custom_map"),
    ("Export to SolarNode…", "e", "export"), ("Save scan results", "x", "save_results"),
    ("Scan tab", "1", "tab('scan_tab')"), ("Node tab", "2", "tab('node_tab')"),
    ("Configured tab", "3", "tab('cfg_tab')"), ("Logs tab", "4", "tab('logs_tab')"),
    ("Refresh selected device", "r", "refresh_device"), ("Reload views", "r", "reload"), ("Help", "?", "help"), ("Quit", "q", "quit"),
]


class ActionsScreen(ModalScreen):
    """Menu with every action and its key. Dismisses with the chosen action (or None)."""
    BINDINGS = [("escape", "cancel", "Close"), ("a", "cancel", "Close")]
    DEFAULT_CSS = """
    ActionsScreen { align: center middle; }
    ActionsScreen #box { width: 44; height: auto; max-height: 100%; padding: 1 2; background: $panel; border: round $primary; }
    ActionsScreen #title { text-style: bold; color: $primary; }
    ActionsScreen OptionList { height: auto; max-height: 20; margin-top: 1; background: $panel; border: none; padding: 0; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="box"):
            yield Static("Actions", id="title")
            yield OptionList(*(Option(Text.assemble(f"{label:<28}", (f"{key:>4}", "dim")), id=act) for label, key, act in ACTIONS))

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.dismiss(event.option_id)


def device_text(d: dict) -> str:
    dash = lambda v: v or "—"  # noqa: E731
    return (f"[b]Address[/] {d['addr']}   [b]Status[/] {d['kind'].upper()}   [b]Identified via[/] {dash(d['src'])}\n"
            f"[b]Brand[/] {dash(d['brand'])}   [b]Model[/] {dash(d['model'])}\n"
            f"[b]Serial[/] {dash(d['serial'])}   [b]Firmware[/] {dash(d['fw'])}\n"
            f"[b]Map[/] {d['map'] or '[red]no CSV map matched[/]'}")


class DevicesTable(DataTable):
    """The footer shows what applies to the selected device while this table has focus."""
    BINDINGS = [Binding("r", "app.refresh_device", "Refresh")]


class ReadingsTable(DataTable):
    """Footer: Edit only while an RW register is selected, plus Refresh for the device."""
    BINDINGS = [Binding("enter", "edit_register", "Edit", key_display="⏎"),
                Binding("r", "app.refresh_device", "Refresh")]

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "edit_register":
            dev, ri = self.app._rd_dev, self.cursor_row
            return bool(dev and 0 <= ri < len(dev["readings"]) and dev["readings"][ri]["row"]["access"] == "RW")
        return True

    def action_edit_register(self) -> None:
        self.app.action_edit_register()


class EcosuiteApp(App):
    TITLE = "Ecosuite: ECN Command Center"
    SUB_TITLE = "Modbus RTU/TCP scanner"
    BINDINGS = [
        # Only these show in the footer; every other key still works and is listed in the Actions menu
        Binding("a", "actions", "Actions"),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("s", "scan", "Scan", show=False),
        Binding("escape", "stop", "Stop", show=False),
        Binding("i", "import", "Import map", show=False),
        Binding("c", "custom_map", "Custom map", show=False),
        Binding("e", "export", "Export", show=False),
        Binding("x", "save_results", "Save results", show=False),
        Binding("1", "tab('scan_tab')", "Scan", show=False),
        Binding("2", "tab('node_tab')", "Node", show=False),
        Binding("3", "tab('cfg_tab')", "Configured", show=False),
        Binding("4", "tab('logs_tab')", "Logs", show=False),
        Binding("r", "reload", "Reload", show=False),
    ]
    CSS = """
    /* one-line borderless fields (the app CSS wins over the widgets' focus borders too); focus shows as a lighter background */
    Input { border: none; height: 1; padding: 0 1; }
    Select > SelectCurrent { border: none; padding: 0 1; }
    Input:focus, Select:focus > SelectCurrent, SelectCurrent:focus { background: $surface-lighten-1; }
    #tabs { height: 1fr; }
    TabPane { padding: 0; }
    #nodeinfo { padding: 1 2; }
    #cfgmsg { padding: 0 2; color: $text-muted; }
    #logbar { height: auto; padding: 1 2 1 2; }
    #loglevel { width: 22; margin-right: 3; }
    #logcomp { width: 46; margin-right: 3; }
    #logsearch { width: 1fr; }
    #body { height: 1fr; }
    #left { width: 46; padding: 0 2 1 2; border: round $surface-lighten-2; border-title-color: $text-muted; }
    #left Label { color: $text-muted; margin-top: 1; }
    #left .row, #rtu_box, #tcp_box { height: auto; }
    #tcp_box { display: none; }
    #left.tcp #rtu_box { display: none; }
    #left.tcp #tcp_box { display: block; }
    #left .row > Vertical { width: 1fr; height: auto; padding-right: 1; }
    #left .row Button { margin: 1 1 0 0; }
    #mid { width: 1fr; }
    #right { width: 1fr; }
    #devices { height: 1fr; border: round $surface-lighten-2; border-title-color: $text-muted; }
    #identity { height: auto; min-height: 5; border: round $surface-lighten-2; border-title-color: $text-muted; padding: 0 2; }
    #readings { height: 1fr; border: round $surface-lighten-2; border-title-color: $text-muted; }
    #left:focus-within, #devices:focus, #readings:focus { border: round $primary; border-title-color: $primary; }
    Screen.compact #left { width: 40; padding: 0 1; }
    Screen.compact #left Label { margin-top: 0; }
    Screen.compact #custom { display: none; }  /* no room at 80x24 (Scan must stay reachable): use key c or the map list */
    Screen.compact #left .row Button { margin: 0 1 0 0; }
    /* narrow terminal: scan panel on the left, devices above the readings on the right */
    Screen.narrow #body { layout: grid; grid-size: 2 2; grid-columns: 40 1fr; grid-rows: 9 1fr; }
    Screen.narrow #left { row-span: 2; }
    Screen.narrow #mid, Screen.narrow #right { width: 100%; }
    Screen.compact #identity { display: none; }
    Screen.compact #statusbar { height: 1; }
    Screen.compact #bar, Screen.compact #status { margin-top: 0; }
    Screen.compact #bar { width: 36; }
    Button { min-width: 14; height: 3; border: round $surface-lighten-2; background: transparent; text-style: bold; width: 1fr; }
    Button.-success { color: $success; border: round $success; }
    Button.-error { color: $error; border: round $error; }
    /* Hover/press must not paint a background: Textual fills the border cells too, so the whole rectangle (corners
       included) lights up. Feedback is a brighter border + label, and a heavy border while pressed. */
    Button.-style-default:hover, Button.-style-default.-active { background: transparent; border: round $primary; color: $primary; }
    Button.-style-default.-active { border: heavy $primary; }
    Button.-style-default.-success:hover { border: round $success-lighten-2; color: $success-lighten-2; }
    Button.-style-default.-error:hover { border: round $error-lighten-2; color: $error-lighten-2; }
    Button.-style-default.-success.-active { border: heavy $success; color: $success; }
    Button.-style-default.-error.-active { border: heavy $error; color: $error; }
    Button:focus { text-style: bold; }
    Button:disabled { color: $text-disabled; border: round $surface-lighten-1; }
    #status.error { color: $error; }
    #toosmall { display: none; width: 100%; height: 100%; content-align: center middle; text-align: center; color: $warning; }
    Screen.too-small #toosmall { display: block; }
    Screen.too-small #body, Screen.too-small #statusbar { display: none; }
    #statusbar { height: 3; padding: 0 1; background: $panel; }
    #bar { width: 46; margin-top: 1; }
    #status { width: 1fr; margin-top: 1; padding-left: 2; }
    """

    def __init__(self):
        super().__init__()
        self.maps = []
        self.load_errors = []
        for p in sorted(glob.glob(os.path.join(HERE, "maps", "*.csv"))):
            try:
                self.maps.append(eng.load_map(p))
            except (OSError, ValueError) as e:
                self.load_errors.append(str(e))
        self.st = {"running": False, "devices": [], "cur": 0, "lo": 1, "total": 1, "msg": "Ready"}
        self.stop_event = threading.Event()
        self.fahr = False  # readings are always shown in °C
        self.sel_addr = None
        self._dev_sig = self._rd_sig = None
        self._rd_dev = None  # device whose readings are on screen

    def _map_options(self) -> list:
        return [("Auto (match any)", 0)] + [(m["name"], i + 1) for i, m in enumerate(self.maps)] + [("+ Custom map…", -1)]

    # ------------------------------------------------------------------ layout
    def compose(self) -> ComposeResult:
        ports = eng.ports()
        default_port = next((p for p in ports if p.endswith(("ttyRS485", "ttyUSB_1"))), ports[0])
        yield Header(show_clock=True)
        yield Static(f"Terminal too small\n\nNeeds at least {MIN_W}×{MIN_H}. Enlarge the window.", id="toosmall")
        with TabbedContent(id="tabs"):
            with TabPane("Scan  [dim]1[/]", id="scan_tab"):
                with Horizontal(id="body"):
                    with VerticalScroll(id="left"):
                        yield Label("Connection")
                        yield Select([("RTU (serial)", "rtu"), ("TCP", "tcp")], value="rtu", allow_blank=False, id="mode")
                        with Vertical(id="rtu_box"):
                            yield Label("Port")
                            yield Select([(p, p) for p in ports], value=default_port, allow_blank=False, id="port")
                            yield Label("Baud rate")
                            yield Select([(str(b), b) for b in eng.BAUDS], value=9600, allow_blank=False, id="baud")
                        with Vertical(id="tcp_box"):
                            yield Label("IP Address")
                            yield Input("", placeholder="192.168.1.50", id="ip")
                            yield Label("Port")
                            yield Input("502", id="tcpport", type="integer")
                        yield Label("Modbus map")
                        yield Select(self._map_options(), value=0, allow_blank=False, id="map")
                        yield Button("Import map from URL…", id="import")
                        yield Button("Create custom map…", id="custom")
                        yield Label("Modbus address (unit ID) range")
                        with Horizontal(classes="row"):
                            with Vertical():
                                yield Label("From")
                                yield Input("1", id="lo", type="integer")
                            with Vertical():
                                yield Label("To")
                                yield Input("249", id="hi", type="integer")
                            with Vertical():
                                yield Label("Timeout ms")
                                yield Input("150", id="tmo", type="integer")
                        with Horizontal(classes="row"):
                            yield Button("Scan", id="scan", variant="success")
                            yield Button("Stop", id="stop", variant="error", disabled=True)
                        yield Button("Export to SolarNode…", id="export", disabled=True)
                        yield Button("Save scan results", id="save", disabled=True)
                    with Vertical(id="mid"):
                        yield DevicesTable(id="devices")
                    with Vertical(id="right"):
                        yield Static(id="identity")
                        yield ReadingsTable(id="readings")
            with TabPane("Node  [dim]2[/]", id="node_tab"):
                yield Static(id="nodeinfo")
            with TabPane("Configured  [dim]3[/]", id="cfg_tab"):
                yield Static("", id="cfgmsg")
                yield DataTable(id="cfg")
            with TabPane("Logs  [dim]4[/]", id="logs_tab"):
                with Horizontal(id="logbar"):
                    yield Select([("All", "ALL"), ("INFO", "INFO"), ("ERROR", "ERROR"), ("WARN", "WARN")], value="ALL", allow_blank=False, id="loglevel")
                    yield Select([("All components", "ALL")], value="ALL", allow_blank=False, id="logcomp")
                    yield Input(placeholder="Search logs…", id="logsearch")
                yield RichLog(id="log", markup=False, wrap=False, highlight=False)
        with Horizontal(id="statusbar"):
            yield Static(id="bar")
            yield Static("Ready", id="status")
        yield Footer()

    def on_mount(self) -> None:
        base = BUILTIN_THEMES["monokai"]  # same palette, but yellow instead of purple as the primary colour
        self.register_theme(Theme(name="ecosuite", primary="#E6DB74", secondary=base.secondary, accent=base.accent,
                                  warning=base.warning, error=base.error, success=base.success, foreground=base.foreground,
                                  background=base.background, surface=base.surface, panel=base.panel, variables=base.variables))
        self.theme = "ecosuite"
        self.query_one("#left").border_title = "SCAN"
        self.query_one("#identity").border_title = "DEVICE"
        dev = self.query_one("#devices", DataTable)
        dev.border_title, dev.cursor_type, dev.zebra_stripes = "DEVICES", "row", True
        dev.add_columns("Addr", "Status", "Serial", "Brand / Model")  # the map is on the DEVICE card
        rd = self.query_one("#readings", DataTable)
        rd.border_title, rd.cursor_type, rd.zebra_stripes = "READINGS", "row", True
        rd.border_subtitle = "Enter on an RW row to edit"
        rd.add_columns("Reading", "Value", "Unit", "Acc", "Note")
        self.query_one("#identity", Static).update("[dim]Run a scan, then pick a device.[/]")
        if self.load_errors:
            self.notify("\n".join(self.load_errors), title="Map error", severity="warning")
        self.query_one("#cfg", DataTable).add_columns("Component", "Name")
        self.query_one("#cfg", DataTable).zebra_stripes = True
        self.set_interval(2, self.refresh_views)
        self.set_interval(0.25, self.tick)

    def on_resize(self, event) -> None:
        compact = event.size.height < 32 or event.size.width < 110  # small terminal: borderless widgets, no identity card
        self.screen.set_class(compact, "compact")
        self.screen.set_class(event.size.width < 150, "narrow")  # three columns need room; below this the devices go above the readings
        self.screen.set_class(event.size.width < MIN_W or event.size.height < MIN_H, "too-small")
        for w in self.query("Select, Input, Button"):
            w.compact = compact

    # ------------------------------------------------------------------ actions
    def action_scan(self) -> None:
        if self.st["running"]:
            return
        try:
            lo, hi = int(self.query_one("#lo", Input).value), int(self.query_one("#hi", Input).value)
            tmo = int(self.query_one("#tmo", Input).value)
        except ValueError:
            return self.notify("Address From, To and Timeout must be numbers.", severity="error")
        lo, hi = max(1, lo), min(249, hi)
        if lo > hi:
            return self.notify("Address 'From' must not be greater than 'To'.", severity="error")
        idx = self.query_one("#map", Select).value
        self.stop_event = threading.Event()
        if self.query_one("#mode", Select).value == "tcp":
            ip, tp = self.query_one("#ip", Input).value.strip(), self.query_one("#tcpport", Input).value
            if not ip or not tp.isdigit() or not 0 < int(tp) < 65536:
                return self.notify("Enter an IP address and a port (1–65535).", severity="error")
            port, baud = f"{ip}:{tp}", eng.TCP
        else:
            port, baud = self.query_one("#port", Select).value, self.query_one("#baud", Select).value
        cfg = {"port": port, "baud": baud,
               "fc": 3, "reg": 0, "n": 1, "lo": lo, "hi": hi, "timeout": max(20, tmo) / 1000,
               "maps": [self.maps[idx - 1]] if idx else list(self.maps), "force": bool(idx), "stop": self.stop_event}
        self.st = {"running": True, "devices": [], "cur": lo, "lo": lo, "total": hi - lo + 1, "msg": "", "cfg": cfg}
        self.sel_addr, self._dev_sig, self._rd_sig = None, None, None
        threading.Thread(target=eng.scan, args=(cfg, self.st), daemon=True).start()

    def on_descendant_focus(self, event) -> None:
        if isinstance(event.widget, Input) and event.widget.id in ("lo", "hi", "tmo", "tcpport"):
            # select everything so typing replaces the number; an untouched field keeps its value
            self.call_after_refresh(event.widget.select_all)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "logsearch":
            self.refresh_views(force=True)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id in ("loglevel", "logcomp"):
            self.refresh_views(force=True)
        elif event.select.id == "map":
            if event.value == -1:  # "Custom map…": keep the previous choice until a map is actually saved
                with self.prevent(Select.Changed):
                    event.select.value = getattr(self, "_map_prev", 0)
                self.action_custom_map()
            else:
                self._map_prev = event.value
        elif event.select.id == "mode":
            self.query_one("#left").set_class(event.value == "tcp", "tcp")

    def action_import(self) -> None:
        if self.st["running"]:
            return self.notify("Wait for the scan to finish.", severity="warning")
        self.push_screen(ImportScreen(), self._imported)

    def action_save_results(self) -> None:
        """Write the scanned devices to a new folder in exports/: devices.csv plus one CSV of registers per device."""
        if self.st["running"]:
            return self.notify("Wait for the scan to finish.", severity="warning")
        if not self.st["devices"]:
            return self.notify("Nothing to save: scan first.", severity="warning")
        try:
            files = eng.scan_report(self.st["devices"], self.st.get("cfg"))
            folder = os.path.join(HERE, "exports", time.strftime("scan_%Y%m%d_%H%M%S"))
            os.makedirs(folder, exist_ok=True)
            for name, text in files.items():
                with open(os.path.join(folder, name), "w", encoding="utf-8", newline="") as f:
                    f.write(text)
        except OSError as e:
            return self.notify(f"Cannot save: {e}", severity="error")
        self.notify(f"{len(self.st['devices'])} device(s) saved in {os.path.relpath(folder, HERE)}/ ({len(files)} files)")

    def action_export(self) -> None:
        if self.st["running"]:
            return self.notify("Wait for the scan to finish.", severity="warning")
        by_name = {m["name"]: m for m in self.maps}
        items = [(f"{d['addr']:>3}  {(d['brand'] + ' ' + d['model']).strip() or '(unidentified)'}  ·  {d['map']}  ·  {len(by_name[d['map']]['rows'])} registers", d, by_name[d["map"]])
                 for d in self.st["devices"] if d["map"] in by_name]
        if not items:
            return self.notify("No scanned device has a map to export. Scan with a map first.", severity="warning")
        cfg = self.st.get("cfg") or {}
        if not cfg:
            return self.notify("Scan first: the connection to export is taken from the last scan.", severity="warning")
        link = ("tcp", *cfg["port"].rsplit(":", 1)) if cfg["baud"] == eng.TCP else ("rtu", cfg["port"], cfg["baud"])
        env = _dotenv()
        self.sn_conn = getattr(self, "sn_conn", {k: v for k, v in (("url", env.get("SOLARNODE_UI_URL")), ("user", env.get("SOLARNODE_UI_USER")), ("pw", env.get("SOLARNODE_UI_PASSWORD"))) if v})
        self.push_screen(ExportScreen(items, link, self.sn_conn), lambda msg: msg and self.notify(msg))

    def action_actions(self) -> None:
        self.push_screen(ActionsScreen(), lambda act: act and self.call_after_refresh(self.run_action, act))

    def action_custom_map(self) -> None:
        if self.st["running"]:
            return self.notify("Wait for the scan to finish.", severity="warning")
        self.push_screen(CustomMapScreen(), self._custom_saved)

    def _custom_saved(self, mp) -> None:
        if not mp:
            return
        self.maps.append(mp)
        sel = self.query_one("#map", Select)
        sel.set_options(self._map_options())
        sel.value = len(self.maps)
        self.notify(f"Map '{mp['name']}' saved in maps/ ({len(mp['rows'])} registers) and selected.")

    def _imported(self, res) -> None:
        if not res:
            return
        new, skipped = res
        self.maps.extend(new)
        sel = self.query_one("#map", Select)
        sel.set_options(self._map_options())
        sel.value = len(self.maps)
        self.notify("Imported " + ", ".join(f"'{m['name']}' ({len(m['rows'])} registers)" for m in new) + "; the last one is selected."
                    + (f" Skipped (already exist): {', '.join(skipped)}." if skipped else ""))

    # ------------------------------------------------------------------ extra views
    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    def action_reload(self) -> None:
        if self.query_one(TabbedContent).active == "scan_tab" and self.st["devices"] and not self.st["running"]:
            return self.action_refresh_device()  # on the scan tab, r re-reads the selected device
        self.refresh_views(force=True)

    def action_refresh_device(self) -> None:
        """Read the selected device again (after the scan), using the map chosen in the SCAN panel."""
        devs = self.st["devices"]
        if self.st["running"]:
            return self.notify("Wait for the scan to finish.", severity="warning")
        if not devs or not self.st.get("cfg"):
            return self.notify("Nothing to refresh: scan first.", severity="warning")
        if getattr(self, "_refreshing", False):
            return
        dev = next((d for d in devs if d["addr"] == self.sel_addr), devs[-1])
        idx = self.query_one("#map", Select).value
        cfg = dict(self.st["cfg"], maps=[self.maps[idx - 1]] if idx > 0 else list(self.maps), force=idx > 0, stop=threading.Event())
        self._refreshing = True
        self.notify(f"Reading device {dev['addr']} again…")
        threading.Thread(target=self._refresh_work, args=(cfg, dev), daemon=True).start()

    def _refresh_work(self, cfg, dev) -> None:
        err = eng.refresh_device(cfg, dev)
        self._refreshing = False
        self.call_from_thread(self._refreshed, dev, err)

    def _refreshed(self, dev, err) -> None:
        self._dev_sig = self._rd_sig = None  # redraw the list and the readings
        if err:
            return self.notify(f"Device {dev['addr']} not refreshed: {err}.", severity="warning")
        self.notify(f"Device {dev['addr']} refreshed: {len(dev['readings'])} readings ({dev['map']}).")

    def on_tabbed_content_tab_activated(self, event) -> None:
        self.refresh_views(force=True)

    def refresh_views(self, force: bool = False) -> None:
        if len(self._screen_stack) == 0:  # shutting down
            return
        tab = self.query_one(TabbedContent).active
        if tab == "node_tab":
            self.query_one("#nodeinfo", Static).update(node_info())
        elif tab == "logs_tab":
            log = self.query_one("#log", RichLog)
            try:
                level = self.query_one("#loglevel", Select).value
                csel = self.query_one("#logcomp", Select)
                needle = self.query_one("#logsearch", Input).value.strip().lower()
                raw = _tail(LOG, 5000)
                ui = getattr(self, "_ui_comps", None)
                if ui is None:  # read the node's component names once, in the background
                    self._ui_comps = []
                    threading.Thread(target=self._load_ui_comps, daemon=True).start()
                name = (lambda c: _ui_component(c, ui)) if ui else (lambda c: c)
                comps = sorted({t for _u, t in (ui or [])} | {name(e[1]) for e in map(_entry, raw) if e})
                if comps != getattr(self, "_log_comps", None):
                    self._log_comps = comps
                    cur = csel.value
                    with self.prevent(Select.Changed):
                        csel.set_options([("All components", "ALL")] + [(c, c) for c in comps])
                        csel.value = cur if cur in comps else "ALL"
                comp = csel.value
                if level == "ALL" and comp == "ALL" and not needle:
                    lines = raw[-200:]
                else:
                    lines = _filter_log(raw, level, comp, name)
                    if needle:
                        lines = [l for l in lines if needle in l.lower()]
                    lines = lines[-200:]
            except OSError as e:
                lines = [f"Cannot read {LOG}: {e}"]
            if force or lines != getattr(self, "_log_lines", None):
                self._log_lines = lines
                log.clear()
                log.write("\n".join(lines))
        elif tab == "cfg_tab" and force:
            self.query_one("#cfgmsg", Static).update("Reading the node's settings…")
            threading.Thread(target=self._load_cfg, daemon=True).start()

    def _load_ui_comps(self) -> None:
        try:
            comps = _load_ui_components(_dotenv())
        except (ValueError, OSError):
            comps = []
        self._ui_comps = comps or []
        self.call_from_thread(lambda: self.refresh_views(force=True))

    def _load_cfg(self) -> None:
        env = _dotenv()
        try:
            read, _t, _o = eng._node_login(env.get("SOLARNODE_UI_URL", "http://127.0.0.1:8080"), env.get("SOLARNODE_UI_USER", ""), env.get("SOLARNODE_UI_PASSWORD", ""))
            rows = [r for r in list(csv.reader(io.StringIO(read("/a/settings/export"))))[1:] if r]
            res = [(r[0].removeprefix("net.solarnetwork.node.").removesuffix(".FACTORY"), r[1]) for r in rows if r[0].endswith(".FACTORY")]
            err = None
        except (ValueError, OSError) as e:
            res, err = [], str(e)
        self.call_from_thread(self._show_cfg, res, err)

    def _show_cfg(self, res, err) -> None:
        t = self.query_one("#cfg", DataTable)
        t.clear()
        t.add_rows(res)
        self.query_one("#cfgmsg", Static).update(err or f"{len(res)} components on the node. r reloads. Login comes from .env.")

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_stop(self) -> None:
        self.stop_event.set()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        {"scan": self.action_scan, "stop": self.action_stop, "import": self.action_import, "custom": self.action_custom_map, "export": self.action_export, "save": self.action_save_results}[event.button.id]()

    def action_edit_register(self) -> None:
        self._edit_row(self.query_one("#readings", DataTable).cursor_row)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "readings":
            self._edit_row(event.cursor_row)

    def _edit_row(self, ri: int) -> None:
        if self.st["running"] or "cfg" not in self.st:
            return self.notify("Wait for the scan to finish.", severity="warning") if self.st["running"] else None
        dev = self._rd_dev
        if dev is None or ri >= len(dev["readings"]):
            return
        rd = dev["readings"][ri]
        if rd["row"]["access"] != "RW":
            return self.notify(f"{rd['name']} is read-only.", severity="information")
        self.push_screen(EditScreen(rd, dev, self.st["cfg"]), lambda res: self._edited(res, dev, ri, rd))

    def _edited(self, res, dev, ri, rd) -> None:
        if not res:
            return
        r = rd["row"]
        if res["switched"]:
            code = struct.unpack(">H", res["data"])[0]
            lbl = r["enum"].get(str(code), "")
            if lbl.isdigit() and int(lbl) in eng.BAUDS:  # follow the device so the next scan finds it
                self.query_one("#baud", Select).value = self.st["cfg"]["baud"] = int(lbl)
            return self.notify(f"Baud code {code} written; the device now speaks {lbl or 'the new speed'}. Port baud set to match: rescan.",
                               title="Written", timeout=10)
        dev["addr"], dev["readings"][ri] = res["new_addr"], res["new"]
        want = eng.decode_value(r, res["data"])
        same = res["new"]["value"] in (want, r["enum"].get(str(want)))
        self.notify(f"{rd['name']} now reports {res['new']['value']}" + ("" if same else "  (differs from what was written!)"),
                    title="Written" if same else "Check", severity="information" if same else "warning", timeout=8)
        self.sel_addr, self._rd_sig, self._dev_sig = dev["addr"], None, None

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "devices" and event.row_key is not None and event.row_key.value not in (None, "__empty__"):
            self.sel_addr, self._rd_sig = int(event.row_key.value), None
        if event.data_table.id == "readings":
            self._refresh_footer()  # Edit shows in the footer only for an RW register

    # ------------------------------------------------------------------ refresh from the scan thread's state
    def _refresh_footer(self) -> None:
        """Re-evaluate which footer entries apply (not while the app is closing: there is no screen left)."""
        if len(self._screen_stack):
            self.refresh_bindings()

    def tick(self) -> None:
        if len(self._screen_stack) == 0 or not self.screen.query("#bar"):  # a timer can fire while the app is shutting down
            return
        st = self.st
        devs = list(st["devices"])
        self._refresh_devices(devs)
        self._refresh_detail(devs)
        total = max(1, st["total"])
        done = min(total, st["cur"] - st["lo"] + (0 if st["running"] else 1)) if (st["running"] or devs or st["cur"]) else 0
        fill = round(30 * done / total)  # own text bar: Textual's ProgressBar did not render in this layout
        self.query_one("#bar", Static).update(f"[$success]{'█' * fill}[/][$text-muted]{'░' * (30 - fill)}[/] {100 * done // total:3d}%")
        failed = st["msg"].startswith(("Cannot", "I/O")) and not st["running"]
        if st["running"]:
            text = f"[b]{SPINNER[int(time.monotonic() * 10) % len(SPINNER)]} Scanning[/] address {st['cur']}  ·  [b]{len(devs)}[/] found"
        else:
            text = ("✗ " if failed else "✓ " if st["msg"].startswith("Scan complete") else "■ " if st["msg"] == "Scan stopped" else "") + (st["msg"] or "Ready")
        self.query_one("#status", Static).update(text)
        self.query_one("#status").set_class(failed, "error")
        self.query_one("#scan", Button).disabled = st["running"]
        self.query_one("#stop", Button).disabled = not st["running"]
        self.query_one("#export", Button).disabled = st["running"] or not any(d["map"] for d in devs)  # nothing to export before a scan
        self.query_one("#save", Button).disabled = st["running"] or not devs

    def _refresh_devices(self, devs) -> None:
        sig = tuple((d["addr"], d["kind"], d["map"], d["brand"], d["model"], d["serial"], len(d["readings"])) for d in devs)
        if sig == self._dev_sig:
            return
        self._dev_sig = sig
        table = self.query_one("#devices", DataTable)
        table.clear()
        for d in reversed(devs):  # newest first
            name = f"{d['brand']} {d['model']}".strip() or "(unidentified)"
            ok = d["kind"] == "ok"
            table.add_row(Text(str(d["addr"]), style="bold"), Text(("✓ " if ok else "! ") + d["kind"].upper(), style="green" if ok else "yellow"),
                          d["serial"] or "—", name, key=str(d["addr"]))
        if not devs:
            table.add_row("", "", "", Text("Scanning…" if self.st["running"] else "No devices. Press Scan.", style="dim italic"), key="__empty__")
        table.border_title = f"DEVICES ({len(devs)})"
        addrs = [d["addr"] for d in reversed(devs)]
        if devs:
            table.move_cursor(row=addrs.index(self.sel_addr) if self.sel_addr in addrs else 0)

    def _empty_text(self) -> str:
        st = self.st
        if st["running"]:
            return "[b]Scanning…[/]\nDevices appear here as they answer."
        if st["msg"].startswith("Cannot"):
            return (f"[b $error]✗ Port error[/]\n{st['msg']}\n"
                    "[dim]Run this app on the node (ssh), and check the adapter is plugged in.[/]")
        if "cfg" in st:
            c = st["cfg"]
            return (f"[b]No device answered[/] at {c['lo']}–{c['hi']}, {'TCP' if c['baud'] == eng.TCP else str(c['baud']) + ' baud'}.\n"
                    "[dim]Check the baud rate, A/B wiring and power, or raise the timeout.[/]")
        return "[b]Welcome[/]\nPick a port, baud rate and map, then press [b]Scan[/] (s)."

    def _refresh_detail(self, devs) -> None:
        d = next((x for x in devs if x["addr"] == self.sel_addr), devs[-1] if devs else None)
        sig = self._empty_text() if d is None else (d["addr"], d["map"], d["brand"], d["model"], d["serial"], d["fw"], self.fahr,
                                      tuple((r["name"], r["value"], r["err"]) for r in d["readings"]))
        if sig == self._rd_sig:
            return
        self._rd_sig = sig
        self._rd_dev = d
        self._refresh_footer()
        ident, table = self.query_one("#identity", Static), self.query_one("#readings", DataTable)
        table.clear()
        if d is None:
            ident.update(self._empty_text())
            table.add_row(Text("Select a device.", style="dim italic"))
            return
        ident.update(device_text(d))
        if not d["readings"]:
            table.add_row("—", Text(d["probe"], style="dim"), "", "", "Pick a map with the Modbus map selector")
        for rd in d["readings"]:
            v, u = eng.fmt(rd, self.fahr)
            rw = rd["row"]["access"] == "RW"
            table.add_row(rd["name"], Text(v, style="bold red" if rd["err"] else "bold green"), u,
                          Text("RW" if rw else "R", style="bold yellow" if rw else "dim"), rd["err"] or rd["desc"])


if __name__ == "__main__":
    EcosuiteApp().run()
