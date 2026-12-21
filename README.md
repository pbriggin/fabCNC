# fabCNC - Fabric CNC Web Controller

A web-based controller for a 4-axis fabric CNC cutting machine, built with Python and NiceGUI. Designed to run on a Raspberry Pi 5 with Marlin firmware over serial.

## Features

- **Manual Jogging**: Control X, Y, Z linear axes and A rotary (blade angle) axis with configurable step sizes and feed rate
- **Homing**: Individual axis and home-all functionality via Marlin `G28`
- **DXF Processing**: Upload DXF files; shapes are extracted and converted to point lists using `ezdxf`
- **Toolpath Generation**: Converts DXF shapes to G-code with Z-height management, corner handling (raise/rotate/lower), and adaptive curve feed rate slowdown
- **Shape Nesting**: Optimally pack multiple DXF shapes onto a sheet using the Packaide library (configurable spacing and rotation increments)
- **Toolpath Preview**: Interactive 2D canvas visualization of the generated toolpath with tool orientation (A-axis) overlay
- **Job Control**: Start, pause, resume, and stop G-code job execution with real-time progress tracking
- **Real-time Status**: Live position display (X, Y, Z in mm; A in degrees), job progress bar, and estimated time remaining
- **Network Access**: Accessible from any device on your local network; local IP shown in the UI
- **Auto-Update**: Git-based update checking built into the UI

## Requirements

- Python 3.10 or higher
- Raspberry Pi 5 (or any Linux/macOS for development)
- Marlin-based CNC controller connected through the Raspberry Pi GPIO UART at `/dev/ttyAMA0` and 115200 baud
- Network connection

## Installation

### New Raspberry Pi

1. Flash **Raspberry Pi OS (64-bit, Bookworm or newer)** with Raspberry Pi Imager. Enable SSH and set a username/password in the Imager settings.
2. Boot the Pi, SSH in as that user (not root), and run:
```bash
sudo apt-get install -y git && git clone https://github.com/pbriggin/fabCNC.git ~/fabCNC && ~/fabCNC/setup.sh
```
3. **Write down the factory recovery code** shown at the end and put it on the machine's label. It is shown once and is not saved in any log.
4. Let it reboot when asked, then confirm everything is green:
```bash
~/fabCNC/setup.sh --check
```
5. Open `http://fabcnc.local:8080` (password `2026`) and complete [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) before cutting.

`setup.sh` does everything else: system packages, Python environment, shape nesting, GPIO UART for the SKR Pro (removes the serial console, enables `/dev/ttyAMA0` in `config.txt`, adds the `dialout` group), the `fabcnc` hostname (only if the Pi still has the stock `raspberrypi` name; use `--hostname NAME` otherwise), WiFi provisioning, and the systemd services. It is safe to re-run at any time to repair an install: each step checks what is already in place, boot files are backed up as `*.fabcnc-bak` before their first edit, and a full log is written to `setup.log`. Run `./setup.sh --help` for options.

> **Note:** `packaide` (shape nesting) is a C++ library built from source and can take 10+ minutes on a Pi. If the build fails, setup still finishes and the app works; only nesting is unavailable. Retry with `./setup.sh --rebuild-nesting`.

### Development machine (macOS/Linux)

```bash
git clone https://github.com/pbriggin/fabCNC.git && cd fabCNC && ./setup.sh
```

On macOS this creates `.venv`, installs dependencies, and builds `packaide` with Homebrew (`cmake`, `boost`, `cgal`); no system services are installed.

## Running the Application

```bash
source .venv/bin/activate
cd cnc_ui && python main.py
```

The application will be available at:
- Local access: http://127.0.0.1:8080
- Network access (by hostname): http://fabcnc.local:8080
- Network access (by IP): http://\<raspberry-pi-ip\>:8080

The default operator password remains `2026`. On Linux, `setup.sh` stores that
password and a generated session-signing secret in `/etc/fabcnc.env`; existing
settings are preserved on later setup runs. An authenticated operator can use
**System → Security → Change UI Password** without backend access. The changed
password is stored locally as a salted hash and takes precedence over the
default. `FABCNC_APP_PASSWORD` controls the initial password before the first
user change.
When the UI is served only through HTTPS, set `FABCNC_SECURE_COOKIES=true`.
The controller serial connection defaults to `/dev/ttyAMA0` at `115200` baud.
Set `FABCNC_SERIAL_PORT` and `FABCNC_SERIAL_BAUDRATE` in the environment (or
`/etc/fabcnc.env` on the Pi) to override these defaults.

For development without systemd, set `FABCNC_APP_PASSWORD` and
`FABCNC_STORAGE_SECRET` in the environment before starting `main.py`. The
password defaults to `2026` when the variable is omitted.

During the first Linux setup, `setup.sh` also prints a unique factory recovery
code once. Put that code on the machine's recovery label or card. Only a salted
hash is retained on the Pi. From the login page, **Forgot password?** accepts
this permanent machine-specific code and restores the password to `2026`; the
operator should then sign in and choose a new password. Recovery attempts are
rate-limited, successful recovery invalidates every existing login session, and
running setup again does not replace the machine's recovery code.

## Project Structure

```
cnc_ui/
├── main.py                        # NiceGUI application entry point; UI layout and API endpoints
├── logging_setup.py               # Structured logging config (events/controller/toolpath JSON logs)
├── log_uploader.py                # Remote log bundle upload + per-job piece-count webhook
├── cnc/
│   ├── controller.py              # Marlin serial controller (auto-connects, streams G-code)
│   ├── state.py                   # Thread-safe MachineState (position, status, job progress)
│   └── files.py                   # DXF file upload and storage management
├── dxf_processing/
│   └── dxf_processor.py           # DXF → point-list conversion using ezdxf
├── toolpath_planning/
│   ├── toolpath_generator.py      # Point lists → G-code with Z/A axis management
│   ├── overlap_detector.py        # Detects overlapping shapes in nested layouts
│   └── gcode_visualizer.py        # G-code → matplotlib 2D toolpath visualization
├── static/
│   └── toolpath_canvas.js         # Client-side canvas rendering for toolpath preview
└── uploads/                       # Uploaded DXF files
```

## Usage

### Manual Jogging

1. Set step size (XY, Z, A) and feed rate in the jog controls panel
2. Use the axis buttons (X+/X−, Y+/Y−, Z+/Z−, A+/A−) to move
3. Jogging is disabled during job execution

### Loading and Running a Job

1. Upload a DXF file via the file picker
2. The DXF is processed into shapes and a toolpath is generated automatically
3. Review the toolpath in the 2D canvas preview
4. Optionally use the nesting panel to arrange multiple shapes on the sheet
5. Click **Start** to upload the G-code to the controller SD card and run it there
6. Use **Pause** / **Resume** to hold or continue; **Stop** to abort immediately

### Shape Nesting

- Open the nesting panel and select the shapes to nest
- Configure sheet dimensions (default 1720 × 1660 mm), spacing (mm), and rotation increments
- Click **Nest** to run Packaide; the nested layout is shown in the preview
- Proceed to generate the toolpath from the nested arrangement

### Toolpath Parameters

The toolpath generator uses the following defaults (configurable in `main.py`):

| Parameter | Default | Description |
|---|---|---|
| Cutting height (Z) | −30 mm | Z when blade is down |
| Safe height (Z) | −15 mm | Z when blade is raised |
| Corner angle threshold | 20° | Angle above which Z raises at corners |
| Feed rate | 15,000 mm/min | Cutting speed |
| Plunge rate | 12,000 mm/min | Z plunge speed |
| Rapid rate | 18,000 mm/min | Travel moves |
| Min curve feed rate | 1,000 mm/min | Speed floor for tight curves |
| Curve slowdown radius | 75 mm | Start slowing below this arc radius |

## Architecture

### Marlin SD-card job execution

`controller.py` opens the configured serial device directly and verifies Marlin with `M115`, including logging whether `Cap:EMERGENCY_PARSER:1` is present. The Raspberry Pi default is `/dev/ttyAMA0` at 115200 baud; `FABCNC_SERIAL_PORT` and `FABCNC_SERIAL_BAUDRATE` can override it. For jobs, fabCNC waits for the serial link to become idle, writes a normalized G-code file to the controller SD card with acknowledged `M28`/`M29` transfers, and sends numbered/checksummed lines so Marlin can request retransmission if needed. It confirms the file appears in `M20`, then selects and starts it with `M23`/`M24`. Marlin executes the file locally; fabCNC polls `M27` for byte progress. Position polling is suspended during SD playback so it cannot delay Stop. Short utility sequences continue to use the existing serial streamer.

Pause and resume use Marlin `M25`/`M24`. Stop writes `M524` plus `M410` through a priority serial path, invalidates homing, and does not report success until SD-idle state and serial ordering are confirmed. The currently installed firmware may finish its active command before processing these stop commands, so the physical E-stop remains the only emergency stop. After every software Stop, run a full Home All before further motion. Verify the flashed firmware's SD-print pause behavior (including any configured pause/parking moves) before using these controls on the cutter. If the UART is lost during SD playback, fabCNC retries the configured serial port and probes Marlin with `M115`; once connected, it asks Marlin `M27` and resumes monitoring only when active progress is reported. UART recovery does not use DTR or wait for USB enumeration. A `Not SD printing` response clears the SD-job marker and requires a full re-home; it does not imply the job completed successfully. If Marlin's status is ambiguous, the UI asks for manual recovery. Do not power-cycle the controller while it may still be cutting. Controller power loss is not automatically resumable by fabCNC.

After each confirmed job completion, fabCNC queries Marlin with `M911`. A latched overtemperature prewarn adds `TMC PREWARN LATCHED` and the affected driver axes to the `job_complete` controller log title; a failed query is labeled as unavailable. Marlin keeps the prewarn flag set until `M912` clears it, so the result can include a warning from before the latest job. fabCNC leaves the flag intact to preserve that evidence. `M122` provides more detailed driver diagnostics when investigating a flagged result.

For a disconnected controller, **Force Recovery** retries the configured serial connection; it does not reset Marlin or stop SD playback. If Marlin is connected but halted, guarded recovery can send `M999`, so verify the cutter is stopped and the physical E-stop is released first.

### Thread-Safe State

`MachineState` uses a `threading.Lock` to guard all reads and writes. Background threads handle serial I/O, SD-card uploads, and print monitoring; the NiceGUI UI reads state at ~10 Hz via timers without blocking the event loop.

### DXF → G-code Pipeline

1. `DXFProcessor` reads a DXF file and converts all entities (splines, polylines, arcs, etc.) into lists of `(x, y)` points sampled at a configurable angular resolution
2. `ToolpathGenerator` iterates the point lists, computes segment angles, and emits G-code with:
   - `G0` rapid moves between shapes
   - `G1` cutting moves with adaptive feed rate based on local curve radius
   - Z raise/lower sequences at corners exceeding the angle threshold
   - Continuous A-axis rotation to keep the cutting blade tangent to the path

## Auto-Start on Raspberry Pi

On Linux, `setup.sh` automatically installs and enables two systemd services — no extra steps needed.

### WiFi Provisioning

If the Pi has no saved WiFi credentials on boot, it creates a hotspot called **`fabCNC Setup`**. Connect to it from any phone or laptop and a captive portal lets you select a network and enter the password. Once connected, the hotspot closes and the app starts.

This uses [wifi-connect](https://github.com/balena-os/wifi-connect) (by balena.io), which requires NetworkManager — `setup.sh` handles that automatically.

### Web Server

Once WiFi is up, the `fabcnc` service starts the NiceGUI app. It's accessible at `http://fabcnc.local:8080` from any Mac/iOS device on the network (via mDNS/Bonjour), or by IP at `http://<pi-ip>:8080`.

Useful commands:
```bash
sudo systemctl start fabcnc          # start app now
sudo systemctl status fabcnc         # check app status
sudo systemctl status wifi-provision # check WiFi provisioning status
journalctl -u fabcnc -f              # view app logs
journalctl -u wifi-provision -f      # view provisioning logs
```

### Wi-Fi Reliability (for stationary installs)

The Pi's onboard Wi-Fi has two behaviours that cause repeated UI disconnections ("ping timeout") when the controller is used on a bench or fixed table:

**1. Disable Wi-Fi power-save (persistent)**

The radio sleeps between packets by default, causing latency spikes that drop the WebSocket heartbeat. Disable it permanently:

```bash
echo -e '[connection]\nwifi.powersave = 2' | sudo tee /etc/NetworkManager/conf.d/wifi-powersave-off.conf; ls -l /etc/NetworkManager/conf.d/wifi-powersave-off.conf
```

Verify (should print `Power save: off` and `Power Management:off`):
```bash
iw dev wlan0 get power_save
iwconfig wlan0 2>/dev/null | grep -i 'Power Management'
```

**2. Lock to a single access point (stops AP roaming/flapping)**

When multiple APs broadcast the same SSID the Pi ping-pongs between them, causing a full re-associate + DHCP cycle (multi-second blackout) every few minutes. Pin it to the strongest AP at the machine's location:

```bash
# Auto-detects active connection and strongest BSSID — run from the machine's location
CON=$(nmcli -t -f NAME,TYPE connection show --active | grep -m1 ':802-11-wireless$' | cut -d: -f1); SSID=$(nmcli -g 802-11-wireless.ssid connection show "$CON"); BSSID=$(nmcli -t -f SSID,BSSID device wifi list | sed 's/\\:/=/g' | grep -m1 "^${SSID}:" | cut -d: -f2 | tr '=' ':'); echo "Conn=$CON SSID=$SSID strongest BSSID=$BSSID"; if [ -z "$BSSID" ]; then echo "No BSSID found — aborting"; else sudo nmcli connection modify "$CON" 802-11-wireless.bssid "$BSSID" && sudo nmcli connection up "$CON" && echo "Locked $SSID to $BSSID"; fi
```

Verify the lock was saved (`CON` is printed by the lock command above as `Conn=...`):
```bash
CON=$(nmcli -t -f NAME,TYPE connection show --active | grep -m1 ':802-11-wireless$' | cut -d: -f1)
nmcli -g 802-11-wireless.bssid connection show "$CON"
# Should print the locked BSSID, e.g. AC:8F:A9:8F:FD:44
```

To clear the lock (e.g. if the pinned AP is retired):
```bash
CON=$(nmcli -t -f NAME,TYPE connection show --active | grep -m1 ':802-11-wireless$' | cut -d: -f1)
sudo nmcli connection modify "$CON" -802-11-wireless.bssid "" && echo "BSSID lock cleared"
```

> **Note:** wired Ethernet eliminates both issues entirely and is the most reliable option for a machine that doesn't move.

## Units

- **Linear axes (X, Y, Z)**: Millimeters (mm)
- **Rotary axis (A)**: Degrees (°)
- **Feed rate**: mm/min

## Safety

- Physical E-stop required; no software E-stop is implemented
- Job controls are disabled during manual operations and vice versa
- Run the supervised [hardware validation checklist](docs/HARDWARE_VALIDATION.md)
  after controller, firmware, wiring, or motion-setting changes.

## Logging & Remote Diagnostics

fabCNC writes structured logs to `cnc_ui/logs/` and can ship them to a remote
endpoint when a job completes, aborts, stops, or the controller disconnects.
Operators can also request an upload from the System tab. This supports headless
Raspberry Pi installs where SSH isn't available.

### Files written

| File | Format | Contents |
|------|--------|----------|
| `app.log` | Human-readable | Everything the app prints (rotating, 10 MB × 10) |
| `events.jsonl` | One JSON object per line | File imports, canvas saves/loads/clears, shape transforms / copies / nests / moves / deletes, V-notches, jogs, home, system events |
| `controller.jsonl` | JSON lines | Every serial command sent (`tx`) and received (`rx`), plus job start / pause / resume / stop / complete / error |
| `toolpath.jsonl` | JSON lines | Toolpath-generation summaries (shape count, segments, corners, cut settings, generated gcode line count, notches) |

All four files rotate (default 10 MB × 10 backups).

### Configure from the GUI (no SSH needed)

Open the **System** tab → **Debug** section. There is no editable form for
upload settings (URL, device ID, etc.) — those are only set via
`logging_config.json` (see below). The GUI gives you two buttons:

| Button | What it does |
|--------|--------------|
| Send Logs to Dev | Runs an immediate incremental upload to `upload.url`, using the currently saved config |
| Download Logs | Opens `/debug-bundle` in a new tab — a zip of logs + uploads + canvases + recent gcode |

The current `log_dir` is shown underneath the buttons.

> Per-job piece-count posts (to `upload.piece_count_webhook_url`) happen
> automatically on job completion — there's no separate GUI control for them.
> They use the same `upload.auth_header` field as log uploads (sent as an
> `Authorization` header) if your relay requires one.

### Configure via `logging_config.json`

There's no in-UI form for these settings (see above) — edit
[`logging_config.json`](logging_config.json) directly, commit and push, then
`git pull` on the Pi if you have shell access. Restart the fabcnc service to
apply (or use the **Restart Service** button in the System tab).

```json
{
  "enabled": true,
  "log_dir": "cnc_ui/logs",
  "console_level": "INFO",
  "file_level": "DEBUG",
  "max_file_size_mb": 10,
  "backup_count": 10,
  "upload": {
    "url": "https://v0-good-pigeon.vercel.app/api/fabcnc-logs",
    "method": "POST",
    "device_id": "shop-pi-1",
    "auth_header": "",
    "piece_count_webhook_url": "https://v0-good-pigeon.vercel.app/api/cnc-webhook",
    "include_gcode": true,
    "include_uploads": true,
    "max_bundle_mb": 4
  }
}
```

### Per-job piece-count relay (Good Pigeon)

fabCNC sends one JSON payload per completed job to the Good Pigeon endpoint.
The website counts the job and relays the same payload to your downstream notification destination.
This is a separate mechanism from the log-bundle upload above — it uses its own
URL (`upload.piece_count_webhook_url`), but shares the same auth strategy: the
`upload.auth_header` value (if set) is sent as an `Authorization` header on
both the piece-count post and the log-bundle upload.

1. Set `upload.piece_count_webhook_url` to `https://v0-good-pigeon.vercel.app/api/cnc-webhook`.
2. Keep the payload format exactly `<pieceCount> <machineId>`.
3. If your relay requires auth, set `upload.auth_header` (e.g. `Bearer my-token`) in `logging_config.json` — the same value is used for both endpoints.

On each successful `job_complete`, fabCNC posts JSON with exact content format
`"<pieceCount> <machineId>"` (for example `"12 shop-pi-1"`).

### Remote upload destinations

Any HTTPS endpoint that accepts an upload works:

- **POST multipart** (default): standard form upload with two fields, `manifest`
  (JSON metadata) and `file` (the zip). Works with FastAPI / Express / Flask
  receivers, n8n / Zapier / Make "Catch Hook" nodes, or services like
  [webhook.site](https://webhook.site) for ad-hoc debugging.
- **PUT raw** (`"method": "PUT"`): the entire request body is the zip — point at
  a pre-signed S3 / GCS / R2 URL.

For this repository's current defaults, log bundles are sent to
`https://v0-good-pigeon.vercel.app/api/fabcnc-logs` using `POST` multipart with
fields `manifest` and `file`.

The Pi only pushes *new bytes since the last successful upload*, tracked in
`cnc_ui/logs/.uploader_state.json`, so traffic stays small.

**Size limit:** Vercel's Serverless Functions reject request bodies over
4.5 MB before the handler even runs, so `upload.max_bundle_mb` is enforced
while building the zip — log backups, gcode files, and DXF/canvas uploads are
dropped (in that order) once the running size approaches the budget. The
tracked config sets `max_bundle_mb: 4` to stay safely under Vercel's limit;
raise it if you point `upload.url` at a receiver without that constraint
(e.g. a pre-signed S3 PUT).

Uploads are never silently skipped just because a bundle is too big: if the
receiving end actually rejects a bundle with HTTP 413, `upload_now()` rebuilds
it with a smaller size budget (roughly half the previous attempt) and retries,
up to 5 attempts. Each retry drops more content, in priority order — rotated
log backups, then old gcode files, then DXF/canvas uploads, then (as a last
resort) the tail of the current log files and the recent dmesg/journal
snapshot. Anything dropped is flagged in the manifest (`backups_truncated`,
`gcode_truncated`, `uploads_truncated`, `logs_truncated`,
`system_logs_truncated`, `oversized`) for observability. Log content that gets
skipped this way is not marked as delivered, so it's picked up again on the
next upload once the backlog eases.

### How to fetch logs

Three ways:

1. **Event-triggered upload** — fabCNC uploads logs after job completion,
   abort, or stop, and after a controller disconnect.
2. **One-click upload from the GUI** — open the System tab and click
   **Send Logs to Dev**. Same bundle, sent immediately.
3. **Download from any browser** — `http://<pi>:8080/debug-bundle` returns a
   zip of logs + canvas saves + recent gcode. Useful before remote-upload is
   wired up.

### Diagnostic endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/debug-bundle` | GET | Stream a zip with logs + uploads + canvases + recent gcode |
| `/logs/upload-now` | POST | Trigger an immediate remote upload (`?full=true` for a full re-send) |
| `/logs/status` | GET | JSON: current config (auth header redacted), log files, last upload state |

## License

MIT License
