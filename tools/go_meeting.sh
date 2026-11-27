#!/bin/bash
# Запуск агента Ивана в живую встречу Телемоста для съёмки. Использование: go_meeting.sh <ссылка>
set -e
URL="$1"; ROOT=/home/dev/Claude/Хакатон/app
UNIT="hack7-take-$(date +%H%M%S).service"
sudo -n systemd-run --unit="$UNIT" --uid=max --gid=max -p WorkingDirectory=$ROOT -p RuntimeMaxSec=600 -p TimeoutStopSec=45 \
  -E HOME=/home/max -E PATH=/home/max/.local/bin:/usr/local/bin:/usr/bin:/bin \
  $ROOT/.venv/bin/python -u -m assistant.meeting run "$URL" \
  --avatar assistant/static/avatar_ivan --name 'ИИ-агент Ивана Петрова' \
  --chromium /home/max/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome \
  --profile profiles/ivan_petrov.yaml --demo --memory-db $ROOT/meeting-output/memory.db \
  --title 'Внедрение ИИ-агентов' --leader 'Ивана Петрова' --leader-absent --questions 2 \
  --keyterm Агент --keyterm Дмитрий --keyterm Сергей --keyterm Павел \
  --output $ROOT/meeting-output --join-timeout 90 --seconds 420
echo "$UNIT"
