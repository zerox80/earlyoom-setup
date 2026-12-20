# earlyoom-setup

Richtet [earlyoom](https://github.com/rfjakob/earlyoom) **einmalig** sauber ein. Danach läuft
earlyoom als System-Dienst im Hintergrund und startet bei jedem Boot automatisch – kein
Programm öffnen, nichts weiter tun.

Dazu richtet es **zram** ein: komprimierten Swap im RAM. Was gerade nicht gebraucht wird,
wird gepackt (meist auf ein Drittel), statt dass earlyoom gleich Programme beenden muss.
Gerade auf Rechnern mit 8 GB macht das einen riesigen Unterschied.

## Installation

```bash
curl -fsSLO https://raw.githubusercontent.com/zerox80/earlyoom-setup/main/earlyoom_setup.py
python3 earlyoom_setup.py
```

Das Skript fragt selbst per `sudo` nach dem Passwort. Fehlen earlyoom oder zram-generator,
holt es die Pakete über den Paketmanager (`emerge`, `apt-get`, `dnf`, `pacman` oder `zypper`).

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
| **Swap** | Ist der einzige Swap zram, zählt nur der echte freie RAM – zram liegt selbst im RAM, und „RAM knapp *und* zram fast voll“ würde heißen, dass der RAM schon bei 0 ist und alles einfriert, bevor earlyoom eingreift. Gibt es Swap auf der Platte, greift earlyoom erst, wenn *auch* der freie Swap unter 20 % / 10 % liegt. |
| **Geschützt** | Desktop und System: `gnome-shell`, `Xwayland`, `gdm`, KDE/Sway/Hyprland, `pipewire`, `systemd`, `dbus`, `sshd` … – unter Wayland würde ein Kill der Shell sofort ausloggen. |
| **Zuerst beendet** | Compiler-Prozesse (`cc1plus`, `rustc`, `ld` … – z.B. bei großen `emerge`-Builds). Browser-Tabs absichtlich nicht: Chrome stuft Hintergrund-Tabs selbst schon hoch ein, mit Extra-Vorrang würden bei einem echten Speicherfresser erst alle Tabs sterben statt der Verursacher. |
| **Autostart** | Dienst wird aktiviert und startet bei jedem Boot, startet sich nach einem Absturz selbst neu. |
| **Priorität** | earlyoom läuft mit `Nice=-20` und `OOMScoreAdjust=-100`, damit es unter Last immer reagiert. |
| **systemd-oomd** | Wird abgeschaltet (zwei OOM-Killer kommen sich in die Quere) – erst, nachdem earlyoom nachweislich läuft. `--keep-oomd` lässt es an. |
| **zram** | Komprimierter Swap im RAM über systemds [zram-generator](https://github.com/systemd/zram-generator): **100 % vom RAM** (`--zram PROZENT`), `zstd`, Priorität 100. Die Größe wird bei jedem Boot neu ausgerechnet – steckt die Platte in einem anderen Rechner, passt sie sich von selbst an. Das ist nur die Obergrenze: zram braucht nur so viel RAM, wie gerade gepackt drinliegt. |
| **Kernel** | Passend zu zram: `vm.swappiness=180`, `vm.page-cluster=0`, `vm.watermark_boost_factor=0`, `vm.watermark_scale_factor=125`. Gibt es zusätzlich Swap auf der Platte, bleibt das unangetastet. Ein laufendes zswap wird abgeschaltet (sonst wird doppelt gepackt). |

Unter systemd landet alles in einem eigenen Drop-in
`/etc/systemd/system/earlyoom.service.d/zz-earlyoom-setup.conf`. Ältere Drop-ins, die
`ExecStart` überschreiben (z.B. ein altes `override.conf` aus `systemctl edit`), werden als
`*.disabled-by-earlyoom-setup` beiseitegelegt und bei `--revert` wiederhergestellt.

zram landet in `/etc/systemd/zram-generator.conf`, die Kernel-Werte in
`/etc/sysctl.d/zz-earlyoom-setup-zram.conf`. Gibt es schon eine eigene zram-Konfiguration
oder läuft zram bereits (z.B. Fedora), lässt das Skript zram komplett in Ruhe.

## Sicherheitsnetz

- **Selbsttest vorab:** earlyoom wird mit den neuen Einstellungen kurz im `--dryrun` gestartet.
- **Prüfung danach:** Das Skript kontrolliert, dass der Dienst mit *exakt* den gewünschten
  Argumenten läuft und stabil bleibt.
- **Automatischer Rollback:** Klappt etwas nicht, werden alle Änderungen dieses Laufs
  zurückgedreht. Scheitert nur zram, wird nur zram zurückgedreht und earlyoom trotzdem
  eingerichtet.
- **Getestet mit einem RAM-Fresser:** 20 GiB in 6 Sekunden – earlyoom hat bei 19,5 % freiem RAM
  genau diesen Prozess beendet, sonst nichts, kein Hänger.
- **Größe ändern:** einfach mit anderem `--zram` neu ausführen. Ist genug RAM frei, wird zram
  sofort mit der neuen Größe neu gestartet, sonst greift sie nach dem nächsten Neustart.
- **`--revert`:** stellt den Zustand vor dem ersten Lauf wieder her (Drop-ins, systemd-oomd,
  ob earlyoom an/aus war, zram aus, alte Kernel-Werte).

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
--zram PROZENT     zram-Größe in % vom RAM (Standard: 100, erlaubt 10–200)
--no-zram          kein zram einrichten
```

Die Regex-Listen werden mit dem Prozessnamen aus `/proc/<pid>/comm` verglichen – der ist auf
15 Zeichen gekürzt (z.B. `Isolated Web Co` für Firefox-Tabs).

## Voraussetzungen

- Linux mit systemd (OpenRC wird unterstützt, ist aber noch ungetestet; zram gibt es dort
  nicht automatisch)
- Python 3.8+
- getestet auf Gentoo (systemd, earlyoom 1.7, zram-generator 1.2.1, GNOME/Wayland) – inklusive
  Neuinstallation, Umstieg von einer handgeschriebenen `override.conf`, zweitem Lauf und `--revert`
