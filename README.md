# dia-scanner

Dias mit dem **Rollei DF-S 50 SE** unter Linux scannen.

Der Scanner (USB-ID `0ac8:3370`) meldet sich wie eine Webcam und läuft mit dem Treiber `uvcvideo`, der im Linux-Kernel enthalten ist. In normalen Webcam-Programmen sind die Bilder aber stark blaustichig. `dia-scan.py` stellt Belichtungszeit und Farbverstärkung direkt am Bildsensor ein, gleicht die Lampenfarbe aus und speichert fertige Bilder. Mit `dia-gui.py` gibt es dazu eine grafische Oberfläche.

## Installation

Fedora:

```bash
sudo dnf install v4l-utils python3-numpy python3-pillow python3-gobject gtk3
```

Linux Mint, Ubuntu, Debian:

```bash
sudo apt install v4l-utils python3-numpy python3-pil python3-gi gir1.2-gtk-3.0
```

Die letzten beiden Pakete braucht nur die grafische Oberfläche. Danach das Repository klonen:

```bash
git clone https://github.com/Obi-Wahn/dia-scanner.git
cd dia-scanner
```

### Copy-Knopf freigeben (optional)

Damit der Copy-Knopf am Scanner ohne `sudo` funktioniert, einmalig die mitgelieferte udev-Regel installieren:

```bash
sudo cp 70-dia-scanner.rules /etc/udev/rules.d/
sudo udevadm control --reload
```

Danach den Scanner ab- und wieder anstecken. Ohne die Regel geht alles weiterhin mit der Enter-Taste.

## Grafische Oberfläche

```bash
python3 dia-gui.py
```

Beim ersten Mal auf „Kalibrieren“ klicken und den Anweisungen folgen. Danach ein Dia einschieben und auf „Scannen“ klicken oder die Leertaste oder den Copy-Knopf drücken. Außerdem gibt es:

- Live-Bild mit Reglern für Helligkeit, Mitteltöne, Farbe und Wärme
- „Hoher Kontrast …“: zwei Belichtungen für hellen Himmel und tiefe Schatten
- Serien-Scan: scannt von selbst, sobald ein neues Dia ruhig im Fenster liegt
- Speichern als JPEG, PNG oder TIFF, mit eigenem Ordner und fortlaufender Nummer
- den letzten Scan mit geänderten Reglern neu speichern, ohne noch einmal zu scannen

Einen Eintrag im Anwendungsmenü legt dieser Befehl an:

```bash
python3 dia-gui.py --starter
```

## Benutzung im Terminal

Einmalig kalibrieren. Der Diahalter muss dabei **ganz herausgezogen** sein:

```bash
python3 dia-scan.py --kalibrieren
```

Dias scannen:

```bash
python3 dia-scan.py
```

Dia einlegen, Enter oder den Copy-Knopf am Scanner drücken, auf „gespeichert“ warten, nächstes Dia einlegen. Mit `q` und Enter wird das Programm beendet. Die Bilder liegen im Unterordner `scans/`, der schwarze Rand wird automatisch abgeschnitten.

### Dias mit hohem Kontrast

Statt nur Enter `h` und Enter eingeben. Das Programm belichtet dann zweimal hintereinander: einmal passend für die hellen Stellen und einmal viermal so lang, damit die Schatten weniger rauschen. Das Dia bleibt dabei einfach liegen.

### Optionen

| Option | Wirkung |
| --- | --- |
| `--kalibrieren` | Lampe ohne Diahalter einmessen |
| `--heller EV` | Bild aufhellen, z. B. `0.5` (negativ: abdunkeln) |
| `--gamma WERT` | Mitteltöne, größer bedeutet heller, Standard `1.45` |
| `--saettigung WERT` | Farbsättigung, Standard `1`, `0` ergibt Schwarzweiß |
| `--waerme WERT` | Farbstimmung von `-1` (kühler) bis `1` (wärmer) |
| `--drehen 90\|180\|270` | im Uhrzeigersinn drehen |
| `--spiegeln` | falls das Dia seitenverkehrt liegt |
| `--ganz` | Diarahmen nicht abschneiden |
| `--png` | verlustfrei als PNG statt als JPEG speichern |
| `--bilder N` | Aufnahmen je Dia mitteln (1 bis 16, Standard 4), mehr bedeutet weniger Rauschen |
| `--hilfe` | alle Optionen anzeigen |

## Belichtung und Farben

Ab Werk verstärkt der Scanner Blau am stärksten, obwohl seine Lampe schon bläulich leuchtet. Das Programm verstärkt stattdessen Rot und Grün und regelt die Belichtungszeit selbst, damit helle Stellen nicht übersteuern. Beim Beenden stellt es die Werkswerte wieder her. Verändert werden nur flüchtige Werte, der dauerhafte Speicher des Scanners bleibt unberührt. Nach dem Ab- und Anstecken gelten auf jeden Fall wieder die Werkswerte.

Lässt sich der Bildsensor nicht direkt einstellen, meldet das Programm das und überlässt die Belichtung der Kamera. Für die Aufnahme mit hohem Kontrast muss der Diahalter dann zwischendurch einmal heraus und wieder hinein.

Beim Kalibrieren misst das Programm auch, wie gleichmäßig Rot, Grün und Blau auf die Belichtungszeit reagieren, und gleicht Unterschiede aus. Eine Kalibrierung aus einer älteren Version läuft weiter, enthält diese Messung aber nicht. Darum am besten einmal neu kalibrieren.

## Bekannte Einschränkungen

- Einzelne Funktionen der grafischen Oberfläche, vor allem der Serien-Scan, sind bisher nur mit einem nachgebildeten Scanner getestet.
- Flecken, die auf jedem Bild an derselben Stelle sitzen, sind Staub im Scanner.

## Messhilfen

Diese Skripte werden zum Scannen nicht gebraucht. Sie dienen dazu, Farbkorrektur und Kameraeinstellungen zu bestimmen.

- `dia-messen.sh` nimmt Messbilder mit verschiedenen Einstellungen auf, einmal ohne Diahalter und einmal mit Dia.
- `dia-regler.sh` probiert die Kameraregler an einem eingelegten Dia durch.
- `dia-belichtung.sh` sucht einen Weg, den Scanner kürzer belichten zu lassen als die Automatik.
- `dia-knopf.py` prüft, ob der Copy-Knopf unter Linux ankommt (mit `sudo` starten).

## Datenschutz

Die Skripte arbeiten nur lokal und legen ihre Dateien im eigenen Ordner ab, außer du wählst in der Oberfläche einen anderen oder legst den Menüeintrag an. Scans, Messdaten, Kalibrierung und gemerkte Einstellungen sind in `.gitignore` ausgeschlossen und landen nicht versehentlich im Repository.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
