# Ecosuite web platform (phase 0)

Nodes connect **out** to this server and run Modbus scans on request. Read-only: the only job is a scan.
Standard library only (Python 3.11), no build step.

```
browser  ──HTTPS──▶  server.py  ◀──HTTPS (long poll)──  agent.py (on each node)
                     SQLite                              uses ecosuite.py + maps/ already on the node
```

## Run the server
```sh
python3 web/server.py --host 127.0.0.1 --port 8080
```
First run prints the admin password once (or set `ECOSUITE_ADMIN_PASSWORD`). The data lives in `web/data/` (SQLite, git-ignored).
It speaks plain HTTP: **put a TLS reverse proxy (Caddy, nginx) in front before exposing it**, and keep `--host 127.0.0.1`.

## Connect a node
1. In the web UI: **Add node**. The token is shown once.
2. On the node, with `ecosuite.py`, `maps/` and `web/agent.py` copied there:
```sh
python3 agent.py --server https://commandcenter.example.com --token <token>
```
The agent reports its serial ports and maps; the **Scan** form uses them. It only opens ports the node itself lists, and never runs shell commands.

systemd unit for the agent (`/etc/systemd/system/ecosuite-agent.service`):
```ini
[Unit]
Description=Ecosuite agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/ecosuite/web/agent.py --config /etc/ecosuite-agent.json
Restart=always
RestartSec=5
User=solar
SupplementaryGroups=dialout

[Install]
WantedBy=multi-user.target
```
with `/etc/ecosuite-agent.json` = `{"server": "https://...", "token": "..."}` (chmod 600).

## What is and is not in phase 0
- In: login, nodes with online status, scan on a serial port or TCP, live progress, cancel, devices and readings, history, download as zip (`devices.csv` + one CSV per device).
- Not yet: writing registers, several users, signed tasks, running anything on the node as root, map upload to nodes (maps must already be in the node's `maps/`).

## Test
`python3 tests/test_web.py` starts a server and a real agent against a simulated sensor.
