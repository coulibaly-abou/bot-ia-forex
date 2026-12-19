"""Génère le workflow n8n du bot (fichier JSON importable).

  python n8n/construire_workflow.py                       -> n8n/workflow_*.json (versions publiques)
  python n8n/construire_workflow.py --email moi@x.fr      -> n8n/workflow_*.local.json (non versionnées)

Le workflow : chaque heure en semaine, il lance un cycle d'analyse sur l'API du bot,
demande à Claude d'expliquer les décisions en français, puis envoie un e-mail
s'il y a quelque chose à signaler (coupure, ouverture, stop remonté) ou à 18 h (récap du jour).
Un second workflow envoie chaque vendredi à 22 h 30 le bilan de performance (R, espérance, par paire).
"""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKFLOW_ID = "BotForexIA00001"
CRED_BOT = {"httpHeaderAuth": {"id": "ForexBotApiKey01", "name": "Bot Forex (clé API)"}}
CRED_ANTHROPIC = {"anthropicApi": {"id": "AnthropicApiKey01", "name": "Anthropic (clé API)"}}
CRED_SMTP = {"smtp": {"id": "GmailSmtp00000001", "name": "Gmail SMTP (envoi récap)"}}

JS_PARAMETRES = """
return [{ json: {
  bot_url: '__BOT_URL__',
  destinataire: '__EMAIL__',
  heure_recap: 18,
  modele: 'claude-haiku-5-5'
} }];
"""

JS_MD = r"""
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const texteIA = (c.content || []).filter(b => b.type === 'text').map(b => b.text).join('').trim();
// Markdown simple de Claude -> HTML (le texte est échappé avant).
const md = bloc => {
  const lignes = esc(bloc).split('\n').map(l => l.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/^#+\s*/, ''));
  const puces = lignes.filter(l => /^\s*[-*]\s+/.test(l));
  if (puces.length === lignes.length) return '<ul>' + lignes.map(l => '<li>' + l.replace(/^\s*[-*]\s+/, '') + '</li>').join('') + '</ul>';
  if (puces.length && !/^\s*[-*]\s+/.test(lignes[0])) {
    return '<p>' + lignes[0] + '</p><ul>' + lignes.slice(1).map(l => '<li>' + l.replace(/^\s*[-*]\s+/, '') + '</li>').join('') + '</ul>';
  }
  return '<p>' + lignes.join('<br>') + '</p>';
};
"""

JS_PREPARER = r"""
const p = $('Paramètres').first().json;
const r = $input.first().json;
const heure = Number(new Date().toLocaleString('en-US', { timeZone: 'Europe/Paris', hour: 'numeric', hour12: false }));
const manuel = $('Test manuel').isExecuted;
if (!r || r.success !== true) {
  // API éteinte (PC redémarré...) : un seul e-mail d'erreur par jour, à l'heure du récap, pas toutes les heures.
  return [{ json: { ...p, envoyer: manuel || heure === p.heure_recap,
    erreur: (r && (r.error || r.message)) || 'Bot injoignable', claude: null } }];
}
const d = r.data;
const mouvements = d.reports.reduce((n, x) => n + x.opened.length + x.closed.length, 0);
const envoyer = d.alerts_total > 0 || mouvements > 0 || heure === p.heure_recap;

const resume = d.reports.map(x => ({
  profil: x.profile_name,
  equite_usd: x.snapshot.equity,
  performance_pct: x.snapshot.return_pct,
  baisse_depuis_plus_haut_pct: x.snapshot.drawdown_pct,
  positions: x.snapshot.open_positions.map(o => ({ symbole: o.symbol, sens: o.side, lots: o.lots,
    entree: o.entry_price, cours: o.current_price, stop: o.stop_loss, objectif: o.take_profit, pnl_usd: o.unrealized_usd })),
  alertes: x.alerts.map(a => `[${a.level}] ${a.message}`),
  tendances: x.trends.map(t => `${t.symbol} ${t.direction} (score ${t.score}, RSI ${Math.round(t.rsi)}, ADX ${Math.round(t.adx)})`),
  erreurs: x.errors,
}));

const consignes = `Tu es l'analyste d'un bot de trading Forex qui fonctionne UNIQUEMENT en simulation (paper trading, compte fictif).
Explique en français simple, pour un débutant, ce que le bot a décidé à ce cycle et pourquoi :
- pour chaque profil : état du portefeuille, positions coupées ou ouvertes, stops remontés ;
- les tendances de marché importantes (haussier / baissier / neutre) ;
- un point de vigilance sur le risque.
Règles : ne promets jamais de gains, n'invente aucun prix, chiffre ni raison absents des données, reste court (250 mots max).
La taille d'une position vient uniquement de la règle de risque (perdre au plus un petit % fixe du capital si le stop
est touché), jamais de la force de la tendance. Texte simple : titres courts, listes avec « - », gras avec **,
termine par : « Simulation uniquement — ce n'est pas un conseil en investissement. »`;

const claude = {
  model: p.modele,
  max_tokens: 1200,
  ...(p.modele.startsWith('claude-haiku') ? { thinking: { type: 'disabled' } } : {}),
  system: consignes,
  messages: [{ role: 'user', content: 'Données du cycle (unité ' + d.timeframe + ') :\n' + JSON.stringify(resume, null, 1) }],
};
return [{ json: { ...p, envoyer, erreur: null, donnees: d, claude } }];
"""

JS_COMPOSER = r"""
const prep = $('Préparer l\'analyse').first().json;
const c = $input.first().json || {};
__JS_MD__

if (prep.erreur) {
  return [{ json: { destinataire: prep.destinataire, sujet: '[Bot Forex] Bot injoignable',
    html: `<p>Le cycle d'analyse n'a pas pu s'exécuter : <b>${esc(prep.erreur)}</b></p>
<p>Vérifie que l'API tourne (python -m forexbot serve) et que la clé API est la bonne.</p>` } }];
}

const d = prep.donnees;
const couleur = { urgent: '#c62828', attention: '#ef6c00', info: '#1565c0' };
const profils = d.reports.map(x => {
  const s = x.snapshot;
  const alertes = x.alerts.length
    ? '<ul>' + x.alerts.map(a => `<li style="color:${couleur[a.level] || '#333'}">${esc(a.message)}</li>`).join('') + '</ul>'
    : '<p>Aucune action à ce cycle.</p>';
  const lignes = s.open_positions.map(o => `<tr><td>${esc(o.symbol)}</td><td>${esc(o.side)}</td><td>${o.lots}</td>
<td>${o.entry_price.toFixed(5)}</td><td>${o.current_price == null ? '?' : o.current_price.toFixed(5)}</td>
<td>${o.stop_loss.toFixed(5)}</td><td>${o.unrealized_usd == null ? '?' : o.unrealized_usd.toFixed(2) + ' $'}</td></tr>`).join('');
  const tableau = lignes ? `<table border="1" cellpadding="4" style="border-collapse:collapse;font-size:13px">
<tr><th>Paire</th><th>Sens</th><th>Lots</th><th>Entrée</th><th>Cours</th><th>Stop</th><th>Latent</th></tr>${lignes}</table>`
    : '<p>Aucune position ouverte.</p>';
  return `<h3>${esc(x.profile_name)} — ${s.equity.toFixed(2)} $ (${s.return_pct >= 0 ? '+' : ''}${s.return_pct} %)</h3>
<p>Solde ${s.balance.toFixed(2)} $ · baisse depuis le plus haut ${s.drawdown_pct} % · ${s.stats.trades} trade(s), ${s.stats.win_rate_pct} % gagnants</p>
${alertes}${tableau}`;
}).join('<hr>');

const commentaire = texteIA
  ? texteIA.split(/\n{2,}/).map(md).join('')
  : '<p><i>Commentaire IA indisponible pour ce cycle.</i></p>';
const sujet = d.urgent_total > 0
  ? `[Bot Forex] ${d.urgent_total} action(s) urgente(s)`
  : (d.alerts_total > 0 ? `[Bot Forex] ${d.alerts_total} alerte(s)` : '[Bot Forex] Récap du jour');

return [{ json: { destinataire: prep.destinataire, sujet, html: `<div style="font-family:Arial,sans-serif;max-width:720px">
<h2>Bot IA Forex — cycle ${esc(d.timeframe)} (${esc(d.generated_at)})</h2>
<h3>Analyse de l'IA</h3>${commentaire}<hr>${profils}
<p style="color:#777;font-size:12px">Simulation uniquement (paper trading). Aucun ordre réel n'est passé. Ce n'est pas un conseil en investissement.</p>
</div>` } }];
"""


def node(name: str, type_: str, version: float, position: list[int], params: dict, **extra: object) -> dict:
    return {
        "parameters": params,
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, "bot-forex/" + name)),
        "name": name,
        "type": type_,
        "typeVersion": version,
        "position": position,
        **extra,
    }


def code(name: str, position: list[int], js: str) -> dict:
    return node(name, "n8n-nodes-base.code", 2, position, {"jsCode": js.strip()})


def claude_node(name: str, position: list[int]) -> dict:
    return node(name, "n8n-nodes-base.httpRequest", 4.2, position, {
        "method": "POST",
        "url": "https://api.anthropic.com/v1/messages",
        "authentication": "predefinedCredentialType",
        "nodeCredentialType": "anthropicApi",
        "sendHeaders": True,
        "headerParameters": {"parameters": [{"name": "anthropic-version", "value": "2023-06-01"}]},
        "sendBody": True,
        "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.claude || {}) }}",
        "options": {"timeout": 120000},
    }, credentials=CRED_ANTHROPIC, retryOnFail=True, maxTries=3, waitBetweenTries=5000,
        onError="continueRegularOutput")


def email_node(name: str, position: list[int], email: str) -> dict:
    return node(name, "n8n-nodes-base.emailSend", 2.1, position, {
        "fromEmail": f"Bot IA Forex <{email}>",
        "toEmail": "={{ $json.destinataire }}",
        "subject": "={{ $json.sujet }}",
        "emailFormat": "html",
        "html": "={{ $json.html }}",
        "options": {"appendAttribution": False},
    }, credentials=CRED_SMTP)


def workflow_settings(error_workflow: str | None) -> dict:
    settings = {"executionOrder": "v1", "timezone": "Europe/Paris"}
    return {**settings, "errorWorkflow": error_workflow} if error_workflow else settings


def links(*pairs: tuple[str, str, int]) -> dict:
    """pairs = (source, cible, sortie) ; la sortie 0 d'un IF = vrai."""
    connections: dict = {}
    for source, target, output in pairs:
        outputs = connections.setdefault(source, {"main": []})["main"]
        while len(outputs) <= output:
            outputs.append([])
        outputs[output].append({"node": target, "type": "main", "index": 0})
    return connections


def build(bot_url: str, email: str, error_workflow: str | None) -> dict:
    nodes = [
        node("Chaque heure (lun-ven)", "n8n-nodes-base.scheduleTrigger", 1.2, [0, 0],
             {"rule": {"interval": [{"field": "cronExpression", "expression": "5 7-22 * * 1-5"}]}}),
        node("Test manuel", "n8n-nodes-base.manualTrigger", 1, [0, 200], {}),
        code("Paramètres", [220, 100], JS_PARAMETRES.replace("__BOT_URL__", bot_url).replace("__EMAIL__", email)),
        node("Lancer le cycle d'analyse", "n8n-nodes-base.httpRequest", 4.2, [440, 100], {
            "method": "POST",
            "url": "={{ $json.bot_url }}/cycle",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": "{}",
            "options": {"timeout": 180000},
        }, credentials=CRED_BOT, retryOnFail=True, maxTries=2, waitBetweenTries=5000,
            onError="continueRegularOutput"),
        code("Préparer l'analyse", [660, 100], JS_PREPARER),
        node("Quelque chose à signaler ?", "n8n-nodes-base.if", 2, [880, 100], {
            "conditions": {
                "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose"},
                "conditions": [{"id": "envoyer", "leftValue": "={{ $json.envoyer }}", "rightValue": "",
                                "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
                "combinator": "and",
            },
            "options": {},
        }),
        claude_node("Claude explique", [1100, 0]),
        code("Composer l'e-mail", [1320, 0], JS_COMPOSER.replace("__JS_MD__", JS_MD.strip())),
        email_node("Envoyer l'e-mail", [1540, 0], email),
    ]
    connections = links(
        ("Chaque heure (lun-ven)", "Paramètres", 0),
        ("Test manuel", "Paramètres", 0),
        ("Paramètres", "Lancer le cycle d'analyse", 0),
        ("Lancer le cycle d'analyse", "Préparer l'analyse", 0),
        ("Préparer l'analyse", "Quelque chose à signaler ?", 0),
        ("Quelque chose à signaler ?", "Claude explique", 0),
        ("Claude explique", "Composer l'e-mail", 0),
        ("Composer l'e-mail", "Envoyer l'e-mail", 0),
    )
    return {"id": WORKFLOW_ID, "name": "Bot IA Forex — analyse et alertes (simulation)", "nodes": nodes,
            "connections": connections, "settings": workflow_settings(error_workflow), "pinData": {}, "active": False}


WEEKLY_ID = "BotForexPerf0001"

JS_PREPARER_HEBDO = r"""
const p = $('Paramètres').first().json;
const r = $input.first().json;
if (!r || r.success !== true) {
  return [{ json: { ...p, erreur: (r && (r.error || r.message)) || 'Bot injoignable', claude: null } }];
}
const d = r.data;
const stat = s => ({ trades: s.trades, gagnants_pct: s.win_rate_pct, profit_factor: s.profit_factor,
  resultat_usd: s.total_pnl_usd, esperance_usd_par_trade: s.expectancy_usd, r_moyen: s.avg_r });
const resume = d.profiles.map(x => ({
  profil: x.profile_name, compte_mt5_demo: x.mt5_demo, performance_pct: x.return_pct,
  pire_baisse_pct: x.max_drawdown_pct, global: stat(x.stats),
  par_paire: Object.fromEntries(Object.entries(x.by_symbol).map(([k, v]) => [k, stat(v)])),
  par_type_de_sortie: Object.fromEntries(Object.entries(x.by_exit).map(([k, v]) => [k, stat(v)])),
  fiabilite: x.reliability,
}));
const consignes = `Tu commentes le bilan de performance d'un bot de trading Forex en SIMULATION (compte démo, aucun argent réel).
En français simple, pour un débutant, en 200 mots maximum :
- ce qui marche et ce qui ne marche pas (paires, types de sortie), en t'appuyant sur le R moyen et l'espérance ;
- rappelle clairement la fiabilité : sous 30 trades le hasard domine, il en faut environ 100 pour conclure ;
- une seule piste d'amélioration prudente, à tester d'abord en backtest.
Règles : n'invente aucun chiffre absent des données, ne promets aucun gain. Texte simple : listes avec « - », gras avec **,
termine par : « Simulation uniquement — ce n'est pas un conseil en investissement. »`;
const claude = {
  model: p.modele, max_tokens: 1000,
  ...(p.modele.startsWith('claude-haiku') ? { thinking: { type: 'disabled' } } : {}),
  system: consignes,
  messages: [{ role: 'user', content: 'Bilan cumulé depuis le début :\n' + JSON.stringify(resume, null, 1) }],
};
return [{ json: { ...p, erreur: null, donnees: d, claude } }];
"""

JS_COMPOSER_HEBDO = r"""
const prep = $('Préparer le bilan').first().json;
const c = $input.first().json || {};
__JS_MD__
if (prep.erreur) {
  return [{ json: { destinataire: prep.destinataire, sujet: '[Bot Forex] Bilan hebdo impossible (bot injoignable)',
    html: `<p>Le bilan n'a pas pu être calculé : <b>${esc(prep.erreur)}</b></p>` } }];
}
const fmt = v => v == null ? '—' : v;
const ligne = (nom, s) => `<tr><td>${esc(nom)}</td><td>${s.trades}</td><td>${s.win_rate_pct} %</td><td>${fmt(s.profit_factor)}</td>
<td>${s.total_pnl_usd.toFixed(2)} $</td><td>${s.expectancy_usd.toFixed(2)} $</td><td>${fmt(s.avg_r)}</td></tr>`;
const entete = '<tr><th></th><th>Trades</th><th>Gagnants</th><th>Profit factor</th><th>Résultat</th><th>Espérance / trade</th><th>R moyen</th></tr>';
const table = (titre, groupes) => {
  const lignes = Object.entries(groupes).map(([k, v]) => ligne(k, v)).join('');
  return lignes ? `<h4>${titre}</h4><table border="1" cellpadding="4" style="border-collapse:collapse;font-size:13px">${entete}${lignes}</table>` : '';
};
const profils = prep.donnees.profiles.map(x => `<h3>${esc(x.profile_name)}${x.mt5_demo ? ' (MT5 démo)' : ''} —
${x.return_pct >= 0 ? '+' : ''}${x.return_pct} % · pire baisse ${x.max_drawdown_pct} %</h3>
<p><i>${esc(x.reliability)}</i></p>
${table('Global', { 'Tous les trades': x.stats })}${table('Par paire', x.by_symbol)}${table('Par type de sortie', x.by_exit)}`).join('<hr>');
const commentaire = texteIA ? texteIA.split(/\n{2,}/).map(md).join('') : '<p><i>Commentaire IA indisponible.</i></p>';
return [{ json: { destinataire: prep.destinataire, sujet: '[Bot Forex] Bilan de performance de la semaine',
  html: `<div style="font-family:Arial,sans-serif;max-width:760px">
<h2>Bot IA Forex — bilan de performance</h2>
<p style="font-size:13px">R = résultat divisé par le risque pris au départ (+2 R : gagné deux fois la mise risquée).
L'espérance est le gain moyen par trade ; elle doit rester positive sur un grand nombre de trades.</p>
<h3>Lecture de l'IA</h3>${commentaire}<hr>${profils}
<p style="color:#777;font-size:12px">Simulation uniquement (compte démo). Ce n'est pas un conseil en investissement.</p>
</div>` } }];
"""


def build_weekly(bot_url: str, email: str, error_workflow: str | None) -> dict:
    """Bilan hebdomadaire : vendredi 22 h 30, GET /performance, commentaire de Claude, e-mail."""
    nodes = [
        node("Vendredi 22 h 30", "n8n-nodes-base.scheduleTrigger", 1.2, [0, 0],
             {"rule": {"interval": [{"field": "cronExpression", "expression": "30 22 * * 5"}]}}),
        node("Test manuel", "n8n-nodes-base.manualTrigger", 1, [0, 200], {}),
        code("Paramètres", [220, 100], JS_PARAMETRES.replace("__BOT_URL__", bot_url).replace("__EMAIL__", email)),
        node("Lire la performance", "n8n-nodes-base.httpRequest", 4.2, [440, 100], {
            "method": "GET",
            "url": "={{ $json.bot_url }}/performance",
            "authentication": "genericCredentialType",
            "genericAuthType": "httpHeaderAuth",
            "options": {"timeout": 60000},
        }, credentials=CRED_BOT, retryOnFail=True, maxTries=2, waitBetweenTries=5000,
            onError="continueRegularOutput"),
        code("Préparer le bilan", [660, 100], JS_PREPARER_HEBDO),
        claude_node("Claude commente", [880, 100]),
        code("Composer le bilan", [1100, 100], JS_COMPOSER_HEBDO.replace("__JS_MD__", JS_MD.strip())),
        email_node("Envoyer le bilan", [1320, 100], email),
    ]
    connections = links(
        ("Vendredi 22 h 30", "Paramètres", 0),
        ("Test manuel", "Paramètres", 0),
        ("Paramètres", "Lire la performance", 0),
        ("Lire la performance", "Préparer le bilan", 0),
        ("Préparer le bilan", "Claude commente", 0),
        ("Claude commente", "Composer le bilan", 0),
        ("Composer le bilan", "Envoyer le bilan", 0),
    )
    return {"id": WEEKLY_ID, "name": "Bot IA Forex — bilan de performance hebdo (simulation)", "nodes": nodes,
            "connections": connections, "settings": workflow_settings(error_workflow), "pinData": {}, "active": False}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", help="adresse qui reçoit les alertes (génère la version locale)")
    parser.add_argument("--url", default="http://host.docker.internal:8010", help="adresse de l'API vue depuis n8n")
    parser.add_argument("--error-workflow", help="id d'un workflow n8n d'alerte en cas d'échec")
    args = parser.parse_args()
    email = args.email or "ton.adresse@exemple.com"
    suffix = ".local.json" if args.email else ".json"
    for stem, builder in (("workflow_bot_forex", build), ("workflow_performance_hebdo", build_weekly)):
        target = HERE / (stem + suffix)
        workflow = builder(args.url, email, args.error_workflow)
        target.write_text(json.dumps(workflow, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Workflow écrit : {target}")  # noqa: T201 - script en ligne de commande


if __name__ == "__main__":
    main()
