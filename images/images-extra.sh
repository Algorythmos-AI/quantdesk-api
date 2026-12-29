#!/usr/bin/env bash
# images-extra.sh console <image@digest> <main commit> | research <image@digest>
# Starts the real image as the host does (read-only, its own user), with no network: it must call itself healthy (console) or
# answer its start check (research). The console carries its build commit (next.config.ts, BUILD_SHA): it must be main's.
set -euo pipefail
app=$1 image=$2 commit=${3:-}
[[ $app == research ]] && { docker run --rm --read-only --tmpfs /tmp --network none --cap-drop ALL "$image" --help >/dev/null; echo "same: research answers its start check"; exit 0; }
c=$(docker run -d --read-only --tmpfs /tmp --tmpfs /app/.next/cache:uid=10011,gid=10011 --network none --cap-drop ALL "$image"); trap 'docker rm -f "$c" >/dev/null' EXIT
for _ in $(seq 1 45); do s=$(docker inspect -f '{{.State.Health.Status}}' "$c"); [[ $s == healthy ]] && break; sleep 2; done
[[ $s == healthy ]] || { echo "DIFFERENT: the console is $s"; docker logs --tail 20 "$c"; exit 1; }
[[ -z $commit ]] || docker exec "$c" grep -rqF "$commit" /app/.next/server || { echo "DIFFERENT: the console does not carry the commit $commit"; exit 1; }
echo "same: the console is healthy and carries ${commit:-no commit asked}"
