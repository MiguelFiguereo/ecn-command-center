# Ecosuite: ECN Command Center

Modbus scanner for SolarNodes, over **RTU** (serial) or **TCP**. For RTU, run it **on the node** (over SSH), because the USB-RS485 adapter is plugged into the node. For TCP it can run anywhere that reaches the device's IP (Linux/macOS; Windows is not supported).

## Requirements
Python 3.11+, a UTF-8 terminal of at least 60x18 (80x24 recommended). Textual and its dependencies are vendored in `vendor/`, so nothing needs installing.

## Quick start
```sh
ssh -t solar@<node-address> 'cd ecosuite-tui && python3 ecosuite_app.py'
```

## RTU or TCP
The **Connection** switch (default RTU) picks the transport. RTU shows Port and Baud rate. TCP shows **IP Address** and **Port** (502 by default; SolarEdge SunSpec is often 1502). The **Modbus address (unit ID) range** is scanned in both modes: on TCP it is the unit ID, so a daisy chain of inverters (master = gateway) shows one device per ID. A device that ignores the unit ID (e.g. the Monigear sensor) answers on every address.

The device must have Modbus TCP enabled, and gateways accept few simultaneous clients: close other clients while scanning.

## Maps
`maps/*.csv` describe the registers of each device model (see the header of any file for the format). "Auto" tries every map. Included: Sonbest SM7820B, a generic RS485 thermistor and the Monigear MN-NHTM/WTHM (TCP).

## Export to SolarNode
`e` (or the **Export to SolarNode…** button) turns scanned devices that have a map into a SolarNode settings CSV. Pick the devices (Space), then **Save file** (to `exports/`) or **Send to node** with the node's web UI URL, user and password (asked each time, never stored).

The connection is matched on the node by its parameters, not its name: serial port + baud rate for RTU, IP + port for TCP. If the node already has one, its name is reused and nothing is created or changed. If not, the app asks for a name for the new connection (a suggestion is filled in) and creates it. A name already used by a connection with other parameters is refused.

Sending logs in to the node, downloads its current settings, merges ours into them and imports the result, so nothing already configured is lost. A copy of the node's previous settings is saved as `exports/node_before_*.csv`. The node only applies imported components after a restart, so the option **Restart SolarNode** is on by default (the node's web UI is down for about a minute; the device itself is not rebooted). Only numeric read-only registers without a role are exported. The node needs the Modbus (and Modbus TCP) SolarNode packages installed.

## Save scan results
`x` (or the **Save scan results** button) writes the scan to a new folder `exports/scan_<date>_<time>/`: `devices.csv` has one row per device found (address, status, brand, model, serial, firmware, map, connection, probe, number of registers) and `device_<address>.csv` has the registers read from each device (register, name, value, unit, access, error, description).

## Keyboard
`a` Actions menu (every action and its key; the footer only shows Actions, Help and Quit), `s` scan, `r` re-read the selected device (scan tab) or reload the view, `i` import a map, `c` create a custom map, `e` export to SolarNode, `x` save the scan results. The footer also shows what applies to the selected device or register: Refresh, and Edit on an RW register. `Esc` stop (or close help), `Tab`/`Shift+Tab` move between fields, arrows move in tables, `?` help, `q` quit, `Ctrl+P` command palette. The mouse works everywhere.

## Terminal compatibility
Truecolor is forced (`COLORTERM=truecolor`) because SSH does not forward it. Below 110x32 the layout turns compact; below 60x18 a "terminal too small" message is shown. Status is always paired with a symbol (`✓` ok, `!` exception, `✗` error), never colour alone.

## Troubleshooting
- `Cannot open /dev/...`: you chose RTU but are running on your PC, not on the node, or the adapter is unplugged.
- TCP: `Cannot open host:port` means the IP/port is unreachable or Modbus TCP is disabled on the device.
- No devices found: check baud rate, A/B wiring, sensor power and the timeout.
- Terminal left in a strange state after a crash: type `reset`.

## Tests
`python3 tests/test_app_smoke.py` (headless, simulated sensor) and `python3 ecosuite.py --selftest` (Modbus engine).
