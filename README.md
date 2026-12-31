# xExtension-Nogon

Extension FreshRSS pour synchroniser, archiver et transférer des articles vers une instance personnelle de Nogon via `/api/add` et `/api/batch`.

## Fonctionnalités

- envoi automatique des nouveaux articles et synchronisation des favoris/labellisés ;
- envoi manuel depuis la lecture FreshRSS avec protection CSRF ;
- file JSONL locale en cas d’indisponibilité de Nogon ;
- dépilage unitaire ou par lots, avec retries et dead-letters ;
- récupération optionnelle des pages via FlareSolverr ;
- nettoyage optionnel des paramètres de tracking ;
- supervision CLI et interface de progression par utilisateur.

## Installation

1. Copier le dépôt dans `extensions/` de FreshRSS :

   ```bash
   cd /opt/freshrss/extensions
   git clone <URL_DU_DEPOT> xExtension-Nogon
   ```

2. Activer l’extension **Nogon** pour l’utilisateur concerné.
3. Dans sa configuration, renseigner :
   - l’URL de l’instance Nogon ;
   - le chemin de l’endpoint, généralement `/api/add` ;
   - le token Bearer si l’instance en exige un ;
   - l’`Origin` public si Nogon impose un contrôle CSRF particulier.
4. Installer les scripts de `bin/` et les fichiers de `deploy/freshrss/` selon la documentation d’exploitation.

## File d’attente et dead-letters

Les fichiers sont placés dans le répertoire de données FreshRSS :

- `nogon-queue-<utilisateur>.jsonl` : file active ;
- `.processing` : file en cours de traitement ;
- `.lock` : verrou des producteurs et de la rotation ;
- `.consume.lock` : verrou des consommateurs ;
- `nogon-dead-<utilisateur>.jsonl` : articles refusés ou illisibles, conservés pour analyse.

Une réponse de lot ambiguë n’est jamais considérée comme un succès. Les lignes invalides ne sont pas effacées silencieusement. Les anciens noms de files ne sont plus migrés automatiquement : ils sont conservés pour une migration manuelle vérifiée, afin d’éviter de mélanger les files de deux comptes.

## Sécurité

- les actions de configuration et de contrôle global sont réservées aux administrateurs et protégées par CSRF ;
- les requêtes cURL sont limitées à HTTP(S) et les redirections de l’API ne sont pas suivies ;
- les URLs d’articles doivent avoir une destination publique, y compris après résolution DNS ;
- les notifications distantes sont échappées ;
- les URLs journalisées ne contiennent ni identifiants, ni query string, ni chemin sensible ;
- les files, dead-letters, statuts et logs sont créés avec des permissions restrictives ;
- les tokens ne doivent pas être placés dans les arguments des commandes.

La validation des URLs ne remplace pas un contrôle réseau de sortie pour FlareSolverr ; voir [docs/OPERATIONS.md](docs/OPERATIONS.md) et l’exemple `deploy/freshrss/nogon-egress-proxy.env`.

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_*.py' -v
bash -n bin/nogon-eta bin/nogon-healthcheck.sh test_benchmark.sh
```

`test_benchmark.sh` ajoute des contrôles de syntaxe, de permissions et de connectivité. La CI Forgejo exécute la suite Python et les validations shell. Le workflow de mirror GitHub est volontairement manuel (`workflow_dispatch`). Les tests d’intégration avec une instance réelle sont documentés dans [docs/OPERATIONS.md](docs/OPERATIONS.md) et restent opt-in.

## Documentation

- [Contrat API et file](docs/API.md)
- [Exploitation, sauvegarde et sécurité](docs/OPERATIONS.md)
