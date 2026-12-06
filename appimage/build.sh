#!/bin/sh
# Build the OneDrive AppImage: the abraunegg/onedrive client, built from source, plus
# this repo's GUI. Runs in a fedora:<Larch's release> container (see the workflow).
#
#   appimage/build.sh                                   latest client release
#   CLIENT_VERSION=v2.5.12 appimage/build.sh
#   CLIENT_VERSION=v2.5.12 RELEASE_TAG=v2.5.12.1 appimage/build.sh
#
# Output: dist/OneDrive-<release>-<arch>.AppImage and its .zsync file.
# Needs:  git curl patchelf rsvg-convert, and the client's build deps
#         (ldc libcurl-devel sqlite-devel dbus-devel libnotify-devel, make, gcc).
#
# The target is Larch OS only. The GUI uses Larch's own Python, PyGObject, GTK 4 and
# libadwaita; the client links against Larch's libcurl/sqlite/dbus/libnotify. Only
# libraries missing from Larch (appimage/larch-libs.txt) are bundled, e.g. the D runtime.
set -eu

cd "$(dirname "$0")/.."
ROOT=$(pwd)

ARCH=${ARCH:-$(uname -m)}
REPO=${GITHUB_REPOSITORY:-projectlarch/onedrive}
WORK=${WORK:-$ROOT/build}
DIST=$ROOT/dist
APPDIR=$WORK/AppDir
CLIENT_VERSION=${CLIENT_VERSION:-$(sh "$ROOT/appimage/latest-client.sh")}
RELEASE_TAG=${RELEASE_TAG:-$CLIENT_VERSION}
VERSION=${RELEASE_TAG#v}

case $ARCH in
  x86_64|aarch64) ;;
  *) echo "unsupported architecture: $ARCH" >&2; exit 1 ;;
esac
for tool in git curl patchelf rsvg-convert ldd make; do
  command -v $tool >/dev/null || { echo "$tool is required" >&2; exit 1; }
done

echo "Building OneDrive $RELEASE_TAG (client $CLIENT_VERSION) for $ARCH"

# ---- client ---------------------------------------------------------------
SRC=$WORK/onedrive-$CLIENT_VERSION
if [ ! -x "$SRC/onedrive" ]; then
  rm -rf "$SRC"
  git -c advice.detachedHead=false clone --depth 1 --branch "$CLIENT_VERSION" \
    https://github.com/abraunegg/onedrive.git "$SRC"
  (cd "$SRC" && ./configure --enable-notifications && make -j"$(nproc)")
fi

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/lib" "$APPDIR/usr/share/onedrive-gui" "$DIST"
install -m 755 "$SRC/onedrive" "$APPDIR/usr/bin/onedrive"
strip "$APPDIR/usr/bin/onedrive" 2>/dev/null || true

# ---- libraries Larch OS doesn't have --------------------------------------
# ldd lists the whole dependency closure; bundle each library whose soname isn't
# on Larch, and point the client at them with an $ORIGIN rpath (no LD_LIBRARY_PATH,
# so nothing leaks into the browser xdg-open starts).
LARCH_LIBS=$ROOT/appimage/larch-libs.txt
missing=$(ldd "$APPDIR/usr/bin/onedrive" | awk '/not found/ {print $1}')
if [ -n "$missing" ]; then
  echo "unresolved libraries in the build container: $missing" >&2
  exit 1
fi
ldd "$APPDIR/usr/bin/onedrive" | awk '$2 == "=>" && $3 ~ /^\// {print $1, $3}' |
while read -r soname path; do
  if ! grep -qxF "$soname" "$LARCH_LIBS"; then
    echo "bundling $soname ($path)"
    cp -L "$path" "$APPDIR/usr/lib/$soname"
    patchelf --set-rpath '$ORIGIN' "$APPDIR/usr/lib/$soname"
  fi
done
patchelf --set-rpath '$ORIGIN/../lib' "$APPDIR/usr/bin/onedrive"

# Quick check that the client runs from the AppDir before packing it
"$APPDIR/usr/bin/onedrive" --version

# ---- GUI ------------------------------------------------------------------
cp -r "$ROOT/onedrive_gui" "$APPDIR/usr/share/onedrive-gui/"
find "$APPDIR/usr/share/onedrive-gui" -name __pycache__ -prune -exec rm -rf {} +

# ---- AppDir metadata --------------------------------------------------------
install -m 755 "$ROOT/appimage/AppRun" "$APPDIR/AppRun"
cp "$ROOT/data/org.larchos.OneDrive.desktop" "$APPDIR/"
# also where AppStream validation (appimagetool runs it) looks for the launchable
mkdir -p "$APPDIR/usr/share/applications"
cp "$ROOT/data/org.larchos.OneDrive.desktop" "$APPDIR/usr/share/applications/"
cp "$ROOT/data/org.larchos.OneDrive.svg" "$APPDIR/"
# AppStream metadata, with this build as its release
mkdir -p "$APPDIR/usr/share/metainfo"
sed "s|<!-- @RELEASE@ -->|<release version=\"$VERSION\" date=\"$(date -u +%Y-%m-%d)\"><url>https://github.com/$REPO/releases/tag/$RELEASE_TAG</url></release>|" \
  "$ROOT/data/org.larchos.OneDrive.appdata.xml" > "$APPDIR/usr/share/metainfo/org.larchos.OneDrive.appdata.xml"
mkdir -p "$APPDIR/usr/share/icons/hicolor/scalable/apps"
cp "$ROOT/data/org.larchos.OneDrive.svg" "$APPDIR/usr/share/icons/hicolor/scalable/apps/"
# appimagetool makes .DirIcon (the icon file managers and app stores show) from a PNG only
rsvg-convert -w 256 -h 256 "$ROOT/data/org.larchos.OneDrive.svg" -o "$APPDIR/org.larchos.OneDrive.png"

# ---- pack -------------------------------------------------------------------
TOOL=$WORK/appimagetool-$(uname -m).AppImage
if [ ! -x "$TOOL" ]; then
  curl -fL --retry 3 \
    "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$(uname -m).AppImage" \
    -o "$TOOL"
  chmod +x "$TOOL"
fi

OUT=OneDrive-$VERSION-$ARCH.AppImage
cd "$DIST"
rm -f "$OUT" "$OUT.zsync"
# --appimage-extract-and-run: works without FUSE (containers, CI).
# appimagetool writes its output into $OWD; set it so a stale inherited value can't
# redirect the output (see ../node/build.sh).
OWD=$DIST ARCH=$ARCH "$TOOL" --appimage-extract-and-run \
  -u "gh-releases-zsync|${REPO%/*}|${REPO#*/}|latest|OneDrive-*-$ARCH.AppImage.zsync" \
  "$APPDIR" "$OUT"

ls -la "$DIST"
