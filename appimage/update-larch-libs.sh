#!/bin/sh
# Regenerate larch-libs.txt: the shared libraries a Larch OS system provides.
# Run on a current Larch OS install (GNOME). build.sh bundles only libraries
# that are not in this list.
set -eu
cd "$(dirname "$0")"
{
  echo "# Shared libraries present on Larch OS $(cat /usr/lib/larch/version) (${XDG_CURRENT_DESKTOP:-unknown}), from \`ldconfig -p\`."
  echo "# build.sh bundles a library only if its soname is NOT listed here."
  echo "# Regenerate on a current Larch system: appimage/update-larch-libs.sh"
  ldconfig -p | awk 'NR>1 && $1 ~ /\.so/ {print $1}' | sort -u
} > larch-libs.txt
echo "larch-libs.txt: $(grep -vc '^#' larch-libs.txt) libraries"
