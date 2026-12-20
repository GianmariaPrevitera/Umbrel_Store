# Plugin

Ogni plugin è una cartella in `plugins/<nome>/` con:

- `plugin.json`: `{"name": "nome", "command": "comando", "description": "...", "version": "1.0.0"}`
- `plugin.py`: deve definire `run(ctx)`.

`ctx` offre `ctx.args` (testo dopo il comando), `ctx.chat_id`, `ctx.message` (messaggio Telegram),
`ctx.send(testo)` e `ctx.data_dir` (cartella privata del plugin).
Se `run` restituisce una stringa, viene inviata come risposta.

Il plugin gira dentro l'app e ha accesso alla rete: installa solo plugin di cui ti fidi.

Dalla pagina dell'app, abilitare un plugin lo scarica da questa cartella del repository; disabilitarlo lo elimina.
