# Plugin

Ogni plugin è uno zip in questa cartella: `plugins/<nome>.zip`, che contiene la cartella `<nome>/` con:

- `plugin.json`: `{"name": "nome", "command": "comando", "description": "...", "version": "1.0.0"}`
- `plugin.py`: deve definire `run(ctx)` (comando) e, se usa i pulsanti, `on_callback(ctx)` (clic).

Dalla pagina dell'app, abilitare un plugin scarica il suo zip da questa cartella del repository; disabilitarlo lo elimina.
Per pubblicare una nuova versione: aumenta `version` in `plugin.json` e sostituisci lo zip.

## `ctx` in `run(ctx)` e `on_callback(ctx)`

| | |
|---|---|
| `ctx.args` | testo dopo il comando (vuoto nei clic) |
| `ctx.data` | dati del pulsante cliccato (vuoto nei comandi) |
| `ctx.chat_id`, `ctx.message` | chat e messaggio Telegram (nei clic: il messaggio che contiene il pulsante) |
| `ctx.callback` | solo nei clic: `id`, `data`, `from`, `chat_id`, `message_id` |
| `ctx.data_dir` | cartella privata del plugin |
| `ctx.send(testo, buttons=None, parse_mode=None)` | invia un messaggio, con pulsanti opzionali |
| `ctx.edit(testo, buttons=None, message_id=None, parse_mode=None)` | modifica un messaggio (nei clic: quello del pulsante). Senza `buttons` la tastiera viene tolta |
| `ctx.edit_buttons(buttons, message_id=None)` | cambia solo i pulsanti |
| `ctx.button(testo, dati=None, url=None)` | crea un pulsante: con `dati` il clic arriva a `on_callback`, con `url` apre un link |
| `ctx.answer(testo=None, alert=False)` | conferma il clic (toglie il caricamento; con `testo` mostra un avviso) |

`buttons` è una lista di righe, ognuna una lista di pulsanti (oppure una lista semplice = una riga).
I dati dei pulsanti possono essere lunghi al massimo circa 50 caratteri (limite di Telegram: 64 byte, compreso il prefisso del comando).

Se `run` o `on_callback` restituiscono una stringa: `run` la invia come risposta, `on_callback` la usa per modificare il messaggio del pulsante.
Dopo ogni clic l'app conferma comunque il clic a Telegram, anche se il plugin non chiama `ctx.answer()`.

Esempio (`contatore`):

```python
def _tastiera(ctx, n):
    return [[ctx.button("-1", n - 1), ctx.button("+1", n + 1)], [ctx.button("Azzera", 0)]]

def run(ctx):
    ctx.send("Contatore: 0", buttons=_tastiera(ctx, 0))

def on_callback(ctx):
    n = int(ctx.data)
    ctx.edit(f"Contatore: {n}", buttons=_tastiera(ctx, n))
    ctx.answer()
```

Il plugin gira dentro l'app e ha accesso alla rete: installa solo plugin di cui ti fidi.
