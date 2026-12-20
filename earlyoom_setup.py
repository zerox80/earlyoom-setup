#!/usr/bin/env python3
"""
earlyoom_setup.py – richtet earlyoom EINMAL sauber ein (plus zram-Swap).

Danach läuft earlyoom als System-Dienst im Hintergrund und startet bei jedem
Boot automatisch. Du musst nie wieder etwas öffnen oder starten.
Dazu kommt zram: komprimierter Swap im RAM, damit earlyoom seltener eingreifen muss.

  python3 earlyoom_setup.py             einrichten (fragt per sudo nach dem Passwort)
  python3 earlyoom_setup.py --dry-run   nur zeigen, was passieren würde
  python3 earlyoom_setup.py --status    prüfen, ob alles läuft
  python3 earlyoom_setup.py --revert    alles rückgängig machen

Nach dem Einrichten liegt eine Kopie unter /usr/local/bin/earlyoom-setup,
also geht auch einfach:  earlyoom-setup --status
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import pty
import re
import select
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter

GIB = 1024 ** 3

UNIT = "earlyoom.service"
SYSTEMCTL = ["systemctl"]
JOURNALCTL = ["journalctl"]
DROPIN_DIR = "/etc/systemd/system/earlyoom.service.d"
# "zz-" sortiert hinter override.conf & Co. → unsere Einstellung gewinnt immer
DROPIN_NAME = "zz-earlyoom-setup.conf"
DISABLED_SUFFIX = ".disabled-by-earlyoom-setup"
STATE_DIR = "/var/lib/earlyoom-setup"
OPENRC_CONF = "/etc/conf.d/earlyoom"
OPENRC_PIDFILE = "/run/earlyoom.pid"
INSTALL_COPY = "/usr/local/bin/earlyoom-setup"
OOMD_UNITS = ("systemd-oomd.socket", "systemd-oomd.service")
MARKER = "# Verwaltet von earlyoom_setup.py"

# zram: komprimierter Swap im RAM, eingerichtet über systemds zram-generator
ZRAM_CONF = "/etc/systemd/zram-generator.conf"
ZRAM_VENDOR_CONFS = ("/usr/lib/systemd/zram-generator.conf", "/usr/local/lib/systemd/zram-generator.conf",
                     "/run/systemd/zram-generator.conf")
ZRAM_GENERATORS = ("/usr/lib/systemd/system-generators/zram-generator",
                   "/lib/systemd/system-generators/zram-generator")
ZRAM_DEV = "zram0"
ZRAM_SWAP_UNIT = "dev-zram0.swap"
ZRAM_SETUP_UNIT = "systemd-zram-setup@zram0.service"
ZRAM_DEFAULT_PCT = 100  # zram-Größe in % vom RAM; wird bei jedem Boot neu ausgerechnet
SYSCTL_FILE = "/etc/sysctl.d/zz-earlyoom-setup-zram.conf"  # "zz-" → wird als Letztes geladen
# Für Swap im RAM üblich (ArchWiki, Pop!_OS): Auslagern ist billig → lieber packen als
# Dateicache verwerfen, und beim Zurückholen keine Nachbarseiten mitlesen.
ZRAM_SYSCTL = {"vm.swappiness": "180", "vm.page-cluster": "0",
               "vm.watermark_boost_factor": "0", "vm.watermark_scale_factor": "125"}
ZSWAP_PARAM = "/sys/module/zswap/parameters/enabled"
ZSWAP_TMPFILES = "/etc/tmpfiles.d/earlyoom-setup-zswap.conf"

# earlyoom vergleicht die Regex mit /proc/<pid>/comm – das ist auf 15 Zeichen
# gekürzt, deshalb z.B. "gnome-session-b".
# Browser-Tabs stehen absichtlich NICHT drin: Chrome stuft Hintergrund-Tabs selbst schon
# hoch ein (oom_score_adj bis 1000). Mit Extra-Vorrang hat earlyoom bei einem echten
# Speicherfresser erst alle Tabs abgeschossen (je ~80 MiB) statt den Verursacher.
DEFAULT_PREFER = "^(cc1|cc1plus|cc1obj|rustc|lto1|ld|ld.bfd|ld.gold|ld.lld|ld.mold)$"
DEFAULT_AVOID = (
    "^(init|systemd|systemd-journal|systemd-logind|systemd-udevd|dbus-daemon|dbus-broker"
    "|dbus-broker-lau|polkitd|NetworkManager|sshd|gdm|gdm-wayland-ses|gdm-x-session"
    "|gnome-shell|gnome-session-b|Xwayland|Xorg|kwin_wayland|kwin_x11|plasmashell"
    "|ksmserver|sddm|lightdm|sway|Hyprland|pipewire|pipewire-pulse|wireplumber|pulseaudio)$"
)

PKG_MANAGERS = [
    ("emerge", ["emerge", "--noreplace", "--quiet-build"],
     {"earlyoom": "sys-apps/earlyoom", "zram": "sys-apps/zram-generator"}),
    ("apt-get", ["apt-get", "install", "-y"], {"earlyoom": "earlyoom", "zram": "systemd-zram-generator"}),
    ("dnf", ["dnf", "install", "-y"], {"earlyoom": "earlyoom", "zram": "zram-generator"}),
    ("pacman", ["pacman", "-S", "--needed", "--noconfirm"], {"earlyoom": "earlyoom", "zram": "zram-generator"}),
    ("zypper", ["zypper", "--non-interactive", "install"], {"earlyoom": "earlyoom", "zram": "zram-generator"}),
]

# ───────────────────────────── Ausgabe ──────────────────────────────

_TTY = sys.stdout.isatty()


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def info(msg: str) -> None:
    print(_c("36", "→ ") + msg)


def ok(msg: str) -> None:
    print(_c("32", "✓ ") + msg)


def warn(msg: str) -> None:
    print(_c("33", "! ") + msg)


def head(msg: str) -> None:
    print("\n" + _c("1", msg))


class SetupError(Exception):
    pass


# ───────────────────────────── Helfer ───────────────────────────────

def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, text=True, capture_output=True)
    if check and r.returncode != 0:
        raise SetupError(f"'{shlex.join(cmd)}' fehlgeschlagen:\n{(r.stderr or r.stdout).strip()}")
    return r


def out(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, text=True, capture_output=True).stdout.strip()
    except OSError:
        return ""


def read_file(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def write_file(path: str, text: str, mode: int = 0o644) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)  # z.B. /etc/sysctl.d fehlt auf manchen Systemen
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def remove(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def dropin_path() -> str:
    return os.path.join(DROPIN_DIR, DROPIN_NAME)


def state_file() -> str:
    return os.path.join(STATE_DIR, "state.json")


def load_state() -> dict | None:
    text = read_file(state_file())
    return json.loads(text) if text else None


def save_state(state: dict) -> None:
    os.makedirs(STATE_DIR, exist_ok=True)
    write_file(state_file(), json.dumps(state, indent=2) + "\n", 0o600)


def new_state(init: str) -> dict:
    return {"version": 1, "init": init, "created": dt.datetime.now().isoformat(timespec="seconds"),
            "moved_dropins": [], "oomd": None, "openrc_conf": None, "earlyoom_before": None, "zram": None}


def fmt_pct(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def fmt_size(b: float) -> str:
    return f"{b / GIB:.1f} GiB"


def read_meminfo() -> dict[str, int]:
    info_ = {}
    with open("/proc/meminfo") as f:
        for line in f:
            key, val = line.split(":", 1)
            info_[key] = int(val.split()[0]) * 1024
    return info_


def detect_init() -> str | None:
    if os.path.isdir("/run/systemd/system"):
        return "systemd"
    if shutil.which("openrc-run") or os.path.exists("/sbin/openrc-run"):
        return "openrc"
    return None


def ensure_root() -> None:
    if os.geteuid() == 0:
        return
    if not shutil.which("sudo") or not os.path.isfile(os.path.abspath(__file__)):
        raise SetupError("Bitte als root ausführen: sudo python3 earlyoom_setup.py")
    info("Brauche root-Rechte – starte mit sudo neu …")
    os.execvp("sudo", ["sudo", sys.executable, os.path.abspath(__file__), *sys.argv[1:]])


def read_cmdline(pid: str | int | None) -> list[str] | None:
    if not pid or str(pid) == "0":
        return None
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [x.decode(errors="replace") for x in f.read().split(b"\0") if x]
    except OSError:
        return None


def unit_state(unit: str) -> dict[str, str]:
    return {
        "load": out([*SYSTEMCTL, "show", "-p", "LoadState", "--value", unit]),
        "enabled": out([*SYSTEMCTL, "is-enabled", unit]) or "unknown",
        "active": out([*SYSTEMCTL, "is-active", unit]) or "unknown",
    }


def opt_value(argv: list[str], opt: str) -> str | None:
    for i, a in enumerate(argv[:-1]):
        if a == opt:
            return argv[i + 1]
    return None


# ─────────────────────── earlyoom-spezifisch ────────────────────────

def earlyoom_version(binary: str) -> str:
    try:
        r = subprocess.run([binary, "-v"], text=True, capture_output=True)  # v1.7 schreibt auf stderr
    except OSError:
        return "earlyoom (fehlt)"
    lines = (r.stdout + r.stderr).strip().splitlines()
    return lines[0] if lines else "earlyoom (Version unbekannt)"


def install_pkg(what: str) -> None:
    for tool, cmd, names in PKG_MANAGERS:
        if shutil.which(tool):
            full = [*cmd, names[what]]
            info(f"{names[what]} fehlt – installiere: {shlex.join(full)}")
            if subprocess.run(full).returncode != 0:
                raise SetupError(f"Installation von {names[what]} fehlgeschlagen.")
            return
    raise SetupError(f"Kein bekannter Paketmanager gefunden – bitte {what} von Hand installieren.")


def install_earlyoom(init: str) -> str:
    install_pkg("earlyoom")
    binary = shutil.which("earlyoom")
    if not binary:
        raise SetupError("Konnte earlyoom nicht installieren – bitte mit dem Paketmanager nachinstallieren.")
    if init == "systemd":
        run([*SYSTEMCTL, "daemon-reload"], check=False)
    return binary


def compute_thresholds(a: argparse.Namespace, mem_total: int, zram_only: bool) -> dict[str, float]:
    term = float(a.buffer)
    if a.cap_gib:
        term = min(term, a.cap_gib * GIB / mem_total * 100)
    kill = float(a.kill) if a.kill is not None else term / 2
    if a.swap is not None:
        sterm, skill = float(a.swap), float(a.swap) / 2
    elif zram_only:
        # zram liegt selbst im RAM. "RAM knapp UND zram fast voll" heißt: der RAM ist längst
        # bei 0 und alles friert ein, bevor earlyoom eingreift. Darum zählt hier nur der RAM
        # (Swap-Bedingung 100 % = immer erfüllt); was zram belegt, steckt schon in MemAvailable.
        sterm, skill = 100.0, 100.0
    else:
        sterm = float(a.buffer)
        skill = sterm / 2
    if not 0 < kill < term:
        raise SetupError(f"--kill ({fmt_pct(kill)} %) muss kleiner als der Puffer ({fmt_pct(term)} %) sein.")
    return {k: round(v, 2) for k, v in dict(term=term, kill=kill, sterm=sterm, skill=skill).items()}


def build_args(th: dict[str, float], a: argparse.Namespace, init: str) -> list[str]:
    args = [
        "-m", f"{fmt_pct(th['term'])},{fmt_pct(th['kill'])}",
        "-s", f"{fmt_pct(th['sterm'])},{fmt_pct(th['skill'])}",
        "-r", "3600",  # stündlich eine Statuszeile ins Log statt jede Sekunde
    ]
    if not a.no_prefer and a.prefer:
        args += ["--prefer", a.prefer]
    if not a.no_avoid and a.avoid:
        args += ["--avoid", a.avoid]
    if shutil.which("systembus-notify"):
        args.append("-n")  # Desktop-Benachrichtigung, wenn etwas gekillt wurde
    if init == "openrc":
        args.append("-p")  # unter OpenRC läuft earlyoom als root → eigene Priorität hochsetzen
    return args


def preflight(binary: str, args: list[str], timeout: float = 4.0) -> tuple[bool, str]:
    """earlyoom kurz im --dryrun starten und prüfen, ob es die Argumente akzeptiert."""
    master, slave = pty.openpty()  # pty → earlyoom puffert seine Ausgabe nicht
    p = subprocess.Popen([binary, "--dryrun", *args, "-r", "0"], stdin=subprocess.DEVNULL,
                         stdout=slave, stderr=slave, close_fds=True)
    os.close(slave)
    buf = b""
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                tail = buf.split(b"SIGKILL when", 1)
                if len(tail) == 2 and b"\n" in tail[1]:
                    break
            elif p.poll() is not None:
                break
    finally:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        os.close(master)
    text = buf.decode(errors="replace").replace("\r", "")
    return "SIGKILL when" in text, text


def scan_processes(prefer: str | None, avoid: str | None) -> tuple[Counter, Counter]:
    pref, avo = Counter(), Counter()
    rp = re.compile(prefer) if prefer else None
    ra = re.compile(avoid) if avoid else None
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        comm = read_file(f"/proc/{pid}/comm")
        if not comm or not read_file(f"/proc/{pid}/cmdline"):  # Kernel-Threads überspringen
            continue
        comm = comm.rstrip("\n")
        if rp and rp.search(comm):
            pref[comm] += 1
        if ra and ra.search(comm):
            avo[comm] += 1
    return pref, avo


def fmt_counter(c: Counter) -> str:
    if not c:
        return "(gerade keiner aktiv)"
    return ", ".join(f"{k} ×{n}" if n > 1 else k for k, n in c.most_common())


def systemd_quote(arg: str) -> str:
    s = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return s if re.fullmatch(r"[\w@+=:,./-]+", s) else f'"{s}"'


def render_dropin(binary: str, args: list[str], mem_total: int, swap_total: int) -> str:
    cmd = " ".join(systemd_quote(x) for x in [binary, *args])
    return f"""\
# Verwaltet von earlyoom_setup.py – nicht von Hand ändern, sondern Skript neu ausführen.
# Erstellt {dt.datetime.now():%Y-%m-%d %H:%M} für {fmt_size(mem_total)} RAM und {fmt_size(swap_total)} Swap.
# Rückgängig machen: sudo earlyoom-setup --revert

[Unit]
# Nie aufgeben, den Dienst neu zu starten
StartLimitIntervalSec=0

[Service]
ExecStart=
ExecStart={cmd}
Restart=always
RestartSec=2
# earlyoom soll unter Last immer CPU bekommen und selbst nie gekillt werden
Nice=-20
OOMScoreAdjust=-100
"""


def render_openrc_conf(args: list[str]) -> str:
    return f"""\
# Verwaltet von earlyoom_setup.py – nicht von Hand ändern, sondern Skript neu ausführen.
# Rückgängig machen: sudo earlyoom-setup --revert
EARLYOOM_ARGS={shlex.quote(shlex.join(args))}
"""


def conflicting_dropins() -> list[str]:
    """Andere Drop-ins, die ebenfalls ExecStart setzen (z.B. ein altes override.conf)."""
    paths = set(out([*SYSTEMCTL, "show", "-p", "DropInPaths", "--value", UNIT]).split())
    paths |= set(glob.glob(os.path.join(DROPIN_DIR, "*.conf")))
    found = []
    for p in sorted(paths):
        if os.path.basename(p) == DROPIN_NAME:
            continue
        text = read_file(p)
        if text and re.search(r"^\s*ExecStart\s*=", text, re.M):
            found.append(p)
    return found


def running_argv() -> list[str] | None:
    if detect_init() == "openrc":
        pid = (read_file(OPENRC_PIDFILE) or "").strip()
    else:
        pid = out([*SYSTEMCTL, "show", "-p", "MainPID", "--value", UNIT])
    return read_cmdline(pid)


def wait_for_args(expected: list[str], timeout: float = 10.0) -> tuple[bool, list[str] | None]:
    """Wartet, bis der Dienst mit genau diesen Argumenten läuft – und stabil bleibt."""
    deadline = time.monotonic() + timeout
    argv = None
    while time.monotonic() < deadline:
        argv = running_argv()
        if argv and argv[1:] == expected:
            time.sleep(1.5)
            argv = running_argv()
            if argv and argv[1:] == expected:
                return True, argv
        time.sleep(0.3)
    return False, argv


def journal_lines(n: int = 20) -> list[str]:
    inv = out([*SYSTEMCTL, "show", "-p", "InvocationID", "--value", UNIT])
    if not inv:
        return []
    text = out([*JOURNALCTL, f"_SYSTEMD_INVOCATION_ID={inv}", "-o", "cat", "--no-pager", "-n", str(n)])
    return [ln for ln in text.splitlines() if ln and not ln.startswith("-- ")]


# ─────────────────────────── systemd-oomd ───────────────────────────

def oomd_installed() -> bool:
    return unit_state("systemd-oomd.service")["load"] not in ("", "not-found")


def disable_oomd(state: dict, undo: list) -> None:
    if not oomd_installed():
        return
    before = {u: unit_state(u) for u in OOMD_UNITS}
    svc = before["systemd-oomd.service"]
    if svc["enabled"] == "masked" and svc["active"] != "active":
        ok("systemd-oomd ist bereits aus.")
        return
    if state.get("oomd") is None:
        state["oomd"] = before
    present = [u for u, s in before.items() if s["load"] not in ("", "not-found")]
    run([*SYSTEMCTL, "disable", "--now", *present], check=False)
    run([*SYSTEMCTL, "mask", "systemd-oomd.service"])
    undo.append(lambda: restore_oomd(before))
    ok("systemd-oomd abgeschaltet (zwei OOM-Killer gleichzeitig kommen sich in die Quere).")


def restore_oomd(before: dict) -> None:
    run([*SYSTEMCTL, "unmask", "systemd-oomd.service"], check=False)
    for u, s in before.items():
        if s.get("load") in ("", "not-found"):
            continue
        if s.get("enabled") == "enabled":
            run([*SYSTEMCTL, "enable", u], check=False)
        elif s.get("enabled") == "masked":
            run([*SYSTEMCTL, "mask", u], check=False)
    for u, s in before.items():
        if s.get("active") == "active":
            run([*SYSTEMCTL, "start", u], check=False)


# ─────────────────────────────── zram ───────────────────────────────

def swap_entries() -> list[dict]:
    """Aktive Swaps aus /proc/swaps (Größen in Byte)."""
    found = []
    for line in (read_file("/proc/swaps") or "").splitlines()[1:]:
        f = line.split()
        if len(f) >= 4:
            found.append({"dev": f[0], "size": int(f[2]) * 1024, "used": int(f[3]) * 1024})
    return found


def zram_swaps() -> list[dict]:
    return [s for s in swap_entries() if s["dev"].startswith("/dev/zram")]


def zram0_active() -> bool:
    return any(s["dev"] == f"/dev/{ZRAM_DEV}" for s in zram_swaps())


def disk_swap_active() -> bool:
    return any(not s["dev"].startswith("/dev/zram") for s in swap_entries())


def zram_generator_installed() -> bool:
    return any(os.path.exists(p) for p in ZRAM_GENERATORS)


def kernel_has_zram() -> bool:
    if os.path.exists("/sys/module/zram") or os.path.exists("/sys/class/zram-control"):
        return True
    try:
        return subprocess.run(["modprobe", "-n", "-q", "zram"], capture_output=True).returncode == 0
    except OSError:
        return False


def modprobe_zram() -> None:
    try:
        subprocess.run(["modprobe", "zram"], capture_output=True)
    except OSError:
        pass


def zram_size(mem_total: int, pct: float) -> int:
    return int(mem_total * pct / 100)


def zram_used(dev: str = f"/dev/{ZRAM_DEV}") -> int:
    """Wie viel (ungepackt) gerade in diesem zram liegt."""
    return next((s["used"] for s in zram_swaps() if s["dev"] == dev), 0)


def zram_algorithms(dev: str = ZRAM_DEV) -> list[str]:
    """Was der Kernel zum Packen anbietet; das aktive steht in [eckigen Klammern]."""
    return (read_file(f"/sys/block/{dev}/comp_algorithm") or "").split()


def pick_algorithm() -> str | None:
    have = [x.strip("[]") for x in zram_algorithms()]
    return next((alg for alg in ("zstd", "lz4", "lzo-rle") if alg in have), None)


def zram_plan(a: argparse.Namespace, init: str) -> tuple[str, str]:
    """('setup' | 'ours' | 'skip', Grund fürs Überspringen)"""
    if a.no_zram:
        return "skip", "wird nicht angefasst (--no-zram)"
    if init != "systemd":
        return "skip", "unter OpenRC nicht automatisch (dafür gibt es z.B. sys-block/zram-init)"
    conf = read_file(ZRAM_CONF)
    if conf is not None:
        if conf.startswith(MARKER):
            return "ours", ""
        return "skip", f"{ZRAM_CONF} gibt es schon (nicht von diesem Skript) – bleibt, wie es ist"
    if zram_swaps():
        return "skip", "läuft schon (nicht von diesem Skript) – bleibt, wie es ist"
    vendor = next((p for p in ZRAM_VENDOR_CONFS if os.path.exists(p)), None)
    if vendor:
        return "skip", f"ist über {vendor} schon vorgesehen – bleibt, wie es ist"
    if not kernel_has_zram():
        return "skip", "der Kernel kann kein zram – übersprungen"
    return "setup", ""


def render_zram_conf(alg: str | None, pct: float) -> str:
    alg_line = f"compression-algorithm = {alg}\n" if alg else ""
    size = "ram" if pct == 100 else f"ram * {fmt_pct(pct)} / 100"
    return f"""\
{MARKER} – nicht von Hand ändern, sondern Skript neu ausführen.
# Rückgängig machen: sudo earlyoom-setup --revert
#
# Komprimierter Swap im RAM: Was gerade nicht gebraucht wird, wird gepackt
# (meist auf ein Drittel), bevor earlyoom Programme beenden muss.

[{ZRAM_DEV}]
# {fmt_pct(pct)} % vom RAM – wird bei jedem Boot neu ausgerechnet, passt also auf jeden Rechner.
# Das ist nur die Obergrenze: zram braucht nur so viel RAM, wie gerade gepackt drinliegt.
zram-size = {size}
{alg_line}swap-priority = 100
"""


def render_sysctl() -> str:
    lines = "".join(f"{k} = {v}\n" for k, v in ZRAM_SYSCTL.items())
    return f"""\
{MARKER} – gehört zum zram-Swap.
# Rückgängig machen: sudo earlyoom-setup --revert
#
# Swap im RAM ist billig: lieber Ungenutztes packen als Dateicache verwerfen,
# und beim Zurückholen keine Nachbarseiten mitlesen (bringt nur bei Festplatten was).
{lines}"""


def sysctl_path(key: str) -> str:
    return "/proc/sys/" + key.replace(".", "/")


def sysctl_get(key: str) -> str | None:
    return (read_file(sysctl_path(key)) or "").strip() or None


def write_sys(path: str, val: str) -> None:
    """Wert in /proc/sys bzw. /sys schreiben (kein atomares Ersetzen möglich)."""
    with open(path, "w") as f:
        f.write(val)


def sysctl_set(key: str, val: str) -> None:
    write_sys(sysctl_path(key), val)


def restore_sysctl(before: dict) -> None:
    for k, v in before.items():
        if v is not None:
            try:
                sysctl_set(k, v)
            except OSError as e:
                warn(f"Konnte {k} nicht zurücksetzen: {e}")


def stop_zram() -> bool:
    """swapoff + zram-Gerät zurücksetzen. Klappt nicht, wenn der RAM zu voll ist."""
    run([*SYSTEMCTL, "stop", ZRAM_SWAP_UNIT, ZRAM_SETUP_UNIT], check=False)
    return not zram0_active()


def wait_for_zram(timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if zram0_active():
            return True
        time.sleep(0.3)
    return False


def apply_zram(mem_total: int, pct: float) -> None:
    """Richtet zram ein. Geht etwas schief, wird nur der zram-Teil zurückgedreht
    und earlyoom trotzdem eingerichtet – earlyoom ist das Wichtigere."""
    state = load_state() or new_state("systemd")
    z = state.get("zram") or {}
    undo: list = []
    try:
        if not zram_generator_installed():
            install_pkg("zram")
            if not zram_generator_installed():
                raise SetupError("zram-generator ist nach der Installation nicht zu finden.")
            z["installed_pkg"] = True
        modprobe_zram()
        alg = pick_algorithm()

        was_active = zram0_active()
        # beim Rollback als Letztes: altes zram wieder starten, falls es dieser Lauf gestoppt hat
        undo.append(lambda: was_active and not zram0_active() and run([*SYSTEMCTL, "start", ZRAM_SWAP_UNIT], check=False))
        undo.append(lambda: run([*SYSTEMCTL, "daemon-reload"], check=False))
        old = read_file(ZRAM_CONF)
        new = render_zram_conf(alg, pct)
        if old != new:
            write_file(ZRAM_CONF, new)
            undo.append(lambda: write_file(ZRAM_CONF, old) if old is not None else remove(ZRAM_CONF))
            ok(f"Konfiguration geschrieben: {ZRAM_CONF}")
        run([*SYSTEMCTL, "daemon-reload"])

        restart = False
        if was_active and old != new:
            # Neue Größe geht nur mit swapoff → alles kommt kurz zurück in den RAM. Nur, wenn genug Platz ist.
            if zram_used() < read_meminfo()["MemAvailable"] / 2:
                info("zram-Einstellung geändert – starte zram mit der neuen Einstellung neu …")
                if not stop_zram():
                    raise SetupError("Konnte das laufende zram nicht stoppen.")
                restart = True
            else:
                warn("zram ist gerade gut gefüllt – die neue Einstellung greift nach dem nächsten Neustart.")
        if was_active and not restart:
            if old == new:
                ok("zram läuft schon.")
        else:
            undo.append(stop_zram)
            run([*SYSTEMCTL, "start", ZRAM_SWAP_UNIT])
            if not wait_for_zram():
                raise SetupError(f"zram ist nicht als Swap aktiv geworden ({ZRAM_SWAP_UNIT}).")
            ok(f"zram läuft: {fmt_size(zram_size(mem_total, pct))} komprimierter Swap ({fmt_pct(pct)} % vom RAM)"
               f", {alg or 'Standard-Algorithmus des Kernels'}, startet bei jedem Boot mit.")

        if disk_swap_active():
            info("Es gibt zusätzlich Swap auf der Platte – die Swap-Einstellungen des Kernels bleiben, wie sie sind.")
        else:
            before = {k: sysctl_get(k) for k in ZRAM_SYSCTL}
            old_sysctl = read_file(SYSCTL_FILE)
            write_file(SYSCTL_FILE, render_sysctl())
            undo.append(lambda: write_file(SYSCTL_FILE, old_sysctl) if old_sysctl is not None else remove(SYSCTL_FILE))
            undo.append(lambda: restore_sysctl(before))
            for k, v in ZRAM_SYSCTL.items():
                sysctl_set(k, v)
            z.setdefault("sysctl_before", before)  # beim zweiten Lauf den Ursprungszustand behalten
            ok("Kernel auf Swap im RAM eingestellt: " + ", ".join(f"{k.split('.')[1]}={v}" for k, v in ZRAM_SYSCTL.items()))

        if (read_file(ZSWAP_PARAM) or "").strip() == "Y":
            write_file(ZSWAP_TMPFILES, f"{MARKER}\nw {ZSWAP_PARAM} - - - - N\n")
            undo.append(lambda: remove(ZSWAP_TMPFILES))
            write_sys(ZSWAP_PARAM, "N")
            undo.append(lambda: write_sys(ZSWAP_PARAM, "Y"))
            z["zswap_disabled"] = True
            ok("zswap abgeschaltet (zusammen mit zram würde doppelt gepackt).")

        z["conf"] = ZRAM_CONF
        state["zram"] = z
        save_state(state)
    except BaseException as e:
        rollback(undo, "den zram-Teil")
        if not isinstance(e, Exception):
            raise
        warn(f"zram konnte nicht eingerichtet werden, mache ohne weiter: {e}")


def revert_zram(z: dict) -> None:
    conf = read_file(ZRAM_CONF)
    if conf is not None and conf.startswith(MARKER):
        if stop_zram():
            ok("zram abgeschaltet.")
        else:
            warn("zram ließ sich gerade nicht abschalten (zu wenig freier RAM?) – ist nach dem nächsten Neustart weg.")
        remove(ZRAM_CONF)
        ok(f"Entfernt: {ZRAM_CONF}")
        run([*SYSTEMCTL, "daemon-reload"], check=False)
    if os.path.exists(SYSCTL_FILE):
        remove(SYSCTL_FILE)
        ok(f"Entfernt: {SYSCTL_FILE}")
    if z.get("sysctl_before"):
        restore_sysctl(z["sysctl_before"])
        ok("Swap-Einstellungen des Kernels wiederhergestellt.")
    if z.get("zswap_disabled"):
        remove(ZSWAP_TMPFILES)
        try:
            write_sys(ZSWAP_PARAM, "Y")
            ok("zswap wieder an.")
        except OSError as e:
            warn(f"Konnte zswap nicht wieder anschalten: {e}")
    if z.get("installed_pkg"):
        info("Das Paket zram-generator bleibt installiert – ohne Konfiguration macht es nichts.")


def zram_status_lines() -> list[str]:
    lines = []
    for s in zram_swaps():
        dev = s["dev"].rsplit("/", 1)[1]
        alg = next((x.strip("[]") for x in zram_algorithms(dev) if x.startswith("[")), "?")
        line = f"zram (komprimierter Swap): {fmt_size(s['size'])}, {alg}"
        mm = (read_file(f"/sys/block/{dev}/mm_stat") or "").split()
        if len(mm) >= 3 and int(mm[0]) >= 64 * 1024 ** 2:  # darunter überwiegt zrams Verwaltungsaufwand
            orig, used = int(mm[0]), int(mm[2])
            line += f" · {fmt_size(orig)} ausgelagert, braucht {fmt_size(used)} RAM ({orig / max(used, 1):.1f}× gepackt)"
        else:
            line += " · noch (fast) nichts ausgelagert"
        lines.append(line)
    return lines or ["zram (komprimierter Swap): aus"]


# ─────────────────────────── Einrichten ─────────────────────────────

def rollback(undo: list, what: str = "alle Änderungen dieses Laufs") -> None:
    warn(f"Fehler – mache {what} rückgängig …")
    for fn in reversed(undo):
        try:
            fn()
        except Exception as e:  # weitermachen, so viel wie möglich zurückdrehen
            warn(f"Rückgängig-Schritt fehlgeschlagen: {e}")


def apply_systemd(a, binary, args, mem_total, swap_total) -> dict:
    state = load_state() or new_state("systemd")
    state.setdefault("moved_dropins", [])
    was = unit_state(UNIT)
    if state.get("earlyoom_before") is None:
        state["earlyoom_before"] = was
    undo: list = []

    def restore_service():
        run([*SYSTEMCTL, "daemon-reload"], check=False)
        if was["enabled"] != "enabled":
            run([*SYSTEMCTL, "disable", UNIT], check=False)
        run([*SYSTEMCTL, "restart" if was["active"] == "active" else "stop", UNIT], check=False)

    try:
        undo.append(restore_service)  # läuft beim Rollback als Letztes
        os.makedirs(DROPIN_DIR, exist_ok=True)

        for p in conflicting_dropins():
            if not p.startswith(DROPIN_DIR + "/"):
                warn(f"{p} setzt auch ExecStart – liegt woanders, bleibt; unsere Datei hat trotzdem Vorrang.")
                continue
            dst = p + DISABLED_SUFFIX
            if os.path.exists(dst):
                dst += dt.datetime.now().strftime(".%Y%m%d-%H%M%S")
            os.rename(p, dst)
            undo.append(lambda p=p, dst=dst: os.rename(dst, p))
            state["moved_dropins"].append({"from": p, "to": dst})
            info(f"Alte Einstellung beiseitegelegt (Backup): {dst}")

        old = read_file(dropin_path())
        write_file(dropin_path(), render_dropin(binary, args, mem_total, swap_total))
        undo.append(lambda: write_file(dropin_path(), old) if old is not None else remove(dropin_path()))
        ok(f"Konfiguration geschrieben: {dropin_path()}")

        run([*SYSTEMCTL, "daemon-reload"])
        run([*SYSTEMCTL, "enable", UNIT])
        run([*SYSTEMCTL, "restart", UNIT])
        good, argv = wait_for_args(args)
        if not good:
            log = "\n".join(journal_lines(10)) or "(kein Log lesbar)"
            raise SetupError(f"earlyoom läuft nicht mit den neuen Einstellungen.\n"
                             f"Läuft gerade: {shlex.join(argv) if argv else 'nichts'}\nLog:\n{log}")
        ok("earlyoom läuft mit den neuen Einstellungen und startet bei jedem Boot automatisch.")

        # erst jetzt oomd abschalten – so ist das System keine Sekunde ohne Schutz
        if a.keep_oomd:
            if oomd_installed() and unit_state("systemd-oomd.service")["active"] == "active":
                warn("systemd-oomd bleibt an (--keep-oomd).")
        else:
            disable_oomd(state, undo)

        save_state(state)
    except BaseException:
        rollback(undo)
        raise
    return state


def apply_openrc(a, binary, args, mem_total, swap_total) -> dict:
    conf = os.path.realpath(OPENRC_CONF)
    state = load_state() or new_state("openrc")
    was_enabled = run(["rc-update", "show", "default"], check=False).stdout
    was = {"enabled": "enabled" if re.search(r"^\s*earlyoom\s*\|", was_enabled, re.M) else "disabled",
           "active": "active" if run(["rc-service", "earlyoom", "status"], check=False).returncode == 0 else "inactive"}
    if state.get("earlyoom_before") is None:
        state["earlyoom_before"] = was
    old = read_file(conf)
    if state.get("openrc_conf") is None:
        backup = os.path.join(STATE_DIR, "earlyoom.conf.orig") if old is not None else None
        if backup:
            os.makedirs(STATE_DIR, exist_ok=True)
            write_file(backup, old)
        state["openrc_conf"] = {"path": conf, "backup": backup}
    undo: list = []

    def restore_service():
        if was["enabled"] != "enabled":
            run(["rc-update", "del", "earlyoom", "default"], check=False)
        run(["rc-service", "earlyoom", "restart" if was["active"] == "active" else "stop"], check=False)

    try:
        undo.append(restore_service)
        write_file(conf, render_openrc_conf(args))
        undo.append(lambda: write_file(conf, old) if old is not None else remove(conf))
        ok(f"Konfiguration geschrieben: {conf}")
        run(["rc-update", "add", "earlyoom", "default"])
        run(["rc-service", "earlyoom", "restart"])
        good, argv = wait_for_args(args)
        if not good:
            raise SetupError(f"earlyoom läuft nicht mit den neuen Einstellungen "
                             f"(läuft gerade: {shlex.join(argv) if argv else 'nichts'}).")
        ok("earlyoom läuft mit den neuen Einstellungen und startet bei jedem Boot automatisch.")
        save_state(state)
    except BaseException:
        rollback(undo)
        raise
    return state


def install_copy(state: dict) -> None:
    src = os.path.abspath(__file__)
    if not os.path.isfile(src):  # z.B. per "curl … | sudo python3 -" gestartet
        warn(f"Keine Kopie nach {INSTALL_COPY} (Skript wurde nicht aus einer Datei gestartet).")
        return
    if os.path.exists(INSTALL_COPY) and os.path.samefile(src, INSTALL_COPY):
        return
    os.makedirs(os.path.dirname(INSTALL_COPY), exist_ok=True)
    shutil.copyfile(src, INSTALL_COPY)
    os.chmod(INSTALL_COPY, 0o755)
    state["installed_copy"] = INSTALL_COPY
    save_state(state)


def print_plan(binary, version, mem, th, args, init, zram) -> None:
    total, swap = mem["MemTotal"], mem["SwapTotal"]
    head("System")
    print(f"  RAM {fmt_size(total)} · Swap {fmt_size(swap) if swap else 'keiner'} · Init: {init} · {version}")
    print(f"  Gerade verfügbar: {fmt_size(mem['MemAvailable'])} ({mem['MemAvailable'] * 100 / total:.0f} %)")

    head("zram (komprimierter Swap im RAM)")
    if zram["mode"] == "setup":
        alg = zram["alg"] or "zstd, falls der Kernel es kann"
        print(f"  Wird eingerichtet: {fmt_pct(zram['pct'])} % vom RAM → hier {fmt_size(zram['size'])}, Algorithmus {alg}")
        print("  Die Größe wird bei jedem Boot neu ausgerechnet – steckt die Platte in einem anderen")
        print("  Rechner, passt sie sich von selbst an.")
        print("  Was gerade nicht gebraucht wird, wird gepackt (meist auf ein Drittel) – erst wenn")
        print("  auch das voll ist, muss earlyoom ein Programm beenden.")
        if not disk_swap_active():
            print("  Kernel dazu passend: " + ", ".join(f"{k.split('.')[1]}={v}" for k, v in ZRAM_SYSCTL.items()))
    elif zram["mode"] == "ours":
        print(f"  Schon von diesem Skript eingerichtet – wird aufgefrischt ({fmt_pct(zram['pct'])} % vom RAM"
              f" → hier {fmt_size(zram['size'])}).")
    else:
        print(f"  {zram['reason']}")

    head("So greift earlyoom ein")
    print(f"  Verfügbarer RAM unter {fmt_pct(th['term']):>5} % ({fmt_size(total * th['term'] / 100)})"
          f"  → SIGTERM: der größte Speicherfresser wird sauber beendet")
    print(f"  Verfügbarer RAM unter {fmt_pct(th['kill']):>5} % ({fmt_size(total * th['kill'] / 100)})"
          f"  → SIGKILL: falls er nicht reagiert, wird er hart beendet")
    swap_after = swap + (zram["size"] if zram["mode"] == "setup" else 0)
    if swap_after and th["sterm"] >= 100:
        print("  Swap ist nur zram → zählt nicht extra: zram liegt selbst im RAM, deshalb schaut")
        print("  earlyoom nur auf den echten freien RAM (sonst wäre der RAM schon voll, bevor es eingreift).")
    elif swap_after:
        print(f"  … jeweils nur, wenn gleichzeitig der freie Swap unter {fmt_pct(th['sterm'])} % "
              f"({fmt_size(swap_after * th['sterm'] / 100)}) bzw. {fmt_pct(th['skill'])} % liegt.")
    else:
        print("  Kein Swap vorhanden → es zählt nur der RAM.")

    prefer = opt_value(args, "--prefer")
    avoid = opt_value(args, "--avoid")
    pref, avo = scan_processes(prefer, avoid)
    if avoid:
        print(f"  Geschützt (laufen gerade): {fmt_counter(avo)}")
    if prefer:
        print(f"  Wird bevorzugt beendet:    {fmt_counter(pref)}")
    if "-n" not in args:
        print("  Desktop-Benachrichtigungen: aus (dafür wird 'systembus-notify' gebraucht)")
    print(f"\n  Befehl: {shlex.join([binary, *args])}")


def cmd_setup(a: argparse.Namespace) -> int:
    init = detect_init()
    if init is None:
        raise SetupError("Weder systemd noch OpenRC gefunden – wird nicht unterstützt.")
    if not a.dry_run:
        ensure_root()

    binary = shutil.which("earlyoom")
    if not binary:
        if a.dry_run:
            warn("earlyoom ist nicht installiert – würde es jetzt per Paketmanager installieren.")
            binary = "/usr/bin/earlyoom"
        else:
            binary = install_earlyoom(init)
    version = earlyoom_version(binary)

    mem = read_meminfo()
    zmode, zreason = zram_plan(a, init)
    if zmode == "setup" and not a.dry_run:
        modprobe_zram()  # nur damit sich ablesen lässt, welche Algorithmen der Kernel kann
    zram = {"mode": zmode, "reason": zreason, "pct": a.zram, "size": zram_size(mem["MemTotal"], a.zram),
            "alg": pick_algorithm()}
    zram_only = (zmode in ("setup", "ours") or bool(zram_swaps())) and not disk_swap_active()
    th = compute_thresholds(a, mem["MemTotal"], zram_only)
    args = build_args(th, a, init)
    print_plan(binary, version, mem, th, args, init, zram)

    if os.path.exists(binary):
        head("Selbsttest (earlyoom --dryrun)")
        good, text = preflight(binary, args)
        if not good:
            raise SetupError("earlyoom akzeptiert die Einstellungen nicht:\n" + text.strip())
        ok("earlyoom akzeptiert die Einstellungen.")

    if a.dry_run:
        head("Würde jetzt (--dry-run, nichts wird geändert):")
        if zmode == "setup":
            if not zram_generator_installed():
                print("  • zram-generator per Paketmanager installieren")
            print(f"  • schreiben: {ZRAM_CONF}")
            print("    " + render_zram_conf(zram["alg"] or "zstd", a.zram).replace("\n", "\n    ").rstrip())
            print(f"  • systemctl start {ZRAM_SWAP_UNIT}, prüfen, ob zram als Swap läuft")
            if not disk_swap_active():
                print(f"  • schreiben + sofort setzen: {SYSCTL_FILE}")
            if (read_file(ZSWAP_PARAM) or "").strip() == "Y":
                print(f"  • zswap abschalten ({ZSWAP_TMPFILES})")
        elif zmode == "ours":
            print(f"  • {ZRAM_CONF} auffrischen, bei geänderter Größe zram neu starten")
        if init == "systemd":
            for p in conflicting_dropins():
                print(f"  • alte Einstellung beiseitelegen: {p} → {p}{DISABLED_SUFFIX}")
            print(f"  • schreiben: {dropin_path()}")
            print("    " + render_dropin(binary, args, mem["MemTotal"], mem["SwapTotal"]).replace("\n", "\n    ").rstrip())
            print(f"  • systemctl enable + restart {UNIT}, prüfen, ob es mit genau diesen Argumenten läuft")
            if not a.keep_oomd and oomd_installed() and unit_state("systemd-oomd.service")["enabled"] != "masked":
                print("  • systemd-oomd abschalten (disable --now + mask) – erst wenn earlyoom sicher läuft")
        else:
            print(f"  • schreiben: {os.path.realpath(OPENRC_CONF)}")
            print("    " + render_openrc_conf(args).replace("\n", "\n    ").rstrip())
            print("  • rc-update add earlyoom default + rc-service earlyoom restart")
        print(f"  • Kopie des Skripts nach {INSTALL_COPY}")
        return 0

    head("Einrichten")
    if zmode in ("setup", "ours"):
        apply_zram(mem["MemTotal"], a.zram)
        mem = read_meminfo()  # jetzt mit zram-Swap
    apply = apply_systemd if init == "systemd" else apply_openrc
    state = apply(a, binary, args, mem["MemTotal"], mem["SwapTotal"])
    install_copy(state)

    head("Fertig ✓")
    print("  earlyoom läuft jetzt im Hintergrund und startet bei jedem Boot von selbst.")
    if zram0_active() and (read_file(ZRAM_CONF) or "").startswith(MARKER):
        print("  zram läuft auch und startet ebenfalls bei jedem Boot.")
    print("  Du musst nichts weiter tun.\n")
    print("  Status:      earlyoom-setup --status")
    print("  Live-Log:    journalctl -u earlyoom -f" if init == "systemd" else "  Status:      rc-service earlyoom status")
    print("  Rückgängig:  sudo earlyoom-setup --revert")
    return 0


# ─────────────────────────── Rückgängig ─────────────────────────────

def cmd_revert() -> int:
    ensure_root()  # Zustandsdatei ist nur für root lesbar
    state = load_state()
    if not state:
        ok("Nichts rückgängig zu machen – dieses Skript hat (noch) nichts eingerichtet.")
        return 0
    head("Mache alles rückgängig")
    if state.get("zram"):  # zuerst, solange earlyoom noch aufpasst (swapoff holt alles zurück in den RAM)
        revert_zram(state["zram"])
    before = state.get("earlyoom_before")

    if before is None:
        pass  # earlyoom-Teil wurde nie fertig eingerichtet (z.B. nur zram) → earlyoom bleibt, wie es ist
    elif state.get("init") == "openrc":
        oc = state.get("openrc_conf") or {}
        if oc.get("path"):
            if oc.get("backup") and os.path.exists(oc["backup"]):
                write_file(oc["path"], read_file(oc["backup"]) or "")
            else:
                remove(oc["path"])
            ok(f"Ursprüngliche Konfiguration wiederhergestellt: {oc['path']}")
        if before.get("enabled") != "enabled":
            run(["rc-update", "del", "earlyoom", "default"], check=False)
        run(["rc-service", "earlyoom", "restart" if before.get("active") == "active" else "stop"], check=False)
    else:
        remove(dropin_path())
        ok(f"Entfernt: {dropin_path()}")
        for m in state.get("moved_dropins", []):  # vorwärts: die älteste Sicherung ist der Originalzustand
            if os.path.exists(m["to"]) and not os.path.exists(m["from"]):
                os.rename(m["to"], m["from"])
                ok(f"Wiederhergestellt: {m['from']}")
        run([*SYSTEMCTL, "daemon-reload"], check=False)
        if state.get("oomd"):
            restore_oomd(state["oomd"])
            ok("systemd-oomd wieder im alten Zustand.")
        if before.get("enabled") not in ("enabled", None):
            run([*SYSTEMCTL, "disable", UNIT], check=False)
        run([*SYSTEMCTL, "restart" if before.get("active") == "active" else "stop", UNIT], check=False)
    if before is not None:
        ok("earlyoom läuft wieder wie vorher" if before.get("active") == "active" else "earlyoom gestoppt (war vorher aus)")

    remove(state_file())
    for p in glob.glob(os.path.join(STATE_DIR, "*")):
        remove(p)
    try:
        os.rmdir(STATE_DIR)
    except OSError:
        pass
    if state.get("installed_copy"):
        remove(state["installed_copy"])
        ok(f"Entfernt: {state['installed_copy']}")
    return 0


# ───────────────────────────── Status ───────────────────────────────

def cmd_status() -> int:
    init = detect_init()
    binary = shutil.which("earlyoom")
    head("earlyoom Status")
    if not binary:
        warn("earlyoom ist nicht installiert.")
        return 1
    print(f"  {earlyoom_version(binary)} · Init: {init}")
    if init == "openrc":
        enabled = bool(re.search(r"^\s*earlyoom\s*\|", out(["rc-update", "show", "default"]), re.M))
        active = run(["rc-service", "earlyoom", "status"], check=False).returncode == 0
    else:
        s = unit_state(UNIT)
        enabled, active = s["enabled"] == "enabled", s["active"] == "active"
    argv = running_argv()

    def yn(b: bool) -> str:
        return _c("32", "ja") if b else _c("31", "NEIN")

    print(f"  Startet automatisch beim Boot: {yn(enabled)}")
    print(f"  Läuft gerade im Hintergrund:   {yn(active)}")
    managed = os.path.exists(dropin_path() if init == "systemd" else state_file())
    print(f"  Eingerichtet von diesem Skript: {'ja' if managed else 'nein'}")
    if argv:
        print(f"  Läuft mit: {shlex.join(argv[1:])}")
        mem = read_meminfo()
        m = opt_value(argv, "-m")
        if m:
            term = float(m.split(",")[0])
            limit = mem["MemTotal"] * term / 100
            print(f"  Eingriff unter {fmt_size(limit)} verfügbar – gerade verfügbar: "
                  f"{fmt_size(mem['MemAvailable'])} (noch {fmt_size(max(0, mem['MemAvailable'] - limit))} Luft)")
        s = opt_value(argv, "-s")
        if s and mem["SwapTotal"] and float(s.split(",")[0]) >= 100:
            print("  Swap (zram) zählt nicht extra – entscheidend ist nur der echte freie RAM.")
        elif s and mem["SwapTotal"]:
            print(f"  … und erst, wenn auch der Swap unter {fmt_size(mem['SwapTotal'] * float(s.split(',')[0]) / 100)}"
                  f" frei hat – gerade frei: {fmt_size(mem['SwapFree'])} von {fmt_size(mem['SwapTotal'])}")
    if init == "systemd" and oomd_installed():
        o = unit_state("systemd-oomd.service")
        print(f"  systemd-oomd: {o['active']} / {o['enabled']}")
    for line in zram_status_lines():
        print(f"  {line}")
    if init == "systemd":
        lines = journal_lines(200)
        reports = [ln for ln in lines if ln.startswith("mem avail")]
        events = [ln for ln in lines if not ln.startswith("mem avail")][-10:]
        if events or reports:
            print("\n  Log (seit dem letzten Start):")
            for ln in events + reports[-1:]:
                print(f"    {ln}")
    return 0 if (enabled and active) else 1


# ────────────────────────────── main ────────────────────────────────

def zram_pct(s: str) -> float:
    v = float(s)
    if not 10 <= v <= 200:
        raise argparse.ArgumentTypeError("muss zwischen 10 und 200 liegen")
    return v


def pct(s: str) -> float:
    v = float(s)
    if not 0 < v <= 50:
        raise argparse.ArgumentTypeError("muss zwischen 0 und 50 liegen")
    return v


def main() -> int:
    p = argparse.ArgumentParser(
        description="Richtet earlyoom einmalig ein – danach läuft es dauerhaft im Hintergrund.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Ohne Optionen: Standard-Setup mit 20 % Puffer und zram.",
    )
    p.add_argument("--buffer", type=pct, default=20, metavar="PROZENT",
                   help="RAM-Puffer: unter so viel %% verfügbarem RAM greift earlyoom ein (Standard: 20)")
    p.add_argument("--kill", type=pct, metavar="PROZENT",
                   help="ab hier SIGKILL statt SIGTERM (Standard: halber Puffer)")
    p.add_argument("--swap", type=pct, metavar="PROZENT",
                   help="Swap-Schwelle in %% freiem Swap (Standard: wie --buffer; ist nur zram da, zählt Swap nicht)")
    p.add_argument("--cap-gib", type=float, metavar="GIB",
                   help="Puffer höchstens so viele GiB (nützlich bei sehr viel RAM)")
    p.add_argument("--prefer", default=DEFAULT_PREFER, metavar="REGEX",
                   help="diese Prozesse zuerst beenden (Standard: Compiler wie cc1plus, rustc, ld)")
    p.add_argument("--avoid", default=DEFAULT_AVOID, metavar="REGEX",
                   help="diese Prozesse möglichst verschonen (Standard: Desktop/System)")
    p.add_argument("--no-prefer", action="store_true", help="keine bevorzugten Prozesse")
    p.add_argument("--no-avoid", action="store_true", help="keine geschützten Prozesse")
    p.add_argument("--keep-oomd", action="store_true", help="systemd-oomd NICHT abschalten")
    p.add_argument("--zram", type=zram_pct, default=ZRAM_DEFAULT_PCT, metavar="PROZENT",
                   help=f"zram-Größe in %% vom RAM (Standard: {ZRAM_DEFAULT_PCT})")
    p.add_argument("--no-zram", action="store_true", help="kein zram (komprimierten Swap im RAM) einrichten")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts ändern")
    g.add_argument("--status", action="store_true", help="prüfen, ob earlyoom richtig läuft")
    g.add_argument("--revert", action="store_true", help="alle Änderungen rückgängig machen")
    a = p.parse_args()
    sys.stdout.reconfigure(line_buffering=True)  # Reihenfolge stimmt auch mit "| tee log"

    try:
        if a.status:
            return cmd_status()
        if a.revert:
            return cmd_revert()
        return cmd_setup(a)
    except SetupError as e:
        print(_c("31", "✗ ") + str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    sys.exit(main())
