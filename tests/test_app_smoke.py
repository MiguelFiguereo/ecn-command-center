#!/usr/bin/env python3
"""Smoke test for ecosuite_app.py: drives the UI headlessly against a simulated SM7820B on a pty.

Run: python3 tests/test_app_smoke.py        (no hardware needed)
"""
import asyncio, os, pty, struct, sys, threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import ecosuite as eng  # noqa: E402

master, slave = pty.openpty()
EXTRA = {5}  # another device already on the bus
ADDR = [1]  # current slave address; changed by a write to register 0x66
REGS = {0: 3376, 1: 6106, 0x64: 7820, 0x65: 2, 0x66: 1, 0x67: 3, 0x68: 1, 0x69: 1, 0x6B: 0, 0x6C: 0}


def serve():  # a minimal Modbus slave at address 1 that answers FC03 reads
    while True:
        try:
            fr = os.read(master, 256)
        except OSError:
            return
        if len(fr) < 8 or fr[0] not in ({ADDR[0]} | EXTRA) or eng.crc16(fr[:-2]) != struct.unpack("<H", fr[-2:])[0]:
            continue
        if fr[1] == 6 and fr[0] == ADDR[0]:  # write single register: store it and echo the request
            reg, val = struct.unpack(">HH", fr[2:6])
            REGS[reg] = val
            os.write(master, fr)  # the ack comes from the OLD address (the real sensor may answer like this)
            if reg == 0x66:
                ADDR[0] = val
            continue
        if fr[1] != 3:
            continue
        reg, n = struct.unpack(">HH", fr[2:6])
        os.write(master, eng.with_crc(bytes([fr[0], 3, 2 * n]) + b"".join(struct.pack(">H", REGS.get(reg + i, 0)) for i in range(n))))


threading.Thread(target=serve, daemon=True).start()
eng.ports = lambda: [os.ttyname(slave)]
import ecosuite_app as app_mod  # noqa: E402  (after patching ports)


async def main():
    app = app_mod.EcosuiteApp()
    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()
        app.query_one("#hi").value = "3"
        await pilot.click("#scan")
        for _ in range(80):
            await pilot.pause(0.25)
            if not app.st["running"] and app.st["devices"]:
                break
        await pilot.pause(0.8)
        dev, rd = app.query_one("#devices"), app.query_one("#readings")
        assert dev.row_count == 1 and "Sonbest" in str(dev.get_row_at(0)[3]), "device not identified"
        assert rd.row_count == 10, f"expected 10 readings, got {rd.row_count}"
        assert [str(c) for c in rd.get_row_at(0)][:3] == ["temperature", "33.76", "°C"]
        assert [str(c) for c in rd.get_row_at(2)][3] == "RW", "model_code should be RW"
        # a finished scan can be refreshed for one device: new register values show up without a new scan
        REGS[0] = 3500
        app.action_refresh_device()
        for _ in range(40):
            await pilot.pause(0.25)
            if not getattr(app, "_refreshing", False):
                break
        await pilot.pause(0.8)
        assert [str(c) for c in rd.get_row_at(0)][:2] == ["temperature", "35"], [str(c) for c in rd.get_row_at(0)]
        REGS[0] = 3376
        app.action_refresh_device()
        for _ in range(40):
            await pilot.pause(0.25)
            if not getattr(app, "_refreshing", False):
                break
        await pilot.pause(0.8)
        assert [str(c) for c in rd.get_row_at(0)][:3] == ["temperature", "33.76", "°C"]
        # editing: a read-only row is refused, an RW row opens the dialog, bad input is rejected, then review -> write -> read back
        rd.focus()
        rd.move_cursor(row=0)
        await pilot.press("enter")
        await pilot.pause(0.3)
        assert type(app.screen).__name__ != "EditScreen", "read-only row must not open the editor"
        rd.move_cursor(row=8)  # temp_correction (RW)
        await pilot.press("enter")
        await pilot.pause(0.4)
        assert type(app.screen).__name__ == "EditScreen"
        box = app.screen
        box.query_one("#value").value = "99999"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert box.stage == "edit" and "✗" in str(box.query_one("#msg").render()), "out-of-range value must be rejected"
        box.query_one("#value").value = "2"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert box.stage == "confirm" and REGS[0x6B] == 0, "review must not write anything"
        await pilot.click("#ok")
        for _ in range(40):
            await pilot.pause(0.25)
            if type(app.screen).__name__ != "EditScreen":
                break
        assert type(app.screen).__name__ != "EditScreen" and REGS[0x6B] != 0, "write did not reach the device"
        await pilot.pause(0.8)
        assert [str(c) for c in rd.get_row_at(8)][1] == "2", [str(c) for c in rd.get_row_at(8)]
        # changing the device address: the ack arrives from the old address, the read-back from the new one
        rd.move_cursor(row=4)  # device_address (RW)
        await pilot.press("enter")
        await pilot.pause(0.4)
        box = app.screen

        async def review(v):  # type a value, press Enter, wait for the dialog to leave "checking"
            box.query_one("#value").value = v
            box.query_one("#value").focus()
            await pilot.press("enter")
            for _ in range(30):
                await pilot.pause(0.2)
                if box.stage != "checking":
                    break

        await review("1")
        assert box.stage == "edit" and "already this device" in str(box.query_one("#msg").render()), "same address must be refused"
        await review("5")
        assert box.stage == "confirm" and "ALREADY IN USE" in str(box.query_one("#msg").render()), "busy address must be flagged"
        assert str(box.query_one("#ok").label) == "Write anyway"
        await pilot.click("#cancel")  # Back
        await pilot.pause(0.2)
        assert box.stage == "edit"
        await review("71")
        assert box.stage == "confirm" and "Nothing answers" in str(box.query_one("#msg").render()), (box.stage, str(box.query_one("#msg").render()))
        await pilot.click("#ok")
        for _ in range(60):
            await pilot.pause(0.25)
            if type(app.screen).__name__ != "EditScreen":
                break
        assert type(app.screen).__name__ != "EditScreen" and ADDR[0] == 71, "address change was reported as failed"
        await pilot.pause(0.8)
        assert [str(c) for c in rd.get_row_at(4)][1] == "71" and app.query_one("#devices").get_row_at(0)[0].plain == "71"
        ADDR[0] = 1
        # a second, longer scan can be stopped from the Stop button
        app.query_one("#hi").value = "40"
        await pilot.click("#scan")
        await pilot.pause(1.0)
        assert app.st["running"] and app.query_one("#scan").disabled and not app.query_one("#stop").disabled
        await pilot.click("#stop")
        await pilot.pause(1.0)
        assert not app.st["running"] and app.st["msg"] == "Scan stopped"
    # states: error (bad port), no data (nothing answers), too small, small-but-usable
    app = app_mod.EcosuiteApp()
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.screen.has_class("compact") and not app.screen.has_class("too-small")
        assert app.query_one("#scan").region.height > 0 and app.query_one("#scan").region.bottom <= 24, "Scan must fit at 80x24"
        assert "Welcome" in str(app.query_one("#identity").render()) or app.query_one("#identity").display is False
        app.query_one("#port").set_options([("/dev/nope", "/dev/nope")])
        app.query_one("#port").value = "/dev/nope"
        await pilot.click("#scan")
        await pilot.pause(1.0)
        assert app.st["msg"].startswith("Cannot open") and app.query_one("#status").has_class("error")
        assert "✗" in str(app.query_one("#status").render())
        await pilot.press("question_mark")
        await pilot.pause(0.3)
        assert type(app.screen).__name__ == "HelpScreen"
        await pilot.press("escape")
    app = app_mod.EcosuiteApp()
    async with app.run_test(size=(50, 14)) as pilot:
        await pilot.pause()
        assert app.screen.has_class("too-small") and app.query_one("#toosmall").display
    app = app_mod.EcosuiteApp()
    async with app.run_test(size=(200, 55)) as pilot:
        await pilot.pause()
        assert not app.screen.has_class("compact") and app.query_one("#identity").display
    print("app smoke test ok")


asyncio.run(main())
