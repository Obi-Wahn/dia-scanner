#!/usr/bin/env python3
"""Dias mit dem Rollei DF-S 50 SE (USB 0ac8:3370) unter Linux scannen.

  python3 dia-scan.py --kalibrieren   einmalig, mit ganz herausgezogenem Diahalter
  python3 dia-scan.py                 Dias nacheinander scannen
  python3 dia-scan.py --hilfe         alle Optionen

Alle Dateien landen im Ordner dieses Skripts (Bilder in scans/).
Braucht: v4l-utils, python3-numpy, python3-pillow (Mint: python3-pil).
"""
import argparse
import datetime
import glob
import os
import re
import select
import struct
import subprocess
import sys
import tempfile
import time

import numpy as np
from PIL import Image

ORDNER = os.path.dirname(os.path.abspath(__file__))
KALIBRIERUNG = os.path.join(ORDNER, "kalibrierung.npz")
BREITE, HOEHE = 2592, 1944

# Aus Messbildern dieses Scanners bestimmt. Die Kamera skaliert die Farbanteile mit
# Saettigung/3 (Cb) bzw. Saettigung/2.76 (Cr); hier wird das zurueckgerechnet.
# Bei Saettigung 4 laeuft der Blauanteil nicht ueber, bei 5 (Standard) schon.
SAETTIGUNG = 4
FAKTOR_CB, FAKTOR_CR = 3.0 / SAETTIGUNG, 2.76 / SAETTIGUNG
SCHWARZ = np.array([5, 9, 9], np.float32)
WEISS_STANDARD = np.array([33, 57, 149], np.float32)   # Lampe ohne Dia, R:G:B
VOLL = 246.0                                           # hoechster Wert der Kamera

EINSTELLUNGEN = [("white_balance_automatic", 0), ("white_balance_temperature", 6500),
                 ("saturation", SAETTIGUNG), ("auto_exposure", 3)]
STANDARD = [("white_balance_automatic", 1), ("saturation", 5), ("auto_exposure", 3)]


class ScanFehler(Exception):
    pass


def hinweis(text):
    """Meldung an den Benutzer; die grafische Oberflaeche ersetzt diese Funktion."""
    print("  Hinweis:", text)


def v4l2(geraet, *args):
    try:
        p = subprocess.run(["v4l2-ctl", "-d", geraet, *args], capture_output=True,
                           text=True, errors="replace", timeout=90)
    except FileNotFoundError:
        raise ScanFehler("v4l2-ctl fehlt. Bitte das Paket v4l-utils installieren.")
    except subprocess.TimeoutExpired:
        raise ScanFehler("Der Scanner antwortet nicht. Bitte ab- und wieder anstecken.")
    if p.returncode:
        raise ScanFehler("v4l2-ctl meldet: " + (p.stderr.strip() or p.stdout.strip()))
    return p.stdout


def finde_scanner():
    pfade = sorted(glob.glob("/dev/video*"), key=lambda s: int(re.sub(r"\D", "", s) or 0))
    for pfad in pfade:
        info = subprocess.run(["udevadm", "info", "-q", "property", pfad],
                              capture_output=True, text=True).stdout
        if "ID_VENDOR_ID=0ac8" in info.splitlines():
            return pfad
    raise ScanFehler("Scanner nicht gefunden. Ist er eingesteckt?")


class Bedienung:
    """Wartet auf Enter oder den Copy-Knopf oben am Scanner.

    Der Knopf meldet sich nur, solange die Kamera laeuft. Darum laeuft sie beim Warten mit.
    """
    EREIGNIS = struct.Struct("llHHi")   # Zeit (2x), Typ, Code, Wert

    def __init__(self, geraet):
        self.geraet = geraet
        self.puffer = b""
        self.knopf = None
        for pfad in glob.glob("/sys/class/input/event*"):
            try:
                kennung = [open(f"{pfad}/device/id/{n}").read().strip() for n in ("vendor", "product")]
                if kennung == ["0ac8", "3370"]:
                    self.knopf = os.open("/dev/input/" + os.path.basename(pfad),
                                         os.O_RDONLY | os.O_NONBLOCK)
                    break
            except PermissionError:
                print("Der Copy-Knopf ist noch nicht freigegeben (siehe 70-dia-scanner.rules).")
            except OSError:
                pass

    def _gedrueckt(self):
        try:
            daten = os.read(self.knopf, self.EREIGNIS.size * 64)
        except BlockingIOError:
            return False
        except OSError:                 # Scanner abgezogen
            os.close(self.knopf)
            self.knopf = None
            return False
        return any(typ == 1 and wert == 1 for _, _, typ, _, wert in self.EREIGNIS.iter_unpack(daten))

    def _zeile(self):
        zeile, self.puffer = self.puffer.split(b"\n", 1)
        return zeile.decode(errors="replace").strip().lower()

    def warten(self, text):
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
                quellen = [0] + ([self.knopf] if self.knopf is not None else [])
                bereit = select.select(quellen, [], [])[0]
                if self.knopf in bereit and self._gedrueckt() and time.monotonic() > ab:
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
        v4l2(geraet, f"--set-ctrl={name}={wert}")


def zuruecksetzen(geraet):
    for name, wert in STANDARD:
        try:
            v4l2(geraet, f"--set-ctrl={name}={wert}")
        except ScanFehler:
            pass


def einregeln(geraet):
    """Laesst die Kamera laufen, bis die langsame Belichtungsautomatik stabil ist.

    Zu frueh aufgenommen ist Blau uebersteuert, und helle Stellen werden rosa.
    """
    v4l2(geraet, "--set-fmt-video=width=1280,height=1024,pixelformat=YUYV")
    vorher, stabil = None, 0
    for _ in range(12):
        v4l2(geraet, "--stream-mmap", "--stream-count=15", "--stream-to=/dev/null")
        zahl = re.search(r"-?\d+\s*$", v4l2(geraet, "--get-ctrl=exposure_time_absolute"))
        wert = int(zahl.group()) if zahl else None
        stabil = stabil + 1 if wert == vorher else 0
        if stabil == 2:
            return
        vorher = wert


def aufnehmen(geraet, anzahl, regeln=True):
    """Nimmt `anzahl` Bilder auf und gibt den Mittelwert als YUYV-Feld zurueck."""
    if regeln:
        einregeln(geraet)
    v4l2(geraet, f"--set-fmt-video=width={BREITE},height={HOEHE},pixelformat=YUYV")
    with tempfile.TemporaryDirectory(dir=ORDNER, prefix=".aufnahme-") as tmp:
        ziel = os.path.join(tmp, "bild.raw")
        # Nach dem Umschalten der Aufloesung die ersten Bilder verwerfen.
        v4l2(geraet, "--stream-mmap", "--stream-skip=4", f"--stream-count={anzahl}",
             f"--stream-to={ziel}")
        roh = np.fromfile(ziel, np.uint8) if os.path.exists(ziel) else np.zeros(0, np.uint8)
    groesse = BREITE * HOEHE * 2
    bilder = roh.size // groesse
    if bilder == 0:
        raise ScanFehler("Der Scanner hat kein vollstaendiges Bild geliefert.")
    summe = np.zeros(groesse, np.uint16)
    for i in range(bilder):
        summe += roh[i * groesse:(i + 1) * groesse]
    return (summe.astype(np.float32) / bilder).reshape(HOEHE, BREITE, 2)


def aufnehmen_doppelt(geraet, anzahl, bedienung):
    """Kurz und normal belichten, fuer Dias mit hellem Himmel.

    Kuerzer als 156 laesst sich die Kamera nicht direkt einstellen. Ohne Dia regelt sie
    aber von selbst auf etwa 10 herunter, und dieser Wert laesst sich festhalten.
    """
    bedienung.warten("  Halter ganz herausziehen, dann Enter oder Copy druecken. ")
    einregeln(geraet)
    v4l2(geraet, "--set-ctrl=auto_exposure=1")
    try:
        bedienung.warten("  Halter mit dem Dia wieder einlegen, dann Enter oder Copy druecken. ")
        print("  scanne kurz ...")
        kurz = aufnehmen(geraet, max(anzahl, 8), regeln=False)
    finally:
        v4l2(geraet, "--set-ctrl=auto_exposure=3")
    print("  scanne normal, Dia nicht bewegen ...")
    return aufnehmen(geraet, anzahl), kurz


def nach_rgb(yuyv):
    """YUYV in RGB-Werte (Kamera-Gamma 1.5) wandeln, Schwarzwert abgezogen."""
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


def _polynom(h, w):
    yy, xx = np.meshgrid(np.linspace(-1, 1, h), np.linspace(-1, 1, w), indexing="ij")
    return np.stack([xx**i * yy**j for i in range(5) for j in range(5 - i)], -1)


def kalibrieren(geraet, bedienung):
    bedienung.warten("Diahalter GANZ herausziehen, dann Enter oder Copy druecken. ")
    rgb = nach_rgb(aufnehmen(geraet, 6))
    klein = np.median(rgb[:1936, :2592].reshape(121, 16, 162, 16, 3), axis=(1, 3))
    mitte = klein[40:80, 55:107].reshape(-1, 3).mean(0)
    rand = np.percentile(klein[..., 1], 2)
    if mitte[1] < 15 or rand < 0.35 * mitte[1]:
        raise ScanFehler("Das Bild ist nicht gleichmaessig hell. Steckt der Halter noch drin?")
    if (klein.max(-1) > VOLL - 12).mean() > 0.01:
        raise ScanFehler("Die Aufnahme ist ueberbelichtet. Bitte noch einmal versuchen.")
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
    np.savez(KALIBRIERUNG, koeff=np.array(koeff), mitte=mitte)
    print("Lampenfarbe R:G:B = %.0f:%.0f:%.0f" % tuple(mitte))
    print("Kalibrierung gespeichert.")


def lade_licht(breite=BREITE, hoehe=HOEHE):
    """Lampenhelligkeit je Bildpunkt und Farbe, relativ zu Gruen in der Bildmitte."""
    if not os.path.exists(KALIBRIERUNG):
        return WEISS_STANDARD / WEISS_STANDARD[1]
    daten = np.load(KALIBRIERUNG)
    klein = np.tensordot(_polynom(122, 162), daten["koeff"], axes=([2], [1]))
    gross = [np.asarray(Image.fromarray(klein[..., c].astype(np.float32))
                        .resize((breite, hoehe), Image.BICUBIC)) for c in range(3)]
    return np.maximum(np.stack(gross, -1) / daten["mitte"][1], 0.02)


def finde_ausschnitt(gruen):
    """Sucht das helle Diafenster. Gibt (oben, unten, links, rechts) oder None zurueck."""
    hoehe, breite = gruen.shape
    k = max(1, round(breite / 324))
    g = gruen[:hoehe // k * k, :breite // k * k].reshape(hoehe // k, k, breite // k, k).mean((1, 3))
    hell = g > max(4.0, 0.06 * np.percentile(g, 98))

    def bereich(anteil):
        # Aeusserste helle Stellen; dunkle Motive in der Mitte teilen das Bild so nicht
        an = np.flatnonzero(anteil > 0.12)
        return (an[0], an[-1] + 1) if an.size else None

    spalten = bereich(hell.mean(0))
    if spalten is None:
        return None
    zeilen = bereich(hell[:, spalten[0]:spalten[1]].mean(1))
    if zeilen is None:
        return None
    a = tuple(int(v) * k for v in (*zeilen, *spalten))
    # Anteile am Bild, damit es auch bei der verzerrten 5:4-Vorschau stimmt
    h, b = (a[1] - a[0]) / hoehe, (a[3] - a[2]) / breite
    return a if h * b > 0.4 and 0.6 < b / h * 4 / 3 < 1.7 else None


def verbinden(lang, kurz):
    """Ersetzt in `lang` die Stellen mit uebersteuertem Blau durch die kurze Aufnahme."""
    if (kurz[::4, ::4, 2] > VOLL - 30).mean() > 0.02:
        hinweis("Kurze Aufnahme ist selbst zu hell, sie wird nicht verwendet.")
        return False
    anteil = np.clip((lang[..., 2] - (VOLL - 50)) / 30, 0, 1)
    probe = lang[::4, ::4].copy()
    for c in range(3):
        l, k = probe[..., c], kurz[::4, ::4, c]
        # Mittlere Helligkeiten, in denen beide Aufnahmen gut belichtet sind
        gut = (probe[..., 2] < VOLL - 60) & (probe[..., 2] > 80) & (k > 5)
        if gut.sum() < 500:
            hinweis("Kurze Aufnahme passt nicht dazu, sie wird nicht verwendet.")
            return False
        lang[..., c] += anteil * (kurz[..., c] * np.median(l[gut] / k[gut]) - lang[..., c])
    return True


def farben(yuyv, licht, kurz=None):
    """Rohbild mit ausgeglichener Lampenfarbe. Gibt (rgb, ausschnitt, anteil_uebersteuert)."""
    rgb = nach_rgb(yuyv)
    ausschnitt = finde_ausschnitt(rgb[..., 1])
    ueber = np.clip((rgb[..., 2] - (VOLL - 30)) / 15, 0, 1)    # Blau am Anschlag
    if kurz is not None and verbinden(rgb, nach_rgb(kurz)):
        ueber[:] = 0
    rgb /= licht
    # Wo Blau am Anschlag ist, stimmt auch Rot nicht mehr (rosa Lichter). Dort neutral ziehen.
    rgb[..., 0] += ueber * (np.minimum(rgb[..., 0], rgb[..., 1]) - rgb[..., 0])
    rgb[..., 2] += ueber * (np.maximum(rgb[..., 2], rgb[..., 1]) - rgb[..., 2])
    return rgb, ausschnitt, float((ueber > 0.5).mean())


def zuschneiden(feld, ausschnitt):
    """Ausschnitt ohne den unscharfen Rand des Diarahmens."""
    if ausschnitt is None:
        return feld
    oben, unten, links, rechts = ausschnitt
    rand = max(1, round(feld.shape[1] / 108))
    return feld[oben + rand:unten - rand, links + rand:rechts - rand]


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
    # Die Kamera liefert schon Gamma 1.5; mit 1.45 ergibt das zusammen etwa 2.2 (sRGB).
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


def entwickeln(yuyv, licht, opt, kurz=None):
    rgb, ausschnitt, ueber = farben(yuyv, licht, kurz)
    if ueber > 0.05:
        hinweis("Blau ist stellenweise uebersteuert, helle Flaechen koennen Farbstiche haben.")
    if ausschnitt is None:
        hinweis("Diarahmen nicht sicher erkannt, Bild bleibt unbeschnitten.")
    elif ausschnitt[3] - ausschnitt[2] < 0.8 * rgb.shape[1]:
        hinweis("Das Dia liegt versetzt oder ist hochkant. Sitzt der Halter richtig?")
    messfeld = zuschneiden(rgb, ausschnitt)
    feld = toene(rgb if opt.ganz else messfeld, opt, messfeld)
    return ausrichten(Image.fromarray(feld), opt)


def speichern(bild, pfad, qualitaet=95):
    """Speichert als JPEG, PNG oder TIFF, je nach Endung."""
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    art = {".jpg": dict(quality=qualitaet, subsampling=0),
           ".tif": dict(compression="tiff_lzw")}.get(os.path.splitext(pfad)[1].lower(), {})
    bild.save(pfad, dpi=(1800, 1800), **art)
    return pfad


def neuer_pfad(png):
    endung = ".png" if png else ".jpg"
    basis = os.path.join(ORDNER, "scans", datetime.datetime.now().strftime("dia-%Y%m%d-%H%M%S"))
    pfad, nummer = basis + endung, 2
    while os.path.exists(pfad):         # nie einen vorhandenen Scan ueberschreiben
        pfad, nummer = f"{basis}-{nummer}{endung}", nummer + 1
    return pfad


def main():
    p = argparse.ArgumentParser(description="Dias mit dem Rollei DF-S 50 SE scannen",
                                add_help=False)
    p.add_argument("-h", "--hilfe", "--help", action="help", help="diese Hilfe anzeigen")
    p.add_argument("--kalibrieren", action="store_true", help="Lampe ohne Diahalter einmessen")
    p.add_argument("--heller", type=float, default=0, metavar="EV",
                   help="Bild aufhellen, z. B. 0.5 (negativ: abdunkeln)")
    p.add_argument("--gamma", type=float, default=1.45,
                   help="Mitteltoene, groesser = heller, Standard 1.45")
    p.add_argument("--saettigung", type=float, default=1, help="Farbsaettigung, 0 = schwarzweiss")
    p.add_argument("--waerme", type=float, default=0, help="-1 (kuehler) bis 1 (waermer)")
    p.add_argument("--drehen", type=int, choices=[90, 180, 270], help="im Uhrzeigersinn drehen")
    p.add_argument("--spiegeln", action="store_true", help="falls das Dia seitenverkehrt liegt")
    p.add_argument("--ganz", action="store_true", help="Diarahmen nicht abschneiden")
    p.add_argument("--png", action="store_true", help="verlustfrei als PNG speichern")
    p.add_argument("--bilder", type=int, default=4, choices=range(1, 17), metavar="N",
                   help="Aufnahmen je Dia mitteln (weniger Rauschen), Standard 4")
    opt = p.parse_args()

    geraet = finde_scanner()
    print("Scanner:", geraet)
    try:
        vorbereiten(geraet)
        bedienung = Bedienung(geraet)
        if opt.kalibrieren:
            kalibrieren(geraet, bedienung)
            return
        if not os.path.exists(KALIBRIERUNG):
            print("Noch nicht kalibriert, ich nehme Standardwerte. Besser: --kalibrieren")
        licht = lade_licht()
        while True:
            taste = bedienung.warten("Dia einlegen, dann Enter oder Copy druecken "
                                     "(h = heller Himmel, q = Ende): ")
            if taste == "q":
                break
            if taste == "h":
                normal, kurz = aufnehmen_doppelt(geraet, opt.bilder, bedienung)
            else:
                print("  scanne ...")
                normal, kurz = aufnehmen(geraet, opt.bilder), None
            bild = entwickeln(normal, licht, opt, kurz)
            print("  gespeichert:", speichern(bild, neuer_pfad(opt.png)))
    finally:
        zuruecksetzen(geraet)


if __name__ == "__main__":
    try:
        main()
    except ScanFehler as e:
        sys.exit(f"Fehler: {e}")
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nAbgebrochen.")
