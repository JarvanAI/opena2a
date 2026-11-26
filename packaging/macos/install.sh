#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
bash "$script_dir/../linux/install.sh" "$@"
printf '%s\n' 'For macOS login services, see the LaunchAgents instructions in docs/guides/installation.md.'
