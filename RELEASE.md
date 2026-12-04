# Rapport de livraison — Phase 4 v0.4.4 candidat r1

Date de construction : 15 août 2026.

La version 0.4.4 conserve une façade locale bornée et strictement en lecture seule entre
l’index Corpus Thèse et Claude, avec exactement deux opérations :
`search_corpus — Rechercher dans le corpus de thèse` et
`get_passage — Récupérer un passage cité du corpus`. `search_corpus` retourne au plus dix
résultats par appel, mais accepte désormais un curseur opaque facultatif pour parcourir de manière
déterministe toutes les correspondances du snapshot actif. Le plafond cumulatif historique de
1 024 appels du processus MCP est supprimé.

Chaque page de recherche expose un état d’épuisement, un résumé de couverture et un reçu lié au
hash de la requête normalisée, au run d’inventaire autoritatif, au périmètre PDF local, au
snapshot complet de l’index, aux identifiants de passages et aux curseurs. Une liste vide n’est
qualifiée `zero_result_covered` que si le périmètre PDF est complet et la pagination épuisée ;
dans tous les autres cas, l’absence reste non concluante.

L’agent ne choisit jamais une configuration, une base, un chemin, une racine, une requête SQL,
une commande ou une URL. La façade ne parcourt pas le système de fichiers et n’ouvre aucun PDF ;
elle lit seulement le catalogue et l’index SQLite canoniques. Le mode UTF-8 explicite reste
imposé avant le mode isolé de chaque commande Python des scripts PowerShell. Les schémas SQLite
et la politique à deux racines demeurent. Le pipeline passe à `pilot-0.3.5` afin de calculer sous
verrou, transporter et persister un SHA-256 intégral du PDF source pour chaque version publiée.
Tout ancien run non terminal `pilot-0.3.4` est incompatible et ne doit jamais être repris.

## Inventaire autoritatif

Toute réponse exige que le dernier inventaire `completed` corresponde au marqueur durable
`inventory_meta.authoritative_run_id`. Ce marqueur n’est publié qu’atomiquement à la fin d’un run
neuf, jamais repris, lancé après l’attestation humaine `-ConfirmDriveSynchronized`.

Le run `ecbc8846233241a58b2655854d743c9a` a été construit pendant que Google Drive synchronisait.
Même s’il affiche `completed`, il ne porte pas le marqueur Phase 4 et n’est pas autoritatif. Le
planificateur, le pilote, la recherche en ligne de commande et la façade Claude le refusent.
Lorsque Drive affiche « synchronisation terminée », il faut lancer :

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
    -File '.\scripts\inventory.ps1' -New -ConfirmDriveSynchronized
```

Une reprise est réservée au diagnostic : elle reste non autoritative et doit toujours être suivie
d’un inventaire neuf complet.

## Frontière documentaire

Les seules racines sources autorisées demeurent :

- `D:\GoogleDrive\Thèse` ;
- `D:\GoogleDrive\Thèse modèle`.

`D:\GoogleDrive\Rédaction`, qui contient le corps de la thèse de l’utilisateur, reste absolument
interdit, de même que `Anglais`, `Cours`, `Dossier de location`, `Recettes`, `Réinscription` et les
temporaires Drive. Cette interdiction s’applique à l’inventaire, à l’OCR, à la recherche et aux
deux outils Claude. Une ancienne base qui aurait pu contenir `Rédaction` doit être supprimée une
seule fois par l’assainissement explicite avant toute utilisation. Sur le poste de Frédérik,
cette opération a déjà réussi sous v0.3.5 avec `Source files touched = 0` et ne doit pas être
répétée après l’installation v0.4.4. La commande ne concerne qu’un poste encore non assaini :

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
    -File '.\scripts\sanitize-redaction.ps1' -Confirm
```

L’assainissement supprime uniquement les données dérivées reconstructibles sous `D:\TheseIA` et
ne touche aucun fichier source.

## Façade locale et protocole

Le serveur utilise MCP stdio stable et n’ajoute aucune dépendance SDK ou réseau. Son lanceur de
production accepte zéro argument, refuse un processus élevé ou non Windows, impose Python isolé
sans bytecode et fixe la configuration et les temporaires. La commande canonique est :

```text
D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe -I -B -m corpus_these.mcp_entry
```

Une extension MCPB empaquette un petit relais local. La campagne qualifiée cible toutefois Claude
Code natif Windows et la commande stdio brute, enregistrée au scope local du projet sous le nom
exact `corpus-these-read-only`. Claude Desktop/Cowork reste `NO-GO`. Aucun connecteur HTTP public
n’est fourni, installé ou autorisé.

Les entrées, sorties, profondeurs JSON, tailles de texte et journaux sont bornés. Chaque résultat
est déclaré non destructif, sans monde ouvert, et enveloppe le texte du corpus comme donnée non
fiable afin qu’une instruction trouvée dans un document ne gagne aucune autorité.

## Pagination et preuve de couverture

Le schéma d’entrée de `search_corpus` est `query`, `limit`, `cursor`, le curseur restant
facultatif et borné à 2 048 caractères base64url. Il est signé par HMAC et lié à la requête, au
run d’inventaire, au hash du périmètre PDF, au snapshot de l’index, à l’offset, à la limite et au
plafond de deux passages par document. Une continuation est donc reprenable après redémarrage du
processus uniquement si toutes ces valeurs restent identiques.

La réponse au schéma 2 comprend `pagination`, `coverage`, `zero_result_status` et un reçu
`corpus-these-search-receipt/1.0`. `zero_result_covered` exige simultanément une couverture
`complete`, la concordance du catalogue et de l’index et `exhausted=true`. Les états
`complete_with_issues`, `pilot_sample`, `unknown`, `incomplete`, un PDF non local ou un écart de
snapshot interdisent toute conclusion exhaustive.

Le périmètre probatoire ne comprend que les PDF `present/local` du dernier inventaire neuf,
achevé et autoritatif dans les deux racines approuvées. Les autres formats ne sont pas déclarés
recherchés par ce reçu.

## Confidentialité et limites

« Local » décrit le serveur et les bases, pas le modèle : le modèle n’est pas local. Lorsqu’un
outil est appelé, les extraits retournés sont envoyés à Claude pour traitement distant. Aucun PDF
n’est envoyé par l’outil, mais le texte sélectionné quitte le seul périmètre du poste pour être
traité par Claude.

L’interface locale ne constitue pas une sandbox. Elle conserve les permissions du compte
utilisateur, même si son API ne donne accès qu’aux deux lectures validées. Elle n’ajoute ni réseau,
ni HTTP, ni shell, ni écriture, ni ouverture de document. Le Job Object du worker OCR conserve lui
aussi les permissions du compte utilisateur et ne constitue pas une sandbox réseau ou ACL ; un
PDF volontairement malveillant reste hors périmètre.

Claude Code doit être lancé depuis le dossier de projet protégé exact, sans autre extension ou
outil de fichiers, de shell ou de commande capable d’atteindre les racines sources. Une autorité
parallèle plus large pourrait contourner la façade MCP et n’est pas couverte par ses garanties.

La recherche demeure celle du pilote : elle couvre seulement les pages publiées et ne doit jamais
être présentée comme exhaustive du corpus.

## Schémas et versions conservés

- configuration : schéma 4 ;
- inventaire : schéma 2, politique 4 ;
- recherche : schéma 4 ;
- runtime du pilote : schéma 3 ;
- pipeline d’extraction : `pilot-0.3.5`.

Le comportement `waiting_for_drive` du pilote reste inchangé : un fichier instable est différé
sans consommer de tentative OCR. Après promotion, un inventaire autoritatif neuf, un plan neuf et
un run neuf sont obligatoires ; les versions sans digest doivent être réindexées et ne peuvent
pas être promues comme preuves. Ne jamais reprendre
`pr_095c7732b3eaf43bc40602f200908249`.

## Validation avant archive

Ruff, pytest, les contrats wheel/sdist, l’archive applicative et le paquet MCPB sont vérifiés avant
livraison. Le manifeste final est régénéré seulement après le gel des sources. Le SHA-256 de
`corpus-these-v0.4.4-candidate-r1.zip` est publié séparément avec la livraison, comme celui du
MCPB. Ce candidat reste **NON PROMU** tant que la validation Windows complète et la procédure de
promotion atomique séparée n’ont pas réussi.
