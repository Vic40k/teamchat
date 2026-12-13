#!/bin/sh
# Team Chat: starts the server and opens http://127.0.0.1:8765 (the first start opens the setup page).
cd "$(dirname "$0")" && exec python3 teamchat.py "$@"
