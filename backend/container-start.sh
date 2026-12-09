#!/bin/sh
set -eu

if [ "${USE_CONTAINER_REDIS:-false}" = true ]; then
    cache_dir=$(mktemp -d /tmp/proctorai-redis.XXXXXX)
    umask 077
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=localhost \
        -addext subjectAltName=DNS:localhost,IP:127.0.0.1 \
        -keyout "$cache_dir/server.key" -out "$cache_dir/server.crt" 2>/dev/null
    redis-server --bind 127.0.0.1 --protected-mode yes --port 0 --tls-port 6379 \
        --tls-cert-file "$cache_dir/server.crt" --tls-key-file "$cache_dir/server.key" \
        --tls-ca-cert-file "$cache_dir/server.crt" --tls-auth-clients no \
        --dir "$cache_dir" --save '' --appendonly no --daemonize yes \
        --logfile "$cache_dir/redis.log"
    export REDIS_URL="rediss://127.0.0.1:6379/0?ssl_ca_certs=$cache_dir/server.crt&ssl_check_hostname=true"
    export REQUIRE_REDIS_TLS=true
    for attempt in 1 2 3 4 5; do
        if redis-cli -h 127.0.0.1 --tls --cacert "$cache_dir/server.crt" ping 2>/dev/null | grep -qx PONG; then
            break
        fi
        if [ "$attempt" -eq 5 ]; then
            cat "$cache_dir/redis.log" >&2
            exit 1
        fi
        sleep 1
    done
fi

exec uvicorn app.main:asgi_app --host 0.0.0.0 --port "${PORT:-8000}" --no-server-header --no-proxy-headers
