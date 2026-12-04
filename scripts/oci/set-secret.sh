#!/usr/bin/env bash
set -euo pipefail
if [[ ${1:-} == --help ]]; then echo 'Usage: set-secret.sh KEY < secret-input'; exit 0; fi
[[ $# == 1 && $1 =~ ^[A-Z][A-Z0-9_]*$ ]] || { echo 'Expected uppercase key' >&2; exit 2; }
file=${LG_BASE:-/opt/learnguard}/deploy/digitalocean/.env
[[ -f $file ]] || { echo 'Environment file missing' >&2; exit 1; }
value=; IFS= read -r value || [[ -n $value ]]
[[ $value != *[[:space:]\$\#\'\"]* ]] || { echo 'Unsupported characters' >&2; exit 2; }
# The backend refuses to start on either of these.
[[ $1 != JWT_SECRET || ${#value} -ge 32 ]] || { echo 'JWT_SECRET needs at least 32 characters' >&2; exit 2; }
[[ $1 != AUTH_REQUIRED || $value == true ]] || { echo 'AUTH_REQUIRED must stay true in production' >&2; exit 2; }
umask 077
tmp=$(mktemp "${file}.XXXXXX")
trap '[[ ! -e $tmp ]] || unlink "$tmp"' EXIT
LG_SECRET_VALUE=$value; export LG_SECRET_VALUE
awk -v k="$1" 'index($0,k "=")==1 {if (!seen++) print k "=" ENVIRON["LG_SECRET_VALUE"]; next} {print} END {if (!seen) print k "=" ENVIRON["LG_SECRET_VALUE"]}' "$file" > "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$file"
unset LG_SECRET_VALUE value
