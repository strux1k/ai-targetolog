#!/bin/bash
# Установка AI-таргетолога. Можно запускать повторно: обновит плагин, ваши данные не тронет.
set -u
cd "$(dirname "$0")" || exit 1
ROOT="$(pwd -P)"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
AI_HOME="${AI_TARGETOLOG_HOME:-$HOME/.ai-targetolog}"
ok()   { echo "  ✅ $1"; }
warn() { echo "  ⚠️  $1"; }
die()  { echo "  ❌ $1"; exit 1; }

echo "1. Программы"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null || die "Нужен Python 3.8 или новее. На Mac: xcode-select --install"
ok "python3"
command -v claude >/dev/null || die "Не найдена команда claude. Установите Claude Code: https://claude.com/claude-code"
ok "claude"
if command -v node >/dev/null; then ok "node"; else warn "Нет Node.js: агент будет работать, дашборд нет. https://nodejs.org"; fi

echo "2. Защита денег"
python3 plugins/ai-targetolog/scripts/test_guard.py plugins/ai-targetolog/scripts/guard.py >/tmp/ai-targetolog-test.$$ 2>&1 \
  && ok "$(tail -1 /tmp/ai-targetolog-test.$$)" || { cat /tmp/ai-targetolog-test.$$; rm -f /tmp/ai-targetolog-test.$$; die "Тесты защиты не прошли, установка остановлена"; }
rm -f /tmp/ai-targetolog-test.$$

echo "3. Плагин"
claude plugin marketplace remove ai-targetolog-local >/dev/null 2>&1
claude plugin marketplace add "$ROOT" >/dev/null || die "Не удалось подключить папку плагина"
claude plugin uninstall ai-targetolog@ai-targetolog-local >/dev/null 2>&1
claude plugin install ai-targetolog@ai-targetolog-local >/dev/null || die "Не удалось установить плагин"
ok "ai-targetolog установлен"

echo "4. Папка данных: $AI_HOME"
mkdir -p "$AI_HOME/clients"
ENV_FILE="$HOME/.ai-targetolog/.env"; mkdir -p "$HOME/.ai-targetolog"
if [ ! -f "$ENV_FILE" ]; then
  ( umask 077; printf 'META_ACCESS_TOKEN=\nELEVENLABS_API_KEY=\n' > "$ENV_FILE" )
  ok "создан .env для токена Meta и ключа ElevenLabs"
else ok ".env уже есть, не трогаю"; fi
if [ -L "$AI_HOME/corrections.md" ] && [ ! -e "$AI_HOME/corrections.md" ]; then rm "$AI_HOME/corrections.md"; fi
if [ ! -e "$AI_HOME/corrections.md" ]; then ln -s "$ROOT/Правки.md" "$AI_HOME/corrections.md"; ok "журнал правок подключён"; else ok "журнал правок уже есть, не трогаю"; fi
# Паспорта проектов этой папки: плагин ищет их в clients/
for p in Проекты/*/Паспорт.md; do
  [ -f "$p" ] || continue
  slug="$(sed -n 's/^slug:[[:space:]]*//p' "$p" | head -1)"
  case "$slug" in ''|*[!a-zA-Z0-9_-]*) warn "в «$p» не заполнен slug"; continue;; esac
  [ -L "$AI_HOME/clients/$slug.md" ] && rm "$AI_HOME/clients/$slug.md"
  if [ -e "$AI_HOME/clients/$slug.md" ]; then warn "карточка $slug уже есть, не трогаю"; else ln -s "$ROOT/$p" "$AI_HOME/clients/$slug.md"; ok "паспорт $slug"; fi
done

echo
echo "Готово. Дальше:"
echo "  1) claude.ai → Настройки → Коннекторы → подключите Meta Ads"
echo "  2) откройте эту папку в Claude Code и напишите /ai-targetolog:setup"
