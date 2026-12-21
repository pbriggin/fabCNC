#!/usr/bin/env bash
# setup.sh — one-command fabCNC setup.
#
# On a fresh Raspberry Pi (Raspberry Pi OS Bookworm or later):
#     git clone https://github.com/pbriggin/fabCNC.git ~/fabCNC
#     ~/fabCNC/setup.sh
#
# Safe to re-run at any time: every step checks what is already in place and
# only changes what is missing or wrong. A full log is written to setup.log.
#
# Modes:
#     ./setup.sh                  full install / repair (interactive sudo)
#     ./setup.sh --check          verify the install, change nothing
#     ./setup.sh --post-update    used by the in-app "Update Software" button:
#                                 non-interactive, refreshes services only,
#                                 never touches boot config or reboots
#
# Options:
#     --hostname NAME     set the Pi hostname (default: fabcnc, applied only
#                         when the Pi still has the stock "raspberrypi" name)
#     --rebuild-nesting   rebuild packaide even if it is already installed
#     --reboot            reboot automatically at the end if required
#     -h, --help          show this help

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
REPO_DIR="$SCRIPT_DIR"

VENV_DIR="${REPO_DIR}/.venv"
VENV_PYTHON="${VENV_DIR}/bin/python3"
PACKAIDE_REPO="https://github.com/DanielLiamAnderson/Packaide.git"
WC_VERSION="4.11.84"
DEFAULT_HOSTNAME="fabcnc"
SERIAL_PORT="/dev/ttyAMA0"
LOG_FILE="${REPO_DIR}/setup.log"

MODE="full"
REQUESTED_HOSTNAME=""
REBUILD_NESTING=0
AUTO_REBOOT=0

usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
    case "$1" in
        --post-update)     MODE="post-update" ;;
        --check)           MODE="check" ;;
        --hostname)        shift; REQUESTED_HOSTNAME="${1:-}"
                           if [ -z "$REQUESTED_HOSTNAME" ]; then echo "--hostname needs a value" >&2; exit 2; fi ;;
        --rebuild-nesting) REBUILD_NESTING=1 ;;
        --reboot)          AUTO_REBOOT=1 ;;
        -h|--help)         usage; exit 0 ;;
        *)                 echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
    shift
done

# ── Output helpers ──────────────────────────────────────────────────────────
if [ -t 1 ]; then
    C_BOLD=$'\033[1m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_RESET=$'\033[0m'
else
    C_BOLD=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_RESET=""
fi

# fd 3 = the real terminal/caller output, NOT copied to setup.log. Used only
# for the factory recovery code, whose plaintext must never be stored.
exec 3>&1
if [ "$MODE" != "check" ]; then
    # Keep a full transcript for diagnosing failed installs.
    exec > >(tee -a "$LOG_FILE") 2>&1
    echo ""
    echo "===== fabCNC setup (${MODE}) $(date '+%Y-%m-%d %H:%M:%S') ====="
fi

WARNINGS=()
REBOOT_NEEDED=0
RECOVERY_CODE=""
SUDO_KEEPALIVE_PID=""
TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/fabcnc-setup.XXXXXX")"

step() { echo ""; echo "${C_BOLD}==> $*${C_RESET}"; }
ok()   { echo "    ${C_GREEN}✓${C_RESET} $*"; }
info() { echo "    $*"; }
warn() { echo "    ${C_YELLOW}! $*${C_RESET}"; WARNINGS+=("$*"); }
die()  { echo ""; echo "${C_RED}ERROR: $*${C_RESET}" >&2; exit 1; }

cleanup() {
    if [ -n "$SUDO_KEEPALIVE_PID" ]; then kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || true; fi
    rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

on_error() {
    local code=$? line=$1 cmd=$2
    echo "" >&2
    echo "${C_RED}Setup stopped: '${cmd}' failed (exit ${code}) at setup.sh line ${line}.${C_RESET}" >&2
    echo "Full log: ${LOG_FILE}" >&2
    echo "Fix the problem above and run ./setup.sh again — it is safe to re-run." >&2
    exit "$code"
}
trap 'on_error $LINENO "$BASH_COMMAND"' ERR

# Safe inside $(...): every directory lives under TMP_ROOT, removed on exit.
new_tmpdir() { mktemp -d "${TMP_ROOT}/d.XXXXXX"; }

IS_LINUX=0; [[ "$OSTYPE" == linux-gnu* ]] && IS_LINUX=1
IS_MAC=0;   [[ "$OSTYPE" == darwin* ]] && IS_MAC=1
HAS_SYSTEMD=0; command -v systemctl >/dev/null 2>&1 && HAS_SYSTEMD=1

PI_MODEL=""
if [ -r /proc/device-tree/model ]; then
    PI_MODEL="$(tr -d '\0' < /proc/device-tree/model)"
fi
IS_PI=0;  [[ "$PI_MODEL" == *"Raspberry Pi"* ]] && IS_PI=1
IS_PI5=0; [[ "$PI_MODEL" == *"Raspberry Pi 5"* || "$PI_MODEL" == *"Raspberry Pi 500"* || "$PI_MODEL" == *"Compute Module 5"* ]] && IS_PI5=1

BOOT_DIR=""
for d in /boot/firmware /boot; do
    if [ -f "$d/config.txt" ] && [ -f "$d/cmdline.txt" ]; then BOOT_DIR="$d"; break; fi
done

SERVICE_USER="$(id -un)"

# In post-update mode the app runs us with no terminal: sudo must never wait
# for a password (it would hang until the app's timeout).
if [ "$MODE" = "post-update" ]; then
    SUDO=(sudo -n)
else
    SUDO=(sudo)
fi

# ── Preflight ───────────────────────────────────────────────────────────────
preflight() {
    step "Checking this computer..."

    if [ "$(id -u)" -eq 0 ]; then
        die "Run setup as your normal user, not with sudo or as root.
       The app service runs as the user who runs setup; it will ask for your
       password when it needs administrator rights."
    fi

    case "$REPO_DIR" in
        *[[:space:]]*) die "The repository path contains spaces ('${REPO_DIR}'). Move it, e.g. to ~/fabCNC." ;;
    esac

    if [ "$IS_LINUX" -eq 0 ] && [ "$IS_MAC" -eq 0 ]; then
        die "Unsupported operating system '${OSTYPE}'."
    fi

    if [ -n "$PI_MODEL" ]; then ok "Hardware: ${PI_MODEL}"; fi
    if [ "$IS_LINUX" -eq 1 ] && [ "$IS_PI" -eq 0 ]; then
        warn "This is not a Raspberry Pi: UART and hostname setup will be skipped."
    fi
    if [ "$IS_PI" -eq 1 ] && [ "$IS_PI5" -eq 0 ]; then
        warn "fabCNC is validated on a Raspberry Pi 5; this is a '${PI_MODEL}'."
    fi

    if [ "$IS_LINUX" -eq 1 ] && [ -r /etc/os-release ]; then
        # shellcheck disable=SC1091
        local codename
        codename="$(. /etc/os-release; echo "${VERSION_CODENAME:-unknown}")"
        case "$codename" in
            buster|bullseye) warn "OS release '${codename}' is old. Raspberry Pi OS Bookworm or newer is recommended." ;;
            *) ok "OS release: ${codename}" ;;
        esac
    fi

    local avail_kb
    avail_kb="$(df -Pk "$REPO_DIR" | awk 'NR==2 {print $4}')"
    if [ -n "$avail_kb" ] && [ "$avail_kb" -lt 2000000 ]; then
        warn "Less than 2 GB free disk space; the nesting build may fail."
    fi

    if [ "$IS_LINUX" -eq 1 ]; then
        command -v sudo >/dev/null 2>&1 || die "sudo is not installed."
        info "Administrator rights are needed for system packages and services."
        sudo -v || die "Could not get administrator rights."
        # Keep the sudo timestamp fresh during the long nesting build.
        ( trap - ERR; while true; do sudo -n true 2>/dev/null || true; sleep 50; done ) &
        SUDO_KEEPALIVE_PID=$!
    fi

    if command -v curl >/dev/null 2>&1; then
        if ! curl -fsS --max-time 15 -o /dev/null https://pypi.org/simple/pip/; then
            die "Cannot reach the internet (https://pypi.org).
       Check the network connection. If the network works, check the clock:
       'date' must be correct or secure downloads fail."
        fi
        ok "Internet connection"
    fi
}

# ── System packages (Linux) ─────────────────────────────────────────────────
install_system_packages() {
    step "Installing system packages (this can take a few minutes)..."
    local apt_opts=(-y -q -o Acquire::Retries=3 -o DPkg::Lock::Timeout=300)
    sudo apt-get -q -o Acquire::Retries=3 -o DPkg::Lock::Timeout=300 update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install "${apt_opts[@]}" \
        git curl ca-certificates iw avahi-daemon \
        python3 python3-venv python3-dev python3-pip \
        build-essential cmake libboost-all-dev libcgal-dev
    ok "System packages installed"
}

# ── Python environment ──────────────────────────────────────────────────────
check_python() {
    local py
    py="$(command -v python3 || true)"
    [ -n "$py" ] || die "python3 not found. Install Python 3.10 or newer."
    if ! "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
        die "Python 3.10 or newer is required (found $("$py" -V 2>&1))."
    fi
    ok "$("$py" -V 2>&1)"
}

setup_venv() {
    step "Setting up the Python environment..."
    check_python

    # Recreate the venv if it is missing or broken (e.g. after an OS Python upgrade).
    if [ -x "$VENV_PYTHON" ] && "$VENV_PYTHON" -c 'import sys, pip' >/dev/null 2>&1; then
        ok "Using existing environment at .venv"
    else
        if [ -e "$VENV_DIR" ]; then
            info "Existing .venv is broken; recreating it."
            rm -rf "$VENV_DIR"
        fi
        python3 -m venv "$VENV_DIR"
        ok "Created .venv"
    fi

    local pip_opts=(--retries 5 --timeout 60 --disable-pip-version-check)
    "$VENV_PYTHON" -m pip install "${pip_opts[@]}" --quiet --upgrade pip
    "$VENV_PYTHON" -m pip install "${pip_opts[@]}" -r "${REPO_DIR}/requirements.txt"

    "$VENV_PYTHON" -c "import nicegui, ezdxf, numpy, matplotlib, serial" \
        || die "Python packages installed but cannot be imported. See ${LOG_FILE}."
    ok "Python packages installed"
}

# ── Packaide (optional shape nesting, built from source) ────────────────────
# Failure here never stops setup: the app runs without nesting.
build_packaide() {
    if [ "$REBUILD_NESTING" -eq 0 ] && "$VENV_PYTHON" -c "import packaide" >/dev/null 2>&1; then
        ok "Nesting (packaide) already installed"
        return 0
    fi

    if [ "$IS_MAC" -eq 1 ]; then
        if ! command -v brew >/dev/null 2>&1; then
            warn "Homebrew not found; nesting disabled. Install Homebrew, then: brew install cmake boost cgal"
            return 0
        fi
        brew install cmake boost cgal || { warn "brew install failed; nesting disabled."; return 0; }
    fi

    local tmp src build site so jobs mem_kb
    tmp="$(new_tmpdir)"
    src="${tmp}/Packaide"
    build="${src}/build"

    info "Downloading packaide..."
    git clone --depth=1 --quiet "$PACKAIDE_REPO" "$src" || return 1

    # CGAL compiles are memory hungry: limit parallel jobs to ~1 per 1.5 GB RAM.
    jobs="$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo 2)"
    if [ -r /proc/meminfo ]; then
        mem_kb="$(awk '/MemTotal/ {print $2}' /proc/meminfo)"
        local mem_jobs=$(( mem_kb / 1500000 ))
        if [ "$mem_jobs" -lt 1 ]; then mem_jobs=1; fi
        if [ "$mem_jobs" -lt "$jobs" ]; then jobs=$mem_jobs; fi
    fi

    info "Building packaide with ${jobs} parallel job(s) (can take 10+ minutes on a Pi)..."
    cmake -S "$src" -B "$build" \
          -DCMAKE_BUILD_TYPE=Release \
          -DCMAKE_INSTALL_PREFIX="$("$VENV_PYTHON" -c 'import sys; print(sys.prefix)')" \
          -DPython3_EXECUTABLE="$VENV_PYTHON" \
          -DPYTHON_EXECUTABLE="$VENV_PYTHON" || return 1
    cmake --build "$build" --parallel "$jobs" || return 1

    so="$(find "$build" -name '*.so' | head -n 1)"
    [ -n "$so" ] || { echo "packaide build produced no .so file"; return 1; }

    # The C++ extension is wrapped by the repo's __init__.py as 'packaide'.
    site="$("$VENV_PYTHON" -c 'import site; print(site.getsitepackages()[0])')"
    mkdir -p "${site}/packaide" || return 1
    cp "${src}/python/packaide/__init__.py" "${site}/packaide/" || return 1
    cp "$so" "${site}/packaide/packaide.so" || return 1

    "$VENV_PYTHON" -c "import packaide" || return 1
    ok "Nesting (packaide) installed"
}

# ── Raspberry Pi: hostname ──────────────────────────────────────────────────
configure_hostname() {
    step "Checking hostname..."
    local current target
    current="$(hostname)"
    if [ -n "$REQUESTED_HOSTNAME" ]; then
        target="$REQUESTED_HOSTNAME"
    elif [ "$current" = "raspberrypi" ] || [ "$current" = "localhost" ]; then
        target="$DEFAULT_HOSTNAME"
    else
        ok "Keeping hostname '${current}' (use --hostname NAME to change it)"
        return 0
    fi

    if ! [[ "$target" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]]; then
        die "Invalid hostname '${target}': use letters, digits and hyphens only."
    fi
    if [ "$current" = "$target" ]; then
        ok "Hostname is '${target}'"
        return 0
    fi

    sudo hostnamectl set-hostname "$target"
    # Keep /etc/hosts in step so sudo and local name lookups stay fast.
    if grep -qE '^127\.0\.1\.1[[:space:]]' /etc/hosts; then
        sudo sed -i -E "s/^127\.0\.1\.1[[:space:]].*/127.0.1.1\t${target}/" /etc/hosts
    else
        echo -e "127.0.1.1\t${target}" | sudo tee -a /etc/hosts >/dev/null
    fi
    REBOOT_NEEDED=1
    ok "Hostname changed from '${current}' to '${target}'"
}

# ── Raspberry Pi: GPIO UART for the SKR Pro ─────────────────────────────────
configure_uart() {
    step "Configuring the GPIO UART (${SERIAL_PORT}) for the controller board..."
    if [ -z "$BOOT_DIR" ]; then
        warn "Could not find config.txt/cmdline.txt in /boot/firmware or /boot; configure the UART manually."
        return 0
    fi
    local config="${BOOT_DIR}/config.txt" cmdline="${BOOT_DIR}/cmdline.txt"

    # 1. Remove the Linux serial console from the kernel command line so it
    #    cannot print boot messages or a login prompt onto the Marlin link.
    local current new
    current="$(tr -d '\n' < "$cmdline")"
    new="$(echo "$current" | tr ' ' '\n' \
        | grep -vE '^console=(serial0|serial1|ttyAMA0|ttyS0)(,[0-9]+)?$' \
        | grep -v '^$' | paste -sd' ' -)"
    if [ "$new" != "$current" ]; then
        # Never write a cmdline that would leave the Pi unbootable.
        if ! echo " $new " | grep -q ' root='; then
            die "Refusing to edit ${cmdline}: the result would have no root= entry."
        fi
        [ -f "${cmdline}.fabcnc-bak" ] || sudo cp -p "$cmdline" "${cmdline}.fabcnc-bak"
        echo "$new" | sudo tee "$cmdline" >/dev/null
        REBOOT_NEEDED=1
        ok "Removed serial console from ${cmdline} (backup: cmdline.txt.fabcnc-bak)"
    else
        ok "No serial console on the kernel command line"
    fi

    # 2. Enable the PL011 UART on GPIO14/15. Settings go in one managed block
    #    at the end of config.txt under [all], so they win over earlier lines.
    local block="# --- fabCNC UART (managed by setup.sh) ---
[all]
enable_uart=1"
    if [ "$IS_PI5" -eq 1 ]; then
        # Pi 5: GPIO14/15 UART0 appears as /dev/ttyAMA0 only with this set.
        block="${block}
dtparam=uart0=on"
    else
        # Pi 3/4/Zero 2: give GPIO14/15 the PL011 (/dev/ttyAMA0) instead of Bluetooth.
        block="${block}
dtoverlay=disable-bt"
    fi
    block="${block}
# --- end fabCNC UART ---"

    local existing
    existing="$(sed -n '/^# --- fabCNC UART (managed by setup.sh) ---$/,/^# --- end fabCNC UART ---$/p' "$config")"
    if [ "$existing" != "$block" ]; then
        [ -f "${config}.fabcnc-bak" ] || sudo cp -p "$config" "${config}.fabcnc-bak"
        local tmp
        tmp="$(new_tmpdir)/config.txt"
        sed '/^# --- fabCNC UART (managed by setup.sh) ---$/,/^# --- end fabCNC UART ---$/d' "$config" > "$tmp"
        printf '\n%s\n' "$block" >> "$tmp"
        sudo cp "$tmp" "$config"
        REBOOT_NEEDED=1
        ok "Enabled UART in ${config} (backup: config.txt.fabcnc-bak)"
    else
        ok "UART already enabled in ${config}"
    fi

    # 3. Make sure no login prompt runs on the UART.
    local unit
    for unit in serial-getty@ttyAMA0.service serial-getty@serial0.service; do
        if systemctl is-enabled --quiet "$unit" 2>/dev/null || systemctl is-active --quiet "$unit" 2>/dev/null; then
            sudo systemctl disable --now "$unit" || true
            ok "Disabled ${unit}"
        fi
    done
    if [ "$IS_PI5" -eq 0 ] && systemctl list-unit-files hciuart.service >/dev/null 2>&1; then
        sudo systemctl disable hciuart.service >/dev/null 2>&1 || true
    fi

    # 4. Serial port permission for the service user.
    if id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qx dialout; then
        ok "User '${SERVICE_USER}' is in the dialout group"
    else
        sudo usermod -aG dialout "$SERVICE_USER"
        ok "Added '${SERVICE_USER}' to the dialout group"
    fi
}

# ── wifi-connect (WiFi provisioning hotspot) ────────────────────────────────
install_wifi_connect() {
    step "Installing WiFi provisioning (wifi-connect)..."
    local arch wc_arch
    arch="$(uname -m)"
    case "$arch" in
        aarch64) wc_arch="aarch64-unknown-linux-gnu" ;;
        armv7l)  wc_arch="armv7-unknown-linux-gnueabihf" ;;
        x86_64)  wc_arch="x86_64-unknown-linux-gnu" ;;
        *) warn "Unsupported CPU '${arch}'; skipping wifi-connect."; return 0 ;;
    esac

    # Skip the download when this exact version and UI patch are installed, so
    # in-app updates do not depend on GitHub being reachable.
    local marker="/usr/local/share/wifi-connect/.fabcnc-version" want
    want="${WC_VERSION} $(cksum < "${REPO_DIR}/wifi_portal/patch_ui.py" | awk '{print $1}')"
    if [ -x /usr/local/bin/wifi-connect ] && [ "$(cat "$marker" 2>/dev/null)" = "$want" ]; then
        ok "wifi-connect ${WC_VERSION} already installed"
    else
        local tmp base
        tmp="$(new_tmpdir)"
        base="https://github.com/balena-os/wifi-connect/releases/download/v${WC_VERSION}"
        info "Downloading wifi-connect ${WC_VERSION} (${wc_arch})..."
        if curl -fsSL --retry 3 --max-time 120 "${base}/wifi-connect-${wc_arch}.tar.gz" -o "${tmp}/wc.tar.gz" \
           && curl -fsSL --retry 3 --max-time 120 "${base}/wifi-connect-ui.tar.gz" -o "${tmp}/ui.tar.gz" \
           && tar -xzf "${tmp}/wc.tar.gz" -C "$tmp" \
           && [ -f "${tmp}/wifi-connect" ] \
           && mkdir -p "${tmp}/ui" && tar -xzf "${tmp}/ui.tar.gz" -C "${tmp}/ui" \
           && python3 "${REPO_DIR}/wifi_portal/patch_ui.py" "${tmp}/ui/index.html"; then
            "${SUDO[@]}" install -m 0755 "${tmp}/wifi-connect" /usr/local/bin/wifi-connect
            "${SUDO[@]}" mkdir -p /usr/local/share/wifi-connect/ui
            "${SUDO[@]}" cp -r "${tmp}/ui/." /usr/local/share/wifi-connect/ui/
            echo "$want" | "${SUDO[@]}" tee "$marker" >/dev/null
            ok "wifi-connect ${WC_VERSION} installed"
        elif [ -x /usr/local/bin/wifi-connect ]; then
            warn "Could not download wifi-connect; keeping the version already installed."
        else
            warn "Could not download wifi-connect. The 'fabCNC Setup' WiFi hotspot will not work until setup is re-run with internet."
        fi
    fi

    # wifi-connect requires NetworkManager (the default on Bookworm).
    if ! systemctl is-active --quiet NetworkManager 2>/dev/null; then
        if [ "$MODE" = "post-update" ]; then
            warn "NetworkManager is not running; run ./setup.sh from a terminal to switch to it."
        else
            info "Switching networking to NetworkManager (required by wifi-connect)..."
            if [ -n "${SSH_CONNECTION:-}" ]; then
                warn "Networking is changing; this SSH session may drop. If it does, reconnect and re-run ./setup.sh."
            fi
            sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q network-manager
            sudo systemctl disable dhcpcd 2>/dev/null || true
            sudo systemctl stop dhcpcd 2>/dev/null || true
            sudo systemctl enable NetworkManager
            sudo systemctl start NetworkManager
        fi
    fi

    # Runs before fabcnc; opens the "fabCNC Setup" hotspot if offline.
    write_root_file /etc/systemd/system/wifi-provision.service 0644 <<'WCSVC'
[Unit]
Description=WiFi Provisioning (wifi-connect)
Before=fabcnc.service
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash -c '\
    for i in $(seq 1 15); do \
        if nmcli -t -f STATE g 2>/dev/null | grep -q "^connected"; then \
            echo "Network connected, skipping provisioning."; \
            exit 0; \
        fi; \
        sleep 1; \
    done; \
    echo "No network found, starting WiFi provisioning AP..."; \
    UI_DIRECTORY=/usr/local/share/wifi-connect/ui \
    wifi-connect --portal-ssid "fabCNC Setup"'
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
WCSVC
    "${SUDO[@]}" systemctl daemon-reload
    "${SUDO[@]}" systemctl enable --quiet wifi-provision
    ok "wifi-provision service enabled"
}

# Write stdin to a root-owned file, only touching it when the content changed.
write_root_file() {
    local path=$1 mode=$2 tmp
    tmp="$(new_tmpdir)/content"
    cat > "$tmp"
    if [ -f "$path" ] && cmp -s "$tmp" "$path"; then
        return 0
    fi
    "${SUDO[@]}" install -o root -g root -m "$mode" "$tmp" "$path"
}

# ── WiFi power management ───────────────────────────────────────────────────
# The Pi's WiFi driver can sleep and become unreachable until a hard reboot.
disable_wifi_powersave() {
    step "Disabling WiFi power saving..."
    "${SUDO[@]}" mkdir -p /etc/NetworkManager/conf.d
    write_root_file /etc/NetworkManager/conf.d/wifi-power-save-off.conf 0644 <<'WIFICONF'
[connection]
wifi.powersave = 2
WIFICONF
    local iface
    for iface in $(iw dev 2>/dev/null | awk '/Interface/{print $2}'); do
        "${SUDO[@]}" iw dev "$iface" set power_save off 2>/dev/null || true
    done
    ok "WiFi power saving disabled"
}

# ── fabCNC service, credentials, sudoers ────────────────────────────────────
install_app_service() {
    step "Installing the fabCNC service..."

    # Permanent, machine-unique recovery credential, created exactly once.
    # Only its hash stays on the Pi; the plaintext is shown at the end of setup.
    RECOVERY_CODE="$("$VENV_PYTHON" "${REPO_DIR}/cnc_ui/auth.py" provision-recovery 2>/dev/null || true)"
    if [ -n "$RECOVERY_CODE" ]; then
        ok "Factory recovery code created (shown at the end of setup)"
    elif [ -f "${REPO_DIR}/cnc_ui/recovery_config.json" ]; then
        ok "Factory recovery code already provisioned"
    else
        die "Could not create the factory recovery code (cnc_ui/auth.py provision-recovery failed)."
    fi

    # Session secret and settings live outside the repo; never overwritten.
    if ! "${SUDO[@]}" test -f /etc/fabcnc.env; then
        local secret
        secret="$("$VENV_PYTHON" -c 'import secrets; print(secrets.token_hex(32))')"
        write_root_file /etc/fabcnc.env 0600 <<EOF
FABCNC_APP_PASSWORD=2026
FABCNC_STORAGE_SECRET=${secret}
FABCNC_SECURE_COOKIES=false
FABCNC_SERIAL_PORT=${SERIAL_PORT}
FABCNC_SERIAL_BAUDRATE=115200
EOF
        ok "Created /etc/fabcnc.env (UI password: 2026)"
    else
        ok "Keeping existing /etc/fabcnc.env"
    fi

    write_root_file /etc/systemd/system/fabcnc.service 0644 <<EOF
[Unit]
Description=fabCNC Web Controller
After=network.target wifi-provision.service
Wants=wifi-provision.service

[Service]
Type=simple
User=${SERVICE_USER}
# Serial access even if the login user is not (yet) in dialout.
SupplementaryGroups=dialout
EnvironmentFile=-/etc/fabcnc.env
WorkingDirectory=${REPO_DIR}/cnc_ui
ExecStart=${VENV_PYTHON} ${REPO_DIR}/cnc_ui/main.py
Restart=always
RestartSec=10
# Make the app last to be killed if the Pi runs low on memory.
# Without this the OOM killer may target sshd or NetworkManager instead.
OOMScoreAdjust=-500
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
    "${SUDO[@]}" systemctl daemon-reload
    "${SUDO[@]}" systemctl enable --quiet fabcnc
    ok "fabcnc service enabled (starts on boot)"

    # Root-owned helper so the app can reset WiFi without broad privileges.
    "${SUDO[@]}" install -o root -g root -m 0755 \
        "${REPO_DIR}/scripts/forget_wifi_and_reboot.sh" /usr/local/sbin/fabcnc-forget-wifi

    # Narrow passwordless sudo for in-app restart / reboot / WiFi reset.
    # Validated with visudo first: a broken sudoers file would lock out sudo.
    local tmp
    tmp="$(new_tmpdir)/fabcnc-restart"
    echo "${SERVICE_USER} ALL=(ALL) NOPASSWD: /bin/systemctl restart fabcnc.service, /usr/bin/systemctl restart fabcnc.service, /sbin/reboot, /usr/local/sbin/fabcnc-forget-wifi" > "$tmp"
    if "${SUDO[@]}" visudo -cqf "$tmp"; then
        "${SUDO[@]}" install -o root -g root -m 0440 "$tmp" /etc/sudoers.d/fabcnc-restart
        ok "Sudoers rule installed (restart / reboot / WiFi reset)"
    else
        warn "Generated sudoers rule failed validation; in-app restart/reboot may not work."
    fi
}

# ── Verification ────────────────────────────────────────────────────────────
CHECK_FAILS=0
check_item() {  # check_item "label" command...
    local label=$1; shift
    if "$@" >/dev/null 2>&1; then
        echo "    ${C_GREEN}✓${C_RESET} ${label}"
    else
        echo "    ${C_RED}✗${C_RESET} ${label}"
        CHECK_FAILS=$((CHECK_FAILS + 1))
    fi
}

no_serial_console() { [ -n "$BOOT_DIR" ] && ! grep -qE 'console=(serial0|serial1|ttyAMA0|ttyS0)' "${BOOT_DIR}/cmdline.txt"; }
uart_in_config() {
    [ -n "$BOOT_DIR" ] || return 1
    grep -qx 'enable_uart=1' "${BOOT_DIR}/config.txt" || return 1
    if [ "$IS_PI5" -eq 1 ]; then grep -qx 'dtparam=uart0=on' "${BOOT_DIR}/config.txt"; fi
}
no_getty_on_uart() { ! systemctl is-active --quiet serial-getty@ttyAMA0.service; }
in_dialout() { id -nG "$SERVICE_USER" | tr ' ' '\n' | grep -qx dialout; }

verify() {
    step "Verifying the installation..."
    CHECK_FAILS=0
    check_item "Python environment and packages" "$VENV_PYTHON" -c "import nicegui, ezdxf, numpy, matplotlib, serial"
    if "$VENV_PYTHON" -c "import packaide" >/dev/null 2>&1; then
        ok "Nesting (packaide)"
    else
        echo "    ${C_YELLOW}-${C_RESET} Nesting (packaide) not available — optional; re-run with --rebuild-nesting to retry"
    fi

    if [ "$IS_LINUX" -eq 1 ] && [ "$HAS_SYSTEMD" -eq 1 ]; then
        check_item "fabcnc service enabled" systemctl is-enabled --quiet fabcnc
        check_item "wifi-provision service enabled" systemctl is-enabled --quiet wifi-provision
        check_item "Settings file /etc/fabcnc.env" test -f /etc/fabcnc.env
        check_item "Factory recovery code provisioned" test -f "${REPO_DIR}/cnc_ui/recovery_config.json"
    fi

    if [ "$IS_PI" -eq 1 ]; then
        check_item "UART enabled in config.txt" uart_in_config
        check_item "No serial console on the UART (cmdline.txt)" no_serial_console
        check_item "No login prompt running on ${SERIAL_PORT}" no_getty_on_uart
        check_item "User '${SERVICE_USER}' in dialout group" in_dialout
        if [ "$REBOOT_NEEDED" -eq 1 ]; then
            echo "    ${C_YELLOW}-${C_RESET} ${SERIAL_PORT} will be checked after the reboot (run ./setup.sh --check)"
        else
            check_item "${SERIAL_PORT} exists" test -c "$SERIAL_PORT"
        fi
    fi
}

# ── Summary ─────────────────────────────────────────────────────────────────
# Printed to fd 3 only, so the plaintext never lands in setup.log.
show_recovery_code() {
    [ -n "$RECOVERY_CODE" ] || return 0
    {
        echo ""
        echo "    ============================================================"
        echo "    ${C_BOLD}FACTORY RECOVERY CODE: ${RECOVERY_CODE}${C_RESET}"
        echo "    Write this on the machine's recovery label NOW."
        echo "    It is shown only once and cannot be recovered later."
        echo "    ============================================================"
    } >&3
    echo "    (factory recovery code shown on screen; deliberately not logged)"
}

summary() {
    echo ""
    echo "---------------------------------------------------------------------"
    if [ "$CHECK_FAILS" -eq 0 ]; then
        echo "${C_GREEN}${C_BOLD}fabCNC setup complete.${C_RESET}"
    else
        echo "${C_RED}${C_BOLD}fabCNC setup finished with ${CHECK_FAILS} failed check(s) above.${C_RESET}"
    fi

    if [ ${#WARNINGS[@]} -gt 0 ]; then
        echo ""
        echo "Warnings:"
        local w
        for w in "${WARNINGS[@]}"; do echo "  ${C_YELLOW}!${C_RESET} $w"; done
    fi

    if [ "$IS_LINUX" -eq 1 ] && [ "$HAS_SYSTEMD" -eq 1 ]; then
        echo ""
        echo "Open the app:   http://$(hostname).local:8080   (password 2026 unless changed)"
        echo "App logs:       journalctl -u fabcnc -f"
        echo "Re-check:       ./setup.sh --check"
    else
        echo ""
        echo "Run the app:    cd cnc_ui && ../.venv/bin/python3 main.py"
    fi

    show_recovery_code
    echo ""
    echo "Before cutting: complete docs/HARDWARE_VALIDATION.md on this machine."
    echo "---------------------------------------------------------------------"
}

finish_full_install() {
    if [ "$REBOOT_NEEDED" -eq 1 ]; then
        echo ""
        echo "${C_BOLD}A reboot is required to apply the UART/hostname changes.${C_RESET}"
        local answer="n"
        if [ "$AUTO_REBOOT" -eq 1 ]; then
            answer="y"
        elif [ -t 0 ]; then
            if [ -n "$RECOVERY_CODE" ]; then
                read -r -p "Recovery code written down and machine NOT cutting? Reboot now? [y/N] " answer || answer="n"
            else
                read -r -p "Machine NOT cutting? Reboot now? [Y/n] " answer || answer="n"
                if [ -z "$answer" ]; then answer="y"; fi
            fi
        fi
        case "$answer" in
            y|Y|yes|YES) echo "Rebooting..."; sudo reboot ;;
            *) echo "Reboot later with: sudo reboot   (then run ./setup.sh --check)" ;;
        esac
    elif systemctl is-active --quiet fabcnc; then
        # Restarting mid-job would drop the app's view of a running SD print.
        local answer="n"
        if [ -t 0 ]; then
            read -r -p "fabcnc is running. Restart it now to apply changes? Make sure the machine is NOT cutting. [y/N] " answer || answer="n"
        fi
        case "$answer" in
            y|Y|yes|YES) sudo systemctl restart fabcnc; ok "fabcnc service restarted" ;;
            *) echo "Not restarted. Apply later (machine idle) with: sudo systemctl restart fabcnc" ;;
        esac
    else
        sudo systemctl start fabcnc
        ok "fabcnc service started"
    fi
}

# ── Main ────────────────────────────────────────────────────────────────────
case "$MODE" in
    check)
        verify
        summary
        exit $(( CHECK_FAILS > 0 ? 1 : 0 ))
        ;;

    post-update)
        # Called by the running app after 'git reset --hard origin/main'.
        # Refresh Python deps and system integration only. Never prompt,
        # never edit boot config, never restart: the app restarts itself.
        [ "$(id -u)" -ne 0 ] || die "post-update must not run as root."
        if [ -x "$VENV_PYTHON" ]; then
            "$VENV_PYTHON" -m pip install --quiet --retries 3 --timeout 30 --disable-pip-version-check \
                -r "${REPO_DIR}/requirements.txt" \
                || warn "Could not refresh Python packages; keeping the installed versions."
        fi
        if [ "$IS_LINUX" -eq 1 ] && [ "$HAS_SYSTEMD" -eq 1 ]; then
            sudo -n true 2>/dev/null || die "Passwordless sudo is unavailable; run ./setup.sh from a terminal."
            install_wifi_connect
            disable_wifi_powersave
            install_app_service
            show_recovery_code
        fi
        echo "Post-update setup complete."
        ;;

    full)
        preflight
        if [ "$IS_LINUX" -eq 1 ]; then install_system_packages; fi
        setup_venv
        step "Installing shape nesting (optional)..."
        build_packaide || warn "Nesting (packaide) failed to build; the app works without it. Details in setup.log."
        if [ "$IS_PI" -eq 1 ]; then
            configure_hostname
            configure_uart
        fi
        if [ "$IS_LINUX" -eq 1 ] && [ "$HAS_SYSTEMD" -eq 1 ]; then
            install_wifi_connect
            disable_wifi_powersave
            install_app_service
        fi
        verify
        summary
        if [ "$IS_LINUX" -eq 1 ] && [ "$HAS_SYSTEMD" -eq 1 ]; then finish_full_install; fi
        ;;
esac
