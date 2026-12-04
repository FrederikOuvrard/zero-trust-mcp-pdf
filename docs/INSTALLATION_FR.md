# Installation — Phase 4 v0.4.4

> Statut : **CANDIDAT R1 NON PROMU**. La validation Linux ne remplace pas la validation
> Windows sur le poste cible. Aucune extraction dans l’application active n’est autorisée par
> ce document.

La v0.4.4 conserve exactement `search_corpus` et `get_passage`. Elle garde le contrat de
recherche au schéma 2 (pagination, couverture et reçu de snapshot), et ajoute une provenance
probatoire obligatoire : chaque PDF est haché intégralement sous le même verrou stable que
l’extraction. Le SHA-256 est lié au JSONL worker (schéma 2), au rapport, à l’artefact parsé et à
la version publiée. Le pipeline devient `pilot-0.3.5`.

## Ordre obligatoire

1. Fermer Claude, les runtimes Corpus Thèse et tout processus de révision. Ouvrir un PowerShell
   **normal, non administrateur**.
2. Vérifier l’empreinte publiée de l’archive candidate, puis exécuter en premier le validateur
   livré séparément :

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass `
       -File 'D:\TheseIA\installers\corpus-these-v0.4.4-candidate-r1\Valider-Candidat-Corpus-These-v0.4.4-r1.ps1'
   ```

   Le validateur contrôle statiquement l’archive, le manifeste interne et le MCPB avant toute
   extraction. Il extrait seulement dans un nouveau répertoire de validation GUID sous
   `D:\TheseIA\staging`, exécute l’import isolé, Ruff et tous les tests, puis prouve dans un
   `finally` que l’application de production et les bases SQLite (journaux compris) n’ont pas
   changé.
3. Si le résultat n’est pas intégralement `PASS`, s’arrêter. Ne pas exécuter
   `Expand-Archive -Force`, ne pas remplacer l’arbre actif et ne pas modifier les bases.
4. Après le PASS Windows, une **promotion opérateur distincte** doit préparer un arbre
   `app-next`, le valider, effectuer une permutation atomique avec sauvegarde et restaurer cette
   sauvegarde au moindre échec. La promotion n’est pas incluse dans cette validation candidate.

## Reconstruction probatoire obligatoire après promotion

Les versions `pilot-0.3.4` existantes ont un `source_sha256` nul. Elles restent des données
dérivées historiques mais ne sont pas admissibles comme preuves. Ne pas reprendre le run
`pr_095c7732b3eaf43bc40602f200908249` ni aucun run non terminal préparé sous `pilot-0.3.4`.

Après synchronisation complète de Google Drive, la séquence autorisée est :

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
    -File '.\scripts\inventory.ps1' -New -ConfirmDriveSynchronized
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\inventory-status.ps1'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\pilot-plan.ps1'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File '.\scripts\pilot-run.ps1'
```

Exiger un inventaire neuf `completed`, `Authoritative=True`, `Resumed=False`, deux racines et
aucune issue bloquante. Le plan et le run doivent être neufs et porter `pilot-0.3.5`. Un statut
`waiting_for_drive` reste un checkpoint normal : attendre la stabilisation puis relancer la même
commande. Aucun PDF n’est publié sans SHA-256 source de 64 caractères hexadécimaux.

Si ce poste n’a jamais achevé l’assainissement de la racine interdite `Rédaction`, traiter
uniquement les données dérivées avec `scripts\sanitize-redaction.ps1 -Confirm` selon la procédure
déjà qualifiée. Ne jamais toucher les fichiers source Google Drive.

## Contrôle fonctionnel v0.4.4

Après reconstruction, vérifier :

- `search_corpus` renvoie le schéma 2, une pagination cohérente, `coverage`,
  `zero_result_status` et un reçu lié au snapshot ;
- tous les résultats et `get_passage` portent le même `inventory_run_id` et un
  `source_sha256` non nul ;
- un curseur altéré ou lié à une autre requête/snapshot est rejeté ;
- `zero_result_covered` n’existe que pour la première page, sans curseur, épuisée, sur une
  couverture `complete` ;
- les lectures ne modifient ni `corpus.sqlite3`, ni `search.sqlite3`, ni leurs journaux.

Le nom MCP doit rester exactement `corpus-these-read-only`, en stdio local, avec :

```text
D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe -I -B -m corpus_these.mcp_entry
```

Ne créer aucun transport HTTP/SSE. Les extraits explicitement retournés sont transmis à Claude ;
les PDF et bases ne le sont pas directement.
