#!/bin/sh
# Print the tag of the newest abraunegg/onedrive release (not a pre-release), e.g. v2.5.12.
# Uses GH_TOKEN/GITHUB_TOKEN when set, to avoid the anonymous rate limit.
set -eu
token=${GH_TOKEN:-${GITHUB_TOKEN:-}}
curl -fsSL ${token:+-H "Authorization: Bearer $token"} \
  https://api.github.com/repos/abraunegg/onedrive/releases/latest |
  sed -n 's/^ *"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1 | grep . ||
  { echo "could not read the latest abraunegg/onedrive release" >&2; exit 1; }
