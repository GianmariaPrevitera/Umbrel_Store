#!/bin/sh
apk add --no-cache bash curl jq sqlite coreutils tzdata >/dev/null
mkdir -p /data && chmod 777 /data

while true; do
  rm -f /data/sync.now
  bash /scripts/danea_notify.sh || echo "$(date) sync fallita"
  # attende 15 minuti, oppure esce subito se la pagina web richiede "Sincronizza ora"
  i=0
  while [ $i -lt 180 ] && [ ! -f /data/sync.now ]; do sleep 5; i=$((i+1)); done
done
