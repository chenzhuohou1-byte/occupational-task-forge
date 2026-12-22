#!/bin/sh
# POSIX client for a single disposable Linux shell. No Docker binary or socket.
set -eu
PATH=/usr/bin:/bin
export PATH
case "$#:${1:-}" in
    0:) mode=run ;;
    1:--probe) mode=probe ;;
    *) echo "Usage: software/linux < shell_script" >&2; exit 2 ;;
esac
request=$(mktemp _linux/XXXXXXXXXX)
trap 'rm -f "$request" "$request.req" "$request.ready" "$request.out" "$request.code"' EXIT
{
    printf '%s\n' "$mode"
    if test "$mode" = run; then cat; fi
} >"$request"
mv "$request" "$request.req"
i=0
until test -f "$request.ready"; do
    i=$((i+1))
    if test "$i" -gt 3600; then echo 'Linux queue timeout' >&2; exit 124; fi
    sleep 0.1
done
cat "$request.out"
exit "$(cat "$request.code")"
