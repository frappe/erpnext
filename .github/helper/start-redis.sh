#!/bin/bash
#
# Start the bench's cache and queue Redis as daemons from the bench directory, wait until both
# answer, and print their ports. A daemonized redis-server returns before it listens.
#
set -eo pipefail

redis-server config/redis_cache.conf --daemonize yes >&2
redis-server config/redis_queue.conf --daemonize yes >&2
ports=$(python3 -c 'import tomllib; r = tomllib.load(open("bench.toml", "rb"))["redis"]; print(r["cache_port"], r["queue_port"])')
for port in $ports; do
    for _ in $(seq 1 30); do
        redis-cli -p "$port" ping 2>/dev/null | grep -qx PONG && continue 2
        sleep 1
    done
    echo "redis did not answer on port $port" >&2
    exit 1
done
echo "$ports"
