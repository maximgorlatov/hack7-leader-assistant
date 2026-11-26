#!/usr/bin/env bash
export ASSISTANT_LONG_TIMEOUTS=1
set -u

cd -- "$(dirname -- "${BASH_SOURCE[0]}")" || exit 1
case "${1:---demo}" in
    --demo) args=(--demo) ;;
    --live) args=() ;;
    *) printf 'Usage: %s [--demo|--live]\n' "$0" >&2; exit 2 ;;
esac
if (( $# > 1 )); then
    printf 'Usage: %s [--demo|--live]\n' "$0" >&2
    exit 2
fi

python_bin=${ASSISTANT_PYTHON:-.venv/bin/python}
if [[ -z ${ASSISTANT_PYTHON:-} && ! -x $python_bin ]]; then
    python_bin=python3
fi
command -v -- "$python_bin" >/dev/null || exit 127

mkdir -p .runtime || exit 1
exec 9>.runtime/telegram-bot.lock
if ! flock -n 9; then
    printf 'Telegram-бот уже запущен через этот скрипт.\n' >&2
    exit 1
fi

child=
stop_bot() {
    if [[ -n $child ]]; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" 2>/dev/null || true
    fi
    exit 0
}
trap stop_bot INT TERM

while true; do
    "$python_bin" -m assistant.bot "${args[@]}" 9>&- &
    child=$!
    wait "$child"
    status=$?
    child=
    if (( status == 0 )); then
        exit 0
    fi
    printf 'Telegram-бот завершился с кодом %d. Перезапуск через 5 с.\n' "$status" >&2
    sleep 5
done
