# dia-scanner

Dias mit dem **Rollei DF-S 50 SE** unter Linux scannen.

Der Scanner (USB-ID `0ac8:3370`) meldet sich wie eine Webcam und läuft mit dem Treiber `uvcvideo`, der im Linux-Kernel enthalten ist. In normalen Webcam-Programmen sind die Bilder aber stark blaustichig. `dia-scan.py` stellt die Kamera passend ein, gleicht die Lampenfarbe aus und speichert fertige Bilder.

## Installation

Fedora:

```bash
sudo dnf install v4l-utils python3-numpy python3-pillow
```

Linux Mint, Ubuntu, Debian:

```bash
sudo apt install v4l-utils python3-numpy python3-pil
```

Danach das Repository klonen:

```bash
git clone https://github.com/Obi-Wahn/dia-scanner.git
cd dia-scanner
```

## Benutzung

Einmalig kalibrieren. Der Diahalter muss dabei **ganz herausgezogen** sein:

```bash
python3 dia-scan.py --kalibrieren
```

Dias scannen:

```bash
python3 dia-scan.py
```

Dia einlegen, Enter drücken, auf „gespeichert“ warten, nächstes Dia einlegen. Mit `q` wird das Programm beendet. Die Bilder liegen im Unterordner `scans/`, der schwarze Rand wird automatisch abgeschnitten.

### Optionen

| Option | Wirkung |
| --- | --- |
| `--kalibrieren` | Lampe ohne Diahalter einmessen |
| `--heller EV` | Bild aufhellen, z. B. `0.5` (negativ: abdunkeln) |
| `--gamma WERT` | Mitteltöne, größer bedeutet heller, Standard `1.45` |
| `--drehen 90\|180\|270` | im Uhrzeigersinn drehen |
| `--spiegeln` | falls das Dia seitenverkehrt liegt |
| `--ganz` | Diarahmen nicht abschneiden |
| `--png` | verlustfrei als PNG statt als JPEG speichern |
| `--bilder N` | Aufnahmen je Dia mitteln (1 bis 16, Standard 4), mehr bedeutet weniger Rauschen |
| `--hilfe` | alle Optionen anzeigen |

## Bekannte Einschränkungen

- Sehr helle Stellen, zum Beispiel Himmel, können blass wirken, weil der Scanner Blau übersteuert.
- Flecken, die auf jedem Bild an derselben Stelle sitzen, sind Staub im Scanner.

## Messhilfen

Diese Skripte werden zum Scannen nicht gebraucht. Sie dienen dazu, Farbkorrektur und Kameraeinstellungen zu bestimmen.

- `dia-messen.sh` nimmt Messbilder mit verschiedenen Einstellungen auf, einmal ohne Diahalter und einmal mit Dia.
- `dia-regler.sh` probiert die Kameraregler an einem eingelegten Dia durch.
- `dia-belichtung.sh` sucht einen Weg, den Scanner kürzer belichten zu lassen als die Automatik.

## Datenschutz

Die Skripte arbeiten nur lokal und legen alle Dateien in ihrem eigenen Ordner ab. Scans, Messdaten und Kalibrierung sind in `.gitignore` ausgeschlossen und landen nicht versehentlich im Repository.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
