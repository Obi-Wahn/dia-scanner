#!/usr/bin/env bash
# Nimmt Messbilder mit verschiedenen Einstellungen auf (Scanner 0ac8:3370).
# Alle Dateien bleiben im Ordner, in dem dieses Skript liegt. Ergebnis: dia-messung.tar.gz.
# Braucht v4l2-ctl aus v4l-utils, kein sudo.
set -euo pipefail

command -v v4l2-ctl >/dev/null || { echo "v4l2-ctl fehlt. Bitte v4l-utils installieren." >&2; exit 1; }

dev=""
for d in $(ls /dev/video* 2>/dev/null | sort -V); do
    if [ "$(udevadm info -q property "$d" | grep -cxE 'ID_VENDOR_ID=0ac8|ID_MODEL_ID=3370')" = 2 ]; then dev=$d; break; fi
done
[ -n "$dev" ] || { echo "Scanner nicht gefunden. Ist er eingesteckt?" >&2; exit 1; }
echo "Scanner: $dev"

base=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=$(mktemp -d "$base/messung.XXXXXX")
set_ctrl() { v4l2-ctl -d "$dev" --set-ctrl="$1"; }
defaults() {
    set_ctrl white_balance_automatic=1
    set_ctrl auto_exposure=3
    set_ctrl saturation=5
}
cleanup() { defaults >/dev/null 2>&1 || true; rm -rf "$out"; }
trap cleanup EXIT

shot() { # Name Breite Hoehe Anzahl-verworfener-Bilder
    echo "  Aufnahme $1 ..."
    v4l2-ctl -d "$dev" --set-fmt-video="width=$2,height=$3,pixelformat=YUYV"
    v4l2-ctl -d "$dev" --stream-mmap --stream-skip="$4" --stream-count=1 \
        --stream-to="$out/$1.raw" >/dev/null 2>&1
    [ -s "$out/$1.raw" ] || { echo "Aufnahme $1 ist leer." >&2; exit 1; }
    { echo "== $1 $2x$3"; v4l2-ctl -d "$dev" --list-ctrls; } >> "$out/werte.txt"
}

series() { # Vorsilbe
    defaults
    shot "$1-auto" 1280 1024 20
    set_ctrl white_balance_automatic=0
    set_ctrl white_balance_temperature=2800
    shot "$1-wb2800" 1280 1024 20
    set_ctrl white_balance_temperature=6500
    shot "$1-wb6500" 1280 1024 20
    set_ctrl saturation=2
    shot "$1-wb6500-sat2" 1280 1024 20
    set_ctrl auto_exposure=1
    set_ctrl exposure_time_absolute=156
    shot "$1-wb6500-sat2-exp156" 1280 1024 20
    set_ctrl exposure_time_absolute=512
    shot "$1-wb6500-sat2-exp512" 1280 1024 20
    shot "$1-wb6500-sat2-exp512-voll" 2592 1944 8
    defaults
}

read -rp "1/2: Diahalter GANZ herausziehen, dann Enter druecken. " _
series leer
read -rp "2/2: Halter mit einem Dia einlegen, dann Enter druecken. " _
series dia

tar -czf "$base/dia-messung.tar.gz" -C "$out" .
echo "Fertig: $base/dia-messung.tar.gz"
