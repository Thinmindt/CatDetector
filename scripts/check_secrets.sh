#!/bin/bash
# Fail if gitleaks finds a secret in a file git tracks or would add, or in a commit no remote has
# yet. It prints each finding's file and line with the value redacted.
#
# The files are the ones git lists (tracked, and untracked but not ignored), copied into a temp
# tree and scanned there, so ignored files such as .env, .venv/ and node_modules/ are never read.
# The commits are `git log HEAD --not --remotes`. In CI every commit is on a remote, so that range
# is empty and CI scans the files only.
#
# gitleaks is pinned here, by version and by one sha256 per platform. The first run downloads it
# from GitHub into ${XDG_CACHE_HOME:-~/.cache}/conventions/ and checks the hash, so a first run
# offline fails. A platform not listed fails too.
#
# A false positive the owner has reviewed goes in .gitleaksignore at the repository root, one
# fingerprint per line as gitleaks prints it. An entry is the owner's decision: an agent proposes
# one and never adds it. A finding in the files reads <file>:<rule>:<line> and one in a commit
# <commit>:<file>:<rule>:<line>, so the same secret may need one line of each. When a file
# finding's line moves, its fingerprint changes and the new entry is proposed like any other.
# That file is the only way to skip a finding: inline gitleaks:allow comments are not honored,
# and a .gitleaks.toml in the repository is refused.
set -euo pipefail
cd "$(dirname "$0")/.."

version=8.30.1
bin=gitleaks
case "$(uname -sm)" in
    "Linux x86_64")
        asset=linux_x64.tar.gz
        sha=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
        ;;
    "Linux aarch64")
        asset=linux_arm64.tar.gz
        sha=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080
        ;;
    MINGW64_NT*" x86_64")
        asset=windows_x64.zip
        sha=d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e
        bin=gitleaks.exe
        ;;
    *)
        echo "secrets: no pinned gitleaks for $(uname -sm)" >&2
        exit 1
        ;;
esac
cache=${XDG_CACHE_HOME:-$HOME/.cache}/conventions/gitleaks-$version
gitleaks=$cache/$bin
staging='' tree=''
trap 'rm -rf "$staging" "$tree"' EXIT

# Downloaded and unpacked aside, then renamed into place, so no run sees a part-written binary.
if [ ! -x "$gitleaks" ]; then
    url=https://github.com/gitleaks/gitleaks/releases/download/v$version/gitleaks_${version}_$asset
    mkdir -p "$cache"
    staging=$(mktemp -d "$cache/.download.XXXXXX")
    archive=$staging/$asset
    echo "secrets: downloading gitleaks $version from $url"
    if ! curl -fsSL --connect-timeout 20 --max-time 120 -o "$archive" "$url"; then
        echo "secrets: could not download gitleaks from $url" >&2
        exit 1
    fi
    if ! echo "$sha  $archive" | sha256sum -c --status; then
        echo "secrets: the gitleaks download from $url does not match its pinned sha256" >&2
        exit 1
    fi
    case $asset in
        *.zip) unzip -q -o "$archive" "$bin" -d "$staging" ;;
        *) tar -xzf "$archive" -C "$staging" "$bin" ;;
    esac
    mv "$staging/$bin" "$gitleaks"
fi

if [ -e .gitleaks.toml ]; then
    echo "secrets: .gitleaks.toml is refused; the owner adds reviewed findings to .gitleaksignore" >&2
    exit 1
fi
flags=(--no-banner --no-color --redact --verbose --log-level warn --ignore-gitleaks-allow)
tree=$(mktemp -d)
# Only the paths git lists that are still there, and never the contents of a listed directory (an
# untracked nested repository or a submodule shows up as one).
git ls-files -z --cached --others --exclude-standard |
    while IFS= read -r -d '' path; do [ ! -e "$path" ] || printf '%s\0' "$path"; done |
    tar --null --no-recursion -T - -cf - | tar -C "$tree" -xf -
if ! (cd "$tree" && "$gitleaks" dir "${flags[@]}" .) ||
    ! "$gitleaks" git "${flags[@]}" --log-opts="HEAD --not --remotes" .; then
    echo "secrets: gitleaks found a secret above, or could not run; only the owner adds entries to .gitleaksignore" >&2
    exit 1
fi
echo "secrets: none in tracked files or unpushed commits"
