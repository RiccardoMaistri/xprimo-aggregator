#!/usr/bin/env bash
# Deploy script for xPrimo Aggregator
# Usage: ./deploy.sh [build|up|down|logs|restart|status]

set -euo pipefail

COMPOSE_FILE="docker-compose.yml"
PROJECT_NAME="xprimo-aggregator"

case "${1:-up}" in
    build)
        echo "🔨 Building image..."
        docker compose -f "$COMPOSE_FILE" build --pull
        ;;
    up)
        echo "🚀 Starting $PROJECT_NAME..."
        docker network inspect proxy-net >/dev/null 2>&1 || docker network create proxy-net
        docker compose -f "$COMPOSE_FILE" up -d --build
        echo "✅ Deployed at http://campiliberi.duckdns.org (internal: http://100.104.108.25:9092)"
        ;;
    down)
        echo "🛑 Stopping $PROJECT_NAME..."
        docker compose -f "$COMPOSE_FILE" down
        ;;
    restart)
        echo "🔄 Restarting $PROJECT_NAME..."
        docker compose -f "$COMPOSE_FILE" restart
        ;;
    logs)
        docker compose -f "$COMPOSE_FILE" logs -f --tail=100
        ;;
    status)
        docker compose -f "$COMPOSE_FILE" ps
        ;;
    pull)
        echo "📥 Pulling latest image..."
        docker compose -f "$COMPOSE_FILE" pull
        ;;
    *)
        echo "Usage: $0 {build|up|down|restart|logs|status|pull}"
        echo "Default: up"
        exit 1
        ;;
esac