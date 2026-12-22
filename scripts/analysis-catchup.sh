#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
exec 9>/tmp/homemusic-analysis-catchup.lock
flock -n 9 || { echo "Анализ уже запущен"; exit 1; }
cores=$(docker info --format '{{.NCPU}}')
quota=$(LC_ALL=C awk -v n="$cores" 'BEGIN {printf "%.1f", n*0.7}')
threads=$(( (cores*7+9)/10 ))
job() { docker compose exec -T embedder python -m app.catchup "$@"; }
restore() {
    docker compose up -d --no-deps embedder
    job stop || true
}
trap restore EXIT
trap 'exit 130' INT TERM
echo "CPU: $quota из $cores, потоков: $threads"
HM_ANALYSIS_CPUS="$quota" EMBEDDER_CPU_THREADS="$threads" docker compose up -d --no-deps embedder
for attempt in {1..30}; do
    if job status >/dev/null 2>&1; then break; fi
    sleep 2
done
docker compose exec -T hub python -m app.mixes.catchup | job start
while true; do
    remaining=$(job status)
    echo "$(date -Is) Осталось: $remaining"
    [[ "$remaining" == 0 ]] && break
    sleep 60
done
