# Installer et vérifier l’exemple public

L’exemple fournit un PDF du domaine public de deux pages et un serveur MCP local. Il permet de vérifier les annotations des outils, une recherche et la récupération de deux passages avec leur numéro de page. Il ne demande ni compte Claude, ni clé d’API, ni OCR, ni corpus privé. Le vérificateur n’appelle aucun modèle.

## Préparer un essai à neuf

Télécharge l’archive de la version ou du commit à vérifier, puis extrais-la dans un **nouveau dossier**. Note la version ou le commit utilisé. Dans une copie Git, `git rev-parse HEAD` donne la révision exacte ; une archive extraite n’a pas nécessairement de dossier `.git`.

Ouvre un terminal dans le dossier contenant `pyproject.toml`. Il faut Python **3.12** et une connexion pour télécharger les dépendances pendant l’installation. Le dossier contient aussi `scripts/` et `examples/constitution/` : installer uniquement le fichier wheel ne fournit pas cet exemple autonome.

Le dossier de l’exemple peut se trouver hors des chemins de production ; aucun lecteur `D:` n’est requis pour la démonstration. Pour garder les fichiers de ton essai Windows sur `D:`, choisis par exemple un nouveau dossier sous `D:\TheseIA\work`. Les instructions ci-dessous placent l’environnement Python et les fichiers temporaires d’installation dans le dossier de l’essai, et désactivent le cache de téléchargement pip.

## Windows : PowerShell ordinaire

Utilise une nouvelle fenêtre PowerShell, sans élévation administrateur. Dans une copie neuve du projet :

```powershell
if (Test-Path .venv) { throw 'Utilise une nouvelle copie du projet pour cet essai.' }
$demoTemp = Join-Path (Get-Location).Path '.demo-tmp'
New-Item -ItemType Directory -Path $demoTemp -Force | Out-Null
$env:TEMP = $demoTemp
$env:TMP = $demoTemp
$env:TMPDIR = $demoTemp
py -3.12 -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'La création de l’environnement Python a échoué.' }
.\.venv\Scripts\python.exe -m pip install --no-cache-dir .
if ($LASTEXITCODE -ne 0) { throw 'L’installation des dépendances a échoué.' }
.\.venv\Scripts\python.exe -I -B scripts\verify_citation.py
if ($LASTEXITCODE -ne 0) { throw 'La vérification MCP a échoué.' }
```

Les variables temporaires ne concernent que cette fenêtre et ses processus enfants. Ferme la fenêtre après l’essai. L’activation de l’environnement Python et la modification de la politique d’exécution PowerShell ne sont pas nécessaires.

## Linux et macOS : exemple public uniquement

Ces commandes concernent la démonstration publique. Elles ne rendent pas le lanceur de production compatible avec Linux ou macOS. Dans une nouvelle copie du projet, avec Python 3.12 et son module `venv` disponibles :

```sh
(
    set -eu
    if [ -e .venv ]; then
        printf '%s\n' 'Utilise une nouvelle copie du projet pour cet essai.' >&2
        exit 1
    fi
    mkdir -p .demo-tmp
    export TMPDIR="$PWD/.demo-tmp"
    python3.12 -m venv .venv
    .venv/bin/python -m pip install --no-cache-dir .
    .venv/bin/python -I -B scripts/verify_citation.py
)
```

Le sous-shell limite la durée du réglage de `TMPDIR`. Les résultats de CI de la révision examinée, présentés dans le [guide de vérification](VERIFICATION.md), indiquent les environnements effectivement testés.

## Résultat attendu et contrôle des pages

Après l’installation, la vérification fonctionne hors ligne. Elle lance un processus serveur d’exemple, l’interroge par MCP stdio et récupère les extraits à partir des identifiants de citation reçus. Le programme termine avec un code de sortie nul et affiche **2/2 page citations verified.** Ouvre aussi [le PDF fourni](../examples/constitution/constitution-excerpts.pdf) pour comparer les pages physiques :

| Recherche | Vérification dans le PDF |
| --- | --- |
| `bankruptcies` | La page 1 reproduit le passage sur les lois uniformes relatives aux faillites. |
| `obligation` | La page 2 contient les mots « Obligation of Contracts ». |

Le serveur vérifie la taille et l’empreinte du PDF fourni avant de construire son index en mémoire. Il n’accepte pas un autre PDF à sa place. L’index disparaît à la fin du processus. Les fichiers d’installation `.venv` et `.demo-tmp` restent dans le dossier de l’essai ; après fermeture du terminal et du serveur, tu peux supprimer cette copie de démonstration si tu n’en as plus besoin.

Pour conserver une preuve structurée de l’exécution et comprendre les contrôles réalisés, consulte le [guide de vérification](VERIFICATION.md). Un résultat automatisé établit le résultat de cet essai ; il ne constitue pas un retour d’utilisation d’une personne extérieure.

## Si l’installation ou la vérification échoue

| Symptôme | Action utile |
| --- | --- |
| Python 3.12 est introuvable | Vérifie la présence de cette version ; Python 3.13 ou une version ultérieure n’est pas admis par le paquet actuel. |
| Le module `venv` n’est pas disponible | Installe le composant Python 3.12 correspondant pour ton système, puis recommence dans un dossier neuf. |
| `ModuleNotFoundError` ou réponse MCP incomplète | Lis aussi l’erreur du processus serveur ; vérifie que `pip install .` a réussi et que tu utilises le Python de `.venv`. |
| Le PDF ne correspond pas à l’empreinte attendue | Réextrais le PDF depuis la même version du dépôt. Le contrôle doit continuer à refuser un fichier modifié. |
| Échec de téléchargement d’une dépendance | Vérifie la connexion et conserve l’erreur d’installation ; le test MCP n’a pas encore été exécuté avec succès. |

Un résultat d’échec est utile à documenter avec la version, le système, la version de Python et le message exact, après retrait des chemins personnels et identifiants.

## Connexion à un client MCP

La vérification ci-dessus suffit pour essayer le protocole sans modèle. Pour interroger volontairement l’exemple avec Claude Desktop, utilise les chemins absolus vers le Python du nouvel environnement et vers `scripts/citation_demo.py`. [Configuration du client](../README.md#connect-the-example-to-claude-desktop)

Le client reçoit les extraits demandés et peut les transmettre à son fournisseur. Consulte la [notice de confidentialité](../PRIVACY.md) pour distinguer le serveur local du traitement par le client.

## Périmètre du mode de production

L’installation TheseIA de production utilise le lanceur distinct `python -I -B -m corpus_these.mcp_entry`. Il exige Windows sans élévation et les chemins canoniques sur `D:`. Les contrôles d’inventaire, les identités liées aux racines, les reçus signés et les protections d’ouverture de fichiers appartiennent à ce mode. Une réussite de l’exemple public ne qualifie pas ces protections de production.

Changer les chemins dans `config.toml` ne suffit pas à installer le mode de production ailleurs : la configuration, le service et le lanceur les vérifient séparément. La prise en charge de racines de production configurables reste un travail distinct, qui doit conserver ces protections et être qualifié avant publication. [Installation de production](../README.md#existing-theseia-production-installation)

## Documenter un essai réel

Après ton propre essai, tu peux indiquer la version, le système, le résultat et la page vérifiée. Précise si tu as utilisé uniquement l’exemple public. Un blocage à l’installation peut aussi être signalé. [Publier un retour volontaire](https://github.com/FrederikOuvrard/zero-trust-mcp-pdf/issues/new?template=independent-trial.yml)
