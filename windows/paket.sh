#!/bin/bash
# Baut unter Linux das Windows-Paket Dia-Scanner-Windows.zip im angegebenen Ordner.
#
#   windows/paket.sh ZIELORDNER
#
# Braucht: micromamba, x86_64-w64-mingw32-gcc, glib-compile-schemas, rsvg-convert, zip,
# python3 mit Pillow. Python und GTK kommen fertig übersetzt von conda-forge.
set -euo pipefail
repo=$(cd "$(dirname "$0")/.." && pwd)
ziel=$(realpath "${1:?Zielordner fehlt}")
bau=$(mktemp -d)
trap 'rm -rf "$bau"' EXIT
p=$bau/Dia-Scanner
mkdir -p "$p/programm" "$ziel"

micromamba create -y -q -p "$p/python" --platform win-64 -c conda-forge --override-channels \
    python=3.12 pygobject gtk3 numpy=2.0 pillow librsvg adwaita-icon-theme "libblas=*=*openblas"

# Lizenztexte behalten, sonst alles weglassen, was zum Ausführen nicht nötig ist
cd "$p/python"
mkdir Lizenzen
pakete=${CONDA_PKGS_DIRS:-${MAMBA_ROOT_PREFIX:-$HOME/.local/share/mamba}/pkgs}
while read -r d; do
    name=$(basename "${d%/info/licenses}")
    if [ -e "conda-meta/$name.json" ]; then cp -r "$d" "Lizenzen/$name"; fi
done < <(find "$pakete" -type d -path '*/info/licenses' -prune)
[ -n "$(ls Lizenzen)" ]
# (lib, share, bin, etc und fonts stammen von plattformneutralen Hilfspaketen)
rm -rf conda-meta Scripts Tools lib share bin etc fonts Library/{include,cmake,mingw-w64,ssl} \
    Library/share/{gir-1.0,doc,man,gtk-doc,aclocal,pkgconfig,gettext,info,icu,xml,thumbnailers,licenses} \
    Lib/{test,idlelib,lib2to3,ensurepip,pydoc_data,tkinter,turtledemo} libs include tcl DLLs/{_tkinter.pyd,tcl*,tk*} \
    Lib/site-packages/{pip,setuptools,wheel,pkg_resources,_distutils_hack}* Lib/site-packages/numpy/{*/tests,tests,f2py}
find . -name '*.pdb' -delete -o -name '*.lib' -delete -o -name '*.a' -delete -o -name '*.pc' -delete
find . -name __pycache__ -prune -exec rm -rf {} +
# Diese Windows-Bausteine bringt jedes Windows ab Version 10 selbst mit
rm -f api-ms-win-*.dll ucrtbase.dll Library/bin/{api-ms-win-*,ucrtbase}.dll Library/bin/{tcl,tk}8*.dll
find Library/bin -name '*.exe' ! -name 'gspawn-*' -delete
find Library/share/locale -mindepth 1 -maxdepth 1 ! -name 'de' ! -name 'en*' -exec rm -rf {} +
# Der Eintrag für SVG (Programmsymbol, Symbole im Fenster) entstünde sonst erst beim Installieren
cat >> Library/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache <<'SVG'
"lib\\gdk-pixbuf-2.0\\2.10.0\\loaders\\libpixbufloader_svg.dll"
"svg" 6 "gdk-pixbuf" "Scalable Vector Graphics" "LGPL"
"image/svg+xml" "image/svg" "image/svg-xml" "image/vnd.adobe.svg+xml" "text/xml-svg" "image/svg+xml-compressed" ""
"svg" "svgz" "svg.gz" ""
" <svg" "*    " 100
" <!DOCTYPE svg" "*             " 100

SVG
sed -i '/^# LoaderDir/d' Library/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache
glib-compile-schemas Library/share/glib-2.0/schemas

cp "$repo"/{dia-gui.py,dia-scan.py,dia_windows.py,dia-scanner.svg,LICENSE} "$p/programm/"
sed 's/\r*$/\r/; 1s/^/\xef\xbb\xbf/' "$repo/windows/Anleitung.txt" > "$p/Anleitung.txt"

rsvg-convert -w 256 -h 256 "$repo/dia-scanner.svg" -o "$bau/symbol.png"
python3 -c 'import sys; from PIL import Image
Image.open(sys.argv[1]).save(sys.argv[2], sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])' \
    "$bau/symbol.png" "$bau/dia-scanner.ico"
x86_64-w64-mingw32-windres -I "$bau" "$repo/windows/start.rc" "$bau/start.o"
x86_64-w64-mingw32-gcc -O2 -Wall -municode -mwindows -static -s "$repo/windows/start.c" "$bau/start.o" \
    -o "$p/Dia-Scanner.exe"

cd "$bau"
rm -f "$ziel/Dia-Scanner-Windows.zip"
zip -q -r "$ziel/Dia-Scanner-Windows.zip" Dia-Scanner
du -h "$ziel/Dia-Scanner-Windows.zip"
