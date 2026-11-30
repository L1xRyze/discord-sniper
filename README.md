# Discord Username Sniper

Outil local pour générer, classer et suivre des pseudos Discord candidats.

**Il ne vérifie pas automatiquement la disponibilité.** Discord ne documente
aucune méthode pour le faire, et l'outil refuse d'en simuler une. Il n'envoie
aucune requête réseau, ne demande aucun token et ne peut pas modifier un compte.

## Pourquoi pas de vérification automatique

Constat du 30 novembre 2026, dans les sources officielles :

- La [spécification OpenAPI de Discord](https://github.com/discord/discord-api-spec)
  (v10) ne contient aucune route de vérification de pseudo.
- La [ressource User](https://docs.discord.com/developers/resources/user) ne propose
  que `PATCH /users/@me`, qui **change réellement le pseudo** du compte. La première
  version de ce projet l'utilisait ; ce code est supprimé.
- Les routes « pomelo » citées sur le web sont privées : elles ne sont pas utilisées.
- Discord [interdit l'automatisation des comptes utilisateurs](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots).

À la place, vous vérifiez un pseudo vous-même dans l'application Discord, puis vous
notez le résultat avec `record`.

## Installation

Python 3.12 ou plus récent. Aucune dépendance.

```bash
python sniper.py --help
```

## Utilisation

```bash
# Générer, classer, enregistrer
python sniper.py generate --strategy short --length 4 --count 20 --save
python sniper.py generate --strategy patterns --pattern "{word}{digit}" "x{vowel}{consonant}"
python sniper.py generate --strategy affixes --words nova --prefix its --suffix x

# Ajouter à la main ou depuis une liste
python sniper.py add nova luna --category court --priority 80
python sniper.py add --file liste.csv

# Voir la file à vérifier, puis noter ce que Discord affiche
python sniper.py monitor --file liste.txt
python sniper.py record nova available --note "vu dans les paramètres"
python sniper.py available
```

| Commande | Rôle |
|---|---|
| `add` | Ajouter des pseudos, ou une liste TXT/CSV |
| `remove` | Retirer des candidats ; l'historique est conservé |
| `list` | Afficher les candidats (filtres : statut, catégorie, texte) |
| `generate` | Générer et classer des pseudos |
| `check` | Valider le format, et vérifier si une méthode autorisée existe |
| `record` | Noter une vérification faite soi-même |
| `monitor` | Suivre des listes, et vérifier si une méthode autorisée existe |
| `history` | Historique des statuts, ou erreurs avec `--errors` |
| `available` | Disponibilités confirmées récentes |
| `export` | Exporter en CSV, JSON ou TXT |
| `stats` | Statistiques |

Chaque commande accepte `--help`, `--db`, `--config` et `-v`. Codes de sortie :
`0` succès, `1` erreur, `2` mauvais usage, `3` aucune méthode officielle, `130` interruption.

Sans méthode autorisée, `check` et `monitor` renvoient `3`, ne font aucune requête et
n'enregistrent aucune vérification. `monitor` met à jour les listes, affiche la file
à vérifier, puis s'arrête.

## Statuts

| Statut | Sens |
|---|---|
| `AVAILABLE` | Disponibilité confirmée par vous ou par une méthode autorisée |
| `TAKEN` | Pseudo pris, confirmé de la même façon |
| `INVALID` | Format refusé |
| `UNKNOWN` | Impossible à déterminer |
| `ERROR` | Erreur technique |
| `RATE_LIMITED` | Limite de requêtes atteinte |

`AVAILABLE` et `TAKEN` exigent une origine de confirmation, dans le code et par une
contrainte de la base. Une confirmation de plus de 24 h (réglable) est périmée : elle
n'apparaît plus dans `available` sans `--include-stale`.

## Génération

Stratégies : `combinations`, `affixes`, `numbers`, `leet`, `repeats`, `short`,
`random`, `patterns`. Jetons des motifs : `{word}` `{adj}` `{num}` `{digit}`
`{letter}` `{vowel}` `{consonant}` `{any}`.

La note sur 100 combine brièveté (45), lisibilité (35) et préférences (20, avec
`--prefer` et `--prefer-start`). Les générations sont bornées et sans doublon.

Règles de format : 2 à 32 caractères parmi `a-z 0-9 . _`, pas de points consécutifs,
ni « discord », ni `everyone` ou `here`. Discord applique d'autres règles non publiées :
un format valide ne garantit pas que le pseudo soit accepté.

## Listes

- TXT : un pseudo par ligne, `#` pour un commentaire.
- CSV : colonnes `username`, `category` (séparateur `|`), `priority` (0-100), ou une
  seule colonne sans en-tête. Séparateur `,` ou `;`.

## Données et configuration

La base `sniper_results.db` est créée dans le dossier courant. Une base de la première
version est reprise automatiquement, avec tous les statuts remis à `UNKNOWN` : ses
résultats n'étaient pas fiables. Copiez `config.example.toml` en `config.toml` pour
changer les réglages ; une clé inconnue, dont un token, est refusée.

## Architecture

| Fichier | Rôle |
|---|---|
| `sniper.py` | Ligne de commande |
| `models.py`, `errors.py`, `config.py` | Types, erreurs, configuration |
| `validation.py` | Règles de format |
| `username_generator.py` | Génération et classement |
| `storage.py` | Base SQLite |
| `verification.py` | Moteur de vérification et limites |
| `monitor.py` | Surveillance, reprise, arrêt propre |
| `discord_api.py` | Frontière avec Discord ; aucune requête |
| `importers.py`, `exporters.py` | Listes et exports |

Si Discord publie une méthode officielle, il suffit de l'implémenter selon
`AvailabilityProvider` et de la renvoyer dans `get_authorized_provider()`.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Les tests bloquent tout accès réseau et utilisent des bases temporaires.

Projet non affilié à Discord Inc.
