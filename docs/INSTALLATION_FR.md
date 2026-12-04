# Vérifier deux citations sur Windows

Télécharge l’archive de la version, extrais-la dans un dossier de ton choix et ouvre une fenêtre PowerShell ordinaire dans le dossier contenant `pyproject.toml`. Il faut Python 3.12 et une connexion pour le téléchargement initial des dépendances.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -I -B scripts\verify_citation.py
```

Après l’installation, la vérification fonctionne hors ligne. Elle lance le serveur d’exemple, interroge son index par MCP et récupère les extraits à partir des identifiants de citation reçus. Ouvre ensuite [le PDF de deux pages](../examples/constitution/constitution-excerpts.pdf).

| Recherche | Vérification dans le PDF |
| --- | --- |
| `bankruptcies` | La page 1 reproduit le passage sur les lois uniformes relatives aux faillites. |
| `obligation` | La page 2 contient les mots « Obligation of Contracts ». |

Le programme affiche **2/2 page citations verified.** après avoir vérifié les deux pages et leurs extraits. L’exemple utilise uniquement le PDF fourni et crée son index en mémoire. Aucune donnée du corpus de thèse n’est nécessaire.

Pour l’interroger avec Claude Desktop, utilise les chemins absolus vers le Python du nouvel environnement et le script de démonstration. [Configuration du client](../README.md#connect-the-example-to-claude-desktop)

L’installation TheseIA de production dispose d’un lanceur distinct, `python -I -B -m corpus_these.mcp_entry`, avec des chemins imposés sur `D:`. Les contrôles sur les fichiers du catalogue et les reçus signés sont propres à ce mode. [Installation de production](../README.md#existing-theseia-production-installation)

Après ton propre essai, tu peux indiquer la version, le résultat et la page que tu as vérifiée. Un blocage à l’installation peut aussi être signalé. [Publier un retour volontaire](https://github.com/FrederikOuvrard/zero-trust-mcp-pdf/issues/new?template=independent-trial.yml)
