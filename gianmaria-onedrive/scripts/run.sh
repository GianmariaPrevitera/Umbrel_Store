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
  new=$(cat /conf/folders 2>/dev/null)
  if [ -n "$PID" ] && { [ "$new" != "$cur" ] || ! kill -0 $PID 2>/dev/null; }; then
    kill $PID 2>/dev/null; wait $PID; PID=
  fi
  cur=$new
  # lista vuota = nessuna sincronizzazione (altrimenti il client prenderebbe tutto)
  if [ -z "$PID" ] && [ -n "$cur" ]; then
    sed 's#.*#/&/#' /conf/folders > $C/sync_list
    # collegamenti: nome OneDrive -> cartella Umbrel
    find $C/root -maxdepth 1 -type l -delete
    while IFS= read -r f; do
      d=$f
      [ "$f" = Documenti ] && d=Documents
      mkdir -p "/Onedrive/$d" && ln -sfn "/Onedrive/$d" "$C/root/$f"
    done < /conf/folders
    extra=
    cmp -s $C/sync_list $C/applied || extra="--resync --resync-auth"
    cp $C/sync_list $C/applied
    $OD --confdir $C --syncdir $C/root --monitor $extra > $C/log 2>&1 &
    PID=$!
  fi
  sleep 15 & wait $!
done
