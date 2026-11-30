# Discord Username Sniper

Outil local pour générer, classer et suivre des pseudos Discord candidats.

**Par défaut, il ne vérifie pas la disponibilité et n'envoie aucune requête.** Discord
ne documente aucune méthode pour le faire. Une vérification non officielle, lente et
sans garantie, peut être activée. L'outil ne demande aucun token et ne peut pas modifier
un compte.

## Pourquoi pas de vérification automatique

Constat du 30 novembre 2026, dans les sources officielles :

- La [spécification OpenAPI de Discord](https://github.com/discord/discord-api-spec)
  (v10) ne contient aucune route de vérification de pseudo.
- La [ressource User](https://docs.discord.com/developers/resources/user) ne propose
  que `PATCH /users/@me`, qui **change réellement le pseudo** du compte. La première
  version de ce projet l'utilisait ; ce code est supprimé.
- Les routes « pomelo » citées sur le web sont privées : aucune n'est utilisée par défaut.
- Discord [interdit l'automatisation des comptes utilisateurs](https://support.discord.com/hc/en-us/articles/115002192352-Automated-User-Accounts-Self-Bots).

À la place, vous vérifiez un pseudo vous-même dans l'application Discord, puis vous
notez le résultat avec `record`.

## Vérification non officielle (désactivée par défaut)

Avec `unofficial_check = true` dans `config.toml`, `check PSEUDO` et la recherche
automatique (`generate --formats`) interrogent
`POST /api/v9/unique-username/username-attempt-unauthed`, la route de la page
d'inscription de Discord. Elle répondait sans compte le 30 novembre 2026. Avant d'activer :

- Elle n'est **ni documentée ni prise en charge** par Discord, et peut disparaître.
- `AVAILABLE` veut alors dire « non pris à cet instant » : Discord peut refuser le pseudo.
- Les [conditions de Discord](https://discord.com/terms) interdisent le scraping automatisé
  sans accord. Un usage ponctuel est une zone grise, et une recherche automatique s'en
  éloigne davantage, même lente : vous en êtes responsable.

| Garde-fou | Effet |
|---|---|
| Accès limité | `check` refuse plusieurs pseudos et `--all` ; `monitor` n'y a pas accès |
| Cadence | Au plus une requête toutes les 30 s, même entre plusieurs exécutions |
| Limite (429) | Attente annoncée par Discord respectée, même après redémarrage |
| Refus (401, 403, 404) | Plus aucune requête pendant une heure ; la recherche s'arrête |
| Anonymat | Ni token, ni cookie, ni proxy, ni imitation de navigateur |
| Réponse ambiguë | `UNKNOWN` ; seuls `taken: true` et `taken: false` sont retenus |
| Origine | Notée « non officielle » (`unofficial` dans les exports) |

## Recherche automatique

Elle génère des pseudos au hasard, les vérifie un par un, enregistre chaque résultat et
continue jusqu'à une limite ou Ctrl+C. Elle demande `unofficial_check = true`.

```bash
python sniper.py generate --formats 3L 4L 3C 4C
python sniper.py generate --formats 5C --max-checks 50
python sniper.py generate --formats                        # formats de config.toml
python sniper.py generate --formats 3L 4L 4C --without-formats 3L
python sniper.py generate --formats 4C --ignore-file deja_vus.txt
python sniper.py available --formats 4L 4C                 # consulter
python sniper.py available --output disponibles.csv        # exporter (csv, json, txt)
```

Un format est une longueur (2 à 32) suivie de `L` (lettres a-z) ou `C` (lettres et
chiffres). Un format `C` peut donc donner un pseudo tout en lettres.

| Option | Réglage dans `config.toml` | Défaut |
|---|---|---|
| `--formats` | `search_formats` | `3L 4L 3C 4C` |
| `--without-formats` | `search_disabled_formats` | aucun |
| `--max-generated` | `search_max_generated` | 10 000 (`0` = sans limite) |
| `--max-checks` | `search_max_checks` | 100 (`0` = sans limite) |
| `--recheck` | `search_skip_checked = false` | pseudos déjà tranchés ignorés |
| `--ignore-file` | | aucun |
| `--no-check`, `--save`, `--output` | | vérification active |
| | `adaptive_delay` | `true` |
| | `max_request_interval_seconds` | 300 |

- **Durée :** 120 vérifications par heure au mieux. Observé le 30 novembre 2026 : 16 succès
  espacés de 30 s, puis un 429 imposant 35 minutes, soit environ 22 par heure. Les pseudos
  de 3 ou 4 caractères sont presque tous pris.
- **Limite 429 :** la recherche attend la durée demandée, puis réessaie le même pseudo.
  Les requêtes limitées comptent dans `--max-checks`.
- **Délai adaptatif :** après un 429, l'espacement double sans dépasser le rythme réellement
  accepté ; après 30 succès il baisse de 5 %, jamais sous 30 s. Il vise moins de 429. Son
  effet sur le débit réel dépend de la limite de Discord, qui n'est pas publiée.
- **Arrêt automatique :** refus de Discord, ou 5 échecs de suite.
- **Reprise :** les pseudos en attente, limités ou en erreur passent avant les nouveaux.
- **Plusieurs recherches :** elles se partagent la même cadence et ne vont donc pas plus vite.
- **Pseudos retirés :** ceux que vous avez enlevés avec `remove` ne sont jamais revérifiés.
- **Résultat :** un pseudo trouvé n'est **ni réservé ni garanti**.

La génération seule n'envoie aucune requête et ne demande aucune activation. Chaque format
est parcouru en entier, sans doublon, dans un ordre mélangé :

```bash
python sniper.py generate --formats 4L --no-check --max-generated 0 --output 4L.txt
python sniper.py generate --formats 5C --no-check --save --max-generated 500   # file d'attente
python sniper.py generate --formats 5C                                         # la vérifier
python sniper.py stats                                                         # progression
```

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
| `generate` | Générer et classer des pseudos ; recherche automatique avec `--formats` |
| `check` | Valider le format, et vérifier si une méthode autorisée existe |
| `record` | Noter une vérification faite soi-même |
| `monitor` | Suivre des listes, et vérifier si une méthode autorisée existe |
| `history` | Historique des statuts, ou erreurs avec `--errors` |
| `available` | Consulter et exporter les disponibilités confirmées récentes |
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
résultats n'étaient pas fiables. Une base de la version 2.0 est convertie à la première
ouverture, sans perte ; l'ancien code ne pourra plus l'ouvrir. Copiez `config.example.toml` en `config.toml` pour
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
| `search.py` | Recherche automatique |
| `discord_api.py` | Frontière avec Discord ; aucune requête |
| `unofficial_check.py` | Vérification non officielle ; seul module réseau |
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
