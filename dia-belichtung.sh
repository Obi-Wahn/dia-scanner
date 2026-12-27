#!/usr/bin/env bash
# Sucht einen Weg, den Scanner (0ac8:3370) kuerzer belichten zu lassen als die Automatik.
# Ergebnis: dia-belichtung.tar.gz im Ordner dieses Skripts. Braucht v4l-utils, kein sudo.
set -euo pipefail

dev=""
for d in $(ls /dev/video* 2>/dev/null | sort -V); do
    if [ "$(udevadm info -q property "$d" | grep -cxE 'ID_VENDOR_ID=0ac8|ID_MODEL_ID=3370')" = 2 ]; then dev=$d; break; fi
done
[ -n "$dev" ] || { echo "Scanner nicht gefunden. Ist er eingesteckt?" >&2; exit 1; }
echo "Scanner: $dev"

base=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=$(mktemp -d "$base/belichtung.XXXXXX")
ctl() { v4l2-ctl -d "$dev" "$@"; }
ende() {
    for r in power_line_frequency=1 auto_exposure=3 saturation=5 white_balance_automatic=1; do
        ctl --set-ctrl="$r" >/dev/null 2>&1 || true
    done
    rm -rf -- "${out:?}"
}
trap ende EXIT

setze() { ctl --set-ctrl="$1" 2>>"$out/werte.txt" || echo "nicht gesetzt: $1" >> "$out/werte.txt"; }
merke() { { echo "== $1"; ctl --get-ctrl=auto_exposure,exposure_time_absolute; } >> "$out/werte.txt" 2>&1; }
gross() { ctl --set-fmt-video=width=2592,height=1944,pixelformat=YUYV; }
klein() { ctl --set-fmt-video=width=1280,height=1024,pixelformat=YUYV; }
bild() { # Name verwerfen anzahl
    echo "  $1"
    merke "$1 vorher"
    ctl --stream-mmap --stream-skip="$2" --stream-count="$3" --stream-to="$out/$1.raw" >/dev/null 2>&1
    merke "$1 nachher"
}
einregeln() {
    local alt="" neu gleich=0
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        ctl --stream-mmap --stream-count=15 --stream-to=/dev/null >/dev/null 2>&1
        neu=$(ctl --get-ctrl=exposure_time_absolute)
        if [ "$neu" = "$alt" ]; then gleich=$((gleich + 1)); else gleich=0; fi
        [ "$gleich" -lt 2 ] || return 0
        alt=$neu
    done
}

klein
setze white_balance_automatic=0
setze white_balance_temperature=6500
setze saturation=4
setze auto_exposure=3

read -rp "1/4: Dia einlegen (Halter eingerastet), dann Enter. " _
einregeln
bild auto 3 1
setze auto_exposure=1
bild auto-festgehalten 6 1
setze exposure_time_absolute=20
bild manuell20 6 1
for netz in 0 2; do
    setze power_line_frequency=$netz
    setze auto_exposure=3
    einregeln
    bild netz$netz 3 1
done
setze power_line_frequency=1

read -rp "2/4: Diahalter GANZ herausziehen, dann Enter. " _
einregeln
merke "leer eingeregelt"
read -rp "3/4: Dasselbe Dia wieder einlegen, dann Enter. " _
bild anstieg 0 12

read -rp "4/4: Halter noch einmal GANZ herausziehen, dann Enter. " _
einregeln
setze auto_exposure=1
merke "leer festgehalten"
read -rp "Zum Schluss: Dia wieder einlegen, dann Enter. " _
bild leer-festgehalten 3 1
gross
bild leer-festgehalten-voll 3 1

[ ! -f "$base/kalibrierung.npz" ] || cp "$base/kalibrierung.npz" "$out/"
tar -czf "$base/dia-belichtung.tar.gz" -C "$out" .
echo "Fertig: $base/dia-belichtung.tar.gz"
