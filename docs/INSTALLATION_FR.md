# Guide d’installation — `zero-trust-mcp-pdf`

## Prérequis

- **Système d’exploitation :** Windows (environnement de référence et CI validée sous `windows-latest`)
- **Python :** version `3.12`
- **Outils de qualité / test :** `ruff` et `pytest`

## Installation du paquet

Depuis la racine du dépôt :

python -m pip install --upgrade pip
pip install -e .
pip install ruff pytest

## Vérification locale

ruff check .
pytest -q

## Utilisation avec un client MCP (`stdio`)

Le serveur fonctionne en lecture seule sur `stdio` (sans exposition réseau) :

python -I -B -m corpus_these.mcp_entry

Reportez-vous au `README.md` et à `SECURITY.md` pour le modèle de sécurité et les contraintes d’accès aux chemins.