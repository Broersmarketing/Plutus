#!/bin/bash
# Double-click to start the Plutus app. It runs on this Mac only; close this window to stop it.
cd "$(dirname "$0")/.." || exit 1
exec .venv/bin/python app/server.py
