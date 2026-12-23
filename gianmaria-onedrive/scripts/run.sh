#!/bin/bash
# Login, poi un processo "onedrive --monitor" per ogni cartella scelta
OD=/usr/local/bin/onedrive
until [ -s /conf/refresh_token ]; do
  rm -f /conf/response_url
  $OD --confdir /conf --syncdir /tmp/od --auth-files /conf/auth_url:/conf/response_url --display-quota
  sleep 5
done

declare -A PIDS
trap 'kill ${PIDS[@]} 2>/dev/null; wait; exit' TERM INT
while true; do
  declare -A WANT=()
  while IFS=$'\t' read -r src dst; do
    [ -n "$src" ] && [ -n "$dst" ] || continue
    id=$(printf '%s\t%s' "$src" "$dst" | md5sum | cut -c1-12)
    WANT[$id]=1
    kill -0 "${PIDS[$id]:-0}" 2>/dev/null && [ -n "${PIDS[$id]}" ] && continue
    c=/conf/m/$id
    mkdir -p "$c" "/umbrel/$dst" || continue
    [ -s $c/refresh_token ] || cp /conf/refresh_token $c/
    $OD --confdir "$c" --syncdir "/umbrel/$dst" --single-directory "$src" --monitor > "$c/log" 2>&1 &
    PIDS[$id]=$!
  done < <(cat /conf/mappings.tsv 2>/dev/null)
  for id in "${!PIDS[@]}"; do
    [ -n "${WANT[$id]}" ] || { kill "${PIDS[$id]}" 2>/dev/null; unset "PIDS[$id]"; }
  done
  sleep 15 & wait $!
done
