"""Fake SolarNode web UI: checks solarnode_send keeps an existing connection and creates a missing one. Run: python3 tests/test_node_send.py"""
import http.server, os, sys, threading
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ecosuite as eng

NODE = ("key,type,value,flags,modified,note\n"
        "net.solarnetwork.node.io.modbus.ModbusRTU1,serialParams.baudRate,9600,,2026-11-04 07:17:49,\n"
        "net.solarnetwork.node.io.modbus.ModbusRTU1,serialParams.portName,/dev/ttyuUSB0,,2026-11-04 07:17:49,\n"
        "net.solarnetwork.node.io.modbus.ModbusRTU1,uid,ModbusRTU1,,2026-11-04 07:17:49,\n"
        "net.solarnetwork.node.io.modbus.FACTORY,ModbusRTU1,ModbusRTU1,,2026-11-04 07:17:26,\n")
got = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, body, code=200, loc=None):
        self.send_response(code)
        loc and self.send_header("Location", loc)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self.reply(NODE if self.path == "/a/settings/export" else '<input name="_csrf" value="tok">')

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/login":
            return self.reply("", 302, "/a/home")
        got.append(body)
        self.reply("")


srv = http.server.HTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}"
m = eng.load_map(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "maps", "sonbest_sm7820b.csv"))
dev = {"addr": 3, "brand": "Sonbest", "model": "SM7820B"}

# 1. the connection exists on the node with another port: kept as is, and we say so
_, notes = eng.solarnode_send(url, "u", "p", eng.solarnode_export([(dev, m)], "ModbusRTU1", ("rtu", "/dev/ttyUSB_1", 9600)))
assert len(notes) == 1 and "ModbusRTU1 already exists" in notes[0] and "/dev/ttyUSB_1" in notes[0], notes
assert "/dev/ttyuUSB0" in got[-1] and "/dev/ttyUSB_1" not in got[-1] and "Sonbest_SM7820B_3" in got[-1]
# 2. a connection the node doesn't have is created
_, notes = eng.solarnode_send(url, "u", "p", eng.solarnode_export([(dev, m)], "ModbusRTU2", ("rtu", "/dev/ttyUSB_1", 19200)))
assert notes == [] and "ModbusRTU2" in got[-1] and "/dev/ttyUSB_1" in got[-1] and "/dev/ttyuUSB0" in got[-1]
print("node send test ok")

# 3. the export window, against the same fake node: match by port+speed, ask a name only if none matches
import asyncio
import ecosuite_app as app_mod
from textual.widgets import Button, Checkbox, Input, Static


async def window():
    app, notes = app_mod.EcosuiteApp(), []
    app.notify = lambda msg, **k: notes.append(msg)
    async with app.run_test(size=(140, 55)) as pilot:
        mp = app.maps[0]
        app.st["devices"] = [dict(addr=3, kind="ok", brand="Sonbest", model="SM7820B", serial="", map=mp["name"], readings=[], fw="", probe="", src="")]

        async def open_win(port, baud):
            app.st["cfg"] = {"port": port, "baud": baud}
            await pilot.press("e")
            await pilot.pause()
            scr = app.screen
            scr.query_one("#url", Input).value, scr.query_one("#user", Input).value, scr.query_one("#pw", Input).value = url, "u", "p"
            scr.query_one("#restart", Checkbox).value = False
            return scr

        async def press(scr):
            await pilot.click("#send")
            await pilot.pause(1.5)

        n = len(got)
        scr = await open_win("/dev/ttyuUSB0", 9600)  # same port and speed as the node's ModbusRTU1
        await press(scr)
        assert app.screen is not scr and "existing connection ModbusRTU1" in notes[-1], notes
        assert got[-1].count("ModbusRTU1,serialParams.portName") == 1 and "propertyFilters['uid'],ModbusRTU1" in got[-1], "reuse, don't recreate"
        scr = await open_win("/dev/ttyUSB_1", 9600)  # no connection like this: ask a name, suggestion avoids the taken one
        await press(scr)
        assert app.screen is scr and scr.query_one("#net", Input).display and scr.query_one("#net", Input).value == "ModbusRTU2"
        sent = len(got)
        scr.query_one("#net", Input).value = "ModbusRTU1"  # taken by a connection with other parameters
        await press(scr)
        assert app.screen is scr and "already exists" in str(scr.query_one("#msg", Static).content) and len(got) == sent
        scr.query_one("#net", Input).value = "MyPort"
        await press(scr)
        assert app.screen is not scr and "Creating connection MyPort" in notes[-1] and "MyPort,serialParams.portName,/dev/ttyUSB_1" in got[-1], notes
        # same port, other speed is a different connection
        scr = await open_win("/dev/ttyuUSB0", 19200)
        await press(scr)
        assert app.screen is scr and scr.query_one("#net", Input).display

asyncio.run(window())
print("export window test ok")
