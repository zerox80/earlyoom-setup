# earlyoom-setup

Richtet [earlyoom](https://github.com/rfjakob/earlyoom) **einmalig** sauber ein. Danach läuft
earlyoom als System-Dienst im Hintergrund und startet bei jedem Boot automatisch – kein
Programm öffnen, nichts weiter tun.

## Installation

```bash
curl -fsSLO https://raw.githubusercontent.com/zerox80/earlyoom-setup/main/earlyoom_setup.py
python3 earlyoom_setup.py
```

Das Skript fragt selbst per `sudo` nach dem Passwort. Ist earlyoom noch nicht installiert,
holt es das Paket über den Paketmanager (`emerge`, `apt-get`, `dnf`, `pacman` oder `zypper`).

Danach liegt eine Kopie unter `/usr/local/bin/earlyoom-setup`:

```bash
earlyoom-setup --status          # läuft alles?
sudo earlyoom-setup --revert     # alles rückgängig machen
```

## Was eingestellt wird

| | |
|---|---|
| **20 % Puffer** | Fällt der verfügbare RAM unter 20 %, wird der größte Speicherfresser sauber beendet (SIGTERM). |
| **10 % Notbremse** | Reagiert er nicht und der RAM fällt unter 10 %, wird er hart beendet (SIGKILL). |
| **Swap** | Gibt es Swap, greift earlyoom erst, wenn *auch* der freie Swap unter 20 % / 10 % liegt. Ohne Swap zählt nur der RAM. |
| **Geschützt** | Desktop und System: `gnome-shell`, `Xwayland`, `gdm`, KDE/Sway/Hyprland, `pipewire`, `systemd`, `dbus`, `sshd` … – unter Wayland würde ein Kill der Shell sofort ausloggen. |
| **Zuerst beendet** | Browser-Tabs (Chrome/Chromium/Firefox) und Compiler-Prozesse (`cc1plus`, `rustc`, `ld` … – z.B. bei großen `emerge`-Builds). |
| **Autostart** | Dienst wird aktiviert und startet bei jedem Boot, startet sich nach einem Absturz selbst neu. |
| **Priorität** | earlyoom läuft mit `Nice=-20` und `OOMScoreAdjust=-100`, damit es unter Last immer reagiert. |
| **systemd-oomd** | Wird abgeschaltet (zwei OOM-Killer kommen sich in die Quere) – erst, nachdem earlyoom nachweislich läuft. `--keep-oomd` lässt es an. |

Unter systemd landet alles in einem eigenen Drop-in
`/etc/systemd/system/earlyoom.service.d/zz-earlyoom-setup.conf`. Ältere Drop-ins, die
`ExecStart` überschreiben (z.B. ein altes `override.conf` aus `systemctl edit`), werden als
`*.disabled-by-earlyoom-setup` beiseitegelegt und bei `--revert` wiederhergestellt.

## Sicherheitsnetz

- **Selbsttest vorab:** earlyoom wird mit den neuen Einstellungen kurz im `--dryrun` gestartet.
- **Prüfung danach:** Das Skript kontrolliert, dass der Dienst mit *exakt* den gewünschten
  Argumenten läuft und stabil bleibt.
- **Automatischer Rollback:** Klappt etwas nicht, werden alle Änderungen dieses Laufs
  zurückgedreht.
- **`--revert`:** stellt den Zustand vor dem ersten Lauf wieder her (Drop-ins, systemd-oomd,
  ob earlyoom an/aus war).

## Optionen

```
--dry-run          nur anzeigen, was passieren würde (kein root nötig)
--status           prüfen, ob earlyoom richtig läuft
--revert           alle Änderungen rückgängig machen
--buffer PROZENT   Puffer in % verfügbarem RAM (Standard: 20)
--kill PROZENT     ab hier SIGKILL (Standard: halber Puffer)
--swap PROZENT     Schwelle für freien Swap (Standard: wie --buffer)
--cap-gib GIB      Puffer höchstens so viele GiB (bei sehr viel RAM)
--prefer REGEX     eigene Liste "zuerst beenden"
--avoid REGEX      eigene Liste "verschonen"
--no-prefer / --no-avoid
--keep-oomd        systemd-oomd nicht abschalten
```

Die Regex-Listen werden mit dem Prozessnamen aus `/proc/<pid>/comm` verglichen – der ist auf
15 Zeichen gekürzt (z.B. `Isolated Web Co` für Firefox-Tabs).

## Voraussetzungen

- Linux mit systemd (OpenRC wird unterstützt, ist aber noch ungetestet)
- Python 3.8+
- getestet auf Gentoo (systemd, earlyoom 1.7, GNOME/Wayland) – inklusive Neuinstallation,
  Umstieg von einer handgeschriebenen `override.conf` und `--revert`
