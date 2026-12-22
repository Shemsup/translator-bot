#!/bin/zsh
set -eu
LABEL=th.shem.hy-mt3-model
HERE=${0:A:h}
SRC=$HERE/$LABEL.plist
DEST=$HOME/Library/LaunchAgents/$LABEL.plist
DOMAIN=gui/$(id -u)
LOGS=$HOME/Library/Logs/shem-translator
PORT=51337

plist_value() { /usr/libexec/PlistBuddy -c "Print $1" "$2"; }
model_pid() { lsof -nP -t -iTCP:$PORT -sTCP:LISTEN 2>/dev/null | head -1; }
healthy() { [[ $(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:$PORT/health) == 200 ]]; }
wait_healthy() { for _ in {1..45}; do healthy && return 0; sleep 2; done; return 1; }

start_manual() {
  mkdir -p "$LOGS"
  local args=("${(@f)$(/usr/bin/python3 -c 'import plistlib,sys;print("\n".join(plistlib.load(open(sys.argv[1],"rb"))["ProgramArguments"]))' "$SRC")}")
  local dir=$(plist_value :WorkingDirectory "$SRC")
  (cd "$dir" && perl -MPOSIX -e 'fork and wait,exit;setsid;fork and exit;exec @ARGV' nohup "${args[@]}" >> "$LOGS/hymt3-start.log" 2>&1 </dev/null)
}

check() {
  /usr/bin/plutil -lint "$SRC" >/dev/null
  [[ $(plist_value :Label "$SRC") == $LABEL ]]
  [[ $(plist_value :ProgramArguments:4 "$SRC") == 127.0.0.1 ]]
  [[ -x $(plist_value :ProgramArguments:0 "$SRC") ]]
  [[ -f $(plist_value :ProgramArguments:2 "$SRC") ]]
  [[ -f $(plist_value :ProgramArguments:8 "$SRC") ]]
  echo "check ok"
}

install() {
  [[ ${1:-} == --confirm ]] || { echo "refused: pass --confirm after the release gate"; exit 2; }
  check
  [[ ! -e $DEST ]] || { echo "refused: $DEST already exists"; exit 3; }
  local pid=$(model_pid)
  if [[ -n $pid ]]; then
    [[ $(ps -p $pid -o comm=) == *llama-server ]] || { echo "refused: port $PORT is held by another program"; exit 4; }
  fi
  mkdir -p "$LOGS"
  cp "$SRC" "$DEST" || { rm -f "$DEST"; echo "could not install the plist, manual model untouched"; exit 6; }
  local fail='{ echo "install failed, rolling back"; rollback; exit 6; }'
  if [[ -n $pid ]]; then
    kill -TERM $pid || eval $fail
    for _ in {1..20}; do [[ -z $(model_pid) ]] && break; sleep 1; done
    [[ -z $(model_pid) ]] || eval $fail
  fi
  launchctl bootstrap $DOMAIN "$DEST" || eval $fail
  wait_healthy || eval $fail
  echo "model up under launchd"
}

rollback() {
  launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
  rm -f "$DEST"
  for _ in {1..20}; do [[ -z $(model_pid) ]] && break; sleep 1; done
  start_manual
  wait_healthy && echo "manual model restored" || { echo "manual model not healthy"; exit 7; }
}

case ${1:-} in
  check) check ;;
  install) install "${2:-}" ;;
  rollback) rollback ;;
  *) echo "usage: $0 check | install --confirm | rollback"; exit 1 ;;
esac
