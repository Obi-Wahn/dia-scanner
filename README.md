# dia-scanner

Dias mit dem **Rollei DF-S 50 SE** unter Linux und Windows scannen.

Der Scanner (USB-ID `0ac8:3370`) meldet sich wie eine Webcam und läuft mit dem Treiber `uvcvideo`, der im Linux-Kernel enthalten ist. In normalen Webcam-Programmen sind die Bilder aber stark blaustichig. `dia-scan.py` stellt Belichtungszeit und Farbverstärkung direkt am Bildsensor ein, gleicht die Lampenfarbe aus und speichert fertige Bilder. Mit `dia-gui.py` gibt es dazu eine grafische Oberfläche.

![Programmfenster beim Serien-Scan: Live-Bild mit erkanntem Dia, grüne Anzeige „Fertig, Dia wechseln“ und vier fertige Scans](bilder/serien-scan.png)

*Die Dias auf allen Bildern hier sind gezeichnet, der Scanner war dafür nachgebildet.*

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

### Windows 10 und 11

Unter Windows gibt es die grafische Oberfläche als fertiges Paket mit eigenem Python, installiert wird nichts. Ein Treiber ist nicht nötig. `Dia-Scanner-Windows.zip` bei den [Releases](https://github.com/Obi-Wahn/dia-scanner/releases) herunterladen, unter Windows vollständig entpacken und `Dia-Scanner.exe` starten. Die Scans liegen in „Bilder“ im Ordner „Dia-Scans“, Einstellungen und Kalibrierung in `%LOCALAPPDATA%\Dia-Scanner`. Der Copy-Knopf geht ohne weitere Einrichtung. Die Benutzung im Terminal und die Messhilfen gibt es nur unter Linux.

Das Paket baut GitHub: unter „Actions“ den Ablauf „Windows-Paket“ wählen, auf „Run workflow“ klicken und eine Versionsnummer eingeben. Er baut die ZIP-Datei, startet das Programm zur Probe unter Windows und legt das Release an. Wer ein Release stattdessen auf der Release-Seite veröffentlicht, bekommt die ZIP-Datei nach ein paar Minuten von selbst angehängt. Unter „Alle Änderungen“ stehen in jedem Release die übernommenen Pull Requests seit der letzten Version. Selbst bauen geht unter Linux, die Voraussetzungen stehen am Anfang des Skripts:

```bash
windows/paket.sh ZIELORDNER
```

## Grafische Oberfläche

```bash
python3 dia-gui.py
```

Beim ersten Mal auf „Kalibrieren“ klicken und den Anweisungen folgen. Danach ein Dia einschieben und auf „Scannen“ klicken oder die Leertaste oder den Copy-Knopf drücken. Außerdem gibt es:

- Live-Bild mit Reglern für Helligkeit, Mitteltöne, Farbe und Wärme
- Serien-Scan: scannt von selbst, sobald ein neues Dia ruhig im Fenster liegt
- Speichern als JPEG, PNG oder TIFF, mit eigenem Ordner, Datum, Name und fortlaufender Nummer
- Einstellungen für JPEG-Qualität, Aufnahmen je Belichtung, Töne und die Rückkehr zum Live-Bild
- den letzten Scan mit geänderten Reglern neu speichern, ohne noch einmal zu scannen

Unter „Fertiger Scan“ ist das gespeicherte Bild zu sehen, der Diarahmen ist schon abgeschnitten. Nach einem einzelnen Scan erscheint diese Ansicht von selbst. Sobald das Dia herausgenommen oder gewechselt wird, kehrt das Programm zum Live-Bild zurück, frühestens nach vier Sekunden. Unter „Einstellungen“ oben im Fenster lässt sich die Zeit ändern oder die Rückkehr abschalten. Ein Klick auf ein kleines Bild unten zeigt einen früheren Scan, der dann stehen bleibt:

![Programmfenster mit einem fertigen, zugeschnittenen Scan](bilder/fertiger-scan.png)

### Ausschnitt selbst bestimmen

Normalerweise erkennt das Programm den Diarahmen und schneidet ihn ab. Mit dem Häkchen „Ausschnitt selbst bestimmen“ über dem Live-Bild lässt sich der gelbe Rahmen mit der Maus an Ecken und Kanten ziehen oder als Ganzes verschieben. Gespeichert wird, was im Rahmen liegt. Wer nichts zieht, bekommt den automatisch erkannten Ausschnitt.

Der gezogene Rahmen gilt, bis ein anderes Dia zu sehen ist, oder bis „Rahmen zurücksetzen“ gedrückt wird. Solange das Dia nach dem Scan noch im Fenster liegt, lässt sich der Rahmen im Live-Bild ändern und mit „Mit aktuellen Reglern neu speichern“ auf den letzten Scan anwenden. Der Serien-Scan startet in diesem Modus nicht von selbst, damit Zeit zum Ziehen bleibt.

### Anzeige beim Scannen

Ein großer farbiger Balken zeigt, was gerade zu tun ist:

![Die vier Anzeigen untereinander: blau, gelb, rot und grün](bilder/anzeige.png)

| Farbe | Bedeutung |
| --- | --- |
| Blau | Nächstes Dia einlegen |
| Gelb | Dia erkannt, ruhig liegen lassen |
| Rot | Aufnahme läuft, Dia nicht bewegen |
| Grün | Beide Belichtungen sind fertig, Dia wechseln |

Dazu gibt es Töne: ein tiefer Ton, wenn die Aufnahme beginnt, und zwei helle, wenn das Dia gewechselt werden darf. Drei tiefe Töne melden, dass ein Bild nicht gespeichert werden konnte. Der Serien-Scan hält dann an. Unter „Einstellungen“ lassen sich die Töne abschalten.

Hochkant-Dias am besten quer in den Halter legen und danach mit „Links“ oder „Rechts“ drehen, denn das Fenster des Scanners ist für hochkant eingelegte Dias zu niedrig. Der Serien-Scan weist darauf hin, ebenfalls mit drei tiefen Tönen, und nimmt ein hochkant liegendes Dia nicht von selbst auf. „Scannen“ geht trotzdem.

Das Bild wird fertiggestellt, während das nächste Dia schon eingelegt wird. Sieht ein neues Dia dem vorigen sehr ähnlich, startet der Serien-Scan eventuell nicht von selbst. Dann „Scannen“ oder den Copy-Knopf drücken.

### Dateinamen

Eine Datei heißt zum Beispiel `1978-07_Urlaub-001.jpg`. Vorn steht das Datum aus dem Feld „Aufgenommen“ (`1978`, `7.1978` oder `14.7.1978`). Ist das Feld leer, steht dort der Tag des Scans. Die Nummer zählt auch nach einem Neustart hinter der höchsten vorhandenen weiter, ein neuer Scan überschreibt also keine Datei.

Das Aufnahmedatum steht auch in den Bilddaten, damit Fotoprogramme richtig sortieren. Fehlen Tag oder Monat, wird dort der 1. beziehungsweise der Januar eingetragen.

### Desktop-Verknüpfung

Im Programmordner einmal diesen Befehl aufrufen:

```bash
python3 dia-gui.py --starter
```

Danach steht „Dia-Scanner“ mit eigenem Symbol im Anwendungsmenü und lässt sich ohne Terminal starten.

**Fedora mit GNOME:** Übersicht öffnen, nach „Dia-Scanner“ suchen und per Rechtsklick „An Dash anheften“ wählen. Symbole auf dem Schreibtisch zeigt GNOME normalerweise nicht an.

**Linux Mint:** Ein zusätzliches Symbol auf dem Schreibtisch legen diese Befehle an:

```bash
cp ~/.local/share/applications/dia-scanner.desktop "$(xdg-user-dir DESKTOP)/"
chmod +x "$(xdg-user-dir DESKTOP)/dia-scanner.desktop"
```

Nach einem `git pull` startet die Verknüpfung automatisch die neue Version. Wurde sie vor der Einführung des eigenen Symbols angelegt oder der Programmordner verschoben oder umbenannt, `python3 dia-gui.py --starter` noch einmal aufrufen. Das aktualisiert auch ein vorhandenes Symbol auf dem Schreibtisch.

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

### Optionen

| Option | Wirkung |
| --- | --- |
| `--kalibrieren` | Lampe ohne Diahalter einmessen |
| `--heller EV` | Bild aufhellen, z. B. `0.5` (negativ: abdunkeln), von `-2` bis `2` |
| `--gamma WERT` | Mitteltöne, größer bedeutet heller, von `0.8` bis `2.6`, Standard `1.45` |
| `--saettigung WERT` | Farbsättigung von `0` (Schwarzweiß) bis `2`, Standard `1` |
| `--waerme WERT` | Farbstimmung von `-1` (kühler) bis `1` (wärmer) |
| `--drehen 90\|180\|270` | im Uhrzeigersinn drehen |
| `--spiegeln` | falls das Dia seitenverkehrt liegt |
| `--ganz` | Diarahmen nicht abschneiden |
| `--png` | verlustfrei als PNG statt als JPEG speichern |
| `--bilder N` | Aufnahmen je Belichtung mitteln (1 bis 16, Standard 4), mehr bedeutet weniger Rauschen |
| `--hilfe` | alle Optionen anzeigen |

## Belichtung und Farben

Ab Werk verstärkt der Scanner Blau am stärksten, obwohl seine Lampe schon bläulich leuchtet. Das Programm verstärkt stattdessen Rot und Grün und regelt die Belichtungszeit selbst, damit helle Stellen nicht übersteuern. Jedes Dia wird zweimal hintereinander belichtet: einmal passend für die hellen Stellen und einmal viermal so lang. Das ist nötig, weil der Scanner Farben in dunklen Stellen ungenau wiedergibt, und es verringert dort das Rauschen. Das Dia darf dabei nicht bewegt werden.

Beim Beenden stellt das Programm die Werkswerte wieder her. Verändert werden nur flüchtige Werte, der dauerhafte Speicher des Scanners bleibt unberührt. Nach dem Ab- und Anstecken gelten auf jeden Fall wieder die Werkswerte.

Lässt sich der Bildsensor nicht direkt einstellen, meldet das Programm das und überlässt die Belichtung der Kamera. Es belichtet dann nur einmal. Für Dias mit viel hellem Himmel gibt es in diesem Fall den Knopf „Helles Dia …“ (im Terminal `h`): Er belichtet zweimal, der Diahalter muss dafür zwischendurch einmal heraus und wieder hinein.

Beim Kalibrieren misst das Programm auch, wie Rot, Grün und Blau auf die Belichtungszeit reagieren, und gleicht kleine Abweichungen aus. Eine Kalibrierung aus einer älteren Version läuft weiter, enthält diese Messung aber nicht. Darum am besten einmal neu kalibrieren.

## Bekannte Einschränkungen

- Einzelne Funktionen der grafischen Oberfläche, zum Beispiel die Anzeige mit Tönen beim Serien-Scan, sind bisher nur mit einem nachgebildeten Scanner getestet.
- Flecken, die auf jedem Bild an derselben Stelle sitzen, sind Staub im Scanner.

## Messhilfen

Diese Skripte werden zum Scannen nicht gebraucht. Sie dienen dazu, Farbkorrektur und Kameraeinstellungen zu bestimmen.

- `dia-messen.sh` nimmt Messbilder mit verschiedenen Einstellungen auf, einmal ohne Diahalter und einmal mit Dia.
- `dia-regler.sh` probiert die Kameraregler an einem eingelegten Dia durch.
- `dia-belichtung.sh` sucht einen Weg, den Scanner kürzer belichten zu lassen als die Automatik.
- `dia-knopf.py` prüft, ob der Copy-Knopf unter Linux ankommt (mit `sudo` starten).

## Fehlersuche

Unerwartete Fehler und Verbindungsprobleme stehen mit Uhrzeit in `dia-scanner.log`, unter Linux im Programmordner, unter Windows in `%LOCALAPPDATA%\Dia-Scanner`. Die Datei bleibt auf dem Rechner und wird nicht größer als etwa ein halbes Megabyte, danach beginnt eine neue, und eine ältere bleibt erhalten. Sie kann Ordner- und Dateinamen enthalten, vor dem Weitergeben also kurz durchsehen.

## Datenschutz

Die Skripte arbeiten nur lokal und legen ihre Dateien im eigenen Ordner ab (unter Windows in den oben genannten Ordnern), außer du wählst in der Oberfläche einen anderen oder legst die Desktop-Verknüpfung an. Scans, Messdaten, Kalibrierung, Fehlerprotokoll und gemerkte Einstellungen sind in `.gitignore` ausgeschlossen und landen nicht versehentlich im Repository.

## Lizenz

MIT, siehe [LICENSE](LICENSE).
