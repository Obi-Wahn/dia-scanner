#!/usr/bin/env bash
# Probiert die Kameraregler des Scanners (0ac8:3370) an EINEM eingelegten Dia durch.
# Ergebnis: dia-regler.tar.gz im Ordner dieses Skripts. Braucht v4l-utils, kein sudo.
set -euo pipefail

dev=""
for d in $(ls /dev/video* 2>/dev/null | sort -V); do
    if [ "$(udevadm info -q property "$d" | grep -cxE 'ID_VENDOR_ID=0ac8|ID_MODEL_ID=3370')" = 2 ]; then dev=$d; break; fi
done
[ -n "$dev" ] || { echo "Scanner nicht gefunden. Ist er eingesteckt?" >&2; exit 1; }
echo "Scanner: $dev"

base=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
out=$(mktemp -d "$base/regler.XXXXXX")
ctl() { v4l2-ctl -d "$dev" "$@"; }

grund() { # Grundeinstellung des Scan-Programms, alle anderen Regler auf Standard
    ctl --set-ctrl=brightness=0 --set-ctrl=contrast=10 --set-ctrl=hue=0 \
        --set-ctrl=gamma=150 --set-ctrl=sharpness=7 --set-ctrl=backlight_compensation=0
    ctl --set-ctrl=white_balance_automatic=0
    ctl --set-ctrl=white_balance_temperature=6500
    ctl --set-ctrl=saturation=4
    ctl --set-ctrl=auto_exposure=3
}
ende() {
    grund >/dev/null 2>&1 || true
    ctl --set-ctrl=saturation=5 >/dev/null 2>&1 || true
    ctl --set-ctrl=white_balance_automatic=1 >/dev/null 2>&1 || true
    rm -rf -- "${out:?}"
}
trap ende EXIT

einregeln() { # warten, bis die Belichtungsautomatik stabil ist
    local alt="" neu gleich=0
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        ctl --stream-mmap --stream-count=15 --stream-to=/dev/null >/dev/null 2>&1
        neu=$(ctl --get-ctrl=exposure_time_absolute)
        if [ "$neu" = "$alt" ]; then gleich=$((gleich + 1)); else gleich=0; fi
        [ "$gleich" -lt 2 ] || return 0
        alt=$neu
    done
}
bild() { # Name [Regler=Wert ...]
    local name=$1; shift
    echo "  $name"
    grund
    for r in "$@"; do ctl --set-ctrl="$r" 2>>"$out/werte.txt" || true; done
    einregeln
    ctl --stream-mmap --stream-skip=3 --stream-count=1 --stream-to="$out/$name.raw" >/dev/null 2>&1
    { echo "== $name"; ctl --list-ctrls; } >> "$out/werte.txt"
}

read -rp "Dia einlegen (Halter eingerastet), dann Enter druecken. Danach nichts bewegen. " _
ctl --set-fmt-video=width=1280,height=1024,pixelformat=YUYV
bild grund
bild hell-minus5 brightness=-5
bild hell-minus10 brightness=-10
bild kontrast5 contrast=5
bild gamma100 gamma=100
bild gamma200 gamma=200
bild gegenlicht backlight_compensation=1
bild warm white_balance_temperature=2800
bild manuell156 auto_exposure=1 exposure_time_absolute=156
bild grund-ende

tar -czf "$base/dia-regler.tar.gz" -C "$out" .
echo "Fertig: $base/dia-regler.tar.gz"
