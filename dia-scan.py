#!/usr/bin/env python3
"""Dias mit dem Rollei DF-S 50 SE (USB 0ac8:3370) unter Linux scannen.

  python3 dia-scan.py --kalibrieren   einmalig, mit ganz herausgezogenem Diahalter
  python3 dia-scan.py                 Dias nacheinander scannen
  python3 dia-scan.py --hilfe         alle Optionen

Alle Dateien landen im Ordner dieses Skripts (Bilder in scans/).
Braucht: v4l-utils, python3-numpy, python3-pillow (Mint: python3-pil).
Unter Windows nutzt dia-gui.py dieses Skript zusammen mit dia_windows.py, im Terminal
laeuft es nur unter Linux.
"""
import argparse
import contextlib
import ctypes
import datetime
import glob
import logging
import logging.handlers
import os
import re
import select
import struct
import subprocess
import sys
import threading
import time

import numpy as np
from PIL import Image

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import dia_windows
else:
    import fcntl

ORDNER = os.path.dirname(os.path.abspath(__file__))
DATEN = dia_windows.datenordner() if WINDOWS else ORDNER     # Kalibrierung und Einstellungen
KALIBRIERUNG = os.path.join(DATEN, "kalibrierung.npz")
PROTOKOLL = os.path.join(DATEN, "dia-scanner.log")
BREITE, HOEHE = 2592, 1944

# Aus Messbildern dieses Scanners bestimmt. Die Kamera skaliert die Farbanteile mit
# Saettigung/3 (Cb) bzw. Saettigung/2.76 (Cr); hier wird das zurueckgerechnet.
# Bei Saettigung 4 laeuft der Blauanteil nicht ueber, bei 5 (Standard) schon.
SAETTIGUNG = 4
FAKTOR_CB, FAKTOR_CR = 3.0 / SAETTIGUNG, 2.76 / SAETTIGUNG
SCHWARZ = np.array([5, 9, 9], np.float32)
WEISS_STANDARD = np.array([33, 57, 149], np.float32)   # Lampe ohne Dia, R:G:B
VOLL = 246.0                                           # hoechster Wert der Kamera

# Verstaerkung am Bildsensor fuer Rot, Gruen, Blau (8 = einfach). Ab Werk ist Blau am
# staerksten verstaerkt, obwohl die Lampe schon blau ist. DIREKT gleicht die Lampe aus.
WERK, DIREKT = (8, 9, 12), (23, 15, 8)
# Zeigt links und rechts nur je 16 und oben 24 Punkte weniger als ein Scan. Bei 1280x1024 schneidet
# der Scanner an beiden Seiten rund 96 ab, bei 640x480 rechts 32, und das Bild ist groeber.
VORSCHAU = (1600, 1200)
VORSCHAU_BEREICH = (16, 24, 2576, 1944)     # links, oben, rechts, unten im vollen Bild
ZEILEN_VERHAELTNIS = 2.5        # so viel laenger belichtet eine Zeile bei voller Aufloesung

EINSTELLUNGEN = [("white_balance_automatic", 0), ("white_balance_temperature", 6500),
                 ("saturation", SAETTIGUNG), ("auto_exposure", 3)]
# Erlaubte Werte der Bildregler, fuer das Fenster, die gemerkten Einstellungen und das Terminal
GRENZEN = dict(heller=(-2, 2), gamma=(0.8, 2.6), saettigung=(0, 2), waerme=(-1, 1))
STANDARD = [("white_balance_automatic", 1), ("saturation", 5), ("auto_exposure", 3)]


if WINDOWS:
    ScanFehler = dia_windows.ScanFehler
else:
    class ScanFehler(Exception):
        pass

log = logging.getLogger("dia-scanner")


class NurNeues(logging.Filter):
    """Laesst dieselbe Meldung hoechstens einmal je Stunde durch, etwa beim Warten auf den Scanner."""

    def __init__(self):
        super().__init__()
        self.zuletzt = {}

    def filter(self, eintrag):
        text = eintrag.getMessage() + repr(eintrag.exc_info and eintrag.exc_info[1])
        jetzt = time.monotonic()
        if jetzt - self.zuletzt.get(text, -3600) < 3600:
            return False
        self.zuletzt[text] = jetzt
        return True


def protokoll_starten():
    """Schreibt Fehler in PROTOKOLL. Ist das nicht moeglich, laeuft das Programm ohne weiter."""
    logging.raiseExceptions = False
    datei = logging.handlers.RotatingFileHandler(PROTOKOLL, maxBytes=500_000, backupCount=1,
                                                 encoding="utf-8", errors="replace", delay=True)
    datei.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    datei.addFilter(NurNeues())
    log.addHandler(datei)
    log.propagate = False

    def unerwartet(art, fehler, spur):
        if issubclass(art, Exception):
            log.error("Unerwarteter Fehler", exc_info=(art, fehler, spur))
        sys.__excepthook__(art, fehler, spur)

    sys.excepthook = unerwartet
    threading.excepthook = lambda e: unerwartet(e.exc_type, e.exc_value, e.exc_traceback)


# Umschliesst alles, was ein Thread mit dem Scanner macht. Nur Windows braucht das.
scanner_thread = dia_windows.com if WINDOWS else contextlib.nullcontext


def hinweis(text):
    """Meldung an den Benutzer; die grafische Oberflaeche ersetzt diese Funktion."""
    print("  Hinweis:", text)


def pruefe_abbruch():
    """Laeuft waehrend langer Aufnahmen immer wieder; die grafische Oberflaeche bricht sie hiermit ab."""


@contextlib.contextmanager
def ersetzen(pfad):
    """Oeffnet eine Datei zum Schreiben, die erst am Ende an die Stelle von `pfad` tritt.

    Geht dabei etwas schief, bleibt eine vorhandene Datei unveraendert.
    """
    ordner, name = os.path.split(pfad)
    teil = os.path.join(ordner, f".{name}.teil")
    try:
        with open(teil, "w+b") as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        for versuch in range(10):
            try:
                os.replace(teil, pfad)
                break
            except PermissionError:     # unter Windows haelt z. B. ein Virenschutz sie kurz fest
                if not WINDOWS or versuch == 9:
                    raise
                time.sleep(0.2)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(teil)
        raise


def v4l2(geraet, *args, sekunden=90):
    try:
        p = subprocess.run(["v4l2-ctl", "-d", geraet, *args], capture_output=True,
                           text=True, errors="replace", timeout=sekunden)
    except FileNotFoundError:
        raise ScanFehler("v4l2-ctl fehlt. Bitte das Paket v4l-utils installieren.")
    except subprocess.TimeoutExpired:
        raise ScanFehler("Der Scanner antwortet nicht. Bitte ab- und wieder anstecken.")
    if p.returncode:
        raise ScanFehler("v4l2-ctl meldet: " + (p.stderr.strip() or p.stdout.strip()))
    return p.stdout


def regler_setzen(geraet, name, wert):
    if WINDOWS:
        dia_windows.regler_setzen(geraet, name, wert)
    else:
        v4l2(geraet, f"--set-ctrl={name}={wert}", sekunden=10)


def finde_scanner():
    if WINDOWS:
        return dia_windows.finde_scanner()
    pfade = sorted(glob.glob("/dev/video*"), key=lambda s: int(re.sub(r"\D", "", s) or 0))
    for pfad in pfade:
        info = subprocess.run(["udevadm", "info", "-q", "property", pfad],
                              capture_output=True, text=True).stdout
        if {"ID_VENDOR_ID=0ac8", "ID_MODEL_ID=3370"} <= set(info.splitlines()):
            return pfad
    raise ScanFehler("Scanner nicht gefunden. Ist er eingesteckt?")


class Sensor:
    """Stellt Belichtungszeit und Farbverstaerkung direkt am Bildsensor ein.

    Geht ueber die UVC-Zusatzschnittstelle, waehrend die Kamera laeuft. Alle Werte sind
    fluechtig: Nach dem Anstecken gelten wieder die Werkswerte.
    """
    GUID = bytes.fromhex("5dc717a91941da11ae0e000d56ac7b4c")
    ANFRAGE = struct.Struct("BBBxHxxP")                 # uvc_xu_control_query
    ABFRAGE = 0xC0007521 | ANFRAGE.size << 16           # UVCIOC_CTRL_QUERY, mit 32 Bit kleiner
    SETZEN, HOLEN = 0x01, 0x81                          # SET_CUR, GET_CUR
    REGISTER = 4                # Chip-Register. 5 waere der dauerhafte Speicher: nie benutzen!
    AUTOMATIK = 0xB04F          # 4 = aus, 7 = an
    ZEIT, GRUEN1, BLAU, ROT, GRUEN2 = 0x09, 0x2B, 0x2C, 0x2D, 0x2E

    def __init__(self, geraet):
        if WINDOWS:
            zusatz = dia_windows.Zusatz(geraet, self.GUID, self.REGISTER)
            self._anfrage = lambda art, daten: zusatz.ruf(art == self.SETZEN, daten)
            self.fd = None
            return
        self.einheit = self._finde_einheit(geraet)
        self.fd = os.open(geraet, os.O_RDWR | os.O_NONBLOCK)

    @classmethod
    def _finde_einheit(cls, geraet):
        usb = os.path.realpath(f"/sys/class/video4linux/{os.path.basename(geraet)}/device")
        with open(os.path.join(usb, "..", "descriptors"), "rb") as f:
            roh = f.read()
        i = 0
        while i + 2 < len(roh) and roh[i]:
            d = roh[i:i + roh[i]]
            if len(d) >= 20 and d[1] == 0x24 and d[2] == 6 and d[4:20] == cls.GUID:
                return d[3]
            i += roh[i]
        raise ScanFehler("Zusatzschnittstelle nicht vorhanden.")

    def schliessen(self):
        if self.fd is not None:
            os.close(self.fd)

    def _anfrage(self, art, daten):
        puffer = ctypes.create_string_buffer(bytes(daten), 4)
        try:
            fcntl.ioctl(self.fd, self.ABFRAGE, self.ANFRAGE.pack(
                self.einheit, self.REGISTER, art, 4, ctypes.addressof(puffer)))
        except OSError as e:
            raise ScanFehler(f"Der Bildsensor laesst sich nicht einstellen: {e.strerror}")
        return puffer.raw

    def _lesen(self, adresse):
        self._anfrage(self.SETZEN, [0x00, adresse & 255, adresse >> 8, 0])
        return self._anfrage(self.HOLEN, [0, 0, 0, 0])[3]

    def _schreiben(self, adresse, wert):
        self._anfrage(self.SETZEN, [0x20, adresse & 255, adresse >> 8, wert & 255])

    def _waehlen(self, register):
        self._schreiben(0xB482, self._lesen(0xB482) | 0x80)
        self._schreiben(0xB446, register & 255)
        self._schreiben(0xB447, register >> 8)
        self._schreiben(0xB438, 2)

    def lesen(self, register):
        self._waehlen(register)
        self._schreiben(0xB444, 2)
        for _ in range(50):
            time.sleep(0.01)
            status = self._lesen(0xB450)
            if status & 2:
                if status & 1:
                    break
                return self._lesen(0xB44C) | self._lesen(0xB44D) << 8
        raise ScanFehler("Der Bildsensor antwortet nicht.")

    def schreiben(self, register, wert):
        self._waehlen(register)
        self._schreiben(0xB440, wert & 255)
        self._schreiben(0xB441, wert >> 8)
        self._schreiben(0xB444, 1)
        time.sleep(0.02)

    def passt(self):
        """Nur bei genau diesem Chip und Bildsensor wird etwas verstellt."""
        return ((self._lesen(0xB00A), self._lesen(0xB00B)) == (0x8A, 0x33)
                and self.lesen(0x00) == 0x1801)

    def verstaerken(self, rot, gruen, blau):
        for register, wert in ((self.GRUEN1, gruen), (self.BLAU, blau),
                               (self.ROT, rot), (self.GRUEN2, gruen)):
            self.schreiben(register, wert)

    def automatik(self, an):
        self._schreiben(self.AUTOMATIK, 7 if an else 4)


class Belichtung:
    """Regelt die Belichtungszeit so, dass die hellsten Stellen knapp unter dem Anschlag liegen."""
    WARTEN = 4                  # so viele Bilder dauert es, bis eine neue Zeit wirkt
    LAENGSTE = 2000

    def __init__(self, sensor, zeit):
        # Die Kamera muss schon laufen, sonst gehen die Werte beim Start verloren.
        self.sensor = sensor
        sensor.automatik(False)
        sensor.verstaerken(*DIREKT)
        self.setze(zeit)

    def setze(self, zeit):
        self.zeit = int(np.clip(round(zeit), 1, self.LAENGSTE))
        self.sensor.schreiben(self.sensor.ZEIT, self.zeit)
        self.warten = self.WARTEN

    def bild(self, yuyv):
        """Wertet ein Bild aus. Gibt True zurueck, wenn die Belichtung stimmt."""
        if self.warten:
            self.warten -= 1
            return False
        probe = np.stack([yuyv[::8, 0::8], yuyv[::8, 1::8]], 2).reshape(-1, 4).astype(np.float32)
        y = 1.164 * (probe[:, 0] - 16)
        cb, cr = (probe[:, 1] - 128) * FAKTOR_CB, (probe[:, 3] - 128) * FAKTOR_CR
        rgb = np.stack([y + 1.596 * cr, y - 0.392 * cb - 0.813 * cr, y + 2.017 * cb])
        hell = float(np.percentile(rgb.max(0), 99.5))
        if 190 <= hell <= 226:
            return True
        # Am Anschlag ist unbekannt, wie viel zu hell es ist
        zeit = self.zeit * (0.3 if hell > VOLL - 8 else min(210 / max(hell, 10), 8))
        if round(np.clip(zeit, 1, self.LAENGSTE)) == self.zeit:
            return True
        self.setze(zeit)
        return False


def warte_auf_bild(kamera, sekunden=20):
    """Naechstes Bild. Wartet in kurzen Schritten, damit ein Abbruch sofort wirkt."""
    ende = time.monotonic() + sekunden
    while time.monotonic() < ende:
        pruefe_abbruch()
        feld = kamera.naechstes(0.1)
        if feld is not None:
            return feld
    raise ScanFehler("Der Scanner liefert kein Bild. Bitte ab- und anstecken.")


class Kamera:
    """Laufende Aufnahme, liefert ein Bild nach dem anderen als YUYV-Feld."""

    def __init__(self, geraet, breite, hoehe):
        self.form = (hoehe, breite, 2)
        self.feld, self.voll = np.empty(self.form, np.uint8), 0
        v4l2(geraet, f"--set-fmt-video=width={breite},height={hoehe},pixelformat=YUYV")
        self.prozess = subprocess.Popen(
            ["v4l2-ctl", "-d", geraet, "--stream-mmap", "--stream-to=-"], bufsize=0,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def naechstes(self, sekunden):
        """Naechstes Bild oder None, wenn bis dahin keines fertig ist."""
        ziel, ende = memoryview(self.feld).cast("B"), time.monotonic() + sekunden
        while self.voll < len(ziel):
            if not select.select([self.prozess.stdout], [], [], max(ende - time.monotonic(), 0))[0]:
                return None
            anzahl = self.prozess.stdout.readinto(ziel[self.voll:])
            if not anzahl:
                raise ScanFehler("Der Scanner liefert kein Bild mehr. "
                                 "Benutzt ihn gerade ein anderes Programm?")
            self.voll += anzahl
        feld, self.feld, self.voll = self.feld, np.empty(self.form, np.uint8), 0
        return feld

    bild = warte_auf_bild

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.prozess.terminate()
        self.prozess.stdout.close()
        self.prozess.wait()


if WINDOWS:
    class Kamera(dia_windows.Kamera):
        bild = warte_auf_bild


class Scanner:
    """Der angeschlossene Scanner. `sensor` ist None, wenn nur die Automatik benutzbar ist."""

    def __init__(self, geraet):
        self.geraet = geraet
        self.sensor = None
        self.zeit = 165             # zuletzt passende Belichtungszeit, bezogen auf VORSCHAU
        try:
            self._verbinden(geraet)
        except BaseException:           # auch beim Abbruch nichts verstellt oder offen lassen
            zuruecksetzen(geraet)
            if WINDOWS:
                dia_windows.schliessen(geraet)
            raise

    def _verbinden(self, geraet):
        vorbereiten(geraet)
        sensor = None
        try:
            sensor = Sensor(geraet)
            with Kamera(geraet, *VORSCHAU) as kamera:
                kamera.bild()
                if sensor.passt():
                    self.sensor = sensor
        except (OSError, ScanFehler) as e:
            if WINDOWS:
                raise
            log.warning("Bildsensor nicht direkt einstellbar: %s", e)
        finally:
            if sensor and self.sensor is None:
                sensor.schliessen()
        if self.sensor is None:
            if WINDOWS:             # die Ausweichloesung unten gibt es nur unter Linux
                raise ScanFehler("Der Bildsensor antwortet nicht. Bitte den Scanner ab- und wieder anstecken.")
            hinweis("Der Bildsensor laesst sich nicht direkt einstellen, "
                    "die Belichtung regelt die Kamera.")

    @property
    def verstaerkung(self):
        return DIREKT if self.sensor else WERK

    def schliessen(self):
        """Stellt die Werkswerte wieder her."""
        if self.sensor:
            try:
                with Kamera(self.geraet, *VORSCHAU) as kamera:
                    kamera.bild(8)
                    self.sensor.verstaerken(*WERK)
                    self.sensor.automatik(True)
            except (OSError, ScanFehler) as e:
                log.warning("Werkswerte nicht wiederhergestellt: %s", e)
            self.sensor.schliessen()
            self.sensor = None
        zuruecksetzen(self.geraet)
        if WINDOWS:
            dia_windows.schliessen(self.geraet)


class Knopf:
    """Copy-Knopf oben am Scanner. Er meldet sich nur, solange die Kamera laeuft."""
    EREIGNIS = struct.Struct("llHHi")   # Zeit (2x), Typ, Code, Wert
    DRUCK = 1, 212, 1                   # Taste, KEY_CAMERA, gedrueckt

    def __init__(self):
        self.fd = None
        for pfad in glob.glob("/sys/class/input/event*"):
            try:
                kennung = [open(f"{pfad}/device/id/{n}").read().strip() for n in ("vendor", "product")]
                if kennung == ["0ac8", "3370"]:
                    self.fd = os.open("/dev/input/" + os.path.basename(pfad),
                                      os.O_RDONLY | os.O_NONBLOCK)
                    break
            except PermissionError:
                print("Der Copy-Knopf ist noch nicht freigegeben (siehe 70-dia-scanner.rules).")
            except OSError:
                pass

    def gedrueckt(self):
        """True, wenn der Knopf seit dem letzten Aufruf gedrueckt wurde."""
        if self.fd is None:
            return False
        try:
            daten = os.read(self.fd, self.EREIGNIS.size * 64)
        except BlockingIOError:
            return False
        except OSError:                 # Scanner abgezogen
            self.schliessen()
            return False
        return any(tuple(druck) == self.DRUCK for _, _, *druck in self.EREIGNIS.iter_unpack(daten))

    def schliessen(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def finde_knopf(scanner):
    """Der Copy-Knopf oder None, wenn er nicht benutzbar ist."""
    if WINDOWS:
        return dia_windows.Knopf(scanner.sensor)
    knopf = Knopf()
    return knopf if knopf.fd is not None else None


class Bedienung:
    """Wartet im Terminal auf Enter oder den Copy-Knopf.

    Der Knopf meldet sich nur, solange die Kamera laeuft. Darum laeuft sie beim Warten mit.
    """

    def __init__(self, scanner):
        self.geraet = scanner.geraet
        self.puffer = b""
        self.knopf = finde_knopf(scanner)

    def _zeile(self):
        zeile, self.puffer = self.puffer.split(b"\n", 1)
        return zeile.decode(errors="replace").strip().lower()

    def warten(self, text):
        """Schritt eines gefuehrten Ablaufs. Mit q endet das Programm."""
        if self.frage(text) == "q":
            raise EOFError

    def frage(self, text):
        """Gibt die eingetippte Zeile zurueck; Knopf oder nur Enter ergeben ''."""
        print(text, end="", flush=True)
        kamera = None
        if self.knopf is not None:
            kamera = subprocess.Popen(
                ["v4l2-ctl", "-d", self.geraet, "--stream-mmap", "--stream-to=/dev/null"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            ab = time.monotonic() + 0.7     # Nachprellen vom letzten Druck ignorieren
            while b"\n" not in self.puffer:
                fd = self.knopf.fd if self.knopf else None
                bereit = select.select([0] if fd is None else [0, fd], [], [])[0]
                if fd in bereit and self.knopf.gedrueckt() and time.monotonic() > ab:
                    print("[Copy-Knopf]")
                    return ""
                if 0 in bereit:
                    daten = os.read(0, 4096)
                    if not daten:
                        raise EOFError
                    self.puffer += daten
            return self._zeile()
        finally:
            if kamera:
                kamera.terminate()
                kamera.wait()


def vorbereiten(geraet):
    for name, wert in EINSTELLUNGEN:
        regler_setzen(geraet, name, wert)


def zuruecksetzen(geraet):
    for name, wert in STANDARD:
        try:
            regler_setzen(geraet, name, wert)
        except ScanFehler:
            pass


def einregeln(geraet):
    """Laesst die Kamera laufen, bis die langsame Belichtungsautomatik stabil ist.

    Zu frueh aufgenommen ist Blau uebersteuert, und helle Stellen werden rosa.
    """
    v4l2(geraet, "--set-fmt-video=width=1280,height=1024,pixelformat=YUYV")
    vorher, stabil = None, 0
    for _ in range(12):
        pruefe_abbruch()
        v4l2(geraet, "--stream-mmap", "--stream-count=15", "--stream-to=/dev/null")
        zahl = re.search(r"-?\d+\s*$", v4l2(geraet, "--get-ctrl=exposure_time_absolute"))
        wert = int(zahl.group()) if zahl else None
        stabil = stabil + 1 if wert == vorher else 0
        if stabil == 2:
            return
        vorher = wert


def _mitteln(kamera, anzahl):
    summe = np.zeros(kamera.form, np.uint16)
    for _ in range(anzahl):
        summe += kamera.bild()
    return summe.astype(np.float32) / anzahl


class Kurz:
    """Kuerzer belichtete zweite Aufnahme. `faktor` sagt, um wie viel, falls das bekannt ist."""

    def __init__(self, feld, faktor=None):
        self.feld, self.faktor = feld, faktor


def _aufnehmen_direkt(scanner, anzahl, doppelt=False):
    """Belichtet selbst. Gibt (normal, None) oder (lang, Kurz) zurueck."""
    with Kamera(scanner.geraet, BREITE, HOEHE) as kamera:
        kamera.bild()
        regler = Belichtung(scanner.sensor, scanner.zeit / ZEILEN_VERHAELTNIS)
        for _ in range(10 * (regler.WARTEN + 1)):
            if regler.bild(kamera.bild()):
                break
        else:
            hinweis("Die Belichtung kam nicht zur Ruhe. Wurde das Dia bewegt?")
        scanner.zeit = regler.zeit * ZEILEN_VERHAELTNIS
        normal = _mitteln(kamera, anzahl)
        zeit = regler.zeit
        if not doppelt or zeit * 1.5 > regler.LAENGSTE:
            return normal, None
        regler.setze(zeit * 4)
        for _ in range(regler.WARTEN):
            kamera.bild()
        return _mitteln(kamera, anzahl), Kurz(normal, regler.zeit / zeit)


def aufnehmen(scanner, anzahl, regeln=True):
    """Nimmt `anzahl` Bilder auf und gibt den Mittelwert als YUYV-Feld zurueck."""
    if scanner.sensor:
        return _aufnehmen_direkt(scanner, anzahl)[0]
    if regeln:
        einregeln(scanner.geraet)
    with Kamera(scanner.geraet, BREITE, HOEHE) as kamera:
        for _ in range(4):          # nach dem Umschalten der Aufloesung
            kamera.bild()
        return _mitteln(kamera, anzahl)


def aufnehmen_doppelt(scanner, anzahl, bedienung):
    """Belichtet zweimal. Gibt (lang, Kurz) zurueck.

    In dunklen Stellen gibt die Kamera Farben ungenau wieder. Bei der langen Belichtung sind
    sie hell genug, und die kurze liefert die hellen Stellen. Ohne direkte Sensorsteuerung laesst sich die Kamera nicht
    kuerzer als 156 einstellen. Ohne Dia regelt sie aber von selbst auf etwa 10 herunter,
    und dieser Wert laesst sich festhalten.
    """
    if scanner.sensor:
        return _aufnehmen_direkt(scanner, anzahl, doppelt=True)
    geraet = scanner.geraet
    bedienung.warten("  Halter ganz herausziehen, dann Enter oder Copy druecken. ")
    einregeln(geraet)
    v4l2(geraet, "--set-ctrl=auto_exposure=1")
    try:
        bedienung.warten("  Halter mit dem Dia wieder einlegen, dann Enter oder Copy druecken. ")
        print("  scanne kurz ...")
        kurz = aufnehmen(scanner, max(anzahl, 8), regeln=False)
    finally:
        v4l2(geraet, "--set-ctrl=auto_exposure=3")
    print("  scanne normal, Dia nicht bewegen ...")
    return aufnehmen(scanner, anzahl), Kurz(kurz)


def nach_rgb(yuyv):
    """YUYV in RGB-Werte (linear zur Helligkeit) wandeln, Schwarzwert abgezogen."""
    yuyv = yuyv.astype(np.float32, copy=False)      # in uint8 liefe die Rechnung ueber
    y = 1.164 * (yuyv[..., 0] - 16)

    def farbe(ebene, faktor):
        e = (ebene - 128) * faktor
        voll = np.empty(y.shape, np.float32)
        voll[:, 0::2] = e
        voll[:, 1:-1:2] = (e[:, :-1] + e[:, 1:]) / 2
        voll[:, -1] = e[:, -1]
        return voll

    cb, cr = farbe(yuyv[:, 0::2, 1], FAKTOR_CB), farbe(yuyv[:, 1::2, 1], FAKTOR_CR)
    rgb = np.stack([y + 1.596 * cr, y - 0.392 * cb - 0.813 * cr, y + 2.017 * cb], -1)
    return rgb - SCHWARZ


def entmischen(rgb):
    """Rechnet zurueck, dass die Kamera B = 1.25 B - 0.125 R - 0.125 G ausgibt."""
    rgb[..., 2] = 0.8 * rgb[..., 2] + 0.1 * (rgb[..., 0] + rgb[..., 1])
    return rgb


def begradigen(rgb, kennlinie):
    """Macht die Werte je Farbe genau linear, siehe kennlinie_messen()."""
    if kennlinie is not None:
        for c, (gemessen, soll) in enumerate(kennlinie):
            rgb[..., c] = np.interp(rgb[..., c], gemessen, soll)
    return rgb


def kennlinie_messen(scanner):
    """Misst die Lampe mit verschieden langen Belichtungen, ohne Diahalter.

    Gleicht vor allem kleine Fehler beim Schwarzwert aus. Gibt je Farbe gemessene und
    richtige Werte zurueck, oder None, wenn die Messung nicht plausibel ist.
    """
    b, h = VORSCHAU
    with Kamera(scanner.geraet, b, h) as kamera:
        kamera.bild()
        regler = Belichtung(scanner.sensor, scanner.zeit)
        for _ in range(10 * (regler.WARTEN + 1)):
            if regler.bild(kamera.bild()):
                break
        laengste = regler.zeit
        zeiten = sorted({max(1, round(laengste * f)) for f in (0.06, 0.12, 0.2, 0.3, 0.45, 0.65, 0.85, 1)})
        werte = []
        for zeit in zeiten:
            regler.setze(zeit)
            for _ in range(regler.WARTEN):
                kamera.bild()
            feld = _mitteln(kamera, 3)[h * 3 // 8:h * 5 // 8, b * 3 // 8:b * 5 // 8]
            werte.append(entmischen(nach_rgb(feld)).mean((0, 1)))
    werte, zeiten = np.array(werte, np.float64), np.array(zeiten, np.float64)
    linien = []
    for v in werte.T:
        if len(zeiten) < 6 or (np.diff(v) <= 0).any():
            return None
        soll = zeiten * (v[-1] / zeiten[-1])
        if np.abs(soll - v).max() > 0.15 * v[-1]:
            return None
        # An beiden Enden gerade verlaengern
        steigung = np.diff(soll)[[0, -1]] / np.diff(v)[[0, -1]]
        linien.append([[v[0] - 50, *v, v[-1] + 100],
                       [soll[0] - 50 * steigung[0], *soll, soll[-1] + 100 * steigung[1]]])
    return np.array(linien)


class Licht:
    """Kalibrierung, passend zu einer Bildgroesse: Lampenhelligkeit und Kennlinie."""

    def __init__(self, feld, kennlinie=None):
        self.feld, self.kennlinie = feld, kennlinie


def _polynom(h, w):
    yy, xx = np.meshgrid(np.linspace(-1, 1, h), np.linspace(-1, 1, w), indexing="ij")
    return np.stack([xx**i * yy**j for i in range(5) for j in range(5 - i)], -1)


def kalibrieren(scanner, bedienung):
    bedienung.warten("Diahalter GANZ herausziehen, dann Enter oder Copy druecken. ")
    rgb = nach_rgb(aufnehmen(scanner, 6))
    klein = np.median(rgb[:1936, :2592].reshape(121, 16, 162, 16, 3), axis=(1, 3))
    mitte = klein[40:80, 55:107].reshape(-1, 3).mean(0)
    rand = np.percentile(klein[..., 1], 2)
    if mitte[1] < 15 or rand < 0.35 * mitte[1]:
        raise ScanFehler("Das Bild ist nicht gleichmaessig hell. Steckt der Halter noch drin?")
    if (klein.max(-1) > VOLL - 12).mean() > 0.01:
        raise ScanFehler("Die Aufnahme ist ueberbelichtet. Bitte noch einmal versuchen.")
    kennlinie = None
    if scanner.sensor:
        kennlinie = kennlinie_messen(scanner)
        if kennlinie is None:
            hinweis("Die Kennlinie liess sich nicht messen. Farben koennen leicht abweichen.")
    klein = begradigen(entmischen(klein), kennlinie)
    mitte = klein[40:80, 55:107].reshape(-1, 3).mean(0)
    # Glatte Flaeche anpassen, damit Staub auf der Lampe nicht mitkalibriert wird.
    basis = _polynom(121, 162).reshape(-1, 15)
    koeff = []
    for c in range(3):
        werte = klein[..., c].ravel()
        gut = np.ones(werte.size, bool)
        for _ in range(3):
            k = np.linalg.lstsq(basis[gut], werte[gut], rcond=None)[0]
            rest = werte - basis @ k
            gut = np.abs(rest) < 2.5 * rest[gut].std() + 1e-3
        koeff.append(k)
    with ersetzen(KALIBRIERUNG) as f:
        np.savez(f, koeff=np.array(koeff), mitte=mitte, verstaerkung=scanner.verstaerkung,
                 **({} if kennlinie is None else dict(kennlinie=kennlinie)))
    print("Lampenfarbe R:G:B = %.0f:%.0f:%.0f" % tuple(mitte))
    print("Kalibrierung gespeichert.")


def lade_licht(verstaerkung, breite=BREITE, hoehe=HOEHE):
    """Laedt die Kalibrierung, die Lampenhelligkeit relativ zu Gruen in der Bildmitte.

    Eine mit anderer Verstaerkung gemessene Kalibrierung wird umgerechnet.
    """
    koeff, mitte, gemessen, kennlinie = None, WEISS_STANDARD, None, None
    if os.path.exists(KALIBRIERUNG):
        with np.load(KALIBRIERUNG) as daten:
            koeff, mitte = daten["koeff"], daten["mitte"]
            gemessen = daten["verstaerkung"] if "verstaerkung" in daten else None
            if "kennlinie" in daten and tuple(gemessen) == tuple(verstaerkung):
                kennlinie = daten["kennlinie"]
    if gemessen is None:            # Standardwerte und Dateien aelterer Versionen
        gemessen, mitte = WERK, entmischen(mitte.copy())
        koeff = None if koeff is None else entmischen(koeff.T.copy()).T
    faktor = np.divide(verstaerkung, gemessen).astype(np.float32)
    mitte = mitte * faktor
    if koeff is None:
        return Licht(mitte / mitte[1])
    klein = np.tensordot(_polynom(122, 162), koeff, axes=([2], [1])) * faktor
    gross = [np.asarray(Image.fromarray(klein[..., c].astype(np.float32))
                        .resize((breite, hoehe), Image.BICUBIC)) for c in range(3)]
    return Licht(np.maximum(np.stack(gross, -1) / np.float32(mitte[1]), 0.02), kennlinie)


def finde_ausschnitt(gruen):
    """Sucht das helle Diafenster. Gibt (oben, unten, links, rechts) oder None zurueck."""
    hoehe, breite = gruen.shape
    k = max(1, round(breite / 324))
    g = gruen[:hoehe // k * k, :breite // k * k].reshape(hoehe // k, k, breite // k, k).mean((1, 3))

    def fenster(hell, mindestens):
        def bereich(anteil):
            # Aeusserste helle Stellen; dunkle Motive in der Mitte teilen das Bild so nicht
            an = np.flatnonzero(anteil > mindestens)
            return (int(an[0]), int(an[-1]) + 1) if an.size else None

        spalten = bereich(hell.mean(0))
        zeilen = bereich(hell[:, spalten[0]:spalten[1]].mean(1)) if spalten else None
        return (*zeilen, *spalten) if zeilen else None

    def verlaengern(hell, fein, ende):
        """Geht ab Zeile `ende` weiter, solange unter dunklen Bildteilen noch Bild ist.

        In der Naehe heller Bildteile waere es vielleicht nur Streulicht an der Rahmenkante.
        """
        nah = max(1, hell.shape[1] // 40)
        dunkel = np.convolve(hell[max(0, ende - 4):ende].any(0), np.ones(2 * nah + 1), "same") < 0.5
        if dunkel.mean() > 0.15:
            while ende < len(fein) and fein[ende][dunkel].mean() > 0.4:
                ende += 1
        return ende

    def format_von(a):
        # Anteile am Bild, die Aufnahmen sind alle 4:3
        h, b = (a[1] - a[0]) * k / hoehe, (a[3] - a[2]) * k / breite
        return h * b, b / h * 4 / 3

    weiss = np.percentile(g, 98)
    hell = g > max(4.0, 0.06 * weiss)
    a = fenster(hell, 0.12)
    if a is None:
        return None
    # Ein dunkler Bildrand sieht dabei aus wie Diarahmen. Der Rahmen ist aber noch dunkler,
    # darum empfindlicher nachsuchen, zuerst nach breiten dunklen Streifen.
    rahmen = np.percentile(g, 1)
    fein = g > rahmen + max(1.5, 0.0105 * weiss)
    weit = fenster(fein, 0.4)
    if weit:
        zeilen, spalten = 0.024 * len(g), 0.018 * g.shape[1]
        a = (weit[0] if a[0] - weit[0] > zeilen else a[0], weit[1] if weit[1] - a[1] > zeilen else a[1],
             weit[2] if a[2] - weit[2] > spalten else a[2], weit[3] if weit[3] - a[3] > spalten else a[3])
    oben, unten, links, rechts = a
    # Unten ist der Rahmen am dunkelsten, dort geht es genauer. Oben spiegelt er, dort nicht.
    ganz_fein = g > rahmen + max(1.0, 0.0042 * weiss)
    unten = verlaengern(hell[:, links:rechts], ganz_fein[:, links:rechts], unten)
    h, f = hell[oben:unten].T, fein[oben:unten].T
    rechts = verlaengern(h, f, rechts)
    links = len(h) - verlaengern(h[::-1], f[::-1], len(h) - links)
    a = oben, unten, links, rechts
    flaeche, seiten = format_von(a)
    if flaeche <= 0.4 or not 0.6 < seiten < 1.7:
        return None
    return ohne_spiegelung(gruen, tuple(v * k for v in a))


def ohne_spiegelung(gruen, ausschnitt):
    """Rueckt Kanten nach innen, an denen noch ein Streifen vom spiegelnden Diarahmen liegt.

    Der Streifen ist viel dunkler als das Bild daneben und endet in einer geraden Linie.
    Dunkle Motive enden nicht ueberall gleich weit vom Rand, sie bleiben unveraendert.
    """
    oben, unten, links, rechts = ausschnitt
    g = gruen[oben:unten, links:rechts]
    rand, breite = zuschnitt_rand(gruen.shape[1]), gruen.shape[1]
    hell = 0.12 * np.percentile(g[::8, ::8], 98)
    neu = []
    for feld, abzug in ((g, oben_rand(rand)), (g[::-1], rand), (g.T, rand), (g.T[::-1], rand)):
        tief, laenge = round(0.08 * breite), feld.shape[1] // 60
        # Je Zeile neben der Kante 60 Abschnitte
        profil = np.median(feld[:tief, :60 * laenge].reshape(tief, 60, laenge), axis=2)
        innen = np.percentile(profil, 90, axis=0)       # auch wenn neben dem Rand nur etwas Himmel ist
        gut = innen > hell
        neu.append(0)
        if gut.sum() < 15:
            continue
        ende = (profil[:, gut] > 0.4 * innen[gut]).argmax(0)       # hier beginnt das Bild
        # Das Dia kann schief liegen: Abstand von einer Geraden statt vom Mittelwert
        x = np.flatnonzero(gut) / 60
        mitte = np.median(ende)
        nah = np.abs(ende - mitte) < 0.012 * breite
        if nah.mean() < 0.8 or mitte > 0.05 * breite:
            continue
        linie = np.polyval(np.polyfit(x[nah], ende[nah], 1), x)
        if (np.abs(ende - linie) < 0.004 * breite).mean() > 0.75:
            # `zuschneiden` nimmt danach noch den ueblichen Rand weg
            mehr = round(linie.max() + 0.003 * breite) - abzug
            neu[-1] = mehr if mehr > 0.005 * breite else 0
    return oben + neu[0], unten - neu[1], links + neu[2], rechts - neu[3]


def zuschnitt_rand(breite):
    """Breite des unscharfen Rands am Diarahmen."""
    return max(1, round(breite / 108))


def oben_rand(rand):
    return round(1.5 * rand)            # mehr, dort spiegelt die Rahmenkante


def verbinden(lang, hell, kurz, kurz_hell, faktor=None):
    """Ersetzt in `lang` die uebersteuerten Stellen durch die kurze Aufnahme.

    `hell` und `kurz_hell` sind die hoechsten Rohwerte je Bildpunkt.
    """
    if faktor is None and (kurz_hell[::4, ::4] > VOLL - 20).mean() > 0.02:
        hinweis("Kurze Aufnahme ist selbst zu hell, sie wird nicht verwendet.")
        return False
    anteil = np.clip((hell - (VOLL - 50)) / 30, 0, 1)
    probe, kprobe, hell = lang[::4, ::4], kurz[::4, ::4], hell[::4, ::4]
    # Mittlere Helligkeiten, in denen beide Aufnahmen gut belichtet sind
    gut = (hell < VOLL - 60) & (hell > 40) & (kprobe.max(-1) > 5)
    genug = gut.sum() >= 500
    l, k = probe[gut], kprobe[gut]
    if faktor is None and genug:
        dl, dk = l - l.mean(0), k - k.mean(0)
        faktor = (dl * dl).sum() / max((dl * dk).sum(), 1e-3)
    if faktor is None or not 1 < faktor < 100:
        hinweis("Kurze Aufnahme passt nicht dazu, sie wird nicht verwendet.")
        return False
    # Alle Farben sind gleich viel laenger belichtet. Kleine Fehler beim Schwarzwert faengt
    # der Versatz je Farbe ab, sonst bekaemen die hellen Stellen einen Farbstich.
    versatz = np.median(l - faktor * k, axis=0) if genug else np.zeros(3)
    for c in range(3):
        lang[..., c] += anteil * (kurz[..., c] * faktor + versatz[c] - lang[..., c])
    return True


def farben(yuyv, licht, kurz=None):
    """Rohbild mit ausgeglichener Lampenfarbe. Gibt (rgb, ausschnitt, anteil_uebersteuert)."""
    def lesen(feld):
        rgb = nach_rgb(feld)
        hell, blau = rgb.max(-1), rgb[..., 2].copy()
        return begradigen(entmischen(rgb), licht.kennlinie), hell, blau

    rgb, hell, blau = lesen(yuyv)
    ueber = np.clip((blau - (VOLL - 30)) / 15, 0, 1)    # Blau am Anschlag
    if kurz is not None and verbinden(rgb, hell, *lesen(kurz.feld)[:2], kurz.faktor):
        ueber[:] = 0
    ausschnitt = finde_ausschnitt(rgb[..., 1])
    rgb /= licht.feld
    # Wo Blau am Anschlag ist, stimmt auch Rot nicht mehr (rosa Lichter). Dort neutral ziehen.
    rgb[..., 0] += ueber * (np.minimum(rgb[..., 0], rgb[..., 1]) - rgb[..., 0])
    rgb[..., 2] += ueber * (np.maximum(rgb[..., 2], rgb[..., 1]) - rgb[..., 2])
    return rgb, ausschnitt, float((ueber > 0.5).mean())


def zuschneiden(feld, ausschnitt):
    """Ausschnitt ohne den unscharfen Rand des Diarahmens."""
    if ausschnitt is None:
        return feld
    oben, unten, links, rechts = ausschnitt
    rand = zuschnitt_rand(feld.shape[1])
    return feld[oben + oben_rand(rand):unten - rand, links + rand:rechts - rand]


def rahmen_von(ausschnitt, form):
    """Was `zuschneiden` uebrig laesst, als Anteile am Bild: (links, oben, rechts, unten)."""
    if ausschnitt is None:
        return None
    oben, unten, links, rechts = ausschnitt
    hoehe, breite = form[:2]
    rand = zuschnitt_rand(breite)
    return ((links + rand) / breite, (oben + oben_rand(rand)) / hoehe,
            (rechts - rand) / breite, (unten - rand) / hoehe)


def rahmen_schneiden(feld, rahmen):
    """Schneidet genau auf einen Rahmen (Anteile am Bild) zu."""
    hoehe, breite = feld.shape[:2]
    links, oben, rechts, unten = rahmen
    return feld[round(oben * hoehe):round(unten * hoehe), round(links * breite):round(rechts * breite)]


def rahmen_im_scan(rahmen):
    """Rechnet einen Rahmen vom Live-Bild auf das volle Bild um, das ringsum etwas mehr zeigt."""
    l, o, r, u = VORSCHAU_BEREICH
    return ((l + rahmen[0] * (r - l)) / BREITE, (o + rahmen[1] * (u - o)) / HOEHE,
            (l + rahmen[2] * (r - l)) / BREITE, (o + rahmen[3] * (u - o)) / HOEHE)


def toene(rgb, opt, messfeld=None):
    """Schwarz- und Weisspunkt, Helligkeit, Mitteltoene und Farbe. Ergibt 8-Bit-RGB."""
    probe = (rgb if messfeld is None else messfeld)[::4, ::4]
    weiss = max(np.percentile(probe.max(-1), 99.5), 1.0)
    # Schwarzwert je Farbe angleichen (begrenzt), sonst werden Schatten braun.
    schwarz = np.percentile(probe, 0.5, axis=(0, 1))
    schwarz = np.clip(schwarz, -0.06 * weiss, 0.06 * weiss).astype(np.float32)
    faktor = 2.0 ** opt.heller / (weiss - schwarz)
    faktor = faktor * np.array([1 + 0.25 * opt.waerme, 1, 1 - 0.25 * opt.waerme])
    x = np.clip((rgb - schwarz) * faktor.astype(np.float32), 0, 1)
    # Die Kamera ist linear. Weniger als die 2.2 von sRGB genuegt, weil Dias kontrastreich sind.
    x = x ** np.float32(1 / opt.gamma)
    if opt.saettigung != 1:
        grau = (x @ np.array([0.299, 0.587, 0.114], np.float32))[..., None]
        x = np.clip(grau + (x - grau) * np.float32(opt.saettigung), 0, 1)
    return (x * 255 + 0.5).astype(np.uint8)


def ausrichten(bild, opt):
    if opt.spiegeln:
        bild = bild.transpose(Image.FLIP_LEFT_RIGHT)
    if opt.drehen:
        bild = bild.rotate(-opt.drehen, expand=True)
    return bild


def rahmen_ausrichten(rahmen, opt):
    """Rechnet einen Rahmen so um, dass er auf das Ergebnis von `ausrichten` passt."""
    links, oben, rechts, unten = rahmen
    if opt.spiegeln:
        links, rechts = 1 - rechts, 1 - links
    for _ in range((opt.drehen or 0) // 90):
        links, oben, rechts, unten = 1 - unten, links, 1 - oben, rechts
    return links, oben, rechts, unten


def rahmen_zurueckrechnen(rahmen, opt):
    """Umkehrung von `rahmen_ausrichten`."""
    links, oben, rechts, unten = rahmen
    for _ in range((opt.drehen or 0) // 90):
        links, oben, rechts, unten = oben, 1 - rechts, unten, 1 - links
    if opt.spiegeln:
        links, rechts = 1 - rechts, 1 - links
    return links, oben, rechts, unten


def entwickeln(yuyv, licht, opt, kurz=None, rahmen=None):
    """Macht aus der Aufnahme das fertige Bild.

    `rahmen` ist ein von Hand gewaehlter Ausschnitt (Anteile am Bild), sonst zaehlt der erkannte.
    """
    rgb, ausschnitt, ueber = farben(yuyv, licht, kurz)
    if ueber > 0.05:
        hinweis("Blau ist stellenweise uebersteuert, helle Flaechen koennen Farbstiche haben.")
    if rahmen:
        return ausrichten(Image.fromarray(toene(rahmen_schneiden(rgb, rahmen), opt)), opt)
    if ausschnitt is None:
        hinweis("Diarahmen nicht sicher erkannt, Bild bleibt unbeschnitten.")
    elif ausschnitt[3] - ausschnitt[2] < 0.8 * rgb.shape[1]:
        hinweis("Das Dia liegt versetzt oder ist hochkant. Sitzt der Halter richtig?")
    messfeld = zuschneiden(rgb, ausschnitt)
    feld = toene(rgb if opt.ganz else messfeld, opt, messfeld)
    return ausrichten(Image.fromarray(feld), opt)


def lies_datum(text):
    """Liest ein Aufnahmedatum: 1978, 7.1978, 14.7.1978, 1978-07 oder 1978-07-14.

    Gibt (Text fuer den Dateinamen, Datum) zurueck, bei leerer Eingabe None. Fehlende Teile
    zaehlen im Datum als 1. Unlesbares ergibt einen ValueError.
    """
    text = re.sub(r"\s", "", text)
    if not text:
        return None
    if re.fullmatch(r"\d{4}(-\d{1,2}){0,2}", text):
        teile = [int(t) for t in text.split("-")]
    elif re.fullmatch(r"(\d{1,2}[./]){0,2}\d{4}", text):
        teile = [int(t) for t in re.split(r"[./]", text)][::-1]
    else:
        raise ValueError("Datum nicht lesbar")
    datum = datetime.datetime(*(teile + [1, 1])[:3])
    if not 1826 <= datum.year or datum > datetime.datetime.now():
        raise ValueError("Datum liegt nicht in der Vergangenheit")
    return "-".join(f"{t:02d}" for t in teile), datum


def speichern(bild, pfad, qualitaet=95, aufgenommen=None):
    """Speichert als JPEG, PNG oder TIFF, je nach Endung.

    `aufgenommen` (datetime) wird als Aufnahmedatum in die Bilddaten geschrieben.
    """
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    endung = os.path.splitext(pfad)[1].lower()
    art = {".jpg": dict(quality=qualitaet, subsampling=0),
           ".tif": dict(compression="tiff_lzw")}.get(endung, {})
    if aufgenommen and art.get("compression"):
        # Mit LZW kann Pillow keine EXIF-Daten in TIFF schreiben, XMP schon
        art["tiffinfo"] = {700: (
            '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" '
            f'exif:DateTimeOriginal="{aufgenommen:%Y-%m-%dT%H:%M:%S}"/></rdf:RDF></x:xmpmeta>').encode()}
    elif aufgenommen:
        exif = Image.Exif()
        exif[0x8769] = {0x9003: f"{aufgenommen:%Y:%m:%d %H:%M:%S}",                # aufgenommen
                        0x9004: f"{datetime.datetime.now():%Y:%m:%d %H:%M:%S}"}    # digitalisiert
        art["exif"] = exif
    with ersetzen(pfad) as f:
        bild.save(f, Image.registered_extensions()[endung], dpi=(1800, 1800), **art)
    return pfad


def neuer_pfad(png):
    endung = ".png" if png else ".jpg"
    basis = os.path.join(ORDNER, "scans", datetime.datetime.now().strftime("dia-%Y%m%d-%H%M%S"))
    pfad, nummer = basis + endung, 2
    while os.path.exists(pfad):         # nie einen vorhandenen Scan ueberschreiben
        pfad, nummer = f"{basis}-{nummer}{endung}", nummer + 1
    return pfad


def bildwert(name):
    """Liest eine Zahl fuer argparse und lehnt unbrauchbare Werte wie nan oder gamma 0 ab."""
    von, bis = GRENZEN[name]

    def lesen(text):
        try:
            wert = float(text)
        except ValueError:
            wert = None
        if wert is None or not von <= wert <= bis:      # nan erfuellt keinen Vergleich
            raise argparse.ArgumentTypeError(f"{text!r} geht nicht, erlaubt ist eine Zahl von {von} bis {bis}")
        return wert
    return lesen


def main():
    p = argparse.ArgumentParser(description="Dias mit dem Rollei DF-S 50 SE scannen",
                                add_help=False)
    p.add_argument("-h", "--hilfe", "--help", action="help", help="diese Hilfe anzeigen")
    p.add_argument("--kalibrieren", action="store_true", help="Lampe ohne Diahalter einmessen")
    p.add_argument("--heller", type=bildwert("heller"), default=0, metavar="EV",
                   help="Bild aufhellen, z. B. 0.5 (negativ: abdunkeln)")
    p.add_argument("--gamma", type=bildwert("gamma"), default=1.45,
                   help="Mitteltoene, groesser = heller, Standard 1.45")
    p.add_argument("--saettigung", type=bildwert("saettigung"), default=1,
                   help="Farbsaettigung, 0 = schwarzweiss")
    p.add_argument("--waerme", type=bildwert("waerme"), default=0,
                   help="-1 (kuehler) bis 1 (waermer)")
    p.add_argument("--drehen", type=int, choices=[90, 180, 270], help="im Uhrzeigersinn drehen")
    p.add_argument("--spiegeln", action="store_true", help="falls das Dia seitenverkehrt liegt")
    p.add_argument("--ganz", action="store_true", help="Diarahmen nicht abschneiden")
    p.add_argument("--png", action="store_true", help="verlustfrei als PNG speichern")
    p.add_argument("--bilder", type=int, default=4, choices=range(1, 17), metavar="N",
                   help="Aufnahmen je Dia mitteln (weniger Rauschen), Standard 4")
    opt = p.parse_args()
    if WINDOWS:
        raise ScanFehler("Unter Windows bitte dia-gui.py benutzen.")

    geraet = finde_scanner()
    print("Scanner:", geraet)
    scanner = Scanner(geraet)
    try:
        bedienung = Bedienung(scanner)
        if opt.kalibrieren:
            kalibrieren(scanner, bedienung)
            return
        if not os.path.exists(KALIBRIERUNG):
            print("Noch nicht kalibriert, ich nehme Standardwerte. Besser: --kalibrieren")
        licht = lade_licht(scanner.verstaerkung)
        frage = ("Dia einlegen, dann Enter oder Copy druecken (q = Ende): " if scanner.sensor else
                 "Dia einlegen, dann Enter oder Copy druecken (h = heller Himmel, q = Ende): ")
        while True:
            taste = bedienung.frage(frage)
            if taste == "q":
                break
            if scanner.sensor or taste == "h":
                if scanner.sensor:
                    print("  scanne mit zwei Belichtungen, Dia nicht bewegen ...")
                normal, kurz = aufnehmen_doppelt(scanner, opt.bilder, bedienung)
            else:
                print("  scanne ...")
                normal, kurz = aufnehmen(scanner, opt.bilder), None
            bild = entwickeln(normal, licht, opt, kurz)
            print("  gespeichert:", speichern(bild, neuer_pfad(opt.png)))
    finally:
        scanner.schliessen()


if __name__ == "__main__":
    protokoll_starten()
    try:
        main()
    except ScanFehler as e:
        sys.exit(f"Fehler: {e}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nAbgebrochen.")
