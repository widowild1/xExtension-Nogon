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

## Limites de sécurité

La validation DNS et l’URL finale réduisent les risques SSRF, mais ne peuvent pas garantir l’adresse effectivement contactée après un DNS rebinding. Pour une exposition à des flux non fiables, placer FlareSolverr derrière un proxy de sortie avec allowlist et blocage des réseaux privés, ou désactiver FlareSolverr.

Les tokens et les URLs sensibles ne doivent pas être journalisés. Les fichiers de configuration, files et dead-letters doivent rester lisibles uniquement par le compte de service FreshRSS.
