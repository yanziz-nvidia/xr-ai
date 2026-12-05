# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# Local-host recovery of tracking lost by older launchers. Sourced under action.flock.
# The direct maintenance entry point deliberately skips discovery. Even root can
# only stop a matching current-UID process using an existing private owned state.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -Eeuo pipefail
  source "$(dirname -- "${BASH_SOURCE[0]}")/launcher.sh" help >/dev/null
  [[ $# == 3 && ${1:-} == stop && ${2:-} =~ ^(ui|sample)$ && ${3:-} =~ ^[1-9][0-9]*$ ]] || die "usage: recover.sh stop ui|sample PID"
  [[ -d "$STATE_DIR" && -O "$STATE_DIR" && ! -L "$STATE_DIR" && $(stat -c %a "$STATE_DIR") == 700 ]] || die "private owned state directory required"
  for recover_path in "$STATE_DIR"/*; do [[ ! -L "$recover_path" ]] || die "symlink in state"; done
  lock
  recover_kind="$2" recover_pid="$3"
  recover_signal=TERM recover_target="$3" recover_limit=50 recover_pause=.1
  if [[ "$recover_kind" == sample ]]; then
    recover_signal=INT recover_target="-$3" recover_limit=30 recover_pause=1
  fi
  owned "$recover_pid" "$recover_kind" || die "PID $recover_pid is not a matching $recover_kind in this state; nothing stopped"
  kill -"$recover_signal" -- "$recover_target" || die "could not stop $recover_kind PID $recover_pid"
  for ((recover_attempt=0; recover_attempt<recover_limit; recover_attempt++)); do
    kill -0 -- "$recover_target" 2>/dev/null || break
    if [[ "$recover_kind" == ui && $(ps -p "$recover_pid" -o stat=) == Z* ]]; then break; fi
    sleep "$recover_pause"
  done
  (( recover_attempt < recover_limit )) || die "$recover_kind PID $recover_pid still stopping; tracking retained"
  if [[ $(first "$recover_kind.pid") == "$recover_pid" ]]; then rm -f "$STATE_DIR/$recover_kind.pid"; fi
  note "stopped $recover_kind PID $recover_pid; model tracking retained"
  exit 0
fi

for recover_kind in ui sample; do
  alive "$recover_kind.pid" && continue
  recover_pid=""
  recover_app=""
  for recover_path in /proc/[0-9]*; do
    owned "${recover_path##*/}" "$recover_kind" 2>/dev/null || continue
    if [[ -n "$recover_pid" ]]; then
      note "multiple $recover_kind processes: $recover_pid (${recover_app}) and ${recover_path##*/} ($OWNER_APP)"
      note "stop verified processes individually, then retry:"
      printf 'XR_AI_STATE=%q bash %q stop %q %q\n' "$STATE_DIR" "$SCRIPT_DIR/recover.sh" "$recover_kind" "$recover_pid" >&2
      printf 'XR_AI_STATE=%q bash %q stop %q %q\n' "$STATE_DIR" "$SCRIPT_DIR/recover.sh" "$recover_kind" "${recover_path##*/}" >&2
      die "ambiguous $recover_kind recovery; nothing stopped"
    fi
    recover_pid="${recover_path##*/}"
    recover_app="$OWNER_APP"
  done
  if [[ -n "$recover_pid" ]]; then
    printf '%s\n' "$recover_pid" > "$STATE_DIR/$recover_kind.pid"
    note "recovered $recover_kind PID $recover_pid ($recover_app)"
  fi
done
