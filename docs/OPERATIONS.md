# Exploitation, sauvegarde et sécurité

## Sauvegarde

Avant toute migration ou modification des files, sauvegarder le répertoire de données FreshRSS. Les files et dead-letters peuvent contenir du contenu d’articles et des tokens dans les URLs : limiter les permissions de l’archive.

Exemple :

```bash
tar -czf /sauvegarde/freshrss-data-$(date +%Y%m%d-%H%M%S).tar.gz \
  /opt/freshrss/data/nogon-queue-* \
  /opt/freshrss/data/nogon-dead-*
chmod 600 /sauvegarde/freshrss-data-*.tar.gz
```

## Déploiement systemd

Le timer utilise une planification calendaire toutes les deux minutes :

```ini
[Timer]
OnCalendar=*:0/2
Persistent=true
Unit=nogon-drain.service
```

Vérifier les permissions de `/usr/local/bin/drain_nogon_queue.py`, des scripts `bin/` et des fichiers de données. Ne pas supprimer les fichiers `.lock` pendant un traitement.

Au démarrage, un fichier `.processing.tmp` orphelin est restauré si `.processing` est absent. Si les deux fichiers existent, le worker s'arrête sans les écraser : conserver ces fichiers et effectuer une récupération manuelle après sauvegarde.

Les anciens fichiers `nogon-queue-<legacy>.jsonl` ne sont plus renommés automatiquement. Pour les migrer, identifier d'abord le propriétaire réel de chaque fichier, le mettre en quarantaine, puis effectuer une migration explicite après sauvegarde. Ne jamais fusionner deux files dont l'assainissage legacy est identique.

## Supervision

```bash
bin/nogon-status --user <utilisateur>
bin/nogon-eta
python3 bin/nogon-dead-letter --user <utilisateur>
bin/nogon-healthcheck.sh
```

`FRESHRSS_USER` est obligatoire pour le healthcheck afin d’éviter d’utiliser le compte d’un autre utilisateur. Le healthcheck retourne un code non nul si une erreur est détectée.

## Tests d’intégration

Les tests unitaires ne nécessitent pas de service. Pour tester une instance réelle, utiliser uniquement un environnement de staging et exporter :

- `NOGON_TEST_URL` ;
- `NOGON_TEST_TOKEN` ;
- éventuellement `NOGON_TEST_ORIGIN`.

Le script `tests/integration_nogon.py` exige l’option `--execute` pour effectuer le dernier appel réseau :

```bash
python3 tests/integration_nogon.py --execute
```

Il ne doit jamais être exécuté contre une instance de production sans autorisation.

## Proxy de sortie SSRF

Le fichier `deploy/freshrss/nogon-egress-proxy.env` fournit un exemple de configuration `HTTP_PROXY`, `HTTPS_PROXY` et `NO_PROXY`. Il ne déploie pas le proxy : celui-ci doit être installé et configuré séparément avec une allowlist et un blocage des réseaux privés/réservés.

Copier la configuration dans `/etc/freshrss/nogon-egress-proxy.env` avec des permissions restrictives. Le service `nogon-drain.service` charge ce fichier en option (`EnvironmentFile=-...`) et utilise `UMask=0077`. Appliquer également ces variables à l’environnement du service qui effectue les requêtes sortantes (FlareSolverr/Nogon), pas seulement au worker de file. Conserver `127.0.0.1`, `localhost` et `::1` dans `NO_PROXY` pour les services locaux, et ne jamais utiliser `NO_PROXY=*`.

La validation DNS, la pré-vérification de chaque redirection et l’URL finale réduisent les risques SSRF, mais ne remplacent pas ce contrôle réseau (notamment contre le rebinding DNS). Après configuration, vérifier depuis le service que les destinations autorisées passent par le proxy et que les réseaux privés sont refusés.

Les tokens et les URLs sensibles ne doivent pas être journalisés. Les fichiers de configuration, files, dead-letters, statuts et logs doivent rester lisibles uniquement par le compte de service FreshRSS (`0600` ou `0660` maximum, idéalement `0600`).
