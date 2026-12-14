"""Attempts of a series folder: the one closed by campanha.py fechar (FECHADO.json), or, for pilot
rows (never closed in the queue), the last attempt with a qc.json and valid data."""
import json
from pathlib import Path


def closed_attempts(serie):
    for row in sorted(p for p in Path(serie).iterdir() if p.is_dir()):
        fz = row / 'FECHADO.json'
        if fz.exists():
            yield row / json.load(open(fz))['tentativa']
            continue
        if not row.name.startswith('P-'):
            continue
        ok = [t for t in sorted(row.glob('t*')) if (t / 'qc.json').exists()
              and json.load(open(t / 'qc.json')).get('dados_validos')]
        if ok:
            yield ok[-1]
