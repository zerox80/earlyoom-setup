#!/usr/bin/env python3
"""
earlyoom_setup.py – richtet earlyoom EINMAL sauber ein.

Danach läuft earlyoom als System-Dienst im Hintergrund und startet bei jedem
Boot automatisch. Du musst nie wieder etwas öffnen oder starten.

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

# earlyoom vergleicht die Regex mit /proc/<pid>/comm – das ist auf 15 Zeichen
# gekürzt, deshalb z.B. "Isolated Web Co" (Firefox-Tabs) oder "gnome-session-b".
DEFAULT_PREFER = (
    "^(Isolated Web Co|Web Content|WebExtensions|chrome|chromium|chromium-browse"
    "|cc1|cc1plus|cc1obj|rustc|lto1|ld|ld.bfd|ld.gold|ld.lld|ld.mold)$"
)
DEFAULT_AVOID = (
    "^(init|systemd|systemd-journal|systemd-logind|systemd-udevd|dbus-daemon|dbus-broker"
    "|dbus-broker-lau|polkitd|NetworkManager|sshd|gdm|gdm-wayland-ses|gdm-x-session"
    "|gnome-shell|gnome-session-b|Xwayland|Xorg|kwin_wayland|kwin_x11|plasmashell"
    "|ksmserver|sddm|lightdm|sway|Hyprland|pipewire|pipewire-pulse|wireplumber|pulseaudio)$"
)

PKG_MANAGERS = [
    ("emerge", ["emerge", "--noreplace", "--quiet-build", "sys-apps/earlyoom"]),
    ("apt-get", ["apt-get", "install", "-y", "earlyoom"]),
    ("dnf", ["dnf", "install", "-y", "earlyoom"]),
    ("pacman", ["pacman", "-S", "--needed", "--noconfirm", "earlyoom"]),
    ("zypper", ["zypper", "--non-interactive", "install", "earlyoom"]),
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


def install_earlyoom(init: str) -> str:
    for tool, cmd in PKG_MANAGERS:
        if shutil.which(tool):
            info(f"earlyoom fehlt – installiere: {shlex.join(cmd)}")
            if subprocess.run(cmd).returncode != 0:
                raise SetupError("Installation von earlyoom fehlgeschlagen.")
            binary = shutil.which("earlyoom")
            if binary:
                if init == "systemd":
                    run([*SYSTEMCTL, "daemon-reload"], check=False)
                return binary
    raise SetupError("Konnte earlyoom nicht installieren – bitte mit dem Paketmanager nachinstallieren.")


def compute_thresholds(a: argparse.Namespace, mem_total: int) -> dict[str, float]:
    term = float(a.buffer)
    if a.cap_gib:
        term = min(term, a.cap_gib * GIB / mem_total * 100)
    kill = float(a.kill) if a.kill is not None else term / 2
    sterm = float(a.swap) if a.swap is not None else float(a.buffer)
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


# ─────────────────────────── Einrichten ─────────────────────────────

def rollback(undo: list) -> None:
    warn("Fehler – mache alle Änderungen dieses Laufs rückgängig …")
    for fn in reversed(undo):
        try:
            fn()
        except Exception as e:  # weitermachen, so viel wie möglich zurückdrehen
            warn(f"Rückgängig-Schritt fehlgeschlagen: {e}")


def apply_systemd(a, binary, args, mem_total, swap_total) -> dict:
    state = load_state() or {"version": 1, "init": "systemd", "created": dt.datetime.now().isoformat(timespec="seconds"),
                             "moved_dropins": [], "oomd": None, "earlyoom_before": None}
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
    state = load_state() or {"version": 1, "init": "openrc", "created": dt.datetime.now().isoformat(timespec="seconds"),
                             "openrc_conf": None, "earlyoom_before": None}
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


def print_plan(binary, version, mem, th, args, init) -> None:
    total, swap = mem["MemTotal"], mem["SwapTotal"]
    head("System")
    print(f"  RAM {fmt_size(total)} · Swap {fmt_size(swap) if swap else 'keiner'} · Init: {init} · {version}")
    print(f"  Gerade verfügbar: {fmt_size(mem['MemAvailable'])} ({mem['MemAvailable'] * 100 / total:.0f} %)")

    head("So greift earlyoom ein")
    print(f"  Verfügbarer RAM unter {fmt_pct(th['term']):>5} % ({fmt_size(total * th['term'] / 100)})"
          f"  → SIGTERM: der größte Speicherfresser wird sauber beendet")
    print(f"  Verfügbarer RAM unter {fmt_pct(th['kill']):>5} % ({fmt_size(total * th['kill'] / 100)})"
          f"  → SIGKILL: falls er nicht reagiert, wird er hart beendet")
    if swap:
        print(f"  … jeweils nur, wenn gleichzeitig der freie Swap unter {fmt_pct(th['sterm'])} % "
              f"({fmt_size(swap * th['sterm'] / 100)}) bzw. {fmt_pct(th['skill'])} % liegt.")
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
    th = compute_thresholds(a, mem["MemTotal"])
    args = build_args(th, a, init)
    print_plan(binary, version, mem, th, args, init)

    if os.path.exists(binary):
        head("Selbsttest (earlyoom --dryrun)")
        good, text = preflight(binary, args)
        if not good:
            raise SetupError("earlyoom akzeptiert die Einstellungen nicht:\n" + text.strip())
        ok("earlyoom akzeptiert die Einstellungen.")

    if a.dry_run:
        head("Würde jetzt (--dry-run, nichts wird geändert):")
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
    apply = apply_systemd if init == "systemd" else apply_openrc
    state = apply(a, binary, args, mem["MemTotal"], mem["SwapTotal"])
    install_copy(state)

    head("Fertig ✓")
    print("  earlyoom läuft jetzt im Hintergrund und startet bei jedem Boot von selbst.")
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
    before = state.get("earlyoom_before") or {}

    if state.get("init") == "openrc":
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
    if init == "systemd" and oomd_installed():
        o = unit_state("systemd-oomd.service")
        print(f"  systemd-oomd: {o['active']} / {o['enabled']}")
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

def pct(s: str) -> float:
    v = float(s)
    if not 0 < v <= 50:
        raise argparse.ArgumentTypeError("muss zwischen 0 und 50 liegen")
    return v


def main() -> int:
    p = argparse.ArgumentParser(
        description="Richtet earlyoom einmalig ein – danach läuft es dauerhaft im Hintergrund.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Ohne Optionen: Standard-Setup mit 20 % Puffer.",
    )
    p.add_argument("--buffer", type=pct, default=20, metavar="PROZENT",
                   help="RAM-Puffer: unter so viel %% verfügbarem RAM greift earlyoom ein (Standard: 20)")
    p.add_argument("--kill", type=pct, metavar="PROZENT",
                   help="ab hier SIGKILL statt SIGTERM (Standard: halber Puffer)")
    p.add_argument("--swap", type=pct, metavar="PROZENT",
                   help="Swap-Schwelle in %% freiem Swap (Standard: wie --buffer)")
    p.add_argument("--cap-gib", type=float, metavar="GIB",
                   help="Puffer höchstens so viele GiB (nützlich bei sehr viel RAM)")
    p.add_argument("--prefer", default=DEFAULT_PREFER, metavar="REGEX",
                   help="diese Prozesse zuerst beenden (Standard: Browser-Tabs, Compiler)")
    p.add_argument("--avoid", default=DEFAULT_AVOID, metavar="REGEX",
                   help="diese Prozesse möglichst verschonen (Standard: Desktop/System)")
    p.add_argument("--no-prefer", action="store_true", help="keine bevorzugten Prozesse")
    p.add_argument("--no-avoid", action="store_true", help="keine geschützten Prozesse")
    p.add_argument("--keep-oomd", action="store_true", help="systemd-oomd NICHT abschalten")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts ändern")
    g.add_argument("--status", action="store_true", help="prüfen, ob earlyoom richtig läuft")
    g.add_argument("--revert", action="store_true", help="alle Änderungen rückgängig machen")
    a = p.parse_args()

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
