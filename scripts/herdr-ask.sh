#!/usr/bin/env bash
# Display an inspection tab and relay one response without an LLM session.
set -euo pipefail
FILE=""
TO=""
TAG=""
INFO=0
DISPLAY_ONLY=0
CONSUME_SNAPSHOT=0
ANSWER=""
SESSION="${SESSION:-default}"
BACKEND="${HC_TERMINAL_ID:+core}"
BACKEND="${BACKEND:-herdr}"
TAB_ID=""
TYPE=""
usage() {
  printf '%s\n' "Usage: $0 --file <path.md> --to <pane> --tag <tag> [--info] [--answer <text>] [--display-only] [--backend core|herdr] [--session <session>] [--tab-id <id> --type Plan|Update|Info|Q]"
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --help|-h) usage; exit 0 ;;
    --file|-f|--to|-t|--tag|-g|--answer|-a|--backend|--session|--tab-id|--type)
      if [[ $# -lt 2 || -z "$2" ]]; then echo "Missing value for $1" >&2; exit 2; fi
      case "$1" in
        --file|-f) FILE="$2" ;;
        --to|-t) TO="$2" ;;
        --tag|-g) TAG="$2" ;;
        --answer|-a) ANSWER="$2" ;;
        --backend) BACKEND="$2" ;;
        --session) SESSION="$2" ;;
        --tab-id) TAB_ID="$2" ;;
        --type) TYPE="$2" ;;
      esac
      shift 2 ;;
    --info|-i) INFO=1; shift ;;
    --display-only) DISPLAY_ONLY=1; shift ;;
    --consume-snapshot) CONSUME_SNAPSHOT=1; shift ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
if [[ -z "$FILE" || -z "$TO" ]]; then usage >&2; exit 2; fi
case "$BACKEND" in core|herdr) ;; *) echo "Invalid backend: $BACKEND" >&2; exit 2 ;; esac
if [[ -n "$TYPE" ]]; then
  case "$TYPE" in Plan|Update|Info|Q) ;; *) echo "Invalid type: $TYPE" >&2; exit 2 ;; esac
  if [[ -z "$TAB_ID" || ( "$TYPE" == Q && -z "$TAG" ) ]]; then
    echo "--type requires --tab-id (and --tag for Q)" >&2; exit 2
  fi
  if [[ "$TYPE" != Q ]]; then INFO=1; fi
elif [[ -z "$TAG" || -n "$TAB_ID" ]]; then
  echo "Provide --tag, or --type with --tab-id" >&2; exit 2
fi
consume_private_snapshot() {
  local base dir
  [[ "$FILE" == /* && ! -L "$FILE" && ! -L "$(dirname -- "$FILE")" ]] || return 1
  base="$(basename -- "$FILE")"
  dir="$(dirname -- "$FILE")"
  [[ "$base" == snapshot.md && "$(basename -- "$dir")" == aihead-inspect-* ]] || return 1
  rm -f -- "$FILE"
  rmdir -- "$dir" 2>/dev/null || true
}
if [[ "$CONSUME_SNAPSHOT" -eq 1 ]]; then
  if [[ "$DISPLAY_ONLY" -ne 1 || "$BACKEND" != core ]]; then
    echo "--consume-snapshot requires --display-only and --backend core" >&2
    exit 2
  fi
  trap consume_private_snapshot EXIT
fi
if [[ "$BACKEND" == core ]]; then
  python3 -I -c 'import sys, unicodedata; s = open(sys.argv[1], encoding="utf-8", errors="replace").read(); sys.stdout.write("".join(c for c in s if c in "\n\t" or unicodedata.category(c) != "Cc"))' "$FILE"
else
  cat "$FILE"
fi
echo ""
if [[ "$DISPLAY_ONLY" -eq 1 ]]; then
  if [[ "$BACKEND" != core ]]; then
    echo "--display-only is only valid with --backend core" >&2
    exit 2
  fi
  if [[ "$CONSUME_SNAPSHOT" -eq 1 ]]; then
    consume_private_snapshot || exit 1
  fi
  exit 0
fi
ORIG_STTY=""
restore_stty() {
  if [[ -n "$ORIG_STTY" ]]; then
    stty "$ORIG_STTY" 2>/dev/null || true
    ORIG_STTY=""
  fi
}
is_utf8_locale() {
  local charmap=""
  if command -v locale >/dev/null 2>&1; then
    charmap="$(locale charmap 2>/dev/null || true)"
    [[ "$charmap" == "UTF-8" ]] && return 0
  fi
  case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *UTF-8*|*utf8*) return 0 ;;
  esac
  return 1
}
is_valid_utf8() {
  if command -v iconv >/dev/null 2>&1; then
    printf '%s' "$1" | iconv -f UTF-8 -t UTF-8 >/dev/null 2>&1
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$1" | python3 -I -c 'import sys; sys.stdin.buffer.read().decode("utf-8")' >/dev/null 2>&1
    return $?
  fi
  return 2
}
if [[ -t 0 ]]; then
  ORIG_STTY="$(stty -g 2>/dev/null || true)"
  stty iutf8 2>/dev/null || true
  trap 'restore_stty' EXIT
  trap 'restore_stty; trap - INT; kill -s INT $$' INT
  trap 'restore_stty; trap - TERM; kill -s TERM $$' TERM
  trap 'restore_stty; trap - HUP; kill -s HUP $$' HUP
fi
if [[ -z "$ANSWER" ]]; then
  if [[ "$INFO" -eq 1 ]]; then HINT="Enter = οκ, ή γράψε ερώτηση: "; else HINT="Η απάντησή σου (μία γραμμή): "; fi
  while [[ -z "$ANSWER" ]]; do
    if [[ -t 0 ]] && is_utf8_locale; then
      if ! IFS= read -re -p "$HINT" ANSWER; then
        echo "Ακυρώθηκε (EOF)." >&2; exit 1
      fi
    else
      if ! IFS= read -r -p "$HINT" ANSWER; then
        echo "Ακυρώθηκε (EOF)." >&2; exit 1
      fi
    fi
    if [[ "$INFO" -eq 1 && -z "$ANSWER" ]]; then ANSWER="οκ"; fi
    if [[ -n "$ANSWER" ]]; then
      v_rc=0
      is_valid_utf8 "$ANSWER" || v_rc=$?
      if [[ "$v_rc" -eq 1 ]]; then
        echo "Μη έγκυρο UTF-8 στην απάντηση. Δοκίμασε ξανά." >&2
        if [[ -t 0 ]]; then ANSWER=""; else exit 1; fi
      elif [[ "$v_rc" -eq 2 ]]; then
        echo "Προειδοποίηση: δεν υπάρχει iconv/python3 για έλεγχο UTF-8 (μη επαληθευμένο)." >&2
      fi
    fi
  done
fi
if [[ "$TYPE" == Q ]]; then
  PAYLOAD="User answer for ${TAG} tab ${TAB_ID}: ${ANSWER}"
elif [[ -n "$TYPE" ]]; then
  PAYLOAD="User ack/reply for ${TYPE} tab ${TAB_ID}: ${ANSWER}"
else
  PAYLOAD="${TAG}: ${ANSWER}"
fi
p_rc=0
is_valid_utf8 "$PAYLOAD" || p_rc=$?
if [[ "$p_rc" -eq 1 ]]; then
  echo "Μη έγκυρο UTF-8 στο payload. Αποστολή ακυρώθηκε." >&2
  exit 1
elif [[ "$p_rc" -eq 2 ]]; then
  echo "Προειδοποίηση: δεν υπάρχει iconv/python3 για έλεγχο UTF-8 στο payload (μη επαληθευμένο)." >&2
fi
ec=0
if [[ "$BACKEND" == core ]]; then
  hc send "$TO" "$PAYLOAD" >/dev/null || ec=$?
else
  herdr --session "$SESSION" agent prompt "$TO" "$PAYLOAD" >/dev/null || ec=$?
fi
if [[ "$ec" -ne 0 ]]; then
  printf '\033[31mΑΠΟΤΥΧΙΑ αποστολής (%s exit %s). Γράψε την απάντηση στον master.\033[0m\n' "$BACKEND" "$ec" >&2
  IFS= read -r -p "Enter για κλείσιμο" _ || true
  exit 1
fi
printf '\033[32mστάλθηκε → %s\033[0m\n' "$TO"
