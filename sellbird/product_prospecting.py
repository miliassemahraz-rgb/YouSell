"""Rank Sellbird discoveries or Salesforce leads for YouCraft."""

import json
import os
import re
import unicodedata
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from fastapi import APIRouter, HTTPException, Query

from sellbird.state import StateManager
from sellbird.workspace_home import current_home
from sellbird.youcraft_markets import market_country, market_label, market_order

router = APIRouter(prefix="/api/product-sales/prospects")
SALESFORCE_QUERY = (
    "SELECT Id, Name, Company, Title, Industry, Website, Email, Description, Country FROM Lead "
    "WHERE IsConverted = false AND HasOptedOutOfEmail = false "
    "ORDER BY LastModifiedDate DESC LIMIT 2000"
)
QUERY_PATH = "/services/data/v61.0/query"
AUDIENCES = {
    "Finance": ("finance", "cfo", "comptabilite", "controle de gestion", "achats", "procurement"),
    "RH": ("rh", "human resources", "ressources humaines", "talent", "hr"),
    "Opérations": ("operations", "coo", "supply chain", "transformation", "maintenance", "production"),
    "DSI": ("dsi", "cio", "cto", "informatique", "it director", "it manager", "systemes d'information"),
}


USE_CASES = {
    "Finance": "Circuit de demandes d’achat avec seuils d’approbation et historique des décisions.",
    "RH": "Portail d’intégration qui attribue les tâches RH et suit les étapes à compléter.",
    "Opérations": "Application de suivi des incidents qui assigne les actions et alerte en cas de retard.",
    "DSI": "Portail de demandes d’applications internes avec qualification et validation des accès.",
}
SIGNAL_LABELS = {"HIRING_ROLE": "Recrutement repéré", "FUNDING_ROUND": "Levée de fonds repérée"}


def normalized(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold().replace("’", "'"))
                   if not unicodedata.combining(c))


def domain_of(value: str) -> str:
    try:
        host = urlsplit(value if "://" in value else "//" + value).hostname
    except ValueError:
        return ""
    return (host or "").lower().rstrip(".").removeprefix("www.")


def _terms_pattern(terms) -> re.Pattern:
    return re.compile(r"\b(?:" + "|".join(map(re.escape, terms)) + r")\b")


_ROLE_PATTERNS = {label: _terms_pattern(terms) for label, terms in AUDIENCES.items()}
_PROCESS_PATTERNS = {
    "Finance": _terms_pattern(("factures", "demandes d'achat", "achats", "accounts payable", "procurement")),
    "RH": _terms_pattern(("onboarding", "recrutement", "gestion des conges", "gestion du personnel")),
    "Opérations": _terms_pattern(("maintenance", "gestion des incidents", "suivi des interventions", "supply chain")),
    "DSI": _terms_pattern(("automatisation", "digitalisation", "low code", "gestion des acces", "workflow")),
}
_DECISION_ROLE = _terms_pattern((
    "directeur", "directrice", "direction", "responsable", "head", "director", "manager",
    "cfo", "cio", "cto", "coo", "dsi", "vp",
))
_PERSONAL_DOMAINS = {"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "orange.fr"}


def rank_candidates(rows, sector: str, domain: str, market: str = "all"):
    ranked = []
    terms = normalized(sector).split()
    for raw in rows:
        row = dict(raw)
        country = market_country(row.get("location") or "", country=row.get("country") or "")
        if not country or (market == "france" and country != "FR") or (
            market == "canada" and country != "CA"
        ) or (market == "europe" and country in {"FR", "CA"}):
            continue
        website_host = domain_of(row["website"])
        email_host = row["email"].rpartition("@")[2].lower()
        host = website_host or (email_host if email_host not in _PERSONAL_DOMAINS else "")
        if domain and host != domain and not host.endswith("." + domain):
            continue
        industry = normalized(row["industry"])
        if terms and not all(term in industry for term in terms):
            continue
        title = normalized(row["title"])
        role = [label for label, pattern in _ROLE_PATTERNS.items() if pattern.search(title)]
        sector_match = [label for label, pattern in _ROLE_PATTERNS.items() if pattern.search(industry)]
        activity = normalized(row.get("activity") or "")
        process = [label for label, pattern in _PROCESS_PATTERNS.items() if pattern.search(activity)]
        reasons = list(dict.fromkeys(role + process + sector_match))
        if not reasons:
            continue

        signal = json.loads(row["buying_signal"]) if row.get("buying_signal") else None
        primary = reasons[0]
        documented_process = primary in process
        relevant_signal = False
        if signal:
            signal["label"] = SIGNAL_LABELS[signal["code"]]
            detail = normalized(signal.get("detail") or "")
            relevant_signal = signal["code"] == "HIRING_ROLE" and bool(
                _PROCESS_PATTERNS[primary].search(detail) or _ROLE_PATTERNS[primary].search(detail)
            )
        decision_role = bool(role and _DECISION_ROLE.search(title))
        score = (40 if role else 0) + (25 if documented_process else 0)
        score += (15 if decision_role else 0) + (15 if relevant_signal else 0)
        score += 5 if website_host else 0
        score += 4 if signal and not relevant_signal else 0
        priority = (
            "Prioritaire" if role and (documented_process or relevant_signal)
            else "À qualifier" if role or documented_process else "Exploratoire"
        )
        evidence = [
            label for matches, label in (
                (role, "Fonction cible identifiée"),
                (decision_role, "Rôle d’encadrement déclaré"),
                (documented_process, "Processus repéré dans l’activité"),
                (relevant_signal, "Recrutement lié au cas d’usage"),
                (signal and not relevant_signal, "Signal de contexte à vérifier"),
            ) if matches
        ]
        ranked.append({
            "company": row["company"], "name": row["name"], "title": row["title"],
            "industry": row["industry"], "domain": host, "reasons": reasons,
            "relevance": min(score, 100), "signal": signal, "use_case": USE_CASES[primary],
            "priority": priority, "evidence": evidence,
            "country": market_label(country), "market_order": market_order(country),
            "company_key": row.get("company_id") or (host or normalized(row["company"])),
        })
    order = {"Prioritaire": 0, "À qualifier": 1, "Exploratoire": 2}
    ranked.sort(key=lambda row: (order[row["priority"]], row["market_order"], -row["relevance"], normalized(row["company"])))
    seen = set()
    results = []
    for row in ranked:
        key = row.pop("company_key")
        row.pop("market_order")
        if key not in seen:
            results.append(row)
            seen.add(key)
    return results


async def salesforce_candidates():
    env = dotenv_values(current_home().env_file)
    url = os.environ.get("SELLBIRD_SALESFORCE_URL") or env.get("SELLBIRD_SALESFORCE_URL") or ""
    token = os.environ.get("SELLBIRD_SALESFORCE_TOKEN") or env.get("SELLBIRD_SALESFORCE_TOKEN")
    if not url or not token:
        raise HTTPException(503, "Configurez l’accès Salesforce en lecture seule dans Sellbird.")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        raise HTTPException(503, "Adresse d’instance Salesforce invalide.") from None
    if (parsed.scheme != "https" or not parsed.host.endswith(".salesforce.com")
            or parsed.userinfo or parsed.port or parsed.path != "/" or parsed.query or parsed.fragment):
        raise HTTPException(503, "Adresse d’instance Salesforce invalide.")
    rows = []
    path, params = QUERY_PATH, {"q": SALESFORCE_QUERY}
    try:
        async with httpx.AsyncClient(base_url=parsed, headers={"Authorization": f"Bearer {token}"}, timeout=15) as client:
            for _ in range(20):
                response = await client.get(path, params=params)
                response.raise_for_status()
                batch = response.json()
                for lead in batch["records"]:
                    rows.append({key: str(lead.get(field) or "") for key, field in {
                        "company": "Company", "name": "Name", "email": "Email",
                        "title": "Title", "industry": "Industry", "website": "Website", "activity": "Description", "country": "Country",
                    }.items()})
                if batch["done"] or len(rows) >= 2000:
                    return rows[:2000]
                path, params = batch["nextRecordsUrl"], None
                if not re.fullmatch(QUERY_PATH + r"/[A-Za-z0-9_-]+", path):
                    break
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        pass
    raise HTTPException(502, "Impossible de lire les prospects Salesforce. Vérifiez l’accès et les champs autorisés.")


@router.get("")
async def find_product_prospects(
    source: Literal["internet", "salesforce"],
    sector: Annotated[str, Query(max_length=100)] = "",
    domain: Annotated[str, Query(max_length=255)] = "",
    priority_only: bool = False,
    market: Literal["all", "france", "canada", "europe"] = "all",
):
    host = domain_of(domain.strip())
    if domain.strip() and not host:
        raise HTTPException(422, "Domaine web invalide.")
    if source == "salesforce":
        rows = await salesforce_candidates()
    else:
        state = StateManager(current_home().db_path)
        await state.init_db()
        rows = await state.product_prospect_candidates()
    ranked = rank_candidates(rows, sector, host, market)
    if priority_only:
        ranked = [result for result in ranked if result["priority"] == "Prioritaire"]
    return {"results": ranked[:50], "matched": len(ranked), "examined": len(rows)}
