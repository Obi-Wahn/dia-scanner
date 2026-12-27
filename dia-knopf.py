#!/usr/bin/env python3
"""Prueft, ob der Kopierknopf des Scanners (0ac8:3370) unter Linux ankommt.

  sudo python3 dia-knopf.py

sudo ist nur noetig, um das Eingabegeraet zu lesen. Es wird nichts veraendert.
"""
import glob
import os
import select
import struct
import subprocess
import sys
import time

KNOPF = 212                       # KEY_CAMERA
EREIGNIS = struct.Struct("llHHi")  # Zeit, Typ, Code, Wert


def lies(pfad):
    try:
        with open(pfad) as f:
            return f.read().strip()
    except OSError:
        return ""


def video():
    for pfad in sorted(glob.glob("/dev/video*"), key=lambda s: (len(s), s)):
        info = subprocess.run(["udevadm", "info", "-q", "property", pfad],
                              capture_output=True, text=True).stdout
        if {"ID_VENDOR_ID=0ac8", "ID_MODEL_ID=3370"} <= set(info.splitlines()):
            return pfad
    return None


def knopf():
    for sys_pfad in glob.glob("/sys/class/input/event*"):
        if (lies(sys_pfad + "/device/id/vendor"), lies(sys_pfad + "/device/id/product")) == ("0ac8", "3370"):
            return "/dev/input/" + os.path.basename(sys_pfad)
    return None


def warten(fd, sekunden):
    """Zaehlt Tastendruecke innerhalb der angegebenen Zeit."""
    treffer, ende = 0, time.monotonic() + sekunden
    while (rest := ende - time.monotonic()) > 0:
        if select.select([fd], [], [], rest)[0]:
            daten = os.read(fd, EREIGNIS.size * 16)
            for _, _, typ, code, wert in EREIGNIS.iter_unpack(daten):
                if typ == 1 and wert == 1:
                    treffer += 1
                    print(f"  Knopf erkannt! (Code {code}{'' if code == KNOPF else ', unerwartet'})")
    return treffer


def main():
    v, k = video(), knopf()
    print("Kamera:", v or "nicht gefunden")
    print("Knopf: ", k or "vom Treiber nicht angemeldet")
    if not v or not k:
        return
    try:
        fd = os.open(k, os.O_RDONLY | os.O_NONBLOCK)
    except PermissionError:
        sys.exit("Keine Berechtigung. Bitte mit sudo starten.")
    # Der Treiber fragt den Knopf nur ab, solange die Kamera geoeffnet ist.
    kamera = os.open(v, os.O_RDWR)
    print("Test 1, Kamera wartet: 10 Sekunden lang mehrmals den Knopf druecken ...")
    ruhe = warten(fd, 10)
    os.close(kamera)
    print("Test 2, Kamera laeuft: noch einmal 10 Sekunden lang druecken ...")
    p = subprocess.Popen(["v4l2-ctl", "-d", v, "--stream-mmap", "--stream-to=/dev/null"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1)
        lauf = warten(fd, 10)
    finally:
        p.terminate()
        p.wait()
    os.close(fd)
    print(f"Ergebnis: wartend {ruhe}x, laufend {lauf}x erkannt.")


if __name__ == "__main__":
    main()
