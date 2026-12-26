# Plugin

Ogni plugin è uno zip in questa cartella: `plugins/<nome>.zip`, che contiene la cartella `<nome>/` con:

- `plugin.json`: `{"name": "nome", "command": "comando", "description": "...", "version": "1.0.0"}`
- `plugin.py`: le funzioni (hook) che il plugin vuole gestire, definite al livello principale del file.

Dalla pagina dell'app, abilitare un plugin scarica il suo zip da questa cartella del repository; disabilitarlo lo elimina
(insieme a conversazioni e promemoria in sospeso). Per pubblicare una nuova versione: aumenta `version` in `plugin.json`
e sostituisci lo zip.

Ogni chiamata a un hook gira in un **processo separato** che l'app termina dopo **30 secondi**; al massimo 4 plugin
girano insieme. L'app ignora gli eventi di una chat oltre i 10 ogni 10 secondi e gli aggiornamenti Telegram duplicati.

## Hook

| Funzione | Quando viene chiamata |
|---|---|
| `run(ctx)` | l'utente scrive `/comando` |
| `on_message(ctx)` | arriva il messaggio che il plugin aspettava dopo `ctx.ask()` (testo, foto, documento, vocale, posizione...) |
| `on_callback(ctx)` | clic su un pulsante creato con `ctx.button(...)` |
| `on_schedule(ctx)` | scade un messaggio programmato con `ctx.schedule(...)` |
| `on_channel_post(ctx)` | nuovo post in un canale dove il bot è stato aggiunto da un utente autorizzato |
| `on_inline(ctx)` | ricerca inline `@bot comando testo` (va attivata in BotFather con `/setinline`) |

Se un hook restituisce una stringa: `run`, `on_message` e `on_schedule` la inviano come risposta, `on_callback` la usa
per modificare il messaggio del pulsante. Dopo ogni clic l'app conferma comunque il clic a Telegram.

## `ctx`: contesto

| | |
|---|---|
| `ctx.args` | testo dopo il comando |
| `ctx.chat_id`, `ctx.thread_id`, `ctx.user`, `ctx.user_id` | chat, topic del forum, mittente |
| `ctx.message` | messaggio Telegram completo (nei clic: quello che contiene il pulsante) |
| `ctx.kind` | `text`, `photo`, `document`, `voice`, `audio`, `video`, `video_note`, `animation`, `sticker`, `location`, `contact`, `poll`, `other` |
| `ctx.text` | testo o didascalia |
| `ctx.photo`, `ctx.document`, `ctx.voice`, `ctx.location`, `ctx.contact` | contenuto ricevuto (`ctx.photo` = file_id della risoluzione maggiore) |
| `ctx.data` | dati del pulsante cliccato, oppure i `data` di `ctx.schedule` |
| `ctx.state` | stato passato a `ctx.ask()` (in `on_message`) |
| `ctx.query` | testo della ricerca inline (dopo il comando) |
| `ctx.callback` | solo nei clic: `id`, `data`, `from`, `chat_id`, `message_id`, `inline_message_id` |
| `ctx.data_dir` | cartella privata del plugin |

## `ctx`: azioni

| | |
|---|---|
| `ctx.send(testo, buttons=None, parse_mode=None, reply_to=None, silent=False)` | invia un messaggio (`reply_to=True` risponde al messaggio ricevuto; nei forum va nel topic giusto) |
| `ctx.send_photo(foto, caption=None, ...)` | `foto`: file_id, URL, byte o percorso di un file in `ctx.data_dir` |
| `ctx.send_document(documento, caption=None, filename=None, ...)` | come sopra |
| `ctx.edit(testo, buttons=None, message_id=None, parse_mode=None)` | modifica un messaggio (nei clic: quello del pulsante); senza `buttons` la tastiera viene tolta |
| `ctx.edit_buttons(buttons, message_id=None)` | cambia solo i pulsanti |
| `ctx.delete(message_id=None)` | cancella un messaggio |
| `ctx.download(file_id)` | scarica un file ricevuto (max 20 MB) e restituisce i byte |
| `ctx.button(testo, dati=None, url=None)` | pulsante: con `dati` il clic arriva a `on_callback`, con `url` apre un link |
| `ctx.answer(testo=None, alert=False)` | conferma il clic (toglie il caricamento; con `testo` mostra un avviso) |
| `ctx.ask(state=None, ttl=600)` | il prossimo messaggio di questo utente in questa chat arriva a `on_message`. Vale una volta: per continuare richiama `ask()`. `/annulla` interrompe |
| `ctx.clear()` | annulla la conversazione in corso |
| `ctx.schedule(delay=None, at=None, data=None, repeat=None)` | programma `on_schedule` tra `delay` secondi (o al timestamp `at`), con `repeat` ogni N secondi (min. 60). Resiste ai riavvii. Restituisce l'id |
| `ctx.schedules()`, `ctx.unschedule(id=None)` | elenca / cancella i messaggi programmati di questo plugin in questa chat |
| `ctx.inline_article(id, titolo, testo, ...)`, `ctx.answer_inline(risultati)` | risposta a una ricerca inline |

`buttons` è una lista di righe, ognuna una lista di pulsanti (oppure una lista semplice = una riga). I dati dei pulsanti
possono essere lunghi al massimo circa 50 caratteri (limite di Telegram: 64 byte, compreso il prefisso del comando).
`state` e `data` devono essere serializzabili in JSON (max 4 KB).

I comandi `/id` e `/annulla` sono riservati all'app.

## Esempi

- `promemoria`: `/promemoria 10m telefonare a Mario` → `ctx.schedule` + `on_schedule`
- `eco`: conversazione a più passaggi con testo, foto, documenti e posizioni → `ctx.ask` + `on_message`
- `contatore`, `numero`: pulsanti e modifica dei messaggi → `on_callback`

Il plugin gira dentro l'app e ha accesso alla rete: installa solo plugin di cui ti fidi.

## Pulsanti inviati dall'esterno (`POST /send`)

`/send` accetta `"buttons"` (righe di pulsanti) e ogni pulsante può avere la sua azione:

```json
{"text": "Spengo la luce?",
 "buttons": [[
   {"text": "Sì", "data": "si", "callback_url": "http://192.168.1.50:8080/luce/spegni"},
   {"text": "No", "data": "no", "callback_url": "http://192.168.1.50:8080/luce/lascia"}]]}
```

- `"callback_url"` del pulsante: al clic l'app invia la scelta a quell'indirizzo con un POST JSON
  `{request_id, data, label, text, user_id, chat_id, message_id}`, firmato con l'intestazione
  `X-Signature: sha256=<HMAC-SHA256 del corpo con la chiave API>`. Con `"method": "GET"` non c'è corpo: arrivano le
  intestazioni `X-Request-Id`, `X-Answer` (codificata URL) e `X-Signature` = HMAC-SHA256 di `<request_id>.<data>`.
  Un `"callback_url"` a livello di richiesta vale per i pulsanti che non hanno il proprio.
- `"plugin": "conferma"` (a livello di richiesta, al posto dei `callback_url`): il clic arriva a `on_callback(ctx)` di quel
  plugin, con `ctx.data` = il `data` del pulsante (max 64 byte con il comando).
- `{"text": "Apri", "url": "https://..."}`: pulsante che apre un link.

Risponde la prima persona che clicca, poi i pulsanti diventano "✅ <scelta>". Se la consegna fallisce si può cliccare di
nuovo. Le richieste restano valide 7 giorni.
