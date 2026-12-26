#!/usr/bin/env python3
"""Grafische Oberfläche für dia-scan.py (Rollei DF-S 50 SE, USB 0ac8:3370).

  python3 dia-gui.py             Fenster öffnen
  python3 dia-gui.py --starter   Eintrag im Anwendungsmenü anlegen

dia-scan.py muss im selben Ordner liegen. Einstellungen werden in dia-gui.json gemerkt.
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
import select
import subprocess
import sys
import threading
import time
import types

import numpy as np
from PIL import Image

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango  # noqa: E402

ORDNER = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("dia_scan", os.path.join(ORDNER, "dia-scan.py"))
kern = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kern)

EINSTELLUNGEN = os.path.join(ORDNER, "dia-gui.json")
BILD_STANDARD = dict(heller=0.0, gamma=1.45, saettigung=1.0, waerme=0.0)
STANDARD = dict(BILD_STANDARD, drehen=0, spiegeln=False, ganz=False, bilder=4, automatik=False,
                ordner=os.path.join(ORDNER, "scans"), name="dia", aufgenommen="", format="jpg", qualitaet=95)
VORSCHAU = kern.VORSCHAU
VORSCHAU_BYTES = VORSCHAU[0] * VORSCHAU[1] * 2


def lade_einstellungen():
    werte = dict(STANDARD)
    try:
        with open(EINSTELLUNGEN, encoding="utf-8") as f:
            gelesen = json.load(f)
        werte.update({k: v for k, v in gelesen.items()
                      if k in STANDARD and isinstance(v, (type(STANDARD[k]), int, float))})
    except (OSError, ValueError, AttributeError):
        pass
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
    NEU = 0.10              # Mindestunterschied zum zuletzt gescannten Dia

    def __init__(self):
        self.verlauf = collections.deque()
        self.gescannt = None
        self.weg = 0

    def neu_beginnen(self):
        self.verlauf.clear()

    def bild(self, rgb, ausschnitt, hell, jetzt):
        g = np.maximum(rgb[..., 1], 0)
        h, b = g.shape[0] // 16 * 16, g.shape[1] // 20 * 20
        klein = g[:h, :b].reshape(16, h // 16, 20, b // 20).mean((1, 3))
        klein = klein / max(klein.mean(), 1e-3)
        self.klein = klein
        breit = ausschnitt is not None and (ausschnitt[3] - ausschnitt[2]) > 0.8 * g.shape[1]
        rand = ausschnitt is not None and ausschnitt[0] > 0       # ohne Halter kein Rahmen
        self.da = breit and rand and klein[3:-3, 3:-3].std() > 0.05
        self.weg = 0 if self.da else self.weg + 1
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
    def neues_dia(self):
        return self.da and self.ruhig and (
            self.gescannt is None or abs(self.gescannt - self.klein).mean() > self.NEU)


class Arbeiter(threading.Thread):
    """Spricht mit dem Scanner. Alles, was dauert, läuft hier statt im Fenster."""

    def __init__(self, fenster):
        super().__init__(daemon=True)
        self.fenster = fenster
        self.befehle = queue.Queue()
        self.weckruf = os.pipe()
        self.ende = False
        self.erkennung = DiaErkennung()
        self.rohbild = None             # letzter Scan: normal, kurz, rahmen, pfad, aufgenommen
        self.rahmen = None              # von Hand gezogener Rahmen, wie zuletzt gesehen
        self.rahmen_dia = None          # das Dia, zu dem er gehört
        self.rahmen_seit = 0
        self.anders_seit = None         # seit wann ein anderes Dia zu sehen ist
        self.verworfen = None
        kern.hinweis = lambda text: self.melde("hinweis", text)

    # ---- vom Fenster aufgerufen
    def befehl(self, name, *daten):
        self.befehle.put((name, *daten) if daten else name)
        os.write(self.weckruf[1], b"x")

    def beenden(self):
        self.ende = True
        self.befehl("ende")

    # ---- im Arbeits-Thread
    def melde(self, was, *daten):
        GLib.idle_add(self.fenster.ereignis, was, *daten)

    def run(self):
        while not self.ende:
            scanner = None
            try:
                scanner = kern.Scanner(kern.finde_scanner())
                self.betrieb(scanner)
            except Abbruch:
                pass
            except kern.ScanFehler as e:
                self.melde("getrennt", str(e))
                self.pause(3)
            except Exception as e:      # Fenster soll auch bei Unerwartetem weiterlaufen
                self.melde("getrennt", f"{type(e).__name__}: {e}")
                self.pause(3)
            finally:
                if scanner:
                    scanner.schliessen()

    def pause(self, sekunden):
        bis = time.monotonic() + sekunden
        while not self.ende and time.monotonic() < bis:
            time.sleep(0.1)
        while not self.befehle.empty():
            self.befehle.get()

    def betrieb(self, scanner):
        self.scanner = scanner
        self.geraet = scanner.geraet
        bedienung = kern.Bedienung(self.geraet)
        self.knopf = bedienung.knopf
        self.knopf_lesen = bedienung._gedrueckt
        self.bedienung = bedienung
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
                    kern.finde_scanner()        # abgezogen? Dann neu verbinden
                    kern.vorbereiten(self.geraet)
                    self.melde("hinweis", str(e))
                self.erkennung.neu_beginnen()
                self.melde("bereit")
        finally:
            if bedienung.knopf is not None:
                os.close(bedienung.knopf)
                bedienung.knopf = None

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
        self.melde("arbeit", "Einen Moment …")
        return ""

    def scan(self, eingeregelt, doppelt=False):
        opt = self.fenster.optionen()
        if self.anders_seit is not None and time.monotonic() - self.anders_seit > 0.5:
            self.rahmen_verwerfen()         # Dia gerade erst gewechselt
        self.anders_seit = None
        gesehen = getattr(self.erkennung, "klein", None)
        self.melde("arbeit", "Scanne … Dia bitte nicht bewegen")
        if doppelt or self.scanner.sensor:
            normal, kurz = kern.aufnehmen_doppelt(self.scanner, opt.bilder, self)
            gesehen = getattr(self.erkennung, "klein", None)
        else:
            normal, kurz = kern.aufnehmen(self.scanner, opt.bilder, regeln=not eingeregelt), None
        opt = self.fenster.optionen()       # Regler können sich inzwischen geändert haben
        bild, rahmen = kern.entwickeln(normal, self.licht, opt, kurz, self.eigener_rahmen(opt))
        aufgenommen = None
        try:
            datum = kern.lies_datum(str(opt.aufgenommen))
            aufgenommen = datum and datum[1]
        except ValueError:
            self.melde("hinweis", "Das Aufnahmedatum ist nicht lesbar, der Name enthält das heutige Datum.")
        pfad = naechster_pfad(opt.ordner, dateiname(opt), opt.format)
        self.rohbild = types.SimpleNamespace(normal=normal, kurz=kurz, rahmen=rahmen, pfad=pfad,
                                             aufgenommen=aufgenommen)
        self.sichern(bild, pfad, opt)
        self.erkennung.gescannt, self.erkennung.weg = gesehen, 0
        self.melde("gescannt", pfad, self.vorschaubild(bild, 1400), self.vorschaubild(bild, 150))

    def sichern(self, bild, pfad, opt):
        try:
            kern.speichern(bild, pfad, opt.qualitaet, self.rohbild.aufgenommen)
        except OSError as e:
            raise kern.ScanFehler(f"Speichern nicht möglich: {e}")

    def neu_entwickeln(self, pfad, rahmen=None):
        """Letzten Scan mit den aktuellen Reglern und evtl. neuem Rahmen noch einmal speichern."""
        opt, roh = self.fenster.optionen(), self.rohbild
        bild, roh.rahmen = kern.entwickeln(roh.normal, self.licht, opt, roh.kurz, rahmen or roh.rahmen)
        self.sichern(bild, pfad, opt)
        self.melde("ersetzt", pfad, self.vorschaubild(bild, 1400), self.vorschaubild(bild, 150))

    def ganz_zeigen(self, pfad, automatisch=False):
        """Letzten Scan unbeschnitten ans Fenster geben, um den Rahmen zu ändern.

        Mit `automatisch` wird der Rahmen neu gesucht statt der zuletzt benutzte gezeigt.
        """
        opt, roh = self.fenster.optionen(), self.rohbild
        opt = types.SimpleNamespace(**{**vars(opt), "ganz": True})
        bild, rahmen = kern.entwickeln(roh.normal, self.licht, opt, roh.kurz,
                                        None if automatisch else roh.rahmen)
        self.melde("ganzbild", pfad, self.vorschaubild(bild, 1400), rahmen, opt)

    def eigener_rahmen(self, opt):
        return None if opt.rahmen is self.verworfen else opt.rahmen

    def rahmen_verwerfen(self):
        self.verworfen = self.rahmen
        self.melde("rahmen_weg", self.rahmen)

    def pruefe_rahmen(self, opt, jetzt):
        """Ein von Hand gezogener Rahmen gilt, bis ein anderes Dia zu sehen ist."""
        klein = self.erkennung.klein
        if opt.rahmen is not self.rahmen:
            self.rahmen, self.rahmen_dia, self.rahmen_seit = opt.rahmen, klein, jetzt
            self.anders_seit = None
        elif self.eigener_rahmen(opt) is None or opt.rahmen_fest or opt.zieht:
            self.rahmen_dia, self.anders_seit = klein, None
        elif abs(klein - self.rahmen_dia).mean() <= DiaErkennung.NEU:
            self.anders_seit = None
        elif self.anders_seit is None:
            self.anders_seit = jetzt
        elif jetzt - self.anders_seit > 2:
            self.anders_seit = None
            self.rahmen_verwerfen()

    @staticmethod
    def vorschaubild(bild, groesse):
        klein = bild.copy()
        klein.thumbnail((groesse, groesse))
        return klein

    def live(self, gefuehrt=False):
        """Zeigt das Live-Bild, bis etwas zu tun ist, und gibt den Befehl zurück."""
        b, h = VORSCHAU
        kern.v4l2(self.geraet, f"--set-fmt-video=width={b},height={h},pixelformat=YUYV")
        kamera = subprocess.Popen(["v4l2-ctl", "-d", self.geraet, "--stream-mmap", "--stream-to=-"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, bufsize=0)
        aus = kamera.stdout.fileno()
        puffer = bytearray()
        regler = None
        beginn = letztes = time.monotonic()
        try:
            while True:
                quellen = [aus, self.weckruf[0]]
                if self.bedienung.knopf is not None:
                    quellen.append(self.bedienung.knopf)
                bereit = select.select(quellen, [], [], 1)[0]
                jetzt = time.monotonic()
                if self.weckruf[0] in bereit:
                    os.read(self.weckruf[0], 1)
                    befehl = self.befehle.get()
                    if befehl in ("ende", "abbrechen") and (gefuehrt or self.ende):
                        raise Abbruch
                    if isinstance(befehl, tuple):
                        # Inzwischen kann ein neuer Scan dazugekommen sein, dann nichts tun
                        if self.rohbild and self.rohbild.pfad == befehl[1]:
                            {"neu": self.neu_entwickeln, "ganzbild": self.ganz_zeigen}[befehl[0]](*befehl[1:])
                    elif befehl == "weiter":
                        if gefuehrt:
                            return befehl
                    elif not gefuehrt and befehl != "abbrechen":
                        return befehl
                if self.bedienung.knopf in bereit and self.knopf_lesen() and jetzt > beginn + 0.7:
                    return "weiter" if gefuehrt else "scan"
                if aus in bereit:
                    daten = os.read(aus, 1 << 20)
                    if not daten:
                        raise kern.ScanFehler("Der Scanner liefert kein Bild mehr. "
                                              "Benutzt ihn gerade ein anderes Programm?")
                    puffer += daten
                    if len(puffer) >= VORSCHAU_BYTES:
                        roh = np.frombuffer(bytes(puffer[:VORSCHAU_BYTES]), np.uint8)
                        del puffer[:VORSCHAU_BYTES]
                        letztes = jetzt
                        roh = roh.reshape(h, b, 2)
                        if self.scanner.sensor:
                            if regler is None:
                                regler = kern.Belichtung(self.scanner.sensor, self.scanner.zeit)
                            elif regler.bild(roh):
                                self.scanner.zeit = regler.zeit
                        self.zeige(roh, jetzt)
                        opt = self.fenster.optionen()
                        if (not gefuehrt and opt.automatik and self.erkennung.neues_dia
                                and not opt.zieht and jetzt - self.rahmen_seit > 3):
                            return "auto"
                elif jetzt - letztes > 8:
                    raise kern.ScanFehler("Der Scanner liefert kein Bild. Bitte ab- und anstecken.")
        finally:
            kamera.terminate()
            kamera.stdout.close()
            kamera.wait()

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
        rahmen = self.eigener_rahmen(opt) or kern.rahmen_von(ausschnitt, rgb.shape)
        bild = Image.fromarray(kern.toene(rgb, opt, kern.zuschneiden(rgb, rahmen)))
        bild = bild.resize((640, 480), Image.BILINEAR)      # 5:4-Vorschau entzerren
        self.melde("live", kern.ausrichten(bild, opt), rahmen, opt, self.erkennung.da, self.erkennung.ruhig)


class Bildflaeche(Gtk.ScrolledWindow):
    """Zeigt ein Bild, eingepasst in die verfügbare Fläche.

    Bewusst ohne eigenes Zeichnen, denn das bräuchte zusätzlich python3-gi-cairo. Das
    Rollfenster (ohne Leisten) sorgt nur dafür, dass das Bild die Fenstergröße nicht vorgibt.

    Der gelbe Rahmen lässt sich mit der Maus ziehen, solange `ziehbar` gesetzt ist. `gezogen`
    wird dann mit (rahmen, fertig) aufgerufen. Fehlt der Rahmen, zieht man einen neuen auf.
    """
    FARBE = 0xFFAA00FF
    NAH = 14                    # Bildschirmpunkte, in denen eine Kante greifbar ist
    KLEINSTER = 0.05
    ZEIGER = {"l": "w-resize", "r": "e-resize", "o": "n-resize", "u": "s-resize", "lo": "nw-resize",
              "ro": "ne-resize", "lu": "sw-resize", "ru": "se-resize", "m": "move", "neu": "crosshair"}

    def __init__(self, text):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
                         vscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.set_size_request(480, 340)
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
        if self.griff is None or not ziehbar:       # sonst zieht die Maus gerade daran
            if self.griff and self.bewegt:
                self.gezogen(self.eigener_rahmen(), True)
            self.griff = None
            self.rahmen = rahmen and kern.rahmen_ausrichten(rahmen, lage)
            self.lage, self.ziehbar = lage, ziehbar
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
    def __init__(self, app):
        super().__init__(application=app, title="Dia-Scanner", default_width=1180, default_height=800)
        self.werte = lade_einstellungen()
        self.rahmen = None              # von Hand gezogen, sonst None; wird nicht gemerkt
        self.rahmen_fest = False
        self.zieht = False
        self.bearbeitet = False         # Rahmen des letzten Scans wird gerade geändert
        self.neuer_stand()
        self.letzter = None             # nur dieser lässt sich neu entwickeln
        self.gezeigt = None
        self.modus = "getrennt"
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
        self._stand = types.SimpleNamespace(**self.werte, rahmen=self.rahmen,
                                            rahmen_fest=self.rahmen_fest, zieht=self.zieht)

    def setze_wert(self, name, wert):
        self.werte[name] = wert
        self.neuer_stand()
        if name in ("ordner", "name", "format", "aufgenommen"):
            self.zeige_naechsten()

    def setze_rahmen(self, rahmen, fertig=True):
        self.rahmen, self.zieht = rahmen, not fertig
        self.neuer_stand()
        self.aktualisiere_knoepfe()

    # ---- Aufbau
    def baue(self):
        stil = Gtk.CssProvider()
        stil.load_from_data(b".bildflaeche, .bildflaeche image, .bildflaeche label"
                            b" { background: #1f1f1f; color: #b0b0b0; }")
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), stil,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        kopf = Gtk.HeaderBar(show_close_button=True, title="Dia-Scanner")
        self.set_titlebar(kopf)
        self.kopf = kopf
        self.k_kalibrieren = self.knopf("Kalibrieren", lambda *_: self.arbeiter.befehl("kalibrieren"),
                                        "Lampe ohne Diahalter einmessen. Einmal genügt.")
        kopf.pack_start(self.k_kalibrieren)
        kopf.pack_end(self.knopf("Ordner öffnen", self.ordner_oeffnen, "Ordner mit den Scans anzeigen"))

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
        links.pack_start(Gtk.StackSwitcher(stack=self.stapel, halign=Gtk.Align.CENTER), False, False, 0)
        links.pack_start(self.stapel, True, True, 0)
        self.stapel.connect("notify::visible-child", lambda *_: self.aktualisiere_knoepfe())

        self.status = Gtk.Label(xalign=0, wrap=True)
        self.meldung = Gtk.Label(xalign=0, wrap=True)
        self.meldung.get_style_context().add_class("dim-label")
        links.pack_start(self.status, False, False, 0)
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
        self.k_ausschnitt = self.knopf("Ausschnitt ändern …", self.ausschnitt_aendern,
                                       "Rahmen des letzten Scans ändern, ohne neu zu scannen")
        self.k_verwerfen = self.knopf("Änderung verwerfen", lambda *_: self.bearbeiten_beenden())
        for k in (self.k_ausschnitt, self.k_verwerfen):
            k.set_no_show_all(True)     # sonst wird das Fenster beim Start breiter
            reihe.pack_start(k, False, False, 0)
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
        rechts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin=10)
        seite.add(rechts)
        self.baue_bildregler(self.gruppe(rechts, "Bild"))
        self.baue_ausrichtung(self.gruppe(rechts, "Ausrichtung"))
        self.baue_ausschnitt(self.gruppe(rechts, "Ausschnitt"))
        self.baue_speichern(self.gruppe(rechts, "Speichern"))
        self.baue_letzter(self.gruppe(rechts, "Gezeigter Scan"))

    @staticmethod
    def knopf(text, aktion, tipp=None):
        k = Gtk.Button(label=text, tooltip_text=tipp)
        k.connect("clicked", aktion)
        return k

    @staticmethod
    def gruppe(eltern, titel):
        rahmen = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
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
        for name, text, von, bis in (("heller", "Helligkeit", -2, 2), ("gamma", "Mitteltöne", 0.8, 2.6),
                                     ("saettigung", "Farbe", 0, 2), ("waerme", "Wärme", -1, 1)):
            r = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, von, bis, 0.05)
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
        c = Gtk.CheckButton(label="Spiegeln (Dia liegt seitenverkehrt)", active=self.werte["spiegeln"])
        c.connect("toggled", lambda s: self.setze_wert("spiegeln", s.get_active()))
        g.pack_start(c, False, False, 0)

    def baue_ausschnitt(self, g):
        c = Gtk.CheckButton(label="Diarahmen abschneiden", active=not self.werte["ganz"])
        c.connect("toggled", lambda s: (self.setze_wert("ganz", not s.get_active()),
                                        self.aktualisiere_knoepfe()))
        g.pack_start(c, False, False, 0)
        text = Gtk.Label(xalign=0, wrap=True, max_width_chars=34,
                         label="Den gelben Rahmen im Live-Bild mit der Maus ziehen. "
                               "Er gilt, bis du das Dia wechselst.")
        text.get_style_context().add_class("dim-label")
        g.pack_start(text, False, False, 0)
        c = Gtk.CheckButton(label="Rahmen für alle Dias behalten",
                            tooltip_text="Der von Hand gezogene Rahmen bleibt auch beim nächsten Dia")
        c.connect("toggled", self.rahmen_behalten)
        g.pack_start(c, False, False, 0)
        self.k_automatisch = self.knopf("Rahmen wieder automatisch", self.rahmen_automatisch,
                                        "Im Live-Bild und bei „Ausschnitt ändern …“")
        g.pack_start(self.k_automatisch, False, False, 0)

    def rahmen_automatisch(self, *_):
        if self.aendert_scan():
            self.arbeiter.befehl("ganzbild", self.letzter, True)
        else:
            self.setze_rahmen(None)

    def aendert_scan(self):
        return self.bearbeitet and self.stapel.get_visible_child_name() == "scan"

    def rahmen_behalten(self, schalter):
        self.rahmen_fest = schalter.get_active()
        self.neuer_stand()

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
        self.w_qualitaet = Gtk.SpinButton.new_with_range(60, 100, 1)
        self.w_qualitaet.set_value(self.werte["qualitaet"])
        self.w_qualitaet.connect("value-changed", lambda s: self.setze_wert("qualitaet", s.get_value_as_int()))
        self.zeile(g, "JPEG-Qualität", self.w_qualitaet)
        self.w_format.connect("changed", lambda s: (self.setze_wert("format", s.get_active_id()),
                                                    self.w_qualitaet.set_sensitive(s.get_active_id() == "jpg")))
        bilder = Gtk.SpinButton.new_with_range(1, 16, 1)
        bilder.set_value(self.werte["bilder"])
        bilder.set_tooltip_text("Mehr Aufnahmen ergeben weniger Rauschen, dauern aber länger")
        bilder.connect("value-changed", lambda s: self.setze_wert("bilder", s.get_value_as_int()))
        self.zeile(g, "Aufnahmen", bilder)
        self.l_naechster = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.l_naechster.get_style_context().add_class("dim-label")
        g.pack_start(self.l_naechster, False, False, 0)
        if not self.w_format.set_active_id(self.werte["format"]):
            self.w_format.set_active_id("jpg")
        self.datum_geaendert(datum)

    def baue_letzter(self, g):
        self.k_neu = self.knopf("Mit aktuellen Reglern neu speichern", self.neu_speichern,
                                "Ersetzt die Datei des letzten Scans, ohne neu zu scannen")
        self.k_oeffnen = self.knopf("Im Bildbetrachter öffnen", lambda *_: self.oeffnen(self.gezeigt))
        self.k_loeschen = self.knopf("In den Papierkorb", self.loeschen)
        for k in (self.k_neu, self.k_oeffnen, self.k_loeschen):
            g.pack_start(k, False, False, 0)

    # ---- Anzeige
    def zeige_naechsten(self):
        w = self.werte
        self.l_ordner.set_text(w["ordner"])
        self.l_naechster.set_text("Nächste Datei: " + os.path.basename(
            naechster_pfad(w["ordner"], dateiname(self.optionen()), w["format"])))

    def setze_modus(self, modus, text=None):
        self.modus = modus
        self.aktualisiere_knoepfe()
        if text is None:
            self.aktualisiere_status()
        else:
            self.status.set_text(text)

    def aktualisiere_status(self, da=None, ruhig=None):
        if self.modus != "bereit":
            return
        if self.werte["automatik"]:
            text = ("Serien-Scan läuft: nächstes Dia einschieben." if not da else
                    "Serien-Scan läuft: Dia erkannt …" if not ruhig else
                    "Dia ist gescannt. Nächstes Dia einschieben.")
        else:
            text = "Bereit. Dia einschieben, dann Scannen oder den Copy-Knopf drücken."
        if self.status.get_text() != text:
            self.status.set_text(text)

    def aktualisiere_knoepfe(self):
        bereit, schritt = self.modus == "bereit", self.modus == "schritt"
        self.k_scan.set_sensitive(bereit or schritt)
        self.k_scan.set_label("Weiter" if schritt else "Scannen")
        for k in (self.k_hell, self.k_kalibrieren):
            k.set_sensitive(bereit)
        self.k_abbrechen.set_visible(schritt)
        aenderbar = bereit and self.gezeigt is not None and self.gezeigt == self.letzter
        self.k_neu.set_sensitive(aenderbar and not self.bearbeitet)
        self.k_ausschnitt.set_sensitive(aenderbar and not self.werte["ganz"])
        self.k_ausschnitt.set_visible(self.stapel.get_visible_child_name() == "scan")
        self.k_ausschnitt.set_label("Ausschnitt übernehmen" if self.bearbeitet else "Ausschnitt ändern …")
        self.k_verwerfen.set_visible(self.aendert_scan())
        self.k_automatisch.set_sensitive(bereit if self.aendert_scan() else self.rahmen is not None)
        for k in (self.k_oeffnen, self.k_loeschen):
            k.set_sensitive(self.gezeigt is not None)

    def ereignis(self, was, *daten):
        """Nachrichten des Arbeits-Threads, läuft im Fenster-Thread."""
        if was == "live":
            bild, rahmen, lage, da, ruhig = daten
            ganz = self.werte["ganz"]
            self.live_bild.setze(bild, rahmen=None if ganz else self.rahmen or rahmen, lage=lage,
                                 ziehbar=not ganz)
            self.aktualisiere_status(da, ruhig)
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
            self.setze_modus("getrennt", daten[0])
        elif was == "bereit":
            self.setze_modus("bereit")
        elif was == "arbeit":
            self.meldung.set_text("")
            self.setze_modus("arbeit", daten[0])
        elif was == "schritt":
            self.stapel.set_visible_child_name("live")
            self.setze_modus("schritt", daten[0])
        elif was == "hinweis":
            self.meldung.set_text(daten[0])
        elif was == "rahmen_weg":
            if self.rahmen is daten[0]:
                self.setze_rahmen(None)
        elif was == "ganzbild":
            pfad, bild, rahmen, lage = daten
            if pfad == self.gezeigt:
                self.bearbeitet = True
                self.scan_bild.setze(bild, rahmen=rahmen or (0, 0, 1, 1), lage=lage, ziehbar=True)
                self.stapel.set_visible_child_name("scan")
                self.meldung.set_text(("" if rahmen else "Kein Diarahmen erkannt. ")
                                      + "Gelben Rahmen ziehen, dann „Ausschnitt übernehmen“.")
                self.aktualisiere_knoepfe()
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
        return False

    def neuer_scan(self, pfad, gross, klein):
        inhalt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        inhalt.pack_start(Gtk.Image.new_from_pixbuf(als_pixbuf(klein)), True, True, 0)
        inhalt.pack_start(Gtk.Label(label=os.path.basename(pfad), max_width_chars=16,
                                    ellipsize=Pango.EllipsizeMode.MIDDLE), False, False, 0)
        k = Gtk.Button(relief=Gtk.ReliefStyle.NONE, tooltip_text=pfad)
        k.add(inhalt)
        k.pfad, k.gross = pfad, gross
        k.connect("clicked", lambda b: self.zeige_scan(b, wechseln=True))
        self.streifen.pack_start(k, False, False, 0)
        k.show_all()
        kinder = self.streifen.get_children()
        if len(kinder) > 60:            # Speicher begrenzen, Dateien bleiben natürlich erhalten
            kinder[0].destroy()
        self.letzter = pfad
        # Im Serienbetrieb beim Live-Bild bleiben, sonst das Ergebnis zeigen
        self.zeige_scan(k, wechseln=not self.werte["automatik"])
        self.zeige_naechsten()
        if not self.meldung.get_text():
            self.meldung.set_text("Gespeichert: " + pfad)
        self.get_display().beep()
        GLib.timeout_add(100, self.ans_ende)

    def ans_ende(self):
        a = self.rolle.get_hadjustment()
        a.set_value(a.get_upper())
        return False

    def zeige_scan(self, k, wechseln):
        self.gezeigt = k.pfad
        self.bearbeitet = False
        self.scan_bild.setze(k.gross)
        if wechseln:
            self.stapel.set_visible_child_name("scan")
        self.aktualisiere_knoepfe()

    # ---- Aktionen
    def scannen(self, *_):
        if self.modus == "schritt":
            self.arbeiter.befehl("weiter")
        elif self.modus == "bereit":
            self.setze_modus("arbeit", "Scanne …")
            self.arbeiter.befehl("scan")

    def taste(self, _, ereignis):
        if ereignis.keyval == Gdk.KEY_space and not isinstance(self.get_focus(), Gtk.Entry):
            self.scannen()
            return True
        return False

    def neu_speichern(self, *_):
        self.arbeiter.befehl("neu", self.letzter)

    def ausschnitt_aendern(self, *_):
        if not self.bearbeitet:
            self.arbeiter.befehl("ganzbild", self.letzter)
            return
        self.arbeiter.befehl("neu", self.letzter, self.scan_bild.eigener_rahmen())
        self.bearbeiten_beenden("Speichere …")

    def bearbeiten_beenden(self, meldung=""):
        self.meldung.set_text(meldung)
        for kind in self.streifen.get_children():
            if kind.pfad == self.gezeigt:
                self.zeige_scan(kind, wechseln=False)

    def name_geaendert(self, feld):
        sauber = re.sub(r"[/\\\0]", "-", feld.get_text()).strip().lstrip(".")
        self.setze_wert("name", sauber or "dia")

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
        try:
            Gtk.show_uri_on_window(self, Gio.File.new_for_path(pfad).get_uri(), Gdk.CURRENT_TIME)
        except GLib.Error as e:
            self.meldung.set_text(e.message)

    def ordner_oeffnen(self, *_):
        os.makedirs(self.werte["ordner"], exist_ok=True)
        self.oeffnen(self.werte["ordner"])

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
        self.bearbeitet = False
        self.scan_bild.setze(None)
        self.stapel.set_visible_child_name("live")
        self.aktualisiere_knoepfe()
        self.zeige_naechsten()

    def schliessen(self, *_):
        try:
            with open(EINSTELLUNGEN, "w", encoding="utf-8") as f:
                json.dump(self.werte, f, indent=2, ensure_ascii=False)
        except OSError:
            pass
        self.hide()
        self.arbeiter.beenden()
        self.arbeiter.join(12)          # Kamera freigeben und auf Standard zurückstellen
        return False


def starter_anlegen():
    ziel = os.path.join(GLib.get_user_data_dir(), "applications", "dia-scanner.desktop")
    os.makedirs(os.path.dirname(ziel), exist_ok=True)
    skript = os.path.abspath(__file__).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    with open(ziel, "w", encoding="utf-8") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Dia-Scanner\n"
                "Comment=Dias mit dem Rollei DF-S 50 SE scannen\n"
                f'Exec=python3 "{skript}"\nIcon=scanner\nCategories=Graphics;Scanning;\n')
    print("Menüeintrag angelegt:", ziel)


def main():
    if "--starter" in sys.argv:
        starter_anlegen()
        return
    app = Gtk.Application(application_id="de.diascanner.Gui")
    app.connect("activate", lambda a: (a.get_active_window() or Fenster(a)).present())
    app.run(None)


if __name__ == "__main__":
    main()
