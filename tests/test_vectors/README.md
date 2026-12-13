# Vecteurs de test des règles métier

Cas de test au format JSON, **indépendants du langage**, exécutés par :

- les tests du serveur (`tests/test_domain_vectors.py`) — référence ;
- les tests de l'application Android, sur une copie de ces fichiers (ADR-012, ADR-025).

Chaque fichier porte un champ `version`. Toute modification d'un cas incrémente la version
du fichier ; les tests Android vérifient que leur copie est à jour.

Conventions : montants en centimes, dates ISO `AAAA-MM-JJ`, fenêtres semi-ouvertes
`[start, end)`, identifiants de personnes et de lignes arbitraires.

| Fichier | Fonction de référence |
|---|---|
| `money.json` | `domain.money.parse_amount`, `format_amount` |
| `periods.json` | `domain.periods.window_for`, `shift`, `elapsed_days`, `div_round`, `scale_amount`, `spread_targets` |
| `sharing.json` | `domain.sharing.resolve_weights`, `split_cents` |
| `budget.json` | `domain.budget.consumption`, `limit_status` |
| `balance.json` | `domain.balance.balances` (dont le mode compte joint), `suggest_settlements` |
| `recurring.json` | `services.recurring.pending`, `domain.budget.planned` (échéances à venir) |
| `goals.json` | `domain.goals.goal_progress` |
| `normalize.json` | `domain.labels.normalize_label` |
| `account_balance.json` | `domain.accounts.account_balance` (solde depuis le dernier recalage) |
