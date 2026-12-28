#!/bin/bash
# Двойной клик: запускает дашборд и открывает его в браузере. Окно Терминала держит сервер.
cd "$(dirname "$0")" || exit 1
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
PORT="${PORT:-4780}"; export PORT
URL="http://localhost:$PORT"
command -v node >/dev/null || { echo "Нужен Node.js 18 или новее: https://nodejs.org"; read -r -p "Enter, чтобы закрыть"; exit 1; }
if ! lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  ( sleep 1.5; open -a "Google Chrome" "$URL" 2>/dev/null || open "$URL" ) &
  exec node server.mjs
fi
open -a "Google Chrome" "$URL" 2>/dev/null || open "$URL"
