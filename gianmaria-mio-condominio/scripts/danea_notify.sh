#!/usr/bin/env bash
# Import rate Danea MioCondominio in SQLite + notifica Telegram
set -euo pipefail

CFG=/data/config.json
DB=/data/Condominio.db
API="https://mc.cloud.danea.it/api/users"

[ -f "$CFG" ] || { echo "Non configurato"; exit 0; }
c() { jq -r ".$1 // empty" "$CFG"; }
BOT_TOKEN=$(c bot_token); CHAT_ID=$(c chat_id)
DB_ID=$(c db_id); DANEA_USER=$(c username); DANEA_PASS=$(c password)
BASE_URL=$(c base_url); BASE_URL=${BASE_URL:-http://umbrel.local:3947}; BASE_URL=${BASE_URL%/}  # placeholder
if [ -z "$DB_ID" ] || [ -z "$DANEA_USER" ] || [ -z "$DANEA_PASS" ]; then
  echo "Credenziali Danea mancanti"; exit 0
fi

sq()  { sqlite3 -cmd '.timeout 5000' "$DB" "$1"; }
esc() { printf '%s' "${1//\'/\'\'}"; }
get() { curl -fsS -H "Authorization: Bearer $TOKEN" -H "Accept: application/json" "$1"; }

tg() {
  [ -n "$BOT_TOKEN" ] && [ -n "$CHAT_ID" ] || return 0
  local url="https://api.telegram.org/bot$BOT_TOKEN/sendMessage"
  local base=(--data-urlencode "chat_id=$CHAT_ID" --data-urlencode "text=$1")
  if [ -n "${2:-}" ]; then
    # pulsante con link: apre la pagina web e segna la rata come pagata
    local kb
    kb=$(jq -nc --arg u "$BASE_URL/?pagata=$2" '{inline_keyboard:[[{text:"✅ Pagata",url:$u}]]}')
    curl -fsS -o /dev/null "$url" "${base[@]}" --data-urlencode "reply_markup=$kb" && return 0
  fi
  # se Telegram rifiuta l'URL del pulsante, invia comunque il messaggio senza pulsante
  curl -fsS -o /dev/null "$url" "${base[@]}" || true
}

sq "CREATE TABLE IF NOT EXISTS rate (
  id INTEGER PRIMARY KEY AUTOINCREMENT, num INTEGER, data TEXT, descrizione TEXT,
  dovuto REAL, saldo REAL, scaduta INTEGER, stato TEXT, tipo TEXT);"
chmod 666 "$DB" 2>/dev/null || true

# DB vuoto = primo avvio: importa senza notificare
SILENT=0
[ "$(sq 'SELECT COUNT(*) FROM rate;')" -eq 0 ] && SILENT=1

TODAY=$(date -d "$(date +%F)" +%s)

# Login
resp=$(curl -sS -X POST "https://identity.cloud.danea.it/api/login/miocondominio" \
  -H 'Content-Type: application/json' \
  -d "$(jq -n --arg d "$DB_ID" --arg u "$DANEA_USER" --arg p "$DANEA_PASS" \
        '{dbId:$d,isAdmin:false,username:$u,password:$p}')" || true)
TOKEN=$(jq -r '.access_token // empty' <<<"$resp" 2>/dev/null || true)
USER_ID=$(jq -r '.profile.sub | split("##")[2] // empty' <<<"$resp" 2>/dev/null || true)
if [ -z "$TOKEN" ] || [ -z "$USER_ID" ]; then
  # avvisa una sola volta per serie di fallimenti
  [ -f /data/login_failed ] || { tg "⚠️ Login Danea fallito"; touch /data/login_failed; }
  exit 1
fi
rm -f /data/login_failed

for cond in $(get "$API/$USER_ID/condomini" | jq -r '.[].id'); do
  while IFS=$'\t' read -r es_id es_desc; do
    ids=$(get "$API/$USER_ID/condomini/$cond/esercizi/$es_id/unita" \
          | jq -r '[.[].unitaID] | join(",")')
    [ -z "$ids" ] && continue

    tipo="[$es_desc]"; tipo_q=$(esc "$tipo")
    url="$API/$USER_ID/payments?condGenID=$cond&exerciseId=$es_id&unitList=$ids"

    while IFS=$'\t' read -r num data desc dovuto saldo pagata; do
      data=${data:0:10}
      giorni=$(( ( $(date -d "$data" +%s) - TODAY ) / 86400 ))

      if [ "$pagata" = "true" ]; then stato="PAGATA"
      elif [ "$giorni" -lt 0 ];  then stato="SCADUTA"
      elif [ "$giorni" -le 30 ]; then stato="IN SCADENZA"
      else stato=""; fi
      scaduta=$(( giorni < 0 ? 1 : 0 ))
      desc_q=$(esc "$desc")

      existing=$(sq "SELECT id||'|'||stato FROM rate WHERE num=$num AND tipo='$tipo_q' LIMIT 1;")

      if [ -n "$existing" ]; then
        id=${existing%%|*}; old=${existing#*|}
        # rate pagate (PAGATA o data di pagamento manuale): non si toccano
        if [ "$old" = "PAGATA" ] || [[ "$old" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then continue; fi
        sq "UPDATE rate SET data='$data', descrizione='$desc_q', dovuto=$dovuto, saldo=$saldo,
            scaduta=$scaduta, stato='$stato' WHERE id=$id;"
        # notifica solo se lo stato cambia
        [ "$stato" = "$old" ] && continue
      else
        id=$(sq "INSERT INTO rate (num,data,descrizione,dovuto,saldo,scaduta,stato,tipo)
                 VALUES ($num,'$data','$desc_q',$dovuto,$saldo,$scaduta,'$stato','$tipo_q');
                 SELECT last_insert_rowid();")
      fi

      [ "$SILENT" -eq 1 ] && continue
      case "$stato" in
        "")            tg "🆕 $tipo $desc (€$dovuto) scade il $data" "$id" ;;
        "IN SCADENZA") tg "⏰ $tipo $desc in scadenza (€$dovuto)" "$id" ;;
        "SCADUTA")     tg "🚨 $tipo $desc SCADUTA (€$dovuto)" "$id" ;;
      esac
    done < <(get "$url" | jq -r '.rate[]? | select((.dovuto|tonumber) > 0)
        | [.num, .data, .descrizione, (.dovuto|tonumber), (.saldo|tonumber),
           ((.saldo|tonumber) == 0)] | @tsv')
  done < <(get "$API/$USER_ID/condomini/$cond/esercizi" | jq -r '.[] | [.id, .descrizione] | @tsv')
done

date -Iseconds > /data/last_sync
chmod 666 /data/last_sync
