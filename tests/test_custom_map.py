#!/usr/bin/env python3
"""Test of the custom map editor (fields and pasted CSV). Uses a temporary maps/ directory.

Run: python3 tests/test_custom_map.py
"""
import asyncio, os, sys, tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import ecosuite_app as app_mod  # noqa: E402

tmp = tempfile.mkdtemp()
os.makedirs(os.path.join(tmp, "maps"))
app_mod.HERE = tmp


async def main():
    app = app_mod.EcosuiteApp()
    app.maps = []
    async with app.run_test(size=(150, 44)) as pilot:
        await pilot.pause()

        async def click(selector):  # press the button itself: simulated mouse clicks are sometimes lost while the tabs re-layout
            await pilot.pause(0.3)
            app.screen.query_one(selector).press()
            await pilot.pause(0.1)

        async def to_csv_tab():  # the dialog may still be mounting its tabs: retry until the switch sticks
            for _ in range(20):
                app.screen.query_one("#mtabs").active = "csv_pane"
                await pilot.pause(0.3)
                if app.screen.query_one("#mtabs").active == "csv_pane":
                    return
            raise AssertionError("could not switch to the CSV tab")
        sel = app.query_one("#map")
        assert sel.value == 0
        sel.value = -1  # "+ Custom map…"
        await pilot.pause(0.3)
        assert type(app.screen).__name__ == "CustomMapScreen" and sel.value == 0, "editor must open and the selection must stay on Auto"
        scr = app.screen
        # fields: add two registers, then save
        scr.query_one("#mapname").value = "Acme PM-100"
        scr.query_one("#f_name").value = "voltage"
        scr.query_one("#f_reg").value = "0x10"
        scr.query_one("#f_scale").value = "0.1"
        scr.query_one("#f_unit").value = "V"
        await pilot.pause(0.3)
        await click("#add")
        assert len(scr.rows) == 1 and scr.rows[0]["register"] == "0x0010", scr.rows
        scr.query_one("#f_name").value = "bad"
        scr.query_one("#f_reg").value = "zzz"
        await click("#add")
        assert len(scr.rows) == 1 and "Register must be a number" in str(scr.query_one("#msg").render())
        scr.query_one("#f_reg").value = "7"
        scr.query_one("#f_type").value = "input"
        scr.query_one("#f_acc").value = "RW"
        await click("#add")
        assert len(scr.rows) == 1 and "read-only" in str(scr.query_one("#msg").render())
        scr.query_one("#f_acc").value = "R"
        await click("#add")
        assert len(scr.rows) == 2
        await click("#save")
        await pilot.pause(0.3)
        assert type(app.screen).__name__ != "CustomMapScreen", str(scr.query_one("#msg").render())
        assert [m["name"] for m in app.maps] == ["Acme PM-100"] and app.maps[0]["rows"][0]["scale"] == 0.1
        assert os.path.exists(os.path.join(tmp, "maps", "acme_pm-100.csv")) and sel.value == 1
        # pasted CSV
        sel.value = -1
        await pilot.pause(0.3)
        scr = app.screen
        await to_csv_tab()
        await click("#template")
        await pilot.pause(0.2)
        assert "temperature" in scr.query_one("#csv").text
        scr.query_one("#csv").text = scr.query_one("#csv").text.replace("My device", "Pasted one")
        await click("#save")
        await pilot.pause(0.3)
        assert [m["name"] for m in app.maps] == ["Acme PM-100", "Pasted one"] and sel.value == 2, (
            [m["name"] for m in app.maps], type(app.screen).__name__, str(scr.query_one("#msg").render()), scr.query_one("#mtabs").active)
        # a bad CSV is refused and the editor stays open
        sel.value = -1
        await pilot.pause(0.3)
        scr = app.screen
        await to_csv_tab()
        scr.query_one("#csv").text = "# name: Broken\nname,register,type\nx,0x1,nonsense\n"
        await click("#save")
        await pilot.pause(0.3)
        assert type(app.screen).__name__ == "CustomMapScreen" and "Not a valid map" in str(scr.query_one("#msg").render())
        # CSV -> fields keeps the rows
        scr.query_one("#csv").text = "# name: Broken\nname,register,type\nx,0x1,holding\n"
        scr.query_one("#mtabs").active = "fields_pane"
        await pilot.pause(0.3)
        assert len(scr.rows) == 1 and scr.rows[0]["name"] == "x"
        await pilot.press("escape")
        await pilot.pause(0.2)
        assert type(app.screen).__name__ != "CustomMapScreen" and len(app.maps) == 2


asyncio.run(main())
print("custom map test ok")
