#!/usr/bin/env bash
# Show logs of the deployed xPrimo Aggregator container.
# Usage: ./show_logs.sh [tail_lines] [--no-follow]
#
# Examples:
#   ./show_logs.sh                     # follow the last 100 lines (Ctrl+C to exit)
#   ./show_logs.sh 500                 # follow the last 500 lines
#   ./show_logs.sh 200 --no-follow     # print the last 200 lines and exit

set -euo pipefail
cd "$(dirname "$0")"

COMPOSE_FILE="docker-compose.yml"
TAIL="${1:-100}"
FOLLOW="${2:-}"

if ! [[ "$TAIL" =~ ^[0-9]+$ ]]; then
    echo "Usage: $0 [tail_lines] [--no-follow]" >&2
    exit 1
fi

if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
else
    COMPOSE="docker-compose"
fi

CMD=($COMPOSE -f "$COMPOSE_FILE" logs --tail="$TAIL")
if [ "$FOLLOW" != "--no-follow" ]; then
    CMD+=(-f)
fi

echo "📄 Logs of xprimo-aggregator (last $TAIL lines)..."
"${CMD[@]}"
