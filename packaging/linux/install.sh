#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'HELP'
Usage: install.sh [--wheel PATH | --source PATH] [--non-interactive]
                  [--register-mcp] [--install-service] [--dry-run]

Installs OpenA2A for the current user. With no wheel or source path,
installs from the checkout containing this script.
HELP
}

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

artifact=''
kind=''
dry_run=0
setup=(setup --apply)
while (($#)); do
    case "$1" in
        --wheel|--source)
            [[ $# -ge 2 && $2 != -* && -n $2 ]] || fail "$1 needs a path"
            [[ -z $kind ]] || fail 'Choose one of --wheel or --source'
            kind="$1"
            artifact="$2"
            shift
            ;;
        --non-interactive|--register-mcp|--install-service) setup+=("$1") ;;
        --dry-run) dry_run=1 ;;
        -h|--help) usage; exit 0 ;;
        *) fail "Unknown argument: $1" ;;
    esac
    shift
done

if [[ -z $kind ]]; then
    kind=--source
    artifact="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
fi
case "$kind" in
    --wheel) [[ $artifact == *.whl && -f $artifact ]] || fail "Wheel not found: $artifact" ;;
    --source) [[ -f $artifact/pyproject.toml ]] || fail "Source checkout not found: $artifact" ;;
esac
[[ $artifact == /* ]] || artifact="$PWD/$artifact"

run() {
    if ((dry_run)); then
        printf '%q ' "$@"
        printf '\n'
    else
        "$@"
    fi
}

if command -v uv >/dev/null 2>&1; then
    bin_dir="$(uv tool dir --bin)"
    run uv tool install --python '>=3.11' --force "$artifact"
else
    python="$(command -v python3)" || fail 'Install Python 3.11 or newer, or install uv.'
    "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
        fail 'Install Python 3.11 or newer, or install uv.'
    if command -v pipx >/dev/null 2>&1; then
        bin_dir="$(pipx environment --value PIPX_BIN_DIR)"
        run pipx install --python "$python" --force "$artifact"
    else
        venv="${XDG_DATA_HOME:-$HOME/.local/share}/opena2a/venv"
        bin_dir="$venv/bin"
        run "$python" -m venv "$venv"
        run "$bin_dir/python" -m pip install --force-reinstall "$artifact"
    fi
fi

PATH="$bin_dir:$PATH" run "$bin_dir/opena2a" "${setup[@]}"
printf 'OpenA2A CLI path: %s\n' "$bin_dir/opena2a"
