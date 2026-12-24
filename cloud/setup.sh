#!/usr/bin/env bash
# Prepares a Linux cloud machine for heavy checks: Python, web build and KiCad 9 in Docker.
# Run as root from a copy of this repository under /tmp; it is safe to repeat:
#   bash cloud/setup.sh && . .venv/cloud-env.sh
# The second part puts python and kicad-cli on the PATH and names KiCad's settings folder; every new shell needs it again.
# KiCad runs in a container that sees only /tmp, so boards and working folders must be there as well.
# Ends with "SETUP OK", or with "SETUP FAILED", the reasons, and exit code 1.

_cloud_setup() (
  IMAGE='kicad/kicad@sha256:e638b79b0321f29395a5b783e94bb9f3c73303e8da15da27b8f5cb4b67a37729'   # KiCad 9.0.9
  VERSION=9.0.9
  BIN=/tmp/kcbin
  t0=$(date +%s)
  root=$(pwd -P)
  give_up() { printf 'SETUP FAILED: %s\n' "$1" >&2; exit 1; }
  case "$root" in /tmp/*) ;; *) give_up "copy the repository to a folder under /tmp and run this there";; esac
  [ -f pyproject.toml ] && [ -f web/package.json ] || give_up "run this from the top folder of the repository"
  logs=$(mktemp -d /tmp/setup-logs.XXXXXX) || give_up "no log folder could be made under /tmp"
  rm -f .venv/cloud-env.sh   # only there after a setup that worked

  python_step() {
    [ -x .venv/bin/python ] && .venv/bin/python -m pip --version >/dev/null 2>&1 || python3.12 -m venv --clear .venv || return 1
    .venv/bin/python -m pip install -q --disable-pip-version-check -e '.[dev,mcp]' || return 1
    .venv/bin/python -c 'import emc_advisor, mcp, pytest, shapely, fastapi'
  }
  web_step() {
    cd web && npm ci --no-audit --no-fund && npm run build && [ -s dist/index.html ]
  }
  docker_step() {
    if ! docker info >/dev/null 2>&1; then
      setsid nohup dockerd >/tmp/dockerd.log 2>&1 </dev/null &
      for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 0.5; done
      docker info >/dev/null 2>&1 || { echo "dockerd did not start:"; tail -n 20 /tmp/dockerd.log; return 1; }
    fi
    for n in 1 2 3; do
      docker image inspect "$IMAGE" >/dev/null 2>&1 && break
      docker pull -q "$IMAGE" || sleep $((n * 3))
    done
    docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "the KiCad image could not be pulled"; return 1; }
    # a container that already runs is kept: checks may be running in it
    if [ "$(docker inspect -f '{{.State.Running}} {{.Config.Image}} {{.HostConfig.Init}}' kc 2>/dev/null)" != "true $IMAGE true" ]; then
      docker rm -f kc >/dev/null 2>&1
      docker run -d --init --name kc --network none --user 0 -e HOME=/tmp/kchome -v /tmp:/tmp "$IMAGE" sleep infinity >/dev/null || return 1
    fi
    # kicad-cli makes no table of footprint libraries, and without one every footprint of a board gets a library warning, until some other
    # KiCad program makes the table and they are fewer: so the same check gave other counts later in the day. It is there from the start
    docker exec kc sh -c 'd=/tmp/kchome/.config/kicad/${1%.*}; mkdir -p "$d" && for t in fp-lib-table sym-lib-table; do [ -f "$d/$t" ] || cp "/usr/share/kicad/template/$t" "$d/" || exit 1; done' sh "$VERSION" || return 1
    mkdir -p "$BIN" && cat > "$BIN/wrapper.$$" <<'WRAPPER' && chmod 755 "$BIN" "$BIN/wrapper.$$" || return 1
#!/bin/bash
# Runs the program of this name (kicad-cli, or KiCad's python3) in the container "kc". Killing a "docker exec" leaves its process
# running in the container, so it is tied to this one by a pipe: when this one ends, however it ends, the pipe closes and it is killed.
name=$(basename "$0") here=$(pwd -P)
case "$here/" in /tmp/*) ;; *) echo "$name: KiCad sees only /tmp, but the current folder is $here" >&2; exit 2;; esac
exec 0<> <(:)   # a pipe held open from both ends: it closes only when this process is gone
exec docker exec -i -e KICAD_CONFIG_HOME -w "$here" kc sh -c '
  exec 3<&0
  "$0" "$@" </dev/null 3<&- & kicad=$!
  { read -r _ <&3; kill -KILL $kicad; } >/dev/null 2>&1 & guard=$!
  wait $kicad; code=$?
  kill $guard 2>/dev/null
  exit $code' "$name" "$@"
WRAPPER
    cp -p "$BIN/wrapper.$$" "$BIN/python3.$$" && mv -f "$BIN/python3.$$" "$BIN/python3" && mv -f "$BIN/wrapper.$$" "$BIN/kicad-cli" || return 1
    got=$("$BIN/kicad-cli" version) && [ "$got" = "$VERSION" ] || { echo "kicad-cli should say $VERSION but says: ${got:-nothing}"; return 1; }
    got=$(cd /tmp && "$BIN/python3" -I -c 'import pcbnew; print(pcbnew.GetBuildVersion())') && [ "$got" = "$VERSION" ] || { echo "KiCad's python3 should say $VERSION but says: ${got:-nothing}"; return 1; }
    # one real check, since "version" works even when KiCad cannot see the files
    d=$(mktemp -d /tmp/setup-check.XXXXXX) || return 1
    echo '(kicad_pcb (version 20241229) (generator "setup") (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (net 0 ""))' > "$d/a.kicad_pcb"
    "$BIN/kicad-cli" pcb drc --format json -o "$d/a.json" "$d/a.kicad_pcb" && grep -q '"violations"' "$d/a.json"; ok=$?
    rm -rf "$d"
    [ $ok = 0 ] || { echo "KiCad started but could not check a small board under /tmp"; return 1; }
  }

  steps='python web docker'
  for s in $steps; do
    ( "${s}_step"; echo $? > "$logs/$s.code" ) >"$logs/$s.log" 2>&1 </dev/null &
  done
  wait $(jobs -p)
  bad=
  for s in $steps; do
    [ "$(cat "$logs/$s.code" 2>/dev/null)" = 0 ] && continue
    bad="$bad $s"
    printf -- '---- %s step failed, end of %s:\n' "$s" "$logs/$s.log" >&2
    tail -n 25 "$logs/$s.log" >&2
  done
  [ -z "$bad" ] || give_up "these steps:$bad (see above)"
  # .venv first: the python3 beside kicad-cli is KiCad's own, for boards only
  # KICAD_CONFIG_HOME: the one settings folder with the library tables, for every KiCad started here, by hand or by the advisor
  printf 'export PATH="%s/.venv/bin:%s:$PATH" TMPDIR=/tmp KICAD_CONFIG_HOME=/tmp/kchome/.config/kicad\n' "$root" "$BIN" > .venv/cloud-env.sh || give_up ".venv/cloud-env.sh could not be written"
  rm -rf "$logs"
  echo "SETUP OK in $(($(date +%s) - t0)) s: KiCad $VERSION, $(.venv/bin/python --version), $(nproc) cores. In each new shell: . $root/.venv/cloud-env.sh"
)

_cloud_setup
_cloud_code=$?
# sourced: set up this shell too; run: pass the result on
if [ "${BASH_SOURCE[0]}" = "$0" ]; then exit $_cloud_code; fi
[ $_cloud_code = 0 ] && . .venv/cloud-env.sh
return $_cloud_code
