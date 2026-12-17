# Bot Telegram de passage d'ordres sur OKX

Projet personnel, utilisé réellement. Un bot Telegram qui me permet de passer et de gérer mes ordres sur un contrat perpétuel OKX (X-Perp INJ, réglé en USDC) depuis mon téléphone, avec une gestion du risque automatique.

**Il n'y a pas d'IA dans ce bot** : je décide de chaque ordre, le bot l'exécute et protège la position.

## Comment ce projet a été fait

Le code a été écrit par Claude (Anthropic), à partir de mes besoins et de mes règles de gestion du risque. Mon travail : le besoin et les règles (risque fixe par trade, stop obligatoire, un stop existant n'est jamais retiré), la configuration d'OKX et de Telegram, les essais sur le compte démo puis en réel, les corrections demandées, et la relecture du code pour pouvoir l'expliquer.

## Commandes

| Commande | Effet |
|---|---|
| `/achat [stop] [objectif]` | Ouvre un long au marché |
| `/vente [stop] [objectif]` | Ouvre un short au marché |
| `/sl <prix>` | Déplace le stop ; `/sl be` le met au prix d'entrée plus les frais |
| `/tp <prix>` | Fixe ou déplace l'objectif ; `/tp off` le retire |
| `/fermer` | Ferme la position |
| `/statut` | Position, stop, objectif, PnL latent, bankroll |

Exemple : `/achat 7,10 7,60` ouvre un long avec un stop à 7,10 et un objectif à 7,60. Sans prix, le stop par défaut est à 1,5 % du cours.

## Fonctionnement

- **Taille de position calculée depuis le risque** : le bot risque un pourcentage fixe de la bankroll (1 % par défaut) entre le prix d'entrée et le stop. La taille est arrondie au lot du contrat, vers le bas, et plafonnée par la marge disponible.
- **Stop toujours posé** : juste après l'ordre au marché, le bot pose un seul ordre conditionnel (stop et objectif) qui ferme 100 % de la position. Si ce stop ne peut pas être posé, la position est refermée aussitôt.
- **Un stop existant n'est jamais retiré** : pour le modifier, le bot amende l'ordre en place. Si OKX refuse, l'ancien stop reste actif et le bot le signale. Pour fermer une position, il ferme d'abord, puis retire le stop devenu inutile.
- **Surveillance toutes les 15 s** : le bot prévient quand OKX ferme la position (stop, objectif ou liquidation) avec le PnL réalisé, et il alerte chaque minute si une position n'a pas de stop.
- **Un seul ordre à la fois** : un verrou `asyncio` empêche deux commandes de s'exécuter en même temps, par exemple après un double appui.
- **Pas de base de données** : OKX est la seule source de vérité. Le bot relit la position et les ordres à chaque commande.

## Choix techniques

- **Python asynchrone** (`async`/`await`) avec `python-telegram-bot` (la file de tâches sert à la surveillance) et `httpx` pour l'API REST v5 d'OKX.
- **Requêtes signées en HMAC-SHA256** : horodatage, méthode, chemin avec ses paramètres et corps de la requête, comme l'exige OKX.
- **Calculs en `Decimal`** : pas d'erreurs d'arrondi des nombres à virgule flottante sur les prix et les tailles.
- **Mode démo** : avec `OKX_DEMO=1`, chaque requête porte l'en-tête `x-simulated-trading` et part sur le compte démo d'OKX.

## Sécurité

- **Secrets dans `.env`**, ignoré par Git. `.env.example` décrit chaque réglage.
- **Clé API OKX limitée à la lecture et au trading**, jamais au retrait, et idéalement liée à mon adresse IP.
- **Seul mon identifiant Telegram est accepté.** Les messages des autres utilisateurs sont ignorés sans réponse.
- **Les secrets n'apparaissent jamais dans les journaux.** Ceux de `httpx`, qui contiennent les adresses des requêtes, sont réduits aux avertissements.

## Installer et lancer

Python 3.10 ou plus.

```
python -m venv .venv
.venv\Scripts\activate            (Linux / macOS : source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env            (Linux / macOS : cp .env.example .env), puis remplir .env
python bot.py
```

Commence avec `OKX_DEMO=1` et une clé API du compte démo.

## Tests

```
pip install -r requirements-dev.txt
python -m pytest
```

36 tests, sans réseau ni ordre réel : OKX est remplacé par un faux client qui enregistre les appels. Ils couvrent :
- la signature des requêtes et la lecture des erreurs d'OKX ;
- le calcul de la taille et son plafond ;
- la fermeture de sécurité quand le stop ne peut pas être posé ;
- la règle « un stop n'est jamais retiré » ;
- l'ordre fermeture puis annulation ;
- le stop au prix d'entrée plus les frais ;
- le refus des utilisateurs inconnus ;
- l'alerte en cas de position sans stop.

## Limites connues

- Le bot gère un seul contrat et une seule position, en mode « net » (one-way). Au démarrage, il passe le compte dans ce mode.
- La taille est calculée sur le dernier prix : l'entrée réelle peut glisser un peu sur un ordre au marché.
- Tout est dans un seul fichier (`bot.py`, environ 670 lignes) : c'est simple à lire, mais il faudrait le découper si le bot grossissait.
