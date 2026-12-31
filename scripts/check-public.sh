#!/usr/bin/env bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

base="${CHECK_PUBLIC_BASE:-}"
while (($# > 0)); do
  case "$1" in
    --base)
      base="${2:-}"
      shift 2
      ;;
    *)
      echo "usage: scripts/check-public.sh [--base REV]" >&2
      exit 2
      ;;
  esac
done

fail=0
report() { echo "check-public: $1" >&2; fail=1; }

secret_file_re='\.(p12|pem|key|env)$|(^|/)\.env(\.|$)'
home_path='/(Users|home)/[A-Za-z0-9_][A-Za-z0-9_.-]*/'
private_key='-----BEGIN [A-Z ]*PRIVATE KEY-----'
email='[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}'
allowed_hits='([^:]*[@.])?noreply\.github\.com|git@github\.com'
patterns=("$home_path" "$private_key" "$email")
if [[ -f .public-deny ]]; then
  while IFS= read -r line || [[ -n $line ]]; do
    [[ -n $line && $line != \#* ]] && patterns+=("$line")
  done < .public-deny
fi

check_paths() {
  local label="$1"
  shift
  local f bad=()
  while IFS= read -r -d '' f; do
    if [[ $f =~ $secret_file_re ]]; then
      bad+=("$f")
    fi
  done < <("$@")
  if ((${#bad[@]} > 0)); then
    local joined
    joined=$(printf '%s\n' "${bad[@]}")
    report "secret-like files in $label:"$'\n'"$joined"
  fi
}

check_content() {
  local ref="${1:-}"
  local p hits
  for p in "${patterns[@]}"; do
    if [[ -n $ref ]]; then
      hits=$(git grep -noIE -e "$p" "$ref" -- ':!scripts/check-public.sh' | grep -vE ":[0-9]+:($allowed_hits)$" || true)
    else
      hits=$(git grep -noIE -e "$p" -- ':!scripts/check-public.sh' | grep -vE ":[0-9]+:($allowed_hits)$" || true)
    fi
    if [[ -n $hits ]]; then
      report "pattern '$p' matches${ref:+ in $ref}:"$'\n'"$hits"
    fi
  done
}

check_paths "tracked files" git ls-files -z
check_content

if [[ -n $base ]]; then
  empty_tree='4b825dc642cb6eb9a060e54bf8d69288fbee4904'
  zero_sha='0000000000000000000000000000000000000000'
  commits=()
  if [[ $base == "$empty_tree" || $base == "$zero_sha" ]]; then
    while IFS= read -r c; do
      [[ -n $c ]] && commits+=("$c")
    done < <(git rev-list HEAD)
  elif git cat-file -e "${base}^{commit}" 2>/dev/null; then
    while IFS= read -r c; do
      [[ -n $c ]] && commits+=("$c")
    done < <(git rev-list "${base}..HEAD")
  else
    report "unknown base revision: $base"
  fi
  if ((${#commits[@]} > 0)); then
    for c in "${commits[@]}"; do
      check_paths "commit $c" git ls-tree -r -z --name-only "$c"
      check_content "$c"
    done
  fi
fi

exit $fail
