#!/bin/sh
# Decide what the workflow builds. Prints three lines for $GITHUB_OUTPUT:
#   client=<abraunegg tag to build>   tag=<release tag to publish>   build=true|false
#
#   release-tag.sh nightly           mirror upstream: build only if the latest abraunegg
#                                    release is not what our latest release is based on
#   release-tag.sh manual [vX.Y.Z]   always build: the client version given (default: the
#                                    latest upstream), released as vX.Y.Z if that release
#                                    doesn't exist yet, else as the next vX.Y.Z.N
#
# Rebuild tags are vX.Y.Z.N, not vX.Y.Z-a: Sawmill only treats tags matching
# ^[A-Za-z_-]*\d+(\.\d+)+[a-z]?$ as versions and ignores others (store-install.c pick_latest).
# Needs gh (GH_TOKEN) and GITHUB_REPOSITORY.
set -eu
here=$(dirname "$0")
mode=${1:?usage: release-tag.sh nightly|manual [client-version]}
repo=${GITHUB_REPOSITORY:-projectlarch/onedrive}

upstream=$(sh "$here/latest-client.sh")
tags=$(gh release list --repo "$repo" --limit 200 --json tagName --jq '.[].tagName' 2>/dev/null || true)

# vX.Y.Z.N -> vX.Y.Z (a 3-part tag is its own base)
base_of() { printf '%s\n' "$1" | sed -E 's/^(v?[0-9]+\.[0-9]+\.[0-9]+)\.[0-9]+$/\1/'; }

case $mode in
  nightly)
    latest=$(gh release view --repo "$repo" --json tagName --jq .tagName 2>/dev/null || true)
    client=$upstream
    tag=$upstream
    if [ -n "$latest" ] && [ "$(base_of "$latest")" = "$upstream" ]; then
      build=false
    elif printf '%s\n' "$tags" | grep -qxF "$upstream"; then
      build=false          # already released, just not marked latest
    else
      build=true
    fi
    echo "upstream: $upstream, our latest release: ${latest:-none}" >&2
    ;;
  manual)
    client=${2:-$upstream}
    case $client in v*) ;; *) client=v$client ;; esac
    if printf '%s\n' "$tags" | grep -qxF "$client"; then
      n=$(printf '%s\n' "$tags" | grep -E "^$(printf '%s' "$client" | sed 's/\./\\./g')\.[0-9]+\$" |
          sed 's/.*\.//' | sort -n | tail -n 1)
      tag=$client.$(( ${n:-0} + 1 ))
    else
      tag=$client
    fi
    build=true
    ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac

echo "client=$client"
echo "tag=$tag"
echo "build=$build"
