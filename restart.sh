#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$SCRIPT_DIR"

if [[ ! -f ".env" ]]; then
    echo "ERROR: .env not found in $SCRIPT_DIR"
    exit 1
fi
if [[ ! -x "venv/bin/python" ]]; then
    echo "ERROR: venv/bin/python not found in $SCRIPT_DIR"
    exit 1
fi
if [[ ! -f "bot.py" ]]; then
    echo "ERROR: bot.py not found in $SCRIPT_DIR"
    exit 1
fi

set -a
source <(sed 's/\r$//' .env)
set +a

ITEM_SEARCH_PROVIDER="${ITEM_SEARCH_PROVIDER:-wowhead}"
export ITEM_SEARCH_PROVIDER
case "$ITEM_SEARCH_PROVIDER" in
    wowhead)
        ;;
    blizzard)
        if [[ -z "${BLIZZARD_CLIENT_ID:-}" || -z "${BLIZZARD_CLIENT_SECRET:-}" ]]; then
            echo "ERROR: Blizzard search requires BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET in .env"
            exit 1
        fi
        ;;
    *)
        echo "ERROR: ITEM_SEARCH_PROVIDER must be 'wowhead' or 'blizzard'"
        exit 1
        ;;
esac

get_bot_pids() {
    local pid process_dir
    while IFS= read -r pid; do
        [[ -d "/proc/$pid" ]] || continue
        process_dir="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
        if [[ "$process_dir" == "$SCRIPT_DIR" ]]; then
            printf '%s\n' "$pid"
        fi
    done < <(pgrep -f '[b]ot\.py' || true)
}

echo "Stopping existing bot.py process for $SCRIPT_DIR..."
mapfile -t OLD_PIDS < <(get_bot_pids)
if ((${#OLD_PIDS[@]})); then
    kill "${OLD_PIDS[@]}" 2>/dev/null || true
    for i in {1..10}; do
        mapfile -t OLD_PIDS < <(get_bot_pids)
        ((${#OLD_PIDS[@]} == 0)) && break
        sleep 0.5
    done
    if ((${#OLD_PIDS[@]})); then
        echo "Process still running, sending SIGKILL..."
        kill -9 "${OLD_PIDS[@]}" 2>/dev/null || true
        sleep 0.5
    fi
fi

echo "Starting bot.py with the $ITEM_SEARCH_PROVIDER item search provider..."
nohup "$SCRIPT_DIR/venv/bin/python" "$SCRIPT_DIR/bot.py" </dev/null > bot.log 2>&1 &
NEW_PID=$!
disown "$NEW_PID" 2>/dev/null || true

sleep 2
if ps -p "$NEW_PID" >/dev/null 2>&1; then
    echo "Bot started successfully (PID $NEW_PID) and detached. Recent logs:"
    echo "---"
    tail -n 10 bot.log
else
    echo "ERROR: Bot exited immediately. Check bot.log:"
    echo "---"
    tail -n 20 bot.log
    exit 1
fi
