#!/usr/bin/env bash
# Prepares a Linux cloud machine for heavy checks: Python, web build and KiCad 9 in Docker.
# Run as root from a copy of this repository under /tmp:   . cloud/setup.sh
# KiCad runs in a container, so boards and working folders must be under /tmp as well.
IMAGE='kicad/kicad@sha256:e638b79b0321f29395a5b783e94bb9f3c73303e8da15da27b8f5cb4b67a37729'   # KiCad 9.0.9
case "$PWD" in /tmp/*) ;; *) echo "copy the repository to /tmp first"; return 1 2>/dev/null || exit 1;; esac
[ -x .venv/bin/python ] || python3.12 -m venv .venv
.venv/bin/pip install -q -e '.[dev,mcp]' || echo "FAILED: Python packages"
(cd web && npm ci --silent && npm run build --silent) || echo "FAILED: web build"
docker info >/dev/null 2>&1 || { (dockerd >/tmp/dockerd.log 2>&1 &); for _ in $(seq 30); do docker info >/dev/null 2>&1 && break; sleep 1; done; }
docker image inspect "$IMAGE" >/dev/null 2>&1 || docker pull -q "$IMAGE" || echo "FAILED: KiCad image"
docker rm -f kc >/dev/null 2>&1
docker run -d --name kc --network none --user 0 -e HOME=/tmp/kchome -v /tmp:/tmp "$IMAGE" sleep infinity >/dev/null || echo "FAILED: KiCad container"
mkdir -p /tmp/kcbin
printf '#!/bin/sh\nexec docker exec -w "$PWD" kc kicad-cli "$@"\n' > /tmp/kcbin/kicad-cli
chmod +x /tmp/kcbin/kicad-cli
export PATH="/tmp/kcbin:$PATH" TMPDIR=/tmp
echo "KiCad: $(kicad-cli version)   cores: $(nproc)"
