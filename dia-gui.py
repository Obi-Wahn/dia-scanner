#!/usr/bin/env python3
"""Grafische Oberfläche für dia-scan.py (Rollei DF-S 50 SE, USB 0ac8:3370).

  python3 dia-gui.py             Fenster öffnen
  python3 dia-gui.py --starter   Eintrag im Anwendungsmenü anlegen

dia-scan.py muss im selben Ordner liegen, unter Windows auch dia_windows.py.
Einstellungen werden in dia-gui.json gemerkt.
Fedora: sudo dnf install v4l-utils python3-numpy python3-pillow python3-gobject gtk3
Mint:   sudo apt install v4l-utils python3-numpy python3-pil python3-gi gir1.2-gtk-3.0
"""
import collections
import datetime
import importlib.util
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import wave

import numpy as np
from PIL import Image, ImageDraw

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

ORDNER = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("dia_scan", os.path.join(ORDNER, "dia-scan.py"))
kern = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kern)

WINDOWS = kern.WINDOWS
if WINDOWS:
    import winsound
    SCANS = os.path.join(GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_PICTURES)
                         or os.path.expanduser("~"), "Dia-Scans")
else:
    SCANS = os.path.join(ORDNER, "scans")

EINSTELLUNGEN = os.path.join(kern.DATEN, "dia-gui.json")
SYMBOL = os.path.join(ORDNER, "dia-scanner.svg")
STARTER = "dia-scanner"             # Name der .desktop-Datei, daran erkennt der Desktop das Fenster
BILD_STANDARD = dict(heller=0.0, gamma=1.45, saettigung=1.0, waerme=0.0)
STANDARD = dict(BILD_STANDARD, drehen=0, spiegeln=False, ganz=False, bilder=4, automatik=False, ton=True,
                eigener=False, ordner=SCANS, name="dia", aufgenommen="", format="jpg", qualitaet=95,
                zurueck=True, ansehen=4)    # ansehen: Sekunden, die ein fertiger Scan mindestens zu sehen ist
GRENZEN = dict(kern.GRENZEN, bilder=(1, 16), qualitaet=(60, 100), ansehen=(1, 60))
AUSWAHL = dict(drehen=(0, 90, 180, 270), format=("jpg", "png", "tif"))
VORSCHAU = kern.VORSCHAU


def sauberer_name(text):
    """Macht aus einer Eingabe einen brauchbaren Dateinamen."""
    return re.sub(r'[/\\\0<>:"|?*]', "-", text).strip().lstrip(".") or STANDARD["name"]


def brauchbar(name, wert):
    """Ob ein gelesener Wert zu dieser Einstellung passt."""
    if name not in STANDARD:
        return False
    art = type(STANDARD[name])
    if type(wert) is not art and not (art is float and type(wert) is int):  # bool zählt nicht als Zahl
        return False
    if name in GRENZEN:
        von, bis = GRENZEN[name]
        return von <= wert <= bis       # NaN erfüllt keinen Vergleich
    if name in AUSWAHL:
        return wert in AUSWAHL[name]
    return name != "ordner" or bool(wert.strip()) and "\0" not in wert


def lade_einstellungen():
    """Gemerkte Einstellungen; für alles Fehlende oder Unbrauchbare gilt der Standard."""
    werte = dict(STANDARD)
    try:
        with open(EINSTELLUNGEN, encoding="utf-8") as f:
            gelesen = json.load(f)
        werte.update({k: v for k, v in gelesen.items() if brauchbar(k, v)})
        unbrauchbar = [k for k in gelesen if k in STANDARD and not brauchbar(k, gelesen[k])]
        if unbrauchbar:
            kern.log.warning("Einstellungen mit unbrauchbarem Wert, Standard gilt: %s", ", ".join(unbrauchbar))
    except FileNotFoundError:
        pass                            # erster Start
    except (OSError, ValueError, AttributeError) as e:
        kern.log.warning("Einstellungen nicht lesbar, Standard gilt: %s", e)
    werte["name"] = sauberer_name(werte["name"])
    return werte


def naechster_pfad(ordner, name, endung):
    """Fortlaufend nummeriert, hinter der höchsten vorhandenen Nummer dieses Namens."""
    muster = re.compile(re.escape(name) + r"-(\d+)\.\w+$")
    nummern = [0]
    if os.path.isdir(ordner):
        nummern += [int(m.group(1)) for m in map(muster.match, os.listdir(ordner)) if m]
    return os.path.join(ordner, f"{name}-{max(nummern) + 1:03d}.{endung}")


def dateiname(opt):
    """Name ohne Nummer: Aufnahmedatum des Dias, sonst das heutige Datum, dann der Name."""
    try:
        datum = kern.lies_datum(str(opt.aufgenommen))
    except ValueError:
        datum = None
    return f"{datum[0] if datum else datetime.date.today()}_{opt.name}"


def als_pixbuf(bild):
    bild = bild.convert("RGB")
    return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(bild.tobytes()), GdkPixbuf.Colorspace.RGB,
                                           False, 8, bild.width, bild.height, bild.width * 3)


class Abbruch(Exception):
    """Fenster wird geschlossen oder ein geführter Ablauf abgebrochen."""


class DiaErkennung:
    """Erkennt im Live-Bild, ob ein neues Dia ruhig und richtig im Fenster liegt."""
    RUHE = 2.5              # Sekunden; so lange braucht auch die Belichtungsautomatik
    MOTIV = 0.06            # Mindestkontrast; leere Halterung bis 0.02, gemessene Dias ab 0.25
    NEU = 0.10              # Mindestunterschied zum zuletzt gescannten Dia

    def __init__(self):
        self.verlauf = collections.deque()
        self.gescannt = None
        self.weg = 0

    def neu_beginnen(self):
        self.verlauf.clear()

    @staticmethod
    def kontrast(g, ausschnitt):
        """Helligkeitsunterschiede im Ausschnitt, ohne den gleichmäßigen Abfall der Lampe."""
        oben, unten, links, rechts = ausschnitt
        h, b = (unten - oben) // 8, (rechts - links) // 12      # Abstand zum Rahmen
        g = g[oben + h:unten - h, links + b:rechts - b]
        g = g[:g.shape[0] // 12 * 12, :g.shape[1] // 16 * 16]
        werte = g.reshape(12, g.shape[0] // 12, 16, g.shape[1] // 16).mean((1, 3)).ravel()
        y, x = (n.ravel() for n in np.mgrid[-1:1:12j, -1:1:16j])
        lampe = np.stack([np.ones_like(x), x, y, x * y, x * x, y * y], -1)
        rest = werte - lampe @ np.linalg.lstsq(lampe, werte, rcond=None)[0]
        return rest.std() / max(werte.mean(), 1e-3)

    def bild(self, rgb, ausschnitt, hell, jetzt):
        g = np.maximum(rgb[..., 1], 0)
        h, b = g.shape[0] // 16 * 16, g.shape[1] // 20 * 20
        klein = g[:h, :b].reshape(16, h // 16, 20, b // 20).mean((1, 3))
        klein = klein / max(klein.mean(), 1e-3)
        self.klein = klein
        links, rechts = (n / g.shape[1] for n in ausschnitt[2:]) if ausschnitt else (0, 0)
        # Ohne Halter gibt es keinen dunklen Rahmen. Die Lage des Ausschnitts verrät das nicht,
        # denn der Rahmen kann oben spiegeln, dann reicht der Ausschnitt trotz Dia bis zum Rand.
        dunkel, licht = np.percentile(g[::4, ::4], (2, 98))
        rand = dunkel < 0.25 * licht
        motiv = rand and ausschnitt is not None and self.kontrast(g, ausschnitt) > self.MOTIV
        # Ein Hochkant-Dia lässt links und rechts viel Rahmen frei, ein halb eingeschobenes nicht
        self.hochkant = bool(motiv and 0.5 < rechts - links < 0.8 and links > 0.08 and rechts < 0.92)
        self.da = bool(motiv and rechts - links > 0.7 and not self.hochkant)
        self.weg = 0 if self.da or self.hochkant else self.weg + 1
        if self.weg >= 4:
            self.gescannt = None
        self.verlauf.append((jetzt, klein, hell))
        while len(self.verlauf) > 2 and self.verlauf[1][0] < jetzt - self.RUHE:
            self.verlauf.popleft()

    @property
    def ruhig(self):
        """Seit RUHE Sekunden weder Bewegung noch Helligkeitsänderung."""
        if not self.verlauf or self.verlauf[-1][0] - self.verlauf[0][0] < self.RUHE * 0.9:
            return False
        _, klein, hell = self.verlauf[-1]
        return all(abs(k - klein).mean() < 0.04 and abs(h - hell) < 0.02 * hell + 0.3
                   for _, k, h in self.verlauf)

    @property
    def lage(self):
        """„leer“, „neu“, „hochkant“ oder „gescannt“ (das zuletzt gescannte Dia liegt noch da)."""
        vorhanden = self.da or self.hochkant
        if self.gescannt is not None and (
                not vorhanden or abs(self.gescannt - self.klein).mean() <= self.NEU):
            return "gescannt"
        if self.hochkant and self.ruhig:
            return "hochkant"
        return "neu" if vorhanden else "leer"

    @property
    def neues_dia(self):
        return self.da and self.lage == "neu" and self.ruhig


class Arbeiter(threading.Thread):
    """Spricht mit dem Scanner. Alles, was dauert, läuft hier statt im Fenster."""

    def __init__(self, fenster):
        super().__init__(daemon=True)
        self.fenster = fenster
        self.befehle = queue.Queue()
        self.ende = False
        self.raeumt_auf = False         # Werkswerte wiederherstellen, das bricht nichts mehr ab
        self.erkennung = DiaErkennung()
        self.rohbild = None             # (pfad, normal, kurz, aufgenommen, rahmen) des letzten Scans
        self.rahmen = None              # von Hand gezogener Rahmen, wie zuletzt gesehen
        self.rahmen_dia = None          # das Dia, zu dem er gehört
        self.anders_seit = None         # seit wann ein anderes Dia zu sehen ist
        self.verworfen = None
        self.scannt = False             # geführter Ablauf gehört zu einer Aufnahme
        self.entwickler = None          # Thread, der den letzten Scan fertigstellt
        kern.hinweis = lambda text: self.melde("hinweis", text)
        kern.pruefe_abbruch = self.pruefe_abbruch

    # ---- vom Fenster aufgerufen
    def befehl(self, name):
        self.befehle.put(name)

    def beenden(self):
        self.ende = True
        self.befehl("ende")

    # ---- im Arbeits-Thread
    def melde(self, was, *daten):
        GLib.idle_add(self.fenster.ereignis, was, *daten)

    def pruefe_abbruch(self):
        if self.ende and not self.raeumt_auf:
            raise Abbruch

    def run(self):
        with kern.scanner_thread():
            self.arbeite()

    def arbeite(self):
        while not self.ende:
            scanner = None
            try:
                scanner = kern.Scanner(kern.finde_scanner())
                self.betrieb(scanner)
            except Abbruch:
                pass
            except kern.ScanFehler as e:
                kern.log.warning("Kein Scanner: %s", e)
                self.melde("getrennt", str(e))
                self.pause(3)
            except Exception as e:      # Fenster soll auch bei Unerwartetem weiterlaufen
                kern.log.exception("Unerwarteter Fehler am Scanner")
                self.melde("getrennt", f"{type(e).__name__}: {e}")
                self.pause(3)
            finally:
                self.raeumt_auf = True
                try:
                    if scanner:
                        scanner.schliessen()
                except Exception as e:  # sonst endet der Thread, und der Scanner bleibt unbenutzbar
                    kern.log.exception("Unerwarteter Fehler beim Freigeben des Scanners")
                    self.melde("hinweis", f"{type(e).__name__}: {e}")
                self.entwickelt()
                self.raeumt_auf = False

    def pause(self, sekunden):
        bis = time.monotonic() + sekunden
        while not self.ende and time.monotonic() < bis:
            time.sleep(0.1)
        while not self.befehle.empty():
            self.befehle.get()

    def betrieb(self, scanner):
        self.scanner = scanner
        self.geraet = scanner.geraet
        self.knopf = kern.finde_knopf(scanner)
        self.lade_licht()
        self.melde("verbunden", self.knopf is not None, bool(scanner.sensor))
        try:
            while True:
                befehl = self.live()
                try:
                    if befehl in ("scan", "auto"):
                        self.scan(self.erkennung.ruhig)
                    elif befehl == "hell":
                        self.scan(False, doppelt=True)
                    elif befehl == "kalibrieren":
                        self.scannt = False
                        self.melde("arbeit", "Kalibrieren …")
                        kern.kalibrieren(self.scanner, self)
                        self.lade_licht()
                        self.melde("hinweis", "Kalibrierung gespeichert.")
                except Abbruch:
                    if self.ende:
                        raise
                    kern.vorbereiten(self.geraet)
                    self.melde("hinweis", "Abgebrochen.")
                except kern.ScanFehler as e:
                    kern.log.warning("Abgebrochen: %s", e)
                    kern.finde_scanner()        # abgezogen? Dann neu verbinden
                    kern.vorbereiten(self.geraet)
                    self.melde("hinweis", str(e))
                self.erkennung.neu_beginnen()
                self.melde("bereit")
        finally:
            if self.knopf:
                self.knopf.schliessen()

    def lade_licht(self):
        self.licht = kern.lade_licht(self.scanner.verstaerkung)
        klein = (VORSCHAU[0] // 2, VORSCHAU[1] // 2)
        self.licht_klein = kern.lade_licht(self.scanner.verstaerkung, *klein)
        self.melde("kalibriert", os.path.exists(kern.KALIBRIERUNG))

    def warten(self, text):
        """Wird vom Kern für geführte Abläufe aufgerufen (Halter herausziehen usw.)."""
        text = text.strip().replace("druecken", "drücken").replace("Enter oder Copy", "„Weiter“ oder den Copy-Knopf")
        self.melde("schritt", text)
        self.live(gefuehrt=True)
        if self.scannt:
            self.melde("aufnahme")
        else:
            self.melde("arbeit", "Einen Moment …")
        return ""

    def scan(self, eingeregelt, doppelt=False):
        opt = self.fenster.optionen()
        if self.anders_seit is not None and time.monotonic() - self.anders_seit > 0.5:
            self.rahmen_verwerfen()     # Dia gerade erst gewechselt
        gesehen = getattr(self.erkennung, "klein", None)
        self.scannt = True
        self.melde("aufnahme")
        if doppelt or self.scanner.sensor:
            normal, kurz = kern.aufnehmen_doppelt(self.scanner, opt.bilder, self)
            gesehen = getattr(self.erkennung, "klein", None)
        else:
            normal, kurz = kern.aufnehmen(self.scanner, opt.bilder, regeln=not eingeregelt), None
        self.scannt = False
        # Ab hier darf das Dia heraus. Entwickelt wird nebenher, damit das Live-Bild den Wechsel sieht.
        self.erkennung.gescannt, self.erkennung.weg = gesehen, 0
        self.melde("aufgenommen")
        self.entwickelt()
        opt = self.fenster.optionen()
        self.entwickler = threading.Thread(target=self.fertigstellen, daemon=True, args=(
            normal, kurz, self.licht, opt, self.eigener_rahmen(opt)))
        self.entwickler.start()

    def entwickelt(self):
        """Wartet, bis der letzte Scan gespeichert ist."""
        if self.entwickler:
            self.entwickler.join()
            self.entwickler = None

    def fertigstellen(self, normal, kurz, licht, opt, rahmen):
        """Entwickelt und speichert eine Aufnahme, läuft in einem eigenen Thread."""
        try:
            bild = kern.entwickeln(normal, licht, opt, kurz, rahmen and kern.rahmen_im_scan(rahmen))
            aufgenommen = None
            try:
                datum = kern.lies_datum(str(opt.aufgenommen))
                aufgenommen = datum and datum[1]
            except ValueError:
                self.melde("hinweis", "Das Aufnahmedatum ist nicht lesbar, der Name enthält das heutige Datum.")
            pfad = naechster_pfad(opt.ordner, dateiname(opt), opt.format)
            self.rohbild = (pfad, normal, kurz, aufgenommen, rahmen)
            self.sichern(bild, pfad, opt)
            self.melde("gescannt", pfad, self.vorschaubild(bild, 1400), self.vorschaubild(bild, 150))
        except Exception as e:          # muss auffallen, das Dia ist womöglich schon heraus
            kern.log.exception("Scan nicht gespeichert")
            self.melde("speicherfehler", str(e) or type(e).__name__)

    def sichern(self, bild, pfad, opt):
        try:
            kern.speichern(bild, pfad, opt.qualitaet, self.rohbild[3])
        except OSError as e:
            raise kern.ScanFehler(f"Speichern nicht möglich: {e}")

    def neu_entwickeln(self, pfad):
        """Letzten Scan mit den aktuellen Reglern noch einmal speichern."""
        self.entwickelt()
        if not self.rohbild or self.rohbild[0] != pfad:
            return
        _, normal, kurz, aufgenommen, rahmen = self.rohbild
        opt = self.fenster.optionen()
        if not opt.eigener:
            rahmen = None
        elif self.erkennung.lage == "gescannt":     # Dia liegt noch da, der Rahmen gehört dazu
            rahmen = self.eigener_rahmen(opt)
        self.rohbild = (pfad, normal, kurz, aufgenommen, rahmen)
        bild = kern.entwickeln(normal, self.licht, opt, kurz, rahmen and kern.rahmen_im_scan(rahmen))
        self.sichern(bild, pfad, opt)
        self.melde("ersetzt", pfad, self.vorschaubild(bild, 1400), self.vorschaubild(bild, 150))

    def eigener_rahmen(self, opt):
        return None if opt.rahmen is self.verworfen else opt.rahmen

    def rahmen_verwerfen(self):
        self.anders_seit = None
        self.verworfen = self.rahmen
        self.melde("rahmen_weg", self.rahmen)

    def pruefe_rahmen(self, opt, jetzt):
        """Ein von Hand gezogener Rahmen gilt, bis ein anderes Dia zu sehen ist."""
        klein = self.erkennung.klein
        if opt.rahmen is not self.rahmen or opt.zieht or self.eigener_rahmen(opt) is None:
            self.rahmen, self.rahmen_dia, self.anders_seit = opt.rahmen, klein, None
        elif abs(klein - self.rahmen_dia).mean() <= DiaErkennung.NEU:
            self.anders_seit = None
        elif self.anders_seit is None:
            self.anders_seit = jetzt
        elif jetzt - self.anders_seit > 2:
            self.rahmen_verwerfen()

    @staticmethod
    def vorschaubild(bild, groesse):
        klein = bild.copy()
        klein.thumbnail((groesse, groesse))
        return klein

    def live(self, gefuehrt=False):
        """Zeigt das Live-Bild, bis etwas zu tun ist, und gibt den Befehl zurück."""
        regler = None
        beginn = letztes = time.monotonic()
        with kern.Kamera(self.geraet, *VORSCHAU) as kamera:
            while True:
                roh = kamera.naechstes(0.04)        # so lange warten Befehle und Knopf höchstens
                jetzt = time.monotonic()
                befehl = None if self.befehle.empty() else self.befehle.get()
                if befehl:
                    if befehl in ("ende", "abbrechen") and (gefuehrt or self.ende):
                        raise Abbruch
                    if befehl.startswith("neu:"):
                        self.neu_entwickeln(befehl[4:])
                    elif befehl == "weiter":
                        if gefuehrt:
                            return befehl
                    elif not gefuehrt and befehl != "abbrechen":
                        return befehl
                if self.knopf and self.knopf.gedrueckt() and jetzt > beginn + 0.7:
                    return "weiter" if gefuehrt else "scan"
                if roh is not None:
                    letztes = jetzt
                    if self.scanner.sensor:
                        if regler is None:
                            regler = kern.Belichtung(self.scanner.sensor, self.scanner.zeit)
                        elif regler.bild(roh):
                            self.scanner.zeit = regler.zeit
                    self.zeige(roh, jetzt)
                    if (not gefuehrt and self.fenster.optionen().automatik
                            and self.erkennung.neues_dia):
                        return "auto"
                elif jetzt - letztes > 8:
                    raise kern.ScanFehler("Der Scanner liefert kein Bild. Bitte ab- und anstecken.")

    def zeige(self, roh, jetzt):
        # Halbe Auflösung reicht: jede zweite Zeile, jedes zweite Pixelpaar
        klein = np.empty((roh.shape[0] // 2, roh.shape[1] // 2, 2), np.float32)
        klein[..., 0] = roh[::2, ::2, 0]
        klein[:, 0::2, 1] = roh[::2, 0::4, 1]
        klein[:, 1::2, 1] = roh[::2, 1::4, 1]
        opt = self.fenster.optionen()
        rgb, ausschnitt, _ = kern.farben(klein, self.licht_klein)
        self.erkennung.bild(rgb, ausschnitt, float(klein[..., 0].mean()), jetzt)
        self.pruefe_rahmen(opt, jetzt)
        if opt.eigener:                 # den Rahmen zeichnet dann das Fenster
            rahmen = self.eigener_rahmen(opt) or kern.rahmen_von(ausschnitt, rgb.shape)
            bild = Image.fromarray(kern.toene(rgb, opt, rahmen and kern.rahmen_schneiden(rgb, rahmen)))
            self.melde("live", kern.ausrichten(bild, opt), self.erkennung.lage, rahmen, opt)
            return
        bild = Image.fromarray(kern.toene(rgb, opt, kern.zuschneiden(rgb, ausschnitt)))
        if ausschnitt and not opt.ganz:
            o, u, l, r = ausschnitt
            ImageDraw.Draw(bild).rectangle((l + 2, o + 2, r - 3, u - 3), outline=(255, 170, 0), width=2)
        self.melde("live", kern.ausrichten(bild, opt), self.erkennung.lage)


class Ton:
    """Spielt kurze Tonfolgen, ohne das Fenster aufzuhalten."""
    FOLGEN = dict(start=((330, 0.12),), fertig=((660, 0.14), (990, 0.28)),
                  fehler=((220, 0.25), (0, 0.08), (220, 0.25), (0, 0.08), (220, 0.4)))
    PROGRAMME = (["paplay"], ["pw-play"], ["aplay", "-q"])
    RATE = 44100

    def __init__(self, fenster):
        self.fenster = fenster
        self.ordner = tempfile.TemporaryDirectory(prefix="dia-ton-")
        for name, folge in self.FOLGEN.items():
            with wave.open(self.pfad(name), "wb") as w:
                w.setparams((1, 2, self.RATE, 0, "NONE", None))
                w.writeframes(b"".join(self.welle(*ton) for ton in folge))

    def pfad(self, name):
        return os.path.join(self.ordner.name, name + ".wav")

    def welle(self, hoehe, dauer):
        t = np.arange(int(self.RATE * dauer)) / self.RATE
        rampe = np.clip(np.minimum(t, dauer - t) / 0.01, 0, 1)      # gegen Knacken
        return (np.sin(2 * np.pi * hoehe * t) * rampe * 0.5 * 32767).astype("<i2").tobytes()

    def spiele(self, name):
        if self.fenster.optionen().ton:
            threading.Thread(target=self.abspielen, args=(self.pfad(name),), daemon=True).start()

    def abspielen(self, pfad):
        if WINDOWS:
            try:
                winsound.PlaySound(pfad, winsound.SND_FILENAME)
            except RuntimeError:
                pass
            return
        for programm in self.PROGRAMME:
            try:
                if subprocess.run([*programm, pfad], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=5).returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
        GLib.idle_add(lambda: self.fenster.get_display().beep())


class Signal(Gtk.Box):
    """Große farbige Anzeige, die auch mit Blick auf den Scanner auffällt."""
    FARBEN = dict(ruhe=("#3d3d3d", "#ffffff"), einlegen=("#1a5fb4", "#ffffff"),
                  warten=("#f5c211", "#000000"), aufnahme=("#c01c28", "#ffffff"),
                  fertig=("#1a7f4b", "#ffffff"))
    STIL = (".signal { border-radius: 8px; padding: 10px 16px; }"
            ".signal .titel { font-size: 26pt; font-weight: bold; }"
            ".signal .text { font-size: 12pt; }"
            + "".join(f".signal.{n}, .signal.{n} label {{ background: {h}; color: {v}; }}"
                      for n, (h, v) in FARBEN.items()))

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.get_style_context().add_class("signal")
        self.titel = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.titel.get_style_context().add_class("titel")
        self.text = Gtk.Label(xalign=0, wrap=True)
        self.text.get_style_context().add_class("text")
        self.pack_start(self.titel, False, False, 0)
        self.pack_start(self.text, False, False, 0)
        self.stand = None

    def setze(self, art, titel, text):
        if self.stand == (art, titel, text):
            return
        self.stand = art, titel, text
        for name in self.FARBEN:
            self.get_style_context().remove_class(name)
        self.get_style_context().add_class(art)
        self.titel.set_text(titel)
        self.text.set_text(text)


class Bildflaeche(Gtk.ScrolledWindow):
    """Zeigt ein Bild, eingepasst in die verfügbare Fläche.

    Bewusst ohne eigenes Zeichnen, denn das bräuchte zusätzlich python3-gi-cairo. Das
    Rollfenster (ohne Leisten) sorgt nur dafür, dass das Bild die Fenstergröße nicht vorgibt.

    Ein mit `setze` übergebener Rahmen lässt sich mit der Maus ziehen, solange `ziehbar`
    gesetzt ist. `gezogen` wird dann mit (rahmen, fertig) aufgerufen. Fehlt der Rahmen,
    zieht man einen neuen auf.
    """
    FARBE = 0xFFAA00FF
    NAH = 14                    # Bildschirmpunkte, in denen eine Kante greifbar ist
    KLEINSTER = 0.05
    ZEIGER = {"l": "w-resize", "r": "e-resize", "o": "n-resize", "u": "s-resize", "lo": "nw-resize",
              "ro": "ne-resize", "lu": "sw-resize", "ru": "se-resize", "m": "move", "neu": "crosshair"}

    def __init__(self, text):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                         vscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.set_size_request(480, 190)
        self.get_style_context().add_class("bildflaeche")
        self.pixbuf = None
        self.masse = None
        self.anzeige = Gtk.Image()
        self.text = Gtk.Label(label=text)
        self.stapel = Gtk.Stack()
        self.stapel.add(self.text)
        self.stapel.add(self.anzeige)
        self.rahmen = None              # wie angezeigt, also gedreht und gespiegelt
        self.lage = None                # Drehung und Spiegelung des gezeigten Bildes
        self.ziehbar = False
        self.gezogen = lambda rahmen, fertig: None
        self.griff = None               # beim Ziehen: (Kanten, x, y, Rahmen am Anfang)
        self.bewegt = False
        self.zeiger = None
        self.maus = Gtk.EventBox()
        self.maus.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_PRESS_MASK
                             | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.maus.connect("button-press-event", self.maus_gedrueckt)
        self.maus.connect("motion-notify-event", self.maus_bewegt)
        self.maus.connect("button-release-event", self.maus_losgelassen)
        self.maus.add(self.stapel)
        self.add(self.maus)
        self.connect("size-allocate", self.groesse_geaendert)

    def setze(self, bild, text=None, rahmen=None, lage=None, ziehbar=False):
        self.pixbuf = als_pixbuf(bild) if bild is not None else None
        gedreht = self.lage and lage and (self.lage.drehen, self.lage.spiegeln) != (lage.drehen, lage.spiegeln)
        if self.griff is None or not ziehbar or gedreht:        # sonst zieht die Maus gerade daran
            self.maus_losgelassen()
            self.rahmen = rahmen and kern.rahmen_ausrichten(rahmen, lage)
            self.lage, self.ziehbar = lage, ziehbar
            if not ziehbar:
                self.zeige_zeiger(None)
        if text:
            self.text.set_text(text)
        self.masse = None
        self.anpassen()

    def groesse_geaendert(self, *_):
        GLib.idle_add(self.anpassen)

    def anpassen(self):
        if self.pixbuf is None:
            self.stapel.set_visible_child(self.text)
            return False
        b, h = self.pixbuf.get_width(), self.pixbuf.get_height()
        f = min(self.get_allocated_width() / b, self.get_allocated_height() / h)
        masse = max(1, int(b * f)), max(1, int(h * f))
        if masse != self.masse:
            self.masse = masse
            self.skaliert = self.pixbuf.scale_simple(*masse, GdkPixbuf.InterpType.BILINEAR)
            self.zeichne()
            self.stapel.set_visible_child(self.anzeige)
        return False

    def zeichne(self):
        bild = self.skaliert
        if self.rahmen:
            bild = bild.copy()
            b, h = self.masse
            l, o, r, u = self.in_punkten()

            def balken(x1, y1, x2, y2):
                x1, y1, x2, y2 = max(x1, 0), max(y1, 0), min(x2, b), min(y2, h)
                if x2 > x1 and y2 > y1:
                    bild.new_subpixbuf(x1, y1, x2 - x1, y2 - y1).fill(self.FARBE)

            for x in (l - 2, r):
                balken(x, o - 2, x + 2, u + 2)
            for y in (o - 2, u):
                balken(l - 2, y, r + 2, y + 2)
            if self.ziehbar:            # Anfasser an Ecken und Kanten
                for x in (l, (l + r) // 2, r):
                    for y in (o, (o + u) // 2, u):
                        if (x, y) != ((l + r) // 2, (o + u) // 2):
                            balken(x - 5, y - 5, x + 5, y + 5)
        self.anzeige.set_from_pixbuf(bild)

    # ---- Rahmen mit der Maus ziehen
    def in_punkten(self):
        b, h = self.masse
        l, o, r, u = self.rahmen
        return round(l * b), round(o * h), round(r * b), round(u * h)

    def eigener_rahmen(self):
        """Rahmen bezogen auf das Bild des Sensors, also ohne Drehung und Spiegelung."""
        return self.rahmen and kern.rahmen_zurueckrechnen(self.rahmen, self.lage)

    def ort(self, ereignis):
        """Mausposition in Bildpunkten der Anzeige. Das Bild sitzt mittig in der Fläche."""
        return (ereignis.x - (self.maus.get_allocated_width() - self.masse[0]) / 2,
                ereignis.y - (self.maus.get_allocated_height() - self.masse[1]) / 2)

    def kanten_bei(self, x, y):
        if not self.ziehbar or self.pixbuf is None or self.masse is None:
            return None
        if self.rahmen is None:
            return "neu" if 0 <= x <= self.masse[0] and 0 <= y <= self.masse[1] else None
        l, o, r, u = self.in_punkten()
        n = self.NAH
        if not (l - n <= x <= r + n and o - n <= y <= u + n):
            return None
        return (("l" if abs(x - l) <= n else "r" if abs(x - r) <= n else "")
                + ("o" if abs(y - o) <= n else "u" if abs(y - u) <= n else "")) or "m"

    def maus_gedrueckt(self, _, ereignis):
        if ereignis.button != 1 or ereignis.type != Gdk.EventType.BUTTON_PRESS or self.masse is None:
            return False
        x, y = self.ort(ereignis)
        kanten = self.kanten_bei(x, y)
        if kanten:
            self.griff = kanten, x, y, self.rahmen
            self.bewegt = False
        return bool(kanten)

    def maus_bewegt(self, _, ereignis):
        if self.masse is None:
            return False
        x, y = self.ort(ereignis)
        if self.griff is None:
            self.zeige_zeiger(self.kanten_bei(x, y))
            return False
        kanten, x0, y0, anfang = self.griff
        b, h = self.masse
        dx, dy, k = (x - x0) / b, (y - y0) / h, self.KLEINSTER
        if kanten == "neu":
            l, r = sorted(min(max(v / b, 0), 1) for v in (x0, x))
            o, u = sorted(min(max(v / h, 0), 1) for v in (y0, y))
            if r - l < k or u - o < k:
                return True
        else:
            l, o, r, u = anfang
            if kanten == "m":
                dx, dy = min(max(dx, -l), 1 - r), min(max(dy, -o), 1 - u)
                l, o, r, u = l + dx, o + dy, r + dx, u + dy
            if "l" in kanten:
                l = min(max(l + dx, 0), r - k)
            if "r" in kanten:
                r = max(min(r + dx, 1), l + k)
            if "o" in kanten:
                o = min(max(o + dy, 0), u - k)
            if "u" in kanten:
                u = max(min(u + dy, 1), o + k)
        self.rahmen = l, o, r, u
        self.bewegt = True
        self.zeichne()
        self.gezogen(self.eigener_rahmen(), False)
        return True

    def maus_losgelassen(self, *_):
        if self.griff is None:
            return False
        self.griff = None
        if self.bewegt:
            self.gezogen(self.eigener_rahmen(), True)
        return True

    def zeige_zeiger(self, kanten):
        if kanten != self.zeiger:
            self.zeiger = kanten
            self.maus.get_window().set_cursor(
                Gdk.Cursor.new_from_name(self.get_display(), self.ZEIGER[kanten]) if kanten else None)


class Fenster(Gtk.ApplicationWindow):
    GEDULD = 30             # Sekunden, danach lässt sich das Fenster auch bei hängendem Scanner schließen

    def __init__(self, app):
        super().__init__(application=app, title="Dia-Scanner", default_width=1180, default_height=800)
        self.werte = lade_einstellungen()
        self.rahmen = None              # von Hand gezogen, sonst None; wird nicht gemerkt
        self.zieht = False
        self.neuer_stand()
        self.scans = []                 # Pfade in der Reihenfolge des Filmstreifens
        self.letzter = None             # nur dieser lässt sich neu entwickeln
        self.gezeigt = None
        self.zurueck = False            # Scan wurde von selbst gezeigt, danach wieder zum Live-Bild
        self.gezeigt_seit = 0
        self.modus = "getrennt"
        self.lage = "leer"              # was im Fenster liegt, siehe DiaErkennung.lage
        self.anzahl = 0                 # Aufnahmen seit dem Start
        self.fehler = None              # letzter Scan ließ sich nicht speichern
        self.schliesst_seit = None      # Fenster wartet nur noch auf den Arbeits-Thread
        self.fehler_am_ende = None      # letzter Scan ließ sich beim Schließen nicht speichern
        self.ton = Ton(self)
        self.baue()
        self.arbeiter = Arbeiter(self)
        self.connect("delete-event", self.schliessen)
        self.connect("key-press-event", self.taste)
        self.show_all()
        self.aktualisiere_knoepfe()
        self.arbeiter.start()

    # ---- Einstellungen
    def optionen(self):
        """Momentaufnahme der Einstellungen; darf aus dem Arbeits-Thread gelesen werden."""
        return self._stand

    def neuer_stand(self):
        stand = types.SimpleNamespace(**self.werte, rahmen=self.rahmen, zieht=self.zieht)
        if stand.eigener:               # hier zählt der Rahmen, und ausgelöst wird von Hand
            stand.ganz = stand.automatik = False
        self._stand = stand

    def setze_rahmen(self, rahmen, fertig=True):
        self.rahmen, self.zieht = rahmen if self.werte["eigener"] else None, not fertig
        self.neuer_stand()
        self.aktualisiere_knoepfe()

    def setze_wert(self, name, wert):
        self.werte[name] = wert
        self.neuer_stand()
        self.gezeigt_seit = time.monotonic()        # wer etwas einstellt, sieht den Scan noch an
        if name in ("ordner", "name", "format", "aufgenommen"):
            self.zeige_naechsten()

    # ---- Aufbau
    def baue(self):
        stil = Gtk.CssProvider()
        stil.load_from_data(b".bildflaeche, .bildflaeche image, .bildflaeche label"
                            b" { background: #1f1f1f; color: #b0b0b0; }" + Signal.STIL.encode())
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), stil,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        kopf = Gtk.HeaderBar(show_close_button=True, title="Dia-Scanner")
        self.set_titlebar(kopf)
        self.kopf = kopf
        self.k_kalibrieren = self.knopf("Kalibrieren", lambda *_: self.arbeiter.befehl("kalibrieren"),
                                        "Lampe ohne Diahalter einmessen. Einmal genügt.")
        kopf.pack_start(self.k_kalibrieren)
        kopf.pack_end(self.knopf("Ordner öffnen", self.ordner_oeffnen, "Ordner mit den Scans anzeigen"))
        kopf.pack_end(self.knopf("Einstellungen", self.einstellungen_oeffnen, "Allgemeine Einstellungen"))

        quer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.add(quer)
        links = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=10)
        quer.pack_start(links, True, True, 0)

        self.live_bild = Bildflaeche("Suche den Scanner …")
        self.live_bild.gezogen = self.setze_rahmen
        self.scan_bild = Bildflaeche("Noch kein Scan")
        self.stapel = Gtk.Stack()
        self.stapel.add_titled(self.live_bild, "live", "Live-Bild")
        self.stapel.add_titled(self.scan_bild, "scan", "Fertiger Scan")
        self.signal = Signal()
        self.signal.setze("ruhe", "Einen Moment …", "Suche den Scanner.")
        links.pack_start(self.signal, False, False, 0)
        kopfzeile = Gtk.Box(spacing=8)
        kopfzeile.pack_start(Gtk.StackSwitcher(stack=self.stapel), False, False, 0)
        eigener = Gtk.CheckButton(label="Ausschnitt selbst bestimmen", active=self.werte["eigener"], tooltip_text=(
            "Den gelben Rahmen im Live-Bild mit der Maus ziehen. Er gilt, bis du das Dia wechselst."))
        eigener.connect("toggled", self.eigener_geschaltet)
        kopfzeile.pack_end(eigener, False, False, 0)
        self.k_automatisch = self.knopf("Rahmen zurücksetzen", lambda *_: self.setze_rahmen(None),
                                        "Wieder den automatisch erkannten Rahmen nehmen")
        self.k_automatisch.set_no_show_all(True)
        kopfzeile.pack_end(self.k_automatisch, False, False, 0)
        links.pack_start(kopfzeile, False, False, 0)
        links.pack_start(self.stapel, True, True, 0)
        self.stapel.connect("notify::visible-child", self.ansicht_gewechselt)

        self.meldung = Gtk.Label(xalign=0, wrap=True)
        self.meldung.get_style_context().add_class("dim-label")
        links.pack_start(self.meldung, False, False, 0)

        reihe = Gtk.Box(spacing=8)
        links.pack_start(reihe, False, False, 0)
        self.k_scan = self.knopf("Scannen", self.scannen, "Auch mit der Leertaste oder dem Copy-Knopf")
        self.k_scan.get_style_context().add_class("suggested-action")
        self.k_scan.set_size_request(150, 42)
        reihe.pack_start(self.k_scan, False, False, 0)
        self.k_hell = self.knopf("Helles Dia …", lambda *_: self.arbeiter.befehl("hell"),
                                 "Zwei Belichtungen, für viel hellen Himmel oder Schnee")
        reihe.pack_start(self.k_hell, False, False, 0)
        self.k_abbrechen = self.knopf("Abbrechen", lambda *_: self.arbeiter.befehl("abbrechen"))
        reihe.pack_start(self.k_abbrechen, False, False, 0)
        self.s_auto = Gtk.Switch(active=self.werte["automatik"], valign=Gtk.Align.CENTER)
        self.s_auto.connect("notify::active", lambda s, _: (self.setze_wert("automatik", s.get_active()),
                                                            self.aktualisiere_status()))
        reihe.pack_end(self.s_auto, False, False, 0)
        text = Gtk.Label(label="Serien-Scan (automatisch)",
                         tooltip_text="Scannt von selbst, sobald ein neues Dia ruhig im Fenster liegt")
        reihe.pack_end(text, False, False, 0)

        rolle = Gtk.ScrolledWindow(vscrollbar_policy=Gtk.PolicyType.NEVER)
        rolle.set_size_request(-1, 135)
        self.streifen = Gtk.Box(spacing=6)
        rolle.add(self.streifen)
        self.rolle = rolle
        links.pack_start(rolle, False, False, 0)

        seite = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        seite.set_size_request(310, -1)
        quer.pack_start(seite, False, False, 0)
        rechts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin=8)
        seite.add(rechts)
        self.baue_bildregler(self.gruppe(rechts, "Bild"))
        self.baue_ausrichtung(self.gruppe(rechts, "Ausrichtung"))
        self.baue_speichern(self.gruppe(rechts, "Speichern"))
        self.baue_letzter(self.gruppe(rechts, "Gezeigter Scan"))

    @staticmethod
    def knopf(text, aktion, tipp=None):
        k = Gtk.Button(label=text, tooltip_text=tipp)
        k.connect("clicked", aktion)
        return k

    @staticmethod
    def gruppe(eltern, titel):
        rahmen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        ueberschrift = Gtk.Label(xalign=0)
        ueberschrift.set_markup(f"<b>{titel}</b>")
        rahmen.pack_start(ueberschrift, False, False, 0)
        eltern.pack_start(rahmen, False, False, 0)
        return rahmen

    @staticmethod
    def zeile(eltern, text, element):
        z = Gtk.Box(spacing=8)
        z.pack_start(Gtk.Label(label=text, xalign=0, width_chars=11), False, False, 0)
        z.pack_start(element, True, True, 0)
        eltern.pack_start(z, False, False, 0)

    def baue_bildregler(self, g):
        self.regler = {}
        for name, text in (("heller", "Helligkeit"), ("gamma", "Mitteltöne"),
                           ("saettigung", "Farbe"), ("waerme", "Wärme")):
            r = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, *GRENZEN[name], 0.05)
            r.set_value(self.werte[name])
            r.set_value_pos(Gtk.PositionType.RIGHT)
            r.add_mark(BILD_STANDARD[name], Gtk.PositionType.BOTTOM, None)
            r.connect("value-changed", lambda s, n=name: self.setze_wert(n, round(s.get_value(), 2)))
            self.regler[name] = r
            self.zeile(g, text, r)
        g.pack_start(self.knopf("Bildregler zurücksetzen", lambda *_: [
            self.regler[n].set_value(w) for n, w in BILD_STANDARD.items()]), False, False, 0)

    def baue_ausrichtung(self, g):
        reihe = Gtk.Box(spacing=6, homogeneous=True)
        for text, grad in (("⟲ Links", 270), ("⟳ Rechts", 90)):
            reihe.pack_start(self.knopf(text, lambda _, w=grad: self.setze_wert(
                "drehen", (self.werte["drehen"] + w) % 360)), True, True, 0)
        g.pack_start(reihe, False, False, 0)
        for name, text, umkehren in (("spiegeln", "Spiegeln (Dia liegt seitenverkehrt)", False),
                                     ("ganz", "Diarahmen abschneiden", True)):
            c = Gtk.CheckButton(label=text, active=self.werte[name] != umkehren)
            c.connect("toggled", lambda s, n=name, u=umkehren: self.setze_wert(n, s.get_active() != u))
            g.pack_start(c, False, False, 0)
        self.w_abschneiden = c

    def eigener_geschaltet(self, schalter):
        self.setze_wert("eigener", schalter.get_active())
        self.setze_rahmen(None)
        if schalter.get_active():
            self.stapel.set_visible_child_name("live")
        self.aktualisiere_status()

    def baue_speichern(self, g):
        self.w_ordner = Gtk.Button()
        self.w_ordner.set_tooltip_text("Ordner auswählen")
        self.l_ordner = Gtk.Label(ellipsize=Pango.EllipsizeMode.START)
        self.w_ordner.add(self.l_ordner)
        self.w_ordner.connect("clicked", self.ordner_waehlen)
        self.zeile(g, "Ordner", self.w_ordner)
        name = Gtk.Entry(text=self.werte["name"], tooltip_text="Zum Beispiel Urlaub-1978")
        name.connect("changed", self.name_geaendert)
        self.zeile(g, "Name", name)
        datum = Gtk.Entry(text=str(self.werte["aufgenommen"]), placeholder_text="z. B. 1978 oder 7.1978",
                          width_chars=10)
        datum.connect("changed", self.datum_geaendert)
        self.zeile(g, "Aufgenommen", datum)
        self.w_format = Gtk.ComboBoxText()
        for kennung, text in (("jpg", "JPEG"), ("png", "PNG (verlustfrei)"), ("tif", "TIFF (verlustfrei)")):
            self.w_format.append(kennung, text)
        self.zeile(g, "Format", self.w_format)
        self.w_format.connect("changed", lambda s: self.setze_wert("format", s.get_active_id()))
        self.l_naechster = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.l_naechster.get_style_context().add_class("dim-label")
        g.pack_start(self.l_naechster, False, False, 0)
        if not self.w_format.set_active_id(self.werte["format"]):
            self.w_format.set_active_id("jpg")
        self.datum_geaendert(datum)

    def baue_letzter(self, g):
        self.k_neu = self.knopf("Mit aktuellen Reglern neu speichern", self.neu_speichern,
                                "Ersetzt die Datei des letzten Scans, ohne neu zu scannen")
        self.k_oeffnen = self.knopf("Öffnen", lambda *_: self.oeffnen(self.gezeigt),
                                    "Im Bildbetrachter öffnen")
        self.k_loeschen = self.knopf("Papierkorb", self.loeschen, "In den Papierkorb verschieben")
        g.pack_start(self.k_neu, False, False, 0)
        reihe = Gtk.Box(spacing=6, homogeneous=True)
        for k in (self.k_oeffnen, self.k_loeschen):
            reihe.pack_start(k, True, True, 0)
        g.pack_start(reihe, False, False, 0)

    # ---- Anzeige
    def zeige_naechsten(self):
        w = self.werte
        self.l_ordner.set_text(w["ordner"])
        self.l_naechster.set_text("Nächste Datei: " + os.path.basename(
            naechster_pfad(w["ordner"], dateiname(self.optionen()), w["format"])))

    def setze_modus(self, modus, titel=None, text="", art="ruhe"):
        self.modus = modus
        self.aktualisiere_knoepfe()
        if titel is None:
            self.aktualisiere_status()
        else:
            self.signal.setze(art, titel, text)

    def aktualisiere_status(self):
        if self.modus != "bereit":
            return
        serie = self.optionen().automatik
        anzahl = f"{self.anzahl} {'Dia' if self.anzahl == 1 else 'Dias'} aufgenommen. " if self.anzahl else ""
        if self.fehler:
            self.signal.setze("aufnahme", "✖  Nicht gespeichert", self.fehler)
        elif self.lage == "gescannt":
            self.signal.setze("fertig", "✔  Fertig, Dia wechseln", anzahl + (
                "Startet das nächste Dia nicht von selbst, „Scannen“ drücken." if serie else
                "Danach „Scannen“ oder den Copy-Knopf drücken."))
        elif self.werte["eigener"]:
            self.signal.setze("ruhe", "Bereit", "Dia einschieben, gelben Rahmen ziehen, dann „Scannen“ drücken." + (
                " Der Serien-Scan startet dabei nicht von selbst." if self.werte["automatik"] else ""))
        elif not serie:
            self.signal.setze("ruhe", "Bereit", "Dia einschieben, dann „Scannen“ oder den Copy-Knopf drücken.")
        elif self.lage == "hochkant":
            self.signal.setze("warten", "⟳  Hochkant-Dia: quer einlegen",
                              "Sonst fehlt oben und unten etwas. „Scannen“ nimmt es trotzdem so auf.")
        elif self.lage == "leer":
            self.signal.setze("einlegen", "➜  Nächstes Dia einlegen", anzahl +
                              "Startet die Aufnahme nicht von selbst, „Scannen“ drücken.")
        else:
            self.signal.setze("warten", "Dia erkannt, ruhig liegen lassen", "Die Aufnahme startet gleich.")

    def ansicht_gewechselt(self, *_):
        self.zurueck = False
        self.aktualisiere_knoepfe()

    def zurueck_zum_live_bild(self):
        """Nach einem einzelnen Scan, sobald das Dia herausgenommen oder gewechselt wurde."""
        if (self.zurueck and self.werte["zurueck"] and self.modus == "bereit" and self.lage != "gescannt"
                and time.monotonic() - self.gezeigt_seit >= self.werte["ansehen"]):
            self.stapel.set_visible_child_name("live")

    def zeige_aufnahme(self):
        self.setze_modus("arbeit", "●  Aufnahme läuft", "Dia nicht bewegen, bis die Anzeige grün wird.",
                         "aufnahme")

    def aktualisiere_knoepfe(self):
        bereit, schritt = self.modus == "bereit", self.modus == "schritt"
        self.k_scan.set_sensitive(bereit or schritt)
        self.k_scan.set_label("Weiter" if schritt else "Scannen")
        for k in (self.k_hell, self.k_kalibrieren):
            k.set_sensitive(bereit)
        self.k_abbrechen.set_visible(schritt)
        self.k_automatisch.set_visible(self.rahmen is not None)
        self.w_abschneiden.set_sensitive(not self.werte["eigener"])
        self.k_neu.set_sensitive(bereit and self.gezeigt is not None and self.gezeigt == self.letzter)
        for k in (self.k_oeffnen, self.k_loeschen):
            k.set_sensitive(self.gezeigt is not None)

    def ereignis(self, was, *daten):
        """Nachrichten des Arbeits-Threads, läuft im Fenster-Thread."""
        if self.schliesst_seit is not None:
            if was == "speicherfehler":
                self.fehler_am_ende = daten[0]
            return False
        if was == "live":
            bild, lage, *rahmen = daten
            if lage == "hochkant" != self.lage and self.optionen().automatik:
                self.ton.spiele("fehler")
            self.lage = lage
            if rahmen and self.werte["eigener"]:
                self.live_bild.setze(bild, rahmen=self.rahmen or rahmen[0], lage=rahmen[1],
                                     ziehbar=self.modus == "bereit")
            else:
                self.live_bild.setze(bild)
            self.aktualisiere_status()
            self.zurueck_zum_live_bild()
        elif was == "verbunden":
            self.kopf.set_subtitle("Scanner verbunden")
            self.meldung.set_text("" if daten[0] else
                                  "Copy-Knopf nicht freigegeben, siehe 70-dia-scanner.rules.")
            self.k_hell.set_visible(not daten[1])       # sonst belichtet jeder Scan zweimal
            self.setze_modus("bereit")
        elif was == "kalibriert":
            if not daten[0]:
                self.meldung.set_text("Noch nicht kalibriert. Für beste Farben einmal auf "
                                      "„Kalibrieren“ klicken.")
        elif was == "getrennt":
            self.kopf.set_subtitle("Kein Scanner")
            self.live_bild.setze(None, "Kein Scanner")
            self.setze_modus("getrennt", "Kein Scanner", daten[0])
        elif was == "bereit":
            self.setze_modus("bereit")
        elif was == "arbeit":
            self.meldung.set_text("")
            self.setze_modus("arbeit", daten[0])
        elif was == "aufnahme":
            self.meldung.set_text("")
            self.fehler = None
            self.zeige_aufnahme()
            self.ton.spiele("start")
        elif was == "aufgenommen":
            self.anzahl += 1
            self.letzter = None         # bis der neue Scan entwickelt ist
            self.lage = "gescannt"
            self.setze_modus("bereit")
            self.ton.spiele("fertig")
        elif was == "speicherfehler":
            self.fehler = daten[0]
            self.anzahl -= 1
            self.s_auto.set_active(False)       # sonst gehen weitere Dias verloren
            self.aktualisiere_status()
            self.ton.spiele("fehler")
        elif was == "schritt":
            self.stapel.set_visible_child_name("live")
            self.setze_modus("schritt", "Bitte jetzt:", daten[0], "einlegen")
        elif was == "hinweis":
            self.meldung.set_text(daten[0])
        elif was == "rahmen_weg":
            if self.rahmen is daten[0]:
                self.setze_rahmen(None)
        elif was == "gescannt":
            self.neuer_scan(*daten)
        elif was == "ersetzt":
            pfad, gross, klein = daten
            self.meldung.set_text("Neu gespeichert: " + os.path.basename(pfad))
            for kind in self.streifen.get_children():
                if kind.pfad == pfad:
                    kind.gross = gross
                    kind.get_child().get_children()[0].set_from_pixbuf(als_pixbuf(klein))
            if self.gezeigt == pfad:
                self.scan_bild.setze(gross)
                self.gezeigt_seit = time.monotonic()
        return False

    def neuer_scan(self, pfad, gross, klein):
        inhalt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        inhalt.pack_start(Gtk.Image.new_from_pixbuf(als_pixbuf(klein)), True, True, 0)
        inhalt.pack_start(Gtk.Label(label=os.path.basename(pfad), max_width_chars=16,
                                    ellipsize=Pango.EllipsizeMode.MIDDLE), False, False, 0)
        k = Gtk.Button(relief=Gtk.ReliefStyle.NONE, tooltip_text=pfad)
        k.add(inhalt)
        k.pfad, k.gross = pfad, gross
        k.connect("clicked", self.scan_angeklickt)
        self.streifen.pack_start(k, False, False, 0)
        k.show_all()
        kinder = self.streifen.get_children()
        if len(kinder) > 60:            # Speicher begrenzen, Dateien bleiben natürlich erhalten
            kinder[0].destroy()
        self.letzter = pfad
        # Im Serienbetrieb beim Live-Bild bleiben, sonst das Ergebnis zeigen
        einzeln = not self.optionen().automatik
        self.zeige_scan(k, wechseln=einzeln)
        if einzeln:
            self.zurueck, self.gezeigt_seit = True, time.monotonic()
        self.zeige_naechsten()
        if not self.meldung.get_text() or self.meldung.get_text().startswith("Gespeichert: "):
            self.meldung.set_text("Gespeichert: " + pfad)
        GLib.timeout_add(100, self.ans_ende)

    def ans_ende(self):
        a = self.rolle.get_hadjustment()
        a.set_value(a.get_upper())
        return False

    def scan_angeklickt(self, k):
        self.zeige_scan(k, wechseln=True)
        self.zurueck = False            # selbst ausgesucht, also stehen lassen

    def zeige_scan(self, k, wechseln):
        self.gezeigt = k.pfad
        self.scan_bild.setze(k.gross)
        if wechseln:
            self.stapel.set_visible_child_name("scan")
        self.aktualisiere_knoepfe()

    # ---- Aktionen
    def scannen(self, *_):
        if self.modus == "schritt":
            self.arbeiter.befehl("weiter")
        elif self.modus == "bereit":
            self.zeige_aufnahme()
            self.arbeiter.befehl("scan")

    def taste(self, _, ereignis):
        if ereignis.keyval == Gdk.KEY_space and not isinstance(self.get_focus(), Gtk.Entry):
            self.scannen()
            return True
        return False

    def neu_speichern(self, *_):
        self.arbeiter.befehl("neu:" + self.letzter)

    def name_geaendert(self, feld):
        self.setze_wert("name", sauberer_name(feld.get_text()))

    def datum_geaendert(self, feld):
        try:
            kern.lies_datum(feld.get_text())
            symbol, tipp = None, ("Wann das Dia aufgenommen wurde, zum Beispiel 1978, 7.1978 oder "
                                  "14.7.1978. Leer: Der Dateiname enthält das heutige Datum.")
        except ValueError:
            symbol, tipp = "dialog-warning-symbolic", "Bitte so eingeben: 1978, 7.1978 oder 14.7.1978"
        feld.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY, symbol)
        feld.set_tooltip_text(tipp)
        self.setze_wert("aufgenommen", feld.get_text().strip())

    def ordner_waehlen(self, *_):
        d = Gtk.FileChooserNative.new("Ordner für die Scans", self, Gtk.FileChooserAction.SELECT_FOLDER,
                                      "Auswählen", "Abbrechen")
        if os.path.isdir(self.werte["ordner"]):
            d.set_current_folder(self.werte["ordner"])
        if d.run() == Gtk.ResponseType.ACCEPT:
            self.setze_wert("ordner", d.get_filename())
        d.destroy()

    def oeffnen(self, pfad):
        if WINDOWS:
            try:
                os.startfile(pfad)
            except OSError as e:
                self.meldung.set_text(f"Öffnen nicht möglich: {e.strerror}")
            return
        try:
            Gtk.show_uri_on_window(self, Gio.File.new_for_path(pfad).get_uri(), Gdk.CURRENT_TIME)
        except GLib.Error as e:
            self.meldung.set_text(e.message)

    def ordner_oeffnen(self, *_):
        os.makedirs(self.werte["ordner"], exist_ok=True)
        self.oeffnen(self.werte["ordner"])

    def haken(self, name, text, tipp=None):
        c = Gtk.CheckButton(label=text, active=self.werte[name], tooltip_text=tipp)
        c.connect("toggled", lambda s: self.setze_wert(name, s.get_active()))
        return c

    def zahl(self, name, tipp=None):
        z = Gtk.SpinButton.new_with_range(*GRENZEN[name], 1)
        z.set_halign(Gtk.Align.END)
        z.set_value(self.werte[name])
        z.set_tooltip_text(tipp)
        z.connect("value-changed", lambda s: self.setze_wert(name, s.get_value_as_int()))
        return z

    def einstellungen_oeffnen(self, *_):
        """Allgemeine Einstellungen; jede Änderung gilt sofort."""
        d = Gtk.Dialog(title="Einstellungen", transient_for=self, modal=True, resizable=False)
        d.add_button("Schließen", Gtk.ResponseType.CLOSE)
        inhalt = d.get_content_area()
        inhalt.set_property("margin", 14)
        inhalt.set_spacing(16)

        g = self.gruppe(inhalt, "Nach einem einzelnen Scan")
        ansehen = self.zahl("ansehen")
        ansehen.set_sensitive(self.werte["zurueck"])
        zurueck = self.haken("zurueck", "Von selbst zum Live-Bild zurückkehren",
                             "Sobald das Dia herausgenommen oder gewechselt wurde")
        zurueck.connect("toggled", lambda s: ansehen.set_sensitive(s.get_active()))
        g.pack_start(zurueck, False, False, 0)
        self.zeile(g, "Scan mindestens zeigen (Sekunden)", ansehen)

        g = self.gruppe(inhalt, "Qualität")
        self.zeile(g, "Aufnahmen je Belichtung", self.zahl(
            "bilder", "Mehr Aufnahmen ergeben weniger Rauschen, dauern aber länger"))
        qualitaet = self.zahl("qualitaet", "Gilt nur für das Format JPEG")
        qualitaet.set_sensitive(self.werte["format"] == "jpg")
        self.zeile(g, "JPEG-Qualität", qualitaet)

        g = self.gruppe(inhalt, "Ton")
        g.pack_start(self.haken("ton", "Töne beim Scannen",
                                "Ein tiefer Ton: Aufnahme beginnt. Zwei helle Töne: Dia wechseln."),
                     False, False, 0)
        d.connect("response", lambda *_: d.destroy())
        d.show_all()

    def loeschen(self, *_):
        try:
            Gio.File.new_for_path(self.gezeigt).trash(None)
        except GLib.Error as e:
            self.meldung.set_text("Nicht gelöscht: " + e.message)
            return
        self.meldung.set_text("Im Papierkorb: " + os.path.basename(self.gezeigt))
        for kind in self.streifen.get_children():
            if kind.pfad == self.gezeigt:
                kind.destroy()
        if self.letzter == self.gezeigt:
            self.letzter = None
        self.gezeigt = None
        self.scan_bild.setze(None)
        self.stapel.set_visible_child_name("live")
        self.aktualisiere_knoepfe()
        self.zeige_naechsten()

    def schliessen(self, *_):
        """Schließt das Fenster erst, wenn der Arbeits-Thread fertig ist. True hält es offen."""
        if self.schliesst_seit is not None:
            return self.arbeiter.is_alive() and time.monotonic() - self.schliesst_seit < self.GEDULD
        try:
            with kern.ersetzen(EINSTELLUNGEN) as f:
                f.write(json.dumps(self.werte, indent=2, ensure_ascii=False).encode())
        except (OSError, ValueError) as e:      # ValueError: Ordnername nicht als UTF-8 darstellbar
            kern.log.warning("Einstellungen nicht gespeichert: %s", e)
        self.schliesst_seit = time.monotonic()
        self.setze_modus("ende", "Wird beendet …",
                         "Der Scanner wird freigegeben, danach schließt sich das Fenster von selbst.")
        self.arbeiter.beenden()
        # Nachrangig, damit vorher alle Nachrichten des Arbeits-Threads ankommen
        GLib.timeout_add(100, self.warte_auf_ende, priority=GLib.PRIORITY_LOW)
        return True

    def warte_auf_ende(self):
        if self.arbeiter.is_alive():
            if time.monotonic() - self.schliesst_seit >= self.GEDULD:
                self.signal.setze("warten", "Das dauert ungewöhnlich lange",
                                  "Bitte den Scanner abstecken. Hilft das nicht, das Fenster noch einmal schließen.")
            return True
        if self.fehler_am_ende:         # muss auffallen, das Dia ist womöglich schon heraus
            self.signal.setze("aufnahme", "✖  Nicht gespeichert",
                              self.fehler_am_ende + "\nZum Beenden das Fenster noch einmal schließen.")
            return False
        self.destroy()
        return False


def starter_anlegen():
    datei = STARTER + ".desktop"
    ziel = os.path.join(GLib.get_user_data_dir(), "applications", datei)
    os.makedirs(os.path.dirname(ziel), exist_ok=True)
    skript = os.path.abspath(__file__).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    symbol = SYMBOL.replace("\\", "\\\\")
    inhalt = ("[Desktop Entry]\nType=Application\nName=Dia-Scanner\n"
              "Comment=Dias mit dem Rollei DF-S 50 SE scannen\n"
              f'Exec=python3 "{skript}"\nIcon={symbol}\nStartupWMClass={STARTER}\n'
              "Categories=Graphics;Scanning;\n")
    with open(ziel, "w", encoding="utf-8") as f:
        f.write(inhalt)
    print("Menüeintrag angelegt:", ziel)
    schreibtisch = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
    kopie = os.path.join(schreibtisch, datei) if schreibtisch else None
    if kopie and os.path.isfile(kopie):
        with open(kopie, "w", encoding="utf-8") as f:
            f.write(inhalt)
        print("Schreibtisch-Symbol aktualisiert:", kopie)


def main():
    if "--starter" in sys.argv and not WINDOWS:
        starter_anlegen()
        return
    kern.protokoll_starten()
    GLib.set_prgname(STARTER)
    Gdk.set_program_class(STARTER)
    try:
        Gtk.Window.set_default_icon_from_file(SYMBOL)
    except GLib.Error:
        pass                            # ohne SVG-Unterstützung bleibt das allgemeine Symbol
    if WINDOWS:
        Gtk.Settings.get_default().set_property("gtk-font-name", "Segoe UI 9")
    app = Gtk.Application(application_id="de.diascanner.Gui")

    def beenden():                      # Strg+C, Abmelden oder Terminal geschlossen
        for fenster in app.get_windows():
            fenster.close()
        return True

    def oeffnen(_):
        if not app.get_windows():
            Fenster(app)
            for art in () if WINDOWS else (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, art, beenden)
        app.get_windows()[0].present()

    app.connect("activate", oeffnen)
    app.run(None)


if __name__ == "__main__":
    main()
