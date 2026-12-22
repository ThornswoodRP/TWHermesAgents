#!/usr/bin/env bash
# Claude Code and the Hermes add-on that runs it, for the Bots' Claude route:
# one pinned release of each, checked before either is put in place.
#
#   deploy/claude-code.sh <folder>
#
# Puts claude-<version>-linux-<arch>/claude and addon-<commit>/<add-on's name>
# in <folder>, unless they are already there, and prints the two paths, Claude
# Code's first. deploy/install.sh links them as <folder>/claude and
# <folder>/addon.
#
# Claude Code is Anthropic's own program, unmodified, from Anthropic's release
# address, checked by the SHA-256 in that release's manifest.json. The manifest
# was checked against Anthropic's release signing key (31DD DE24 DDFA B679
# F42D 7BD2 BAA9 29FF 1A7E CACE) when it was pinned here. 2.1.354 is the first
# release that knows claude-opus-5-6. To move the pin, check the new manifest's
# signature the same way and take both sums from it.
#
# The add-on is Nous Research's claude-subscription-directsdk
# (NousResearch/hermes-official-plugins, MIT). Git names a commit by the hash
# of all it holds, so fetching it by its commit is the check.
set -euo pipefail

version=2.1.354
case "$(uname -m)" in
  x86_64) arch=x64; sha=90de4f327e39b750d9592f5c5254b398f43b5dbc6faa91dc688b7006966ed7e5 ;;
  aarch64|arm64) arch=arm64; sha=55193c39ec51dd1c4629b69717761f1ce4ff2fa1f119f8d9d99e5a23c27546ef ;;
  *) echo "STOP: no Claude Code is pinned for $(uname -m)." >&2; exit 1 ;;
esac
addon_repo=https://github.com/NousResearch/hermes-official-plugins
addon_commit=f8af18119e300bcc4bc6afaa49058ece21fc52d2
addon_folder=claude-subscription-directsdk
addon=claude-subscription-directsdk-experimental

[[ $# -eq 1 && -n "$1" ]] || { echo "STOP: name the folder Claude Code goes in." >&2; exit 1; }
dest="$1"
program="$dest/claude-$version-linux-$arch/claude"
plugin="$dest/addon-$addon_commit/$addon"
sum() { sha256sum "$1" | cut -d' ' -f1; }

mkdir -p "$dest"
tmp="$(mktemp -d "$dest/.new-XXXXXX")"
trap 'rm -rf "$tmp"' EXIT

if [[ ! -x "$program" || "$(sum "$program")" != "$sha" ]]; then
  url="https://downloads.claude.ai/claude-code-releases/$version/linux-$arch/claude"
  mkdir "$tmp/program"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/program/claude" "$url" \
    || { echo "STOP: Claude Code $version could not be fetched from downloads.claude.ai." >&2; exit 1; }
  got="$(sum "$tmp/program/claude")"
  [[ "$got" == "$sha" ]] || { echo "STOP: Claude Code $version has SHA-256 $got, not the pinned $sha; it was not put in place." >&2; exit 1; }
  chmod 0755 "$tmp/program" "$tmp/program/claude"
  rm -rf "${program%/claude}"
  mv -T "$tmp/program" "${program%/claude}"
fi

if [[ ! -f "$plugin/plugin.yaml" ]]; then
  git init -q "$tmp/repo"
  git -C "$tmp/repo" fetch -q --depth 1 --no-tags "$addon_repo" "$addon_commit" \
    || { echo "STOP: the add-on's commit $addon_commit could not be fetched from $addon_repo." >&2; exit 1; }
  got="$(git -C "$tmp/repo" rev-parse FETCH_HEAD)"
  [[ "$got" == "$addon_commit" ]] || { echo "STOP: the add-on's fetch gave $got, not the pinned $addon_commit; it was not put in place." >&2; exit 1; }
  # Its tests, evals and pictures stay out: a Bot's Hermes loads what is in the folder.
  mkdir -p "$tmp/addon/$addon"
  git -C "$tmp/repo" archive "$addon_commit:$addon_folder" | tar -xf - -C "$tmp/addon/$addon" --no-same-owner \
    --exclude=tests --exclude=evals --exclude=assets --exclude=conftest.py
  grep -qx "name: $addon" "$tmp/addon/$addon/plugin.yaml" \
    || { echo "STOP: the add-on at $addon_commit is not $addon." >&2; exit 1; }
  chmod -R u=rwX,go=rX "$tmp/addon"
  rm -rf "${plugin%/*}"
  mv -T "$tmp/addon" "${plugin%/*}"
fi

echo "$program"
echo "$plugin"
