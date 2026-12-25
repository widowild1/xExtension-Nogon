# Contrat API et file Nogon

## Envoi unitaire

`POST /api/add` reçoit un JSON contenant notamment :

- `url`, `title`, `text` ;
- `label` et `metadata` ;
- éventuellement `html` lorsque FlareSolverr a fourni le contenu.

Une réponse 2xx confirme l’envoi unitaire. Le code 409 est traité comme « déjà présent ».

## Envoi par lot

`POST /api/batch` reçoit :

```json
{
  "ops": [
    {"op": "add", "url": "https://example.com/article", "title": "Exemple"}
  ]
}
```

Pour considérer un lot comme entièrement traité, le worker attend une réponse JSON contenant une liste `results`, `ops` ou `items` de même longueur que les opérations. Chaque élément doit être un objet avec un statut exploitable (`status`, `code` ou `ok`).

Une réponse 2xx vide, invalide, incomplète ou ambiguë est conservée pour **retry**, jamais déclarée envoyée.

## Codes et retries

- **2xx** : envoyé ;
- **409** : conflit/déjà présent ;
- **400, 404, 410, 422** : dead-letter ;
- **401, 403** : arrêt du traitement et conservation des articles pour retry après correction du token ;
- autres erreurs réseau ou HTTP : retry avec pause de récupération.

## Format de la file

Chaque ligne JSONL contient :

```json
{
  "queued_at": 1710000000,
  "fetch": false,
  "payload": {
    "url": "https://example.com/article",
    "title": "Exemple",
    "text": "Contenu",
    "label": "freshrss",
    "metadata": {"source": "freshrss"}
  }
}
```

Les fichiers `.lock` et `.consume.lock` doivent rester présents : les supprimer peut permettre deux consommateurs sur des inodes différents. La rotation utilise un renommage atomique et ne copie pas puis ne supprime pas la source.

Les noms de fichiers utilisent `sanitizeUsername()`. Un suffixe `~<hash>` est ajouté lorsque le nom FreshRSS contient des caractères non autorisés, afin d’éviter les collisions. Le nom FreshRSS réel reste utilisé pour lire `users/<nom>/config.php`.

## Dead-letters

`nogon-dead-<utilisateur>.jsonl` conserve le payload ou la ligne brute, la raison et, lorsque disponible, le code HTTP. Les erreurs HTTP utilisent `reason: "http_<code>"` et peuvent contenir un champ `error` court et expurgé. Pour les anciennes lignes sans `reason`, la lecture déduit la raison du code HTTP sans modifier le fichier. Ces fichiers ne sont pas supprimés automatiquement par le worker.
