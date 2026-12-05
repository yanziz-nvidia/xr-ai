#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -Eeuo pipefail
umask 077
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
SELF="$SCRIPT_DIR/launcher.sh"
STATE_DIR="${XR_AI_STATE:-$HOME/.cache/xr-ai-experiences}"
DEFAULT_REVISION=v0.4.0-beta
SETTINGS=(XR_AI_UI_BIND XR_AI_UI_AUTH XR_AI_TRUST_PROXY XR_AI_PUBLIC_HOST XR_AI_UI_PORT XR_AI_WEB_PORT XR_AI_LIVEKIT_WS_PORT XR_AI_LIVEKIT_TCP_PORT XR_AI_LIVEKIT_UDP_PORT XR_AI_TOKEN_PORT)
export PATH="$HOME/.local/bin:$PATH" UV_PYTHON=3.12 XR_AI_STATE="$STATE_DIR"
export XR_AI_LOG_ROOT="$STATE_DIR/logs"

die() { echo "ERROR: $*" >&2; exit 1; }
note() { echo "XR AI Experiences: $*" >&2; }
first() { head -n1 "$STATE_DIR/$1" 2>/dev/null || true; }
runtime_root() { first runtime-root; }
python() { uv run --quiet --no-project --with 'PyYAML==6.0.3' --with 'loguru==0.7.3' --python "$UV_PYTHON" python "$@"; }
prepare() {
  [[ $(id -u) != 0 && ! -L "$STATE_DIR" ]] || die "regular user/private state required"
  mkdir -p "$STATE_DIR"
  [[ -O "$STATE_DIR" ]] || die "state owner mismatch"
  chmod 700 "$STATE_DIR"
  local path name value
  for path in "$STATE_DIR"/*; do [[ ! -L "$path" ]] || die "symlink in state"; done
  if [[ -f "$STATE_DIR/host.env" ]]; then
    while IFS='=' read -r name value; do
      case " ${SETTINGS[*]} " in *" $name "*) [[ -n ${!name+x} ]] || export "$name=$value";; esac
    done < "$STATE_DIR/host.env"
  fi
}
lock() { exec 9>"$STATE_DIR/action.flock"; flock -n 9 || die "action in progress"; }
alive() { local pid; pid="$(first "$1")"; [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null && owned "$pid" "${1%.pid}"; }
owned() {
  local pid="$1" kind="$2" argument app
  [[ -O /proc/$pid ]] || return 1
  local -a args=()
  while IFS= read -r -d '' argument; do args+=("$argument"); done < "/proc/$pid/cmdline"
  argument="${args[1]:-}"
  app="${argument%/*}/launcher.sh"
  [[ -f "$app" && -O "$app" ]] || return 1
  if [[ "$kind" == sample ]]; then
    [[ ${args[1]:-} == "$app" && ${args[2]:-} == _run ]] || return 1
  else
    [[ ${args[1]:-} == "${app%/*}/server.py" && ${args[2]:-} == "$app" && ${args[3]:-} == "${app%/*}/ui.html" && ${args[4]:-} == "$STATE_DIR" ]] || return 1
  fi
  while IFS= read -r -d '' argument; do
    if [[ "$argument" == "XR_AI_STATE=$STATE_DIR" ]]; then OWNER_APP="$app"; return 0; fi
  done < "/proc/$pid/environ"
  return 1
}
stop_locked() {
  local pid attempt models command root
  if alive sample.pid; then
    pid="$(first sample.pid)"
    # SIGINT also enters cleanup in releases predating startup SIGTERM handling.
    kill -INT -- "-$pid" 2>/dev/null || kill -INT "$pid" 2>/dev/null || true
    for ((attempt=0; attempt<30; attempt++)); do kill -0 -- "-$pid" 2>/dev/null || break; sleep 1; done
    kill -0 -- "-$pid" 2>/dev/null && die "shutdown pending; cannot switch"
  fi
  if [[ ${1:-} != keep && -s "$STATE_DIR/models.active" ]]; then
    { read -r models; read -r command; } < "$STATE_DIR/models.active"
    root="$(runtime_root)"
    [[ -n "$root" && "$models" == "$root/"* && "$command" =~ ^[a-zA-Z0-9_-]+$ ]] || die "invalid model stack"
    # Ready persistent services deliberately outlive orchestrator cancellation.
    uv run --quiet --python "$UV_PYTHON" --project "$models" "$command" --stop || die "model shutdown failed"
    rm -f "$STATE_DIR/models.active"
  fi
  rm -f "$STATE_DIR/sample.pid"
}
stop_ui() {
  local pid attempt
  if alive ui.pid; then
    pid="$(first ui.pid)"
    kill -TERM "$pid" || die "stop existing: XR_AI_STATE=$(printf %q "$STATE_DIR") bash $(printf %q "$OWNER_APP") stop --all"
    for ((attempt=0; attempt<50; attempt++)); do
      ! kill -0 "$pid" 2>/dev/null && break
      [[ $(ps -p "$pid" -o stat=) == Z* ]] && break
      sleep .1
    done
    (( attempt < 50 )) || die "stop existing: XR_AI_STATE=$(printf %q "$STATE_DIR") bash $(printf %q "$OWNER_APP") stop --all"
  fi
  rm -f "$STATE_DIR/ui.pid"
}
switch_revision() {
  local revision="${1:-$DEFAULT_REVISION}" source="$STATE_DIR/source" root commit ref
  python "$SCRIPT_DIR/compat.py" revision "$revision" || return 1
  if [[ "$revision" == current ]]; then
    root="${XR_AI_ROOT:?current requires XR_AI_ROOT}"
    root="$(cd "$root" && pwd -P)"
  else
    if [[ "$revision" == main ]]; then ref=refs/heads/main
    elif [[ "$revision" =~ ^v[0-9][a-zA-Z0-9._-]*$ ]]; then ref="refs/tags/$revision"
    elif [[ "$revision" =~ ^[0-9a-f]{40}$ ]]; then ref="$revision"
    else die "use main/current/tag/full SHA"; fi
    if [[ ! -e "$source" ]]; then git init -q "$source"; fi
    git -C "$source" fetch --quiet --depth 1 https://github.com/NVIDIA/xr-ai.git "$ref" || return 1
    commit="$(git -C "$source" rev-parse 'FETCH_HEAD^{commit}')" || return 1
    [[ "$ref" == refs/* || "$commit" == "$revision" ]] || die "revision mismatch"
    root="$STATE_DIR/runtime/$commit"
    if [[ ! -e "$root" ]]; then mkdir -p "$STATE_DIR/runtime"; git -C "$source" worktree add --quiet --detach "$root" "$commit"; fi
  fi
  [[ -f "$root/agent-samples/simple-vlm-example/pyproject.toml" ]] || die "not an XR AI checkout"
  [[ "$root" == "$(runtime_root)" ]] || stop_locked
  printf '%s\n' "$root" > "$STATE_DIR/runtime-root"
  printf '%s\n' "$revision" > "$STATE_DIR/runtime-ref"
  note "XR AI commit: $(git -C "$root" rev-parse HEAD)"
}
update_runtime() {
  local old="$(runtime_root)" sample="$(first sample.current)"
  [[ -n "$old" ]] || die "run setup first"
  switch_revision "${1:-main}"
  if [[ "$old" != "$(runtime_root)" ]] || ! alive sample.pid; then
    start_sample "${sample:-auto}"
  fi
}
catalog() {
  uv run --quiet --no-project --with 'PyYAML==6.0.3' --with 'PyNvVideoCodec==2.2.2' --python "$UV_PYTHON" python "$SCRIPT_DIR/catalog.py" "$(runtime_root)" "$@"
}
start_sample() {
  local selection sample project command host profile old_models old_profile mode health
  selection="$(catalog --resolve "${1:-auto}")" || return 1
  IFS=$'\t' read -r sample project command profile <<< "$selection"
  [[ -n "$command" ]] || die "sample selection failed"
  # Preflight must not replace the active run's configuration or stop its processes.
  host="${XR_AI_PUBLIC_HOST:-}"
  [[ -n "$host" ]] || host="$(curl -4fsSm8 https://api.ipify.org)" || return 1
  health="$(python "$SCRIPT_DIR/compat.py" health "$(runtime_root)/$project")" || return 1
  mode="$(python "$SCRIPT_DIR/compat.py" configure "$(runtime_root)" "$project" "$host" "$STATE_DIR/hub.next.yaml" \
    "${XR_AI_LIVEKIT_WS_PORT:-7880}" "${XR_AI_LIVEKIT_TCP_PORT:-7881}" "${XR_AI_LIVEKIT_UDP_PORT:-7882}" "${XR_AI_WEB_PORT:-8080}" "${XR_AI_TOKEN_PORT:-8000}")" || return 1
  if [[ -n ${HF_TOKEN:-} ]]; then printf %s "$HF_TOKEN" > "$STATE_DIR/hf"; fi
  old_profile=""
  if [[ -s "$STATE_DIR/models.active" ]]; then
    { read -r old_models; read -r old_profile; read -r old_profile || true; } < "$STATE_DIR/models.active"
  fi
  if [[ -z ${HF_TOKEN:-} && -n "$old_profile" && -n "$profile" ]]; then
    stop_locked keep
    if python "$SCRIPT_DIR/compat.py" switch "$(runtime_root)" "$old_models" "$(runtime_root)/$project/model-servers" "$old_profile" "$profile"; then :
    else [[ $? == 2 ]] || die "model switch failed"; stop_locked; fi
  else stop_locked; fi
  printf '%s\n' "$host" > "$STATE_DIR/public-ip"
  mv "$STATE_DIR/hub.next.yaml" "$STATE_DIR/hub.yaml"
  printf '%s\n' "$mode" > "$STATE_DIR/hub.mode"
  rm -f "$STATE_DIR/sample.exit" "$STATE_DIR/sample.ready"
  printf '%s\n' "$health" > "$STATE_DIR/sample.health"
  printf '%s\n' "$sample" > "$STATE_DIR/sample.current"
  printf '%s\n' "$profile" > "$STATE_DIR/sample.profile"
  date -u +%Y%m%dT%H%M%SZ > "$STATE_DIR/sample.run"
  : > "$STATE_DIR/sample.log"
  # Children must not retain the action lock. Restore SIGINT ignored by background shells.
  nohup env --default-signal=INT setsid bash "$SELF" _run "$project" "$command" > "$STATE_DIR/sample.log" 2>&1 </dev/null 9>&- &
  printf '%s\n' "$!" > "$STATE_DIR/sample.pid"
  note "starting $sample; see chooser logs"
}
run_sample() {
  local project="$1" command="$2" models model_command anonymous=""
  trap 'printf "%s\n" "$?" > "$STATE_DIR/sample.exit"' EXIT
  [[ ! -s "$STATE_DIR/hf" ]] || export HF_TOKEN="$(<"$STATE_DIR/hf")"
  models="$(python "$SCRIPT_DIR/compat.py" models "$(runtime_root)" "$project")"
  model_command="$(python "$SCRIPT_DIR/compat.py" command "$models")"
  printf '%s\n%s\n%s\n' "$models" "$model_command" "$(first sample.profile)" > "$STATE_DIR/models.active"
  if [[ "$models" != */agent-samples/*/model-servers && -z ${HF_TOKEN:-} ]]; then anonymous=--allow-anonymous; fi
  export XR_AI_LOG_TIMESTAMP="$(first sample.run)"
  if [[ "$project" == agent-samples/xr-render-demo ]]; then
    export NV_CXR_ENDPOINT_IP="$(first public-ip)" NV_CXR_MEDIA_PORT=47998
    # Explicit hub configuration also delegates browser-asset preparation to us.
    (cd "$(runtime_root)/client-samples/web-xr-build" && bash ./build.sh)
  fi
  uv run --quiet --python "$UV_PYTHON" --project "$models" "$model_command" $anonymous
  set --; [[ "$(first hub.mode)" != explicit ]] || set -- --hub-config "$STATE_DIR/hub.yaml"
  [[ $(first sample.health) == 0 || -z $(first sample.health) ]] || set -- "$@" --health-port "$(first sample.health)"
  echo XR_AI_SAMPLE_START
  uv run --quiet --python "$UV_PYTHON" --project "$(runtime_root)/$project" "$command" "$@"
}
serve() { unset HF_TOKEN; python "$SCRIPT_DIR/server.py" "$SELF" "$SCRIPT_DIR/ui.html" "$STATE_DIR" "${XR_AI_UI_PORT:-8091}"; }
setup() {
  local command name value attempt child
  [[ $(uname -s) == Linux ]] || die "Linux GPU host required"
  for command in curl docker git python3 setsid flock nvidia-smi uv loginctl; do command -v "$command" >/dev/null || die "$command is required"; done
  loginctl show-user "$(id -un)" -p Linger --value | grep -qx yes || die "enable lingering first: sudo loginctl enable-linger $(id -un)"
  for name in "${SETTINGS[@]}"; do
    value="${!name-}"
    [[ "$value" != *[!a-zA-Z0-9_.:-]* ]] || die "invalid $name"
    [[ -z "$value" && "$name" != XR_AI_PUBLIC_HOST ]] || printf '%s=%s\n' "$name" "$value"
  done > "$STATE_DIR/host.env"
  uv python install "$UV_PYTHON"
  [[ -s "$STATE_DIR/runtime-root" && -z ${XR_AI_VERSION:-} ]] || switch_revision "${XR_AI_VERSION:-$DEFAULT_REVISION}"
  stop_ui
  nohup setsid bash "$SELF" serve > "$STATE_DIR/ui.start.log" 2>&1 </dev/null 9>&- &
  child=$!
  for ((attempt=0; attempt<30; attempt++)); do alive ui.pid && break; kill -0 "$child" 2>/dev/null || break; sleep 1; done
  alive ui.pid || { tail -n30 "$STATE_DIR/ui.start.log" >&2; die "chooser failed; stop existing listener on :${XR_AI_UI_PORT:-8091} (ss -ltnp)"; }
  mv "$STATE_DIR/ui.start.log" "$STATE_DIR/ui.log"
  note "chooser: http://${XR_AI_UI_BIND:-127.0.0.1}:${XR_AI_UI_PORT:-8091}"
  [[ ${XR_AI_UI_AUTH:-none} != none ]] || note "HTTP/no login: trusted networks only"
  alive sample.pid || (start_sample auto) || note "deploy manually; check chooser logs"
  note "stop sample/models: bash $SELF stop; stop chooser too: bash $SELF stop --all"
}

case "${1:-setup}" in
  help|-h|--help) echo "Usage: launch.sh [setup|update [REV]|start SAMPLE|stop [--all]]";;
  _run) prepare; run_sample "${2:?sample project required}" "${3:?sample command required}";;
  serve) prepare; serve;;
  catalog) prepare; shift; catalog "$@";;
  setup|update|commit|start|stop|forget-token)
    prepare; lock
    [[ ! -f "$SCRIPT_DIR/recover.sh" ]] || source "$SCRIPT_DIR/recover.sh"
    case "${1:-setup}" in
      setup) setup;;
      update) update_runtime "${2:-main}";;
      commit) switch_revision "${2:-}";;
      start) start_sample "${2:-auto}";;
      stop) [[ $# == 1 || ( $# == 2 && "$2" == --all ) ]] || die "stop accepts only --all"; stop_locked; [[ ${2:-} != --all ]] || stop_ui;;
      forget-token) stop_locked; rm -f "$STATE_DIR/hf";;
    esac;;
  *) die "unknown command: $1";;
esac
