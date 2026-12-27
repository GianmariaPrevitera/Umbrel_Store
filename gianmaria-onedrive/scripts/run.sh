#!/bin/bash
# Login, poi un processo "onedrive --monitor" per ogni cartella scelta
OD=/usr/local/bin/onedrive
until [ -s /conf/refresh_token ]; do
  rm -f /conf/response_url
  $OD --confdir /conf --syncdir /tmp/od --auth-files /conf/auth_url:/conf/response_url --display-quota
  sleep 5
done

# Un solo client sulla Home di Umbrel, limitato alle cartelle scelte (sync_list)
C=/conf/t
mkdir -p $C/root
[ -s $C/refresh_token ] || cp /conf/refresh_token $C/
echo 'skip_dotfiles = "true"' > $C/config
PID=
trap '[ -n "$PID" ] && kill $PID 2>/dev/null; wait; exit' TERM INT
while true; do
  # links.tsv: "cartella Umbrel<TAB>cartella OneDrive" (prima del primo uso vale la scelta della 1.4.0)
  if [ -f /conf/links.tsv ]; then
    new=$(cat /conf/links.tsv)
  else
    new=$(while IFS= read -r f; do d=$f; [ "$f" = Documenti ] && d=Documents; printf '%s\t%s\n' "$d" "$f"; done < <(cat /conf/folders 2>/dev/null))
  fi
  if [ -n "$PID" ] && { [ "$new" != "$cur" ] || ! kill -0 $PID 2>/dev/null; }; then
    kill $PID 2>/dev/null; wait $PID; PID=
  fi
  cur=$new
  # nessuna coppia = nessuna sincronizzazione (altrimenti il client prenderebbe tutto)
  if [ -z "$PID" ] && [ -n "$cur" ]; then
    # se le coppie cambiano si riparte senza database, così nulla risulta "cancellato"
    extra=
    if [ "$cur" != "$(cat $C/applied 2>/dev/null)" ]; then
      rm -f $C/items.sqlite3* $C/applied
      extra="--resync --resync-auth"
    fi
    find $C/root -mindepth 1 -type l -delete
    find $C/root -mindepth 1 -type d -empty -delete
    mkdir -p $C/root
    : > $C/sync_list
    while IFS=$'\t' read -r l r; do
      echo "/$r/" >> $C/sync_list
      mkdir -p "/Onedrive/$l" "$(dirname "$C/root/$r")" && ln -sfn "/Onedrive/$l" "$C/root/$r"
    done <<< "$cur"
    printf '%s\n' "$cur" > $C/applied
    stdbuf -oL -eL $OD --confdir $C --syncdir $C/root --monitor $extra > $C/log 2>&1 &
    PID=$!
  fi
  sleep 15 & wait $!
done
