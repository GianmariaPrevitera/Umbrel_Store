#!/bin/sh
apk add --no-cache bash curl jq sqlite coreutils tzdata >/dev/null
mkdir -p /data && chmod 777 /data

while true; do
  rm -f /data/sync.now
  bash /scripts/danea_notify.sh || echo "$(date) sync fallita"
  # prossimo controllo: domani alle 08:00 (ora di Roma), oppure subito con "Sincronizza ora"
  target=$(date -d "tomorrow 08:00" +%s)
  while [ "$(date +%s)" -lt "$target" ] && [ ! -f /data/sync.now ]; do sleep 30; done
done
