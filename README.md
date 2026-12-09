# Escarcelle — serveur

Serveur du budget partagé **homeOS** : il conserve les données du foyer (SQLite), synchronise
les téléphones, sert le dashboard web sur le réseau local et expose l'API REST.

> Documentation complète (spécifications, architecture, décisions) : dépôt `docs/`.
> Dashboard : accueil, activité, saisie, budgets et limites, objectifs, factures, analyses,
> paramètres du foyer (personnes, comptes, lignes, partage), appairage, sauvegardes, conflits.

## Déployer

```bash
docker run -d --name homeos-escarcelle --restart unless-stopped \
  -p 8100:8100 \
  -v /chemin/escarcelle_data:/app/data \
  -e ESCARCELLE_PUBLIC_URL=http://192.168.1.19:8100 \
  ghcr.io/tgoeury/homeos-escarcelle-server:latest
```

ou [docker-compose.example.yml](docker-compose.example.yml). Images `linux/arm64` (Raspberry Pi 3 sous OS **64 bits**, la cible de déploiement) et
`linux/amd64` (CI et poste de développement). Le conteneur tourne
avec l'utilisateur `1000` : le dossier monté doit lui être accessible en écriture.

Puis ouvrir `http://192.168.1.19:8100`, **Appairer un téléphone**, et scanner le QR code
depuis l'app (ou saisir l'adresse et le code à 6 chiffres).

## Configuration

Variables d'environnement (les réglages métier se font dans le dashboard) :

| Variable | Défaut | Rôle |
|---|---|---|
| `ESCARCELLE_DATA_DIR` | `/app/data` | base `escarcelle.db`, `attachments/`, `backups/` |
| `ESCARCELLE_PORT` | `8100` | port d'écoute |
| `ESCARCELLE_PUBLIC_URL` | adresse vue par le navigateur | adresse annoncée aux téléphones (QR, `/health`) |
| `ESCARCELLE_TIMEZONE` | `Europe/Paris` | heure des sauvegardes, affichage |
| `ESCARCELLE_BACKUP_ENABLED` | `true` | sauvegarde quotidienne |
| `ESCARCELLE_BACKUP_HOUR` | `3` | heure de la sauvegarde |
| `ESCARCELLE_BACKUP_KEEP_DAILY` | `14` | sauvegardes quotidiennes conservées |
| `ESCARCELLE_BACKUP_KEEP_WEEKLY` | `8` | sauvegardes hebdomadaires conservées en plus |
| `ESCARCELLE_LOG_LEVEL` | `info` | `debug`, `info`, `warning`, `error` |
| `ESCARCELLE_DASHBOARD_PIN` | vide | code exigé pour ouvrir le dashboard (une fois par navigateur) ; vide = ouvert sur le réseau local |
| `ESCARCELLE_REQUIRE_TOKEN` | `true` | `false` **uniquement** en développement |

## Ligne de commande

```bash
docker exec homeos-escarcelle escarcelle pair      # code d'appairage sans passer par le dashboard
docker exec homeos-escarcelle escarcelle backup    # sauvegarde immédiate (+ rétention)
# restauration : arrêter le serveur, puis
docker run --rm -v /chemin/escarcelle_data:/app/data ghcr.io/tgoeury/homeos-escarcelle-server \
  escarcelle restore /app/data/backups/escarcelle-AAAAMMJJ-HHMMSS.tar.gz
```

La restauration met l'état courant de côté (`*.avant-restauration-<date>`) avant de le remplacer.

## API

Documentation interactive : `http://<serveur>:8100/api/docs` (OpenAPI : `/api/openapi.json`).
Montants en **centimes**, dates ISO, horodatages UTC. Toutes les routes `/api/v1` exigent
`Authorization: Bearer <jeton>` sauf `/health` et `/pairing/claim`.

| Route | Rôle |
|---|---|
| `GET /health` | état, version, version de l'API, adresse publique |
| `POST /api/v1/pairing/claim` | code à 6 chiffres → jeton du téléphone |
| `GET/PUT /api/v1/devices/me` | appareil courant, personne qui l'utilise |
| `POST /api/v1/sync` | synchronisation (pousser puis tirer depuis un curseur) |
| CRUD `/api/v1/{persons, accounts, budget-lines, budget-limits, operations, recurring, goals, goal-entries, settlements, attachments, merchant-rules}` | objets du foyer |
| `GET/PUT /api/v1/household` | paramètres du foyer |
| `DELETE /api/v1/budget-lines/{id}?reassign_to=…` ou `?archive=true` | suppression d'une ligne utilisée |
| `PUT/GET /api/v1/attachments/{id}/file` | fichier d'une pièce jointe |
| `GET /api/v1/budget/status`, `/budget/consumption`, `/balance`, `/goals/progress`, `/insights` | calculs |
| `GET /api/v1/export.json`, `/export.csv` | exports |

## Développer

```bash
uv sync                                   # Python 3.12 et dépendances (uv.lock)
uv run escarcelle serve                   # http://localhost:8100, données dans ./data
uv run pytest                             # tests, dont les vecteurs partagés avec l'app
uv run ruff check src tests && uv run ruff format --check src tests
uv run mypy src                           # mode strict
```

Les règles de calcul vivent dans `src/escarcelle/domain/` (fonctions pures). Elles sont
vérifiées par les vecteurs de test `tests/test_vectors/*.json`, que l'app Android exécute
aussi : toute modification d'un calcul passe par ces fichiers (voir leur README).

Le thème **homeOS** du dashboard s'appuie sur la charte graphique commune des services homeOS,
dont `src/escarcelle/web/static/homeos/` est une **copie** posée par
`SmartHome/[prod] homeos_theme/sync.py` (verrou : `homeos-theme.lock.json`). Ne pas la modifier
ici — `tests/test_homeos_theme.py` le refuse : modifier la charte, puis lancer son `sync.py`.
L'habillage propre à Escarcelle est dans `static/theme-homeos.css`.

Nouvelle migration après une modification des modèles :

```bash
printf '[alembic]\nscript_location = src/escarcelle/db/migrations\n' > /tmp/alembic.ini
uv run alembic -c /tmp/alembic.ini -x db=data/escarcelle.db revision --autogenerate -m "…"
```
