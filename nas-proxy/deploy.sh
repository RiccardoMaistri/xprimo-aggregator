#!/usr/bin/env bash
# Deploy the ATA egress proxy on the NAS.
# Usage: ./deploy.sh [up|down|restart|logs|status|test]
#
# Env overrides:
#   LISTEN_IP  address to bind (default: this machine's Tailscale IPv4)
#   ALLOW      client range allowed to use the proxy (default: whole tailnet 100.64.0.0/10)
#   PORT       proxy port (default: 8888)

set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8888}"
ALLOW="${ALLOW:-100.64.0.0/10}"
TEST_URL="https://www.ataprenota.it/it/prenota/"

if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
else
    COMPOSE="docker-compose"
fi

detect_listen_ip() {
    if [ -n "${LISTEN_IP:-}" ]; then
        echo "$LISTEN_IP"
        return
    fi
    # Synology keeps the CLI outside PATH
    for ts in tailscale /var/packages/Tailscale/target/bin/tailscale; do
        if command -v "$ts" >/dev/null 2>&1; then
            "$ts" ip -4 2>/dev/null | head -n1
            return
        fi
    done
}

render_config() {
    local ip
    ip="$(detect_listen_ip)"
    if [ -z "$ip" ]; then
        echo "❌ Tailscale IP not found. Run: LISTEN_IP=100.x.y.z $0 up" >&2
        exit 1
    fi
    LISTEN_IP="$ip"
    sed -e "s|__LISTEN_IP__|$LISTEN_IP|" -e "s|__ALLOW__|$ALLOW|" -e "s|__PORT__|$PORT|" \
        tinyproxy.conf.template > tinyproxy.conf
}

run_test() {
    local proxy="http://$(detect_listen_ip):$PORT"
    echo "🧪 Testing via $proxy"
    local ok blocked
    ok=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 -x "$proxy" "$TEST_URL" || true)
    blocked=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 -x "$proxy" https://www.google.com || true)
    echo "   ataprenota.it -> $ok (expected 200)"
    echo "   google.com    -> $blocked (expected 000/403: not in filter)"
    [ "$ok" = "200" ]
}

case "${1:-up}" in
    up)
        render_config
        echo "🚀 Starting ATA egress proxy on $LISTEN_IP:$PORT (allow $ALLOW)..."
        $COMPOSE up -d --build
        sleep 2
        run_test && echo "✅ Proxy ready. On the server set: ATA_PROXY=http://$LISTEN_IP:$PORT"
        ;;
    down)
        $COMPOSE down
        ;;
    restart)
        render_config
        $COMPOSE up -d --force-recreate
        ;;
    logs)
        $COMPOSE logs -f --tail=100
        ;;
    status)
        $COMPOSE ps
        ;;
    test)
        run_test
        ;;
    *)
        echo "Usage: $0 {up|down|restart|logs|status|test}"
        exit 1
        ;;
esac
