# Bot IA Forex : analyse de portefeuilles, tendances et sorties (simulation)

![tests](https://github.com/coulibaly-abou/bot-ia-forex/actions/workflows/tests.yml/badge.svg)

Un bot qui **surveille plusieurs portefeuilles Forex**, **lit la tendance du marché** et **décide quand couper une position**. Il fonctionne en **paper trading** ou sur un **compte démo MetaTrader 5**, et refuse tout compte réel.
Chaque heure, **n8n** lance un cycle d'analyse. **Claude** explique ensuite les décisions en français et un **e-mail** est envoyé quand il faut agir.

> ⚠️ Projet pédagogique. Simulation uniquement, ce n'est pas un conseil en investissement. Les backtests ci-dessous montrent qu'une stratégie technique simple ne gagne pas sur tous les marchés.

## Ce que fait le bot

| Étape | Rôle | Module |
|---|---|---|
| Données | Bougies OHLC de Yahoo Finance (par défaut), MetaTrader 5, CSV ou d'un marché synthétique | `providers.py` |
| Indicateurs | EMA 20/50/200, RSI, ATR, MACD, ADX (lissage de Wilder, comme MT5) | `indicators.py` |
| Tendance | Score de **-100 à +100** expliqué en français, atténué si le marché n'a pas de direction (ADX < 20) ou s'il est essoufflé (RSI extrême) | `trend.py` |
| Entrées | Suit une tendance nette **sans courir après le prix** (au plus 1 ATR de l'EMA20, RSI dans une zone saine) | `entries.py` |
| Risque | Stop à 2 × ATR, objectif à 2 R, taille calculée pour **perdre au plus x % du capital** si le stop est touché | `risk.py` |
| **Sorties** | Voir ci-dessous | `exits.py` |
| Portefeuilles | Plusieurs profils, chacun avec son capital, sa liste de paires et ses règles de risque | `models.py`, `store.py` |
| Coupe-circuit | Plus de nouvelle entrée si l'équité baisse de plus de 10 % depuis son plus haut | `engine.py` |
| Backtest | Rejoue **exactement le même code** bougie par bougie | `backtest.py` |
| API | FastAPI sécurisée par clé (`X-API-Key`), réponses `{success, data, error}` | `api.py` |
| Orchestration | Workflow n8n : cycle → Claude → e-mail | `n8n/` |

### « Couper au bon moment » : les règles de sortie

Elles sont vérifiées dans cet ordre à chaque cycle, pour chaque position :

1. **Stop-loss ou objectif touché** par une bougie depuis le dernier contrôle. Si les deux sont touchés dans la même bougie, on retient le stop (hypothèse prudente). En cas de gap, l'exécution se fait au prix d'ouverture.
2. **Cours actuel au-delà du stop ou de l'objectif**, pour la bougie encore en formation. Celle-ci est rescannée en entier au cycle suivant, une fois clôturée.
3. **Retournement de tendance** : le score passe nettement contre la position.
4. **Gain ≥ 1,5 R avec un marché essoufflé** (RSI > 75 pour un achat, < 25 pour une vente) : on encaisse.
5. **Position qui stagne** : plus de 120 bougies sans atteindre +0,5 R.
6. **Stop suiveur** : dès +1 R, le stop remonte au point mort puis à 2,5 ATR du prix. Il ne recule jamais.

## Architecture

```mermaid
flowchart LR
    S[n8n<br/>chaque heure lun-ven] -->|POST /cycle<br/>X-API-Key| A[API FastAPI<br/>127.0.0.1:8010]
    A --> D[(Yahoo / MT5 / CSV)]
    A --> E[Moteur<br/>tendance · entrées · sorties]
    E --> P[(Profils JSON)]
    A -->|rapport| S
    S -->|données du cycle| C[Claude<br/>explication en français]
    C --> M[E-mail HTML<br/>si alerte ou récap 18 h]
```

Le moteur (`engine.py`) est **pur** : il reçoit des bougies et renvoie un nouveau profil, sans rien modifier. Toutes les données métier sont des dataclasses immuables.

## Résultats de backtest (données Yahoo réelles, 2 300 bougies, capital 10 000 $, risque 1 % par trade)

Les frais et le spread ne sont pas modélisés, ce qui rend ces résultats **optimistes**.

| Unité | Paire | Trades | % gagnants | Facteur de profit | Rendement | Baisse max |
|---|---|---|---|---|---|---|
| **D1** | EURUSD | 57 | 42,1 | 1,15 | +3,75 % | 7,91 % |
| **D1** | GBPUSD | 63 | 34,9 | 1,00 | +0,07 % | 7,83 % |
| **D1** | USDJPY | 65 | 52,3 | 1,68 | +18,14 % | 4,61 % |
| **D1** | AUDUSD | 40 | 42,5 | 0,84 | −3,62 % | 10,07 % |
| **D1** | XAUUSD | 58 | 53,4 | 1,70 | +14,12 % | 6,32 % |
| H4 | EURUSD | 52 | 30,8 | 0,68 | −9,11 % | 10,65 % |
| H4 | XAUUSD | 66 | 53,0 | 1,83 | +18,28 % | 5,11 % |
| H1 | EURUSD | 51 | 29,4 | 0,84 | −4,97 % | 10,76 % |
| H1 | USDJPY | 33 | 21,2 | 0,51 | −9,95 % | 10,18 % |

Ce qu'on en retient :
- l'unité **journalière (D1)** est la plus robuste, c'est le réglage par défaut ;
- en H1 et H4, le bruit du marché déclenche trop de faux signaux ;
- le **coupe-circuit** plafonne la perte vers 10 % : sans lui, les pires paires perdaient jusqu'à 18 % ;
- une fois le coupe-circuit déclenché, le profil ne prend plus de position tant qu'il n'est pas réinitialisé (`POST /profiles/{id}/reset`). C'est voulu.

Pour reproduire : `python -m forexbot backtest XAUUSD --timeframe D1 --candles 2500`.

## Installation (Windows)

```bash
py -3.13 -m venv .venv
.venv\Scripts\pip install -e ".[dev]"          # ajouter ,mt5 pour MetaTrader 5
copy .env.example .env                          # puis remplir FOREXBOT_API_KEY
.venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
.venv\Scripts\python -m forexbot demo           # crée les profils « prudent » et « dynamique »
lancer_bot.bat                                  # API sur http://127.0.0.1:8010
```

### Ligne de commande

```bash
python -m forexbot trend EURUSD                 # tendance actuelle expliquée
python -m forexbot cycle                        # un cycle d'analyse sur tous les profils
python -m forexbot backtest XAUUSD --timeframe D1
python -m forexbot --provider synthetic cycle   # hors ligne
```

### Trader sur un compte DÉMO MetaTrader 5

Le bot peut passer de **vrais ordres sur un compte démo** (argent fictif). Les décisions restent celles du moteur. Le compte MT5 exécute les ordres, et le bot se synchronise avec lui à chaque cycle :
- avant le cycle, les positions déjà fermées par MT5 (stop ou objectif touché côté serveur) sont reprises au prix réel ;
- après le cycle, le bot envoie les ouvertures, les coupures et les stops remontés.

1. Installe le terminal MetaTrader 5 sur le PC (Windows) et **connecte-toi toi-même** à ton compte démo, avec le même identifiant que sur ton téléphone. Le bot ne voit jamais ton mot de passe : il réutilise la session ouverte dans le terminal.
2. `pip install -e ".[mt5]"`
3. `python -m forexbot mt5-check` affiche le compte et vérifie que c'est bien un compte démo.
4. `python -m forexbot mt5-profile --watchlist EURUSD,USDJPY,XAUUSD --risk 0.5` crée un profil `mt5-demo` avec le capital du compte.
5. Si ton courtier nomme les symboles autrement (`GOLD`, `EURUSD.m`…), renseigne `FOREXBOT_MT5_SYMBOLS` ou `FOREXBOT_MT5_SUFFIX` dans `.env`.

Plusieurs garde-fous protègent le compte :
- **le bot refuse tout ordre si le terminal est connecté à un compte réel** (ou de concours). Cela est vérifié à chaque connexion et couvert par des tests ;
- si le terminal est fermé, le cycle ne modifie rien et envoie une alerte ;
- un ordre refusé (marché fermé, par exemple) annule la position côté bot et déclenche une alerte urgente ;
- si une coupure échoue, l'alerte demande de couper **à la main** dans MT5 ;
- les ordres du bot portent le numéro magique `20261219` : tes positions manuelles ne sont jamais touchées.

Le terminal doit rester ouvert pendant que le bot tourne. Si le compte n'est pas en USD, les montants du bot (en USD) diffèrent légèrement de ceux de MT5.

## API

Tous les appels, sauf `/health`, demandent l'en-tête `X-API-Key`.

| Méthode | Route | Rôle |
|---|---|---|
| GET | `/health` | état du service |
| GET / POST | `/profiles` | lister / créer un profil (`id`, `name`, `initial_balance`, `watchlist`, `risk`, `mt5_demo`) |
| GET / DELETE | `/profiles/{id}` | lire / supprimer |
| POST | `/profiles/{id}/positions` | enregistrer une position prise à la main (`symbol`, `side`, `lots`, stop et objectif facultatifs, calculés par ATR sinon) |
| POST | `/profiles/{id}/reset` | remettre le profil à zéro |
| GET | `/market/{symbol}/trend?timeframe=D1` | tendance d'une paire |
| POST | `/cycle` | lancer un cycle (tous les profils ou `{"profile_ids": [...]}`) |
| POST | `/backtest` | backtest (`symbol`, `timeframe`, `candles`, `risk`) |
| GET | `/mt5/account` | compte MT5 connecté (refus 403 si ce n'est pas un compte démo) |

Instruments disponibles : EURUSD, GBPUSD, AUDUSD, NZDUSD, USDJPY, USDCHF, USDCAD, XAUUSD (paires contre le dollar, pour un P&L en USD exact).

Exemple :

```bash
curl -X POST http://127.0.0.1:8010/profiles -H "X-API-Key: <cle>" -H "Content-Type: application/json" \
  -d '{"id": "alice", "name": "Alice", "initial_balance": 2000, "watchlist": ["EURUSD", "XAUUSD"], "risk": {"risk_per_trade_pct": 0.5}}'
```

## Workflow n8n

1. `python n8n/construire_workflow.py --email ton@adresse.fr` génère `n8n/workflow_bot_forex.local.json` (ce fichier n'est pas versionné). La version publique `workflow_bot_forex.json` utilise une adresse fictive.
2. Dans n8n, crée trois credentials :
   - **Header Auth** « Bot Forex (clé API) », avec `X-API-Key` et ta clé ;
   - **Anthropic** ;
   - **SMTP**.
3. Importe le JSON, puis clique sur **Publish**.
4. Depuis le conteneur n8n, l'API est jointe à l'adresse `http://host.docker.internal:8010`. Elle reste liée à `127.0.0.1`, donc invisible depuis le réseau local.

Comportement : un cycle à la 5ᵉ minute de chaque heure, de 7 h à 22 h, du lundi au vendredi. Un e-mail part seulement s'il y a une alerte, une ouverture ou une coupure, plus un récap à 18 h. Si l'API est éteinte, un seul e-mail d'erreur est envoyé par jour.

## Tests et qualité

```bash
.venv\Scripts\python -m pytest --cov          # 166 tests, couverture 98 %
.venv\Scripts\python -m ruff check src tests
```

- **Tests unitaires** : indicateurs, score, taille de position, chaque règle de sortie, courtier fictif, mesures.
- **Tests d'intégration** : cycle multi-profils, backtest, stockage JSON, API (authentification, validation, erreurs 400/401/404/422/502/500 sans fuite de détails).
- Le trading démo MT5 est testé avec un faux terminal : ordres, refus d'un compte réel, synchronisation, terminal fermé.
- Les fournisseurs Yahoo et MT5 sont testés avec des doubles. Aucun accès réseau n'est nécessaire pour les tests.

## Limites connues

- Pas de frais, de spread ni de swap dans la simulation.
- Une seule position par paire et par profil. Pas de sortie partielle.
- Les cours Yahoo sont indicatifs et légèrement décalés. Pour l'or, c'est le contrat à terme `GC=F` qui sert d'approximation du comptant.
- Le stockage JSON convient pour quelques profils. Au-delà, il faudrait une base de données.

## Licence

MIT
