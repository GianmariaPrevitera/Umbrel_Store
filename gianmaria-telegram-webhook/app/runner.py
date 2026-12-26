#!/usr/bin/env python3
"""Esegue un hook di un plugin in un processo separato (l'app lo termina se supera il tempo massimo).
Legge il lavoro da stdin (JSON) e stampa il risultato in una riga che inizia con RESULT_PREFIX."""
import json
import sys

import plugin_api

job = json.loads(sys.stdin.buffer.read())
print(plugin_api.RESULT_PREFIX + json.dumps(plugin_api.run_job(job)), flush=True)
