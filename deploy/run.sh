#!/bin/sh
# Starts the server with the project's Python environment if it exists (needed for the
# assistant), and with the system Python otherwise.
cd "$(dirname "$0")/.."
if [ -x .venv/bin/python ]; then exec .venv/bin/python -u server.py "$@"; fi
exec /usr/bin/python3 -u server.py "$@"
