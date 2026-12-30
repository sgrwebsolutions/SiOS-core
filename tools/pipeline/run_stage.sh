#!/usr/bin/env bash
# Checkpointed stage runner for long SiOS pipeline steps.
#
# A stage runs detached (setsid + nohup), so it survives the end of a work
# session. Its state lives under $SIOS_PIPELINE_STATE (default
# /workspace/pipeline-state/<stage>/): command, pid, start/end time, exit code,
# log, and a short summary. A resumed session reads the result instead of
# rerunning the step.
#
# Usage:
#   run_stage.sh start  <stage> [--key K] [--force] -- <command> [args...]
#   run_stage.sh status <stage>        # running | done | failed | interrupted | missing
#   run_stage.sh wait   <stage> [secs] # block up to secs (default 60), then print status
#   run_stage.sh tail   <stage> [n]    # last n log lines (default 40)
#   run_stage.sh list                  # all stages and their status
#
# --key ties a result to an input (e.g. a git commit). If a finished stage has
# the same key, start reports the saved result and does not rerun. A different
# key starts a fresh run. --force always reruns.
set -uo pipefail

STATE_ROOT="${SIOS_PIPELINE_STATE:-/workspace/pipeline-state}"

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

valid_name() { [[ "$1" =~ ^[A-Za-z0-9._-]+$ ]]; }

stage_status() {
  local dir="$1"
  if [ ! -d "$dir" ]; then echo missing; return; fi
  if [ -f "$dir/exit_code" ]; then
    if [ "$(cat "$dir/exit_code")" = "0" ]; then echo done; else echo failed; fi
    return
  fi
  if [ -f "$dir/pid" ] && kill -0 "$(cat "$dir/pid")" 2>/dev/null; then
    # Guard against pid reuse: the recorded start time must match.
    local pid start
    pid="$(cat "$dir/pid")"
    start="$(awk '{print $22}' "/proc/$pid/stat" 2>/dev/null || true)"
    if [ -z "$(cat "$dir/pid_start" 2>/dev/null)" ] || [ "$start" = "$(cat "$dir/pid_start")" ]; then
      echo running; return
    fi
  fi
  echo interrupted
}

print_status() {
  local name="$1" dir="$STATE_ROOT/$1" st
  st="$(stage_status "$dir")"
  echo "stage: $name"
  echo "status: $st"
  [ -f "$dir/key" ] && echo "key: $(cat "$dir/key")"
  [ -f "$dir/started" ] && echo "started: $(cat "$dir/started")"
  [ -f "$dir/ended" ] && echo "ended: $(cat "$dir/ended")"
  [ -f "$dir/wall_s" ] && echo "wall_s: $(cat "$dir/wall_s")"
  [ -f "$dir/exit_code" ] && echo "exit_code: $(cat "$dir/exit_code")"
  [ -f "$dir/summary" ] && { echo "summary:"; sed 's/^/  /' "$dir/summary"; }
  [ -f "$dir/log" ] && echo "log: $dir/log"
  case "$st" in done) return 0 ;; running) return 3 ;; missing) return 4 ;; *) return 1 ;; esac
}

summarize_log() {
  local log="$1"
  {
    grep -E '^(Ran [0-9]+ tests?|OK|FAILED|OK \()' "$log" 2>/dev/null | tail -n 3
    grep -E '^==> Built ISO|ISO size check|\[E2E\] Summary|^(PASS|FAIL)\b' "$log" 2>/dev/null | tail -n 6
    grep -E '^(FAIL|ERROR): ' "$log" 2>/dev/null | sort | uniq -c | head -n 20
  } | awk 'NF && !seen[$0]++'
}

cmd_start() {
  local name="$1"; shift
  local key="" force=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --key) key="$2"; shift 2 ;;
      --force) force=1; shift ;;
      --) shift; break ;;
      *) echo "unexpected argument: $1" >&2; return 2 ;;
    esac
  done
  [ $# -gt 0 ] || { echo "no command given" >&2; return 2; }
  local dir="$STATE_ROOT/$name" st
  st="$(stage_status "$dir")"
  if [ "$force" -eq 0 ]; then
    if [ "$st" = "running" ]; then
      echo "stage $name is already running; not starting it again"
      print_status "$name"; return 3
    fi
    if { [ "$st" = "done" ] || [ "$st" = "failed" ]; } && [ "$key" = "$(cat "$dir/key" 2>/dev/null)" ]; then
      echo "stage $name already finished with the same key; reusing saved result"
      print_status "$name"; return $?
    fi
  fi
  if [ -d "$dir" ]; then
    local prev="$STATE_ROOT/.history/$name-$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$STATE_ROOT/.history"
    mv "$dir" "$prev"
  fi
  mkdir -p "$dir"
  printf '%s\n' "$key" > "$dir/key"
  printf '%q ' "$@" > "$dir/command"; echo >> "$dir/command"
  pwd > "$dir/cwd"
  # The inner runner records the result even if the caller goes away.
  setsid nohup bash "$0" __run "$name" "$@" > /dev/null 2>&1 < /dev/null &
  local pid=$!
  echo "$pid" > "$dir/pid"
  sleep 0.2
  awk '{print $22}' "/proc/$pid/stat" 2>/dev/null > "$dir/pid_start" || true
  echo "started stage $name (pid $pid); log: $dir/log"
}

cmd_run() {
  local name="$1"; shift
  local dir="$STATE_ROOT/$name"
  cd "$(cat "$dir/cwd")" || exit 1
  date '+%F %T %z' > "$dir/started"
  local s e rc
  s=$(date +%s)
  "$@" > "$dir/log" 2>&1
  rc=$?
  e=$(date +%s)
  date '+%F %T %z' > "$dir/ended"
  echo $((e - s)) > "$dir/wall_s"
  summarize_log "$dir/log" > "$dir/summary" || true
  echo "$rc" > "$dir/exit_code"
  exit "$rc"
}

main() {
  local action="${1:-}"; shift || true
  case "$action" in
    __run) cmd_run "$@" ;;
    start)
      [ $# -ge 1 ] && valid_name "$1" || { echo "bad stage name" >&2; return 2; }
      cmd_start "$@" ;;
    status)
      [ $# -ge 1 ] && valid_name "$1" || { echo "bad stage name" >&2; return 2; }
      print_status "$1" ;;
    wait)
      [ $# -ge 1 ] && valid_name "$1" || { echo "bad stage name" >&2; return 2; }
      local limit="${2:-60}" t=0
      while [ "$(stage_status "$STATE_ROOT/$1")" = "running" ] && [ "$t" -lt "$limit" ]; do sleep 2; t=$((t + 2)); done
      print_status "$1" ;;
    tail)
      [ $# -ge 1 ] && valid_name "$1" || { echo "bad stage name" >&2; return 2; }
      tail -n "${2:-40}" "$STATE_ROOT/$1/log" ;;
    list)
      local d
      for d in "$STATE_ROOT"/*/; do
        [ -d "$d" ] || continue
        local n; n="$(basename "$d")"
        printf '%-32s %-12s %s\n' "$n" "$(stage_status "$d")" "$(cat "$d/wall_s" 2>/dev/null | sed 's/$/s/')"
      done ;;
    *) usage; return 2 ;;
  esac
}

main "$@"
