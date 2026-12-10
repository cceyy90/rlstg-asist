#!/bin/sh
# Git HTTPS istem aracı: token yalnız güncelleyici ortamından okunur; URL'ye,
# komut argümanına veya Git çıktısına asla yazılmaz.
set -eu
prompt=${1:-}
case "$prompt" in
  *Username*) printf '%s\n' 'x-access-token' ;;
  *Password*)
    if [ -z "${GH_READ_TOKEN:-}" ]; then
      echo 'GitHub read token is unavailable.' >&2
      exit 1
    fi
    printf '%s\n' "$GH_READ_TOKEN"
    ;;
  *) exit 1 ;;
esac
