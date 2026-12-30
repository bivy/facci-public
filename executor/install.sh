#!/bin/sh
# Install, update or remove the executor for this user: `install.sh [install|uninstall|status]` (docs/install.md).
set -eu
exec "${EXECUTOR_PYTHON:-python3}" "$(cd "$(dirname "$0")" && pwd)/service_install.py" "$@"
