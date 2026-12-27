"""Zugriff auf den Rollei DF-S 50 SE unter Windows, wird von dia-scan.py benutzt.

Spricht über DirectShow mit dem Kameratreiber, den Windows mitbringt, ohne Zusatzpakete
außer numpy. Alle Aufrufe müssen aus demselben Thread kommen, innerhalb von `with com():`.
"""
import contextlib
import ctypes
import os
import sys
import threading
import time
import uuid
import weakref
from ctypes import POINTER, byref, c_int, c_long, c_longlong, c_ulong, c_void_p, wintypes

import numpy as np

KENNUNG = "vid_0ac8&pid_3370"
MELDUNG_WEG = "Scanner nicht gefunden. Ist er eingesteckt?"


class ScanFehler(Exception):
    pass


# ---- COM-Grundlagen, von Hand statt mit einem Zusatzpaket

class Guid(ctypes.Structure):
    _fields_ = [("roh", ctypes.c_uint32 * 4)]

    def __init__(self, text=None):
        super().__init__()
        if text:
            ctypes.memmove(ctypes.addressof(self), uuid.UUID(text).bytes_le, 16)

    def __eq__(self, andere):
        return bytes(self) == bytes(andere)


class Medientyp(ctypes.Structure):          # AM_MEDIA_TYPE
    _fields_ = [("haupt", Guid), ("unter", Guid), ("fest", c_int), ("zeitlich", c_int),
                ("groesse", c_ulong), ("formatart", Guid), ("unk", c_void_p),
                ("laenge", c_ulong), ("format", c_void_p)]


class KnotenAnfrage(ctypes.Structure):      # KSP_NODE
    _fields_ = [("satz", Guid), ("id", c_ulong), ("flags", c_ulong),
                ("knoten", c_ulong), ("reserviert", c_ulong)]


class Variante(ctypes.Structure):           # VARIANT
    _fields_ = [("art", ctypes.c_ushort), ("r", ctypes.c_ushort * 3), ("wert", c_void_p), ("rest", c_void_p)]


SYSTEM_DEVICE_ENUM = Guid("62BE5D10-60EB-11d0-BD3B-00A0C911CE86")
I_CREATE_DEV_ENUM = Guid("29840822-5B84-11D0-BD3B-00A0C911CE86")
VIDEO_EINGABE = Guid("860BB310-5D01-11d0-BD3B-00A0C911CE86")
I_PROPERTY_BAG = Guid("55272A00-42CB-11CE-8135-00AA004BB851")
I_BASE_FILTER = Guid("56A86895-0AD4-11CE-B03A-0020AF0BA770")
FILTER_GRAPH = Guid("E436EBB3-524F-11CE-9F53-0020AF0BA770")
I_GRAPH_BUILDER = Guid("56A868A9-0AD4-11CE-B03A-0020AF0BA770")
I_MEDIA_CONTROL = Guid("56A868B1-0AD4-11CE-B03A-0020AF0BA770")
I_MEDIA_FILTER = Guid("56A86899-0AD4-11CE-B03A-0020AF0BA770")
SAMPLE_GRABBER = Guid("C1F400A0-3F08-11d3-9F0B-006008039E37")
I_SAMPLE_GRABBER = Guid("6B652FFF-11FE-4fce-92AD-0266B5D7C78F")
I_SAMPLE_GRABBER_CB = Guid("0579154A-2B53-4994-B0D0-E773148EFF85")
NULL_RENDERER = Guid("C1F400A4-3F08-11d3-9F0B-006008039E37")
I_STREAM_CONFIG = Guid("C6E13340-30AC-11d0-A18C-00A0C9118956")
I_KS_PROPERTY_SET = Guid("31EFAC30-515C-11d0-A9AA-00AA0061BE93")
PIN_EIGENSCHAFTEN = Guid("9B00F101-1567-11d1-B3F1-00AA003761C5")
PIN_AUFNAHME = Guid("FB6C4281-0353-11d1-905F-0000C0CC16BA")
I_KS_TOPOLOGY_INFO = Guid("720D4AC0-7533-11D0-A5D6-28DB04C10000")
I_KS_CONTROL = Guid("28F54685-06FD-11D2-B27A-00A0C9223196")
KNOTEN_SPEZIELL = Guid("941C7AC0-C559-11D0-8A2B-00A0C9255AC1")
I_VIDEO_PROC_AMP = Guid("C6E13360-30AC-11d0-A18C-00A0C9118956")
I_UNKNOWN = Guid("00000000-0000-0000-C000-000000000046")
VIDEO = Guid("73646976-0000-0010-8000-00AA00389B71")
YUY2 = Guid("32595559-0000-0010-8000-00AA00389B71")
FORMAT_VIDEO = Guid("05589F80-C356-11CE-BF01-00AA0055595A")
FORMAT_VIDEO2 = Guid("F72A76A0-EB0A-11D0-ACE4-0000C0CC16BA")

ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")
quartz = ctypes.WinDLL("quartz")
ole32.CoTaskMemFree.argtypes = [c_void_p]


def _fehlertext(hr):
    puffer = ctypes.create_unicode_buffer(300)
    text = puffer.value if quartz.AMGetErrorTextW(c_long(hr), puffer, 300) else ctypes.FormatError(hr)
    return f"{text.strip()} (0x{hr & 0xFFFFFFFF:08X})"


def _pruefe(hr, was):
    if hr >= 0:
        return hr
    if hr & 0xFFFFFFFF == 0x80070005:
        raise ScanFehler("Windows verweigert den Zugriff auf den Scanner. Bitte in den Einstellungen unter "
                         "„Datenschutz und Sicherheit“, „Kamera“ den Zugriff für Desktop-Apps erlauben.")
    raise ScanFehler(f"{was}: {_fehlertext(hr)}")


class Com:
    """Zeiger auf ein COM-Objekt. Methoden werden über ihre Nummer in der Tabelle aufgerufen."""
    alle = weakref.WeakSet()            # für com(), das am Ende alles freigibt

    def __init__(self, zeiger=None):
        self.zeiger = c_void_p(zeiger)
        self.alle.add(self)

    def __bool__(self):
        return bool(self.zeiger.value)

    def ruf(self, nummer, *typen_und_werte):
        typen, werte = typen_und_werte[::2], typen_und_werte[1::2]
        tabelle = ctypes.cast(self.zeiger, POINTER(POINTER(c_void_p)))[0]
        return ctypes.WINFUNCTYPE(c_long, c_void_p, *typen)(tabelle[nummer])(self.zeiger, *werte)

    def als(self, art):
        """Andere Schnittstelle desselben Objekts, leer wenn es sie nicht gibt."""
        neu = Com()
        self.ruf(0, c_void_p, byref(art), c_void_p, byref(neu.zeiger))
        return neu

    def frei(self):
        if self.zeiger.value and not sys.is_finalizing():
            self.ruf(2)
        self.zeiger = c_void_p()

    __del__ = frei


def _erzeuge(klasse, art):
    neu = Com()
    _pruefe(ole32.CoCreateInstance(byref(klasse), None, 1, byref(art), byref(neu.zeiger)),
            "Windows-Baustein fehlt")
    return neu


@contextlib.contextmanager
def com():
    """Meldet den aktuellen Thread bei COM an und am Ende wieder ab, auch nach einem Fehler.

    Umschließt die ganze Arbeit des Threads. Vor dem Abmelden wird jedes noch gehaltene
    COM-Objekt freigegeben, denn danach wäre das ein Zugriff auf entladene Bausteine.
    """
    # S_OK und S_FALSE (war schon angemeldet) verlangen beide eine Abmeldung. Bei einem Fehler
    # gibt es nichts abzumelden: Mit RPC_E_CHANGED_MODE ist COM trotzdem benutzbar, sonst
    # meldet es der erste Zugriff auf den Scanner.
    angemeldet = ole32.CoInitializeEx(None, 0) >= 0
    try:
        yield
    finally:
        _offen.clear()
        for objekt in list(Com.alle):
            objekt.frei()
        if angemeldet:
            ole32.CoUninitialize()


# ---- Gerät

def _geraete():
    """Alle Kameras als (Gerätepfad, Moniker)."""
    liste, reihe = _erzeuge(SYSTEM_DEVICE_ENUM, I_CREATE_DEV_ENUM), Com()
    if liste.ruf(3, c_void_p, byref(VIDEO_EINGABE), c_void_p, byref(reihe.zeiger), c_ulong, 0) != 0:
        return                          # gar keine Kamera angeschlossen
    while True:
        moniker, tasche, wert = Com(), Com(), Variante(art=8)
        if reihe.ruf(3, c_ulong, 1, c_void_p, byref(moniker.zeiger), c_void_p, None) != 0:
            return
        if moniker.ruf(9, c_void_p, None, c_void_p, None, c_void_p, byref(I_PROPERTY_BAG),
                       c_void_p, byref(tasche.zeiger)) < 0:
            continue
        if tasche.ruf(3, wintypes.LPCWSTR, "DevicePath", c_void_p, byref(wert), c_void_p, None) < 0:
            continue
        pfad = ctypes.wstring_at(wert.wert)
        oleaut32.VariantClear(byref(wert))
        yield pfad, moniker


def finde_scanner():
    """Gerätepfad des Scanners."""
    for pfad, _ in _geraete():
        if KENNUNG in pfad.lower():
            return pfad
    raise ScanFehler(MELDUNG_WEG)


def _binde(pfad):
    for name, moniker in _geraete():
        if name == pfad:
            filter_ = Com()
            _pruefe(moniker.ruf(8, c_void_p, None, c_void_p, None, c_void_p, byref(I_BASE_FILTER),
                                c_void_p, byref(filter_.zeiger)), "Der Scanner lässt sich nicht öffnen")
            return filter_
    raise ScanFehler(MELDUNG_WEG)


_offen = {}         # Kamerabild, Regler und Bildsensor teilen sich ein geöffnetes Gerät


def _quelle(pfad):
    if pfad not in _offen:
        _offen[pfad] = _binde(pfad)
    return _offen[pfad]


def schliessen(pfad):
    if pfad in _offen:
        _offen.pop(pfad).frei()


# Name wie unter Linux: Nummer des Reglers
REGLER = dict(white_balance_automatic=7, white_balance_temperature=7, saturation=3)
AUTOMATISCH, FEST = 1, 2


def regler_setzen(pfad, name, wert):
    if name == "auto_exposure":
        return                          # die Belichtung wird hier immer direkt am Bildsensor geregelt
    nummer = REGLER[name]
    regler = _quelle(pfad).als(I_VIDEO_PROC_AMP)
    if not regler:
        raise ScanFehler("Die Kameraregler sind nicht erreichbar. Bitte den Scanner ab- und anstecken.")
    art = FEST
    if name == "white_balance_automatic":
        alt, flags = c_long(), c_long()
        _pruefe(regler.ruf(5, c_long, nummer, c_void_p, byref(alt), c_void_p, byref(flags)), f"Regler {name}")
        wert, art = alt.value, AUTOMATISCH if wert else FEST
    _pruefe(regler.ruf(4, c_long, nummer, c_long, wert, c_long, art), f"Regler {name}")


class Zusatz:
    """Zusatzschnittstelle (UVC Extension Unit) des Scanners.

    Sie antwortet nur, während die Kamera läuft. Darum wird sie erst beim ersten Zugriff gesucht.
    """
    HOLEN, SETZEN, KNOTEN = 1, 2, 0x10000000
    PROBE = 0x0A, 0xB0                  # Adresse der Chip-Kennung, wird nur gelesen

    def __init__(self, pfad, guid, nummer):
        self.anfrage = KnotenAnfrage(id=nummer)
        ctypes.memmove(ctypes.addressof(self.anfrage), guid, 16)
        self.pfad, self.ks = pfad, None

    def _suchen(self):
        quelle, anzahl, verlauf = _quelle(self.pfad), c_ulong(), []
        aufbau = quelle.als(I_KS_TOPOLOGY_INFO)
        if aufbau:
            aufbau.ruf(8, c_void_p, byref(anzahl))
        for i in range(anzahl.value):
            art, ks = Guid(), Com()
            if aufbau.ruf(9, c_ulong, i, c_void_p, byref(art)) < 0 or art != KNOTEN_SPEZIELL:
                continue
            hr = aufbau.ruf(10, c_ulong, i, c_void_p, byref(I_KS_CONTROL), c_void_p, byref(ks.zeiger))
            if hr >= 0:
                self.anfrage.knoten = i
                hr = self._senden(ks, True, [0, *self.PROBE, 0])[0]
                if hr >= 0:
                    self.ks = ks
                    return
            verlauf.append(f"Knoten {i}: {_fehlertext(hr)}")
        print("Zusatzschnittstelle:", anzahl.value, "Knoten.", *verlauf, flush=True)
        raise ScanFehler("Der Bildsensor ist nicht erreichbar. Bitte den Scanner ab- und wieder anstecken. "
                         + " ".join(verlauf))

    def _senden(self, ks, setzen, daten):
        puffer, anzahl = (ctypes.c_ubyte * 4)(*daten), c_ulong()
        self.anfrage.flags = (self.SETZEN if setzen else self.HOLEN) | self.KNOTEN
        hr = ks.ruf(3, c_void_p, byref(self.anfrage), c_ulong, ctypes.sizeof(self.anfrage),
                    c_void_p, byref(puffer), c_ulong, 4, c_void_p, byref(anzahl))
        return hr, bytes(puffer)

    def ruf(self, setzen, daten):
        if self.ks is None:
            self._suchen()
        hr, antwort = self._senden(self.ks, setzen, daten)
        _pruefe(hr, "Der Bildsensor lässt sich nicht einstellen")
        return antwort


# ---- Bilder

class Empfaenger(ctypes.Structure):
    """COM-Objekt (ISampleGrabberCB), dem Windows jedes Bild übergibt. Merkt sich nur das neueste."""
    _fields_ = [("tabelle", c_void_p)]

    ABFRAGE = ctypes.WINFUNCTYPE(c_long, c_void_p, c_void_p, POINTER(c_void_p))
    ZAEHLEN = ctypes.WINFUNCTYPE(c_ulong, c_void_p)
    PROBE = ctypes.WINFUNCTYPE(c_long, c_void_p, ctypes.c_double, c_void_p)
    PUFFER = ctypes.WINFUNCTYPE(c_long, c_void_p, ctypes.c_double, c_void_p, c_long)

    def __init__(self, form):
        super().__init__()
        self.form, self.bytes = form, int(np.prod(form))
        self.neu = threading.Condition()
        self.feld = None
        self.funktionen = (self.ABFRAGE(self._abfrage), self.ZAEHLEN(lambda _: 2), self.ZAEHLEN(lambda _: 1),
                           self.PROBE(self._probe), self.PUFFER(lambda *_: 0))
        self._tabelle = (c_void_p * 5)(*(ctypes.cast(f, c_void_p).value for f in self.funktionen))
        self.tabelle = ctypes.addressof(self._tabelle)

    def _abfrage(self, ich, art, ziel):
        if ctypes.string_at(art, 16) in (bytes(I_UNKNOWN), bytes(I_SAMPLE_GRABBER_CB)):
            ziel[0] = ich
            return 0
        ziel[0] = None
        return -2147467262              # E_NOINTERFACE

    def _probe(self, _, zeit, probe):
        probe, daten = Com(probe), c_void_p()
        try:
            if probe.ruf(3, c_void_p, byref(daten)) >= 0 and probe.ruf(11) >= self.bytes:
                feld = np.empty(self.form, np.uint8)
                ctypes.memmove(feld.ctypes.data, daten, self.bytes)
                with self.neu:
                    self.feld = feld
                    self.neu.notify()
        finally:
            probe.zeiger = c_void_p()   # gehört dem Aufrufer, nicht freigeben
        return 0

    def warten(self, sekunden):
        """Neuestes, noch nicht abgeholtes Bild oder None."""
        with self.neu:
            self.neu.wait_for(lambda: self.feld is not None, sekunden)
            feld, self.feld = self.feld, None
            return feld


def _pin(filter_, richtung, art=None):
    reihe = Com()
    _pruefe(filter_.ruf(10, c_void_p, byref(reihe.zeiger)), "Der Scanner antwortet nicht")
    while True:
        pin, wohin = Com(), c_int()
        if reihe.ruf(3, c_ulong, 1, c_void_p, byref(pin.zeiger), c_void_p, None) != 0:
            return None
        pin.ruf(9, c_void_p, byref(wohin))
        if wohin.value != richtung:
            continue
        if art is None:
            return pin
        eigenschaften, kategorie, anzahl = pin.als(I_KS_PROPERTY_SET), Guid(), c_ulong()
        if (eigenschaften and eigenschaften.ruf(4, c_void_p, byref(PIN_EIGENSCHAFTEN), c_ulong, 0, c_void_p, None,
                                                c_ulong, 0, c_void_p, byref(kategorie), c_ulong, 16,
                                                c_void_p, byref(anzahl)) >= 0 and kategorie == art):
            return pin


def _typ_frei(zeiger):
    typ = zeiger.contents
    if typ.laenge:
        ole32.CoTaskMemFree(typ.format)
    if typ.unk:
        Com(typ.unk).frei()
    ole32.CoTaskMemFree(zeiger)


def _format_setzen(pin, breite, hoehe):
    """Stellt YUY2 in der gewünschten Größe ein und gibt den Medientyp zurück."""
    k, anzahl, groesse = pin.als(I_STREAM_CONFIG), c_int(), c_int()
    if k:
        k.ruf(5, c_void_p, byref(anzahl), c_void_p, byref(groesse))
    platz = ctypes.create_string_buffer(max(groesse.value, 256))
    for i in range(anzahl.value):
        typ = POINTER(Medientyp)()
        if k.ruf(6, c_int, i, c_void_p, byref(typ), c_void_p, platz) < 0 or not typ:
            continue
        t = typ.contents
        # Lage der Bildgröße in VIDEOINFOHEADER und VIDEOINFOHEADER2
        ab = 52 if t.formatart == FORMAT_VIDEO else 76 if t.formatart == FORMAT_VIDEO2 else None
        if ab and t.unter == YUY2 and t.laenge >= ab + 8:
            b, h = (c_long * 2).from_address(t.format + ab)
            if (b, abs(h)) == (breite, hoehe):
                _pruefe(k.ruf(3, c_void_p, typ), "Bildgröße nicht einstellbar")
                return typ
        _typ_frei(typ)
    raise ScanFehler(f"Der Scanner bietet kein Bild mit {breite}x{hoehe} an. Bitte ab- und wieder anstecken.")


class Kamera:
    """Laufende Aufnahme, liefert ein Bild nach dem anderen als YUYV-Feld."""

    def __init__(self, pfad, breite, hoehe):
        self.empfaenger = Empfaenger((hoehe, breite, 2))
        self.quelle = _quelle(pfad)
        self.form = self.empfaenger.form
        self.graph = _erzeuge(FILTER_GRAPH, I_GRAPH_BUILDER)
        self.lauf = Com()
        try:
            self._aufbauen(breite, hoehe)
        except BaseException:
            self.schliessen()
            raise

    def _aufbauen(self, breite, hoehe):
        def hinzu(filter_):
            _pruefe(self.graph.ruf(3, c_void_p, filter_.zeiger, wintypes.LPCWSTR, None), "Aufnahme nicht möglich")

        def verbinde(von, nach, typ):
            _pruefe(self.graph.ruf(7, c_void_p, von.zeiger, c_void_p, nach.zeiger, c_void_p, typ),
                    "Aufnahme nicht möglich")

        hinzu(self.quelle)
        self.greifer = _erzeuge(SAMPLE_GRABBER, I_BASE_FILTER)
        self.ende = _erzeuge(NULL_RENDERER, I_BASE_FILTER)
        g = self.greifer.als(I_SAMPLE_GRABBER)
        g.ruf(4, c_void_p, byref(Medientyp(haupt=VIDEO, unter=YUY2)))
        g.ruf(6, c_int, 0)
        g.ruf(3, c_int, 0)
        _pruefe(g.ruf(9, c_void_p, byref(self.empfaenger), c_long, 0), "Aufnahme nicht möglich")
        hinzu(self.greifer)
        hinzu(self.ende)
        pin = _pin(self.quelle, 1, PIN_AUFNAHME) or _pin(self.quelle, 1)
        if not pin:
            raise ScanFehler("Der Scanner liefert kein Bild. Bitte ab- und anstecken.")
        typ = _format_setzen(pin, breite, hoehe)
        try:
            verbinde(pin, _pin(self.greifer, 0), typ)
        finally:
            _typ_frei(typ)
        verbinde(_pin(self.greifer, 1), _pin(self.ende, 0), None)
        self.graph.als(I_MEDIA_FILTER).ruf(8, c_void_p, None)      # ohne Uhr, jedes Bild sofort
        self.lauf = self.graph.als(I_MEDIA_CONTROL)
        hr = self.lauf.ruf(7)
        if hr < 0:
            _pruefe(hr, "Die Aufnahme startet nicht. Benutzt den Scanner gerade ein anderes Programm?")

    def naechstes(self, sekunden):
        """Nächstes Bild oder None, wenn bis dahin keines fertig ist."""
        return self.empfaenger.warten(sekunden)

    def schliessen(self):
        if self.lauf:
            self.lauf.ruf(9)
        self.lauf.frei()
        if self.graph:
            self.graph.ruf(4, c_void_p, self.quelle.zeiger)
        self.graph.frei()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.schliessen()


class Knopf:
    """Copy-Knopf. Windows meldet ihn nicht, darum wird er direkt im Chip abgefragt."""
    ADRESSE, BIT = 0xB031, 0x40         # Bit ist 0, solange der Knopf gedrückt ist
    ABSTAND = 0.04

    def __init__(self, sensor):
        self.sensor = sensor
        self.unten = False
        self.zuletzt = 0

    def gedrueckt(self):
        """True einmal je Druck."""
        jetzt = time.monotonic()
        if jetzt < self.zuletzt + self.ABSTAND:
            return False
        self.zuletzt = jetzt
        vorher, self.unten = self.unten, not self.sensor._lesen(self.ADRESSE) & self.BIT
        return self.unten and not vorher

    def schliessen(self):
        pass


def datenordner():
    ordner = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Dia-Scanner")
    os.makedirs(ordner, exist_ok=True)
    return ordner
