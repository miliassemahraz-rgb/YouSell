"""Product positioning and manually tracked sales opportunities."""

import asyncio
import re
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Annotated, Literal

import sqlite3

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, HttpUrl, PositiveInt, StringConstraints

from sellbird.config import ConfigFileNotFoundError, load_config
from sellbird.integrations.mail_provider import NATIVE_PROVIDERS
from sellbird.models.conversation import Conversation
from sellbird.state import MAYBE_SENT_PREFIX, StateManager
from sellbird.product_prospecting import AUDIENCES, USE_CASES, normalized
from sellbird.workspace_home import current_home
from sellbird.youcraft_discovery import DiscoverySheet, build_discovery_prompt, discovery_reply_fields, parse_discovery_reply

router = APIRouter(prefix="/api/product-sales")
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Description = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
ActionText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)]
Stage = Literal["qualified", "demo", "trial", "proposal", "won", "lost"]


class Product(BaseModel):
    name: ShortText
    audience: ShortText
    promise: Description
    pricing: ShortText
    url: HttpUrl | None = None
    presentation_url: HttpUrl | None = None


class Opportunity(BaseModel):
    company: ShortText
    next_action: ActionText = ""


class SalesEvent(BaseModel):
    event_id: ShortText
    opportunity_id: PositiveInt
    stage: Literal["trial", "proposal", "won"]


class PilotPlan(BaseModel):
    process: ActionText = ""
    owner: ActionText = ""
    success_criterion: ActionText = ""
    decision_on: date | None = None


class PilotOutcome(BaseModel):
    observation: Description
    decision: Literal["pending", "proposal", "won", "lost"]


class NextActionUpdate(BaseModel):
    next_action: ActionText
    follow_up_on: date | None = None


class StageUpdate(BaseModel):
    stage: Stage


BriefText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1600)]
BriefOutput = Annotated[str, StringConstraints(max_length=12000)]


class SharedDemoPreparation(BaseModel):
    contact: BriefText = ""
    activity: BriefText = ""
    useCase: BriefText = ""
    current: BriefText = ""
    problem: BriefText = ""
    outcome: BriefText = ""
    criterion: BriefText = ""
    validated: BriefText = ""
    objections: BriefText = ""
    nextStep: BriefText = ""
    followUpDate: date | None = None
    prompt: BriefOutput = ""
    speech: BriefOutput = ""


class DemoPreparationUpdate(SharedDemoPreparation):
    revision: PositiveInt | None = None


class OpportunityContext(BaseModel):
    fact: Annotated[str, StringConstraints(max_length=400)] = ""
    use_case: Annotated[str, StringConstraints(max_length=800)] = ""
    source: HttpUrl | None = None
    domain: Annotated[str, StringConstraints(max_length=255)] = ""
    revision: PositiveInt | None = None


@contextmanager
def sales_db():
    folder = current_home().data_dir
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / "product-sales.db")
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS product (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    profile TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity (
                    id INTEGER PRIMARY KEY,
                    company TEXT NOT NULL,
                    next_action TEXT NOT NULL,
                    stage TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_demo_preparation (
                    opportunity_id INTEGER PRIMARY KEY,
                    preparation TEXT NOT NULL,
                    revision INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_research_context (
                    opportunity_id INTEGER PRIMARY KEY,
                    context TEXT NOT NULL,
                    revision INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_acquisition (
                    opportunity_id INTEGER PRIMARY KEY,
                    channel TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_acquisition_signal (
                    opportunity_id INTEGER PRIMARY KEY,
                    label TEXT NOT NULL,
                    url TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_milestone (
                    opportunity_id INTEGER NOT NULL,
                    milestone TEXT NOT NULL,
                    PRIMARY KEY (opportunity_id, milestone)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_source (
                    company_key TEXT PRIMARY KEY,
                    opportunity_id INTEGER NOT NULL UNIQUE,
                    last_stage TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS sales_event (
                    event_id TEXT PRIMARY KEY,
                    opportunity_id INTEGER NOT NULL,
                    stage TEXT NOT NULL,
                    applied INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_follow_up (
                    opportunity_id INTEGER PRIMARY KEY,
                    due_on TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_pilot (
                    opportunity_id INTEGER PRIMARY KEY,
                    plan TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_demo_brief (
                    opportunity_id INTEGER PRIMARY KEY,
                    brief TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_demo_contact (
                    opportunity_id INTEGER PRIMARY KEY,
                    prospect_id TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_market_context (
                    opportunity_id INTEGER PRIMARY KEY,
                    industry TEXT NOT NULL,
                    use_case TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_discovery (
                    opportunity_id INTEGER PRIMARY KEY,
                    answers TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS opportunity_pilot_outcome (
                    opportunity_id INTEGER PRIMARY KEY,
                    outcome TEXT NOT NULL
                )
            """)
            yield db
    finally:
        db.close()


def get_saved_product() -> Product | None:
    with sales_db() as db:
        row = db.execute("SELECT profile FROM product WHERE id = 1").fetchone()
    return Product.model_validate_json(row["profile"]) if row else None


@router.get("")
def overview():
    with sales_db() as db:
        product = db.execute("SELECT profile FROM product WHERE id = 1").fetchone()
        opportunities = db.execute("""
            SELECT o.*, f.due_on AS follow_up_on, pilot.plan AS pilot_plan, demo.brief AS demo_brief, contact.prospect_id IS NOT NULL AS recap_available,
                   discovery.answers AS discovery_answers, discovery.verified AS discovery_verified,
                   result.outcome AS pilot_outcome, COALESCE(acq.channel, '') AS acquisition_channel,
                   COALESCE(signal.label, '') AS acquisition_signal,
                   COALESCE(signal.url, '') AS acquisition_signal_url,
                   EXISTS(SELECT 1 FROM opportunity_milestone m WHERE m.opportunity_id=o.id AND m.milestone='booking') AS booking_confirmed,
                   EXISTS(SELECT 1 FROM opportunity_milestone m WHERE m.opportunity_id=o.id AND m.milestone='demo_held') AS demo_held,
                   EXISTS(SELECT 1 FROM opportunity_milestone m WHERE m.opportunity_id=o.id AND m.milestone='pilot_started') AS pilot_started,
                   prep.preparation AS demo_preparation, prep.revision AS demo_preparation_revision, research.context AS research_context
            FROM opportunity o
            LEFT JOIN opportunity_follow_up f ON f.opportunity_id = o.id
            LEFT JOIN opportunity_pilot pilot ON pilot.opportunity_id = o.id
            LEFT JOIN opportunity_demo_brief demo ON demo.opportunity_id = o.id
            LEFT JOIN opportunity_demo_contact contact ON contact.opportunity_id = o.id
            LEFT JOIN opportunity_discovery discovery ON discovery.opportunity_id = o.id
            LEFT JOIN opportunity_pilot_outcome result ON result.opportunity_id = o.id
            LEFT JOIN opportunity_demo_preparation prep ON prep.opportunity_id = o.id
            LEFT JOIN opportunity_research_context research ON research.opportunity_id = o.id
            LEFT JOIN opportunity_acquisition acq ON acq.opportunity_id = o.id
            LEFT JOIN opportunity_acquisition_signal signal ON signal.opportunity_id = o.id
            ORDER BY o.id DESC
        """).fetchall()
    return {
        "product": Product.model_validate_json(product["profile"]) if product else None,
        "opportunities": [
            {
                **dict(row),
                "pilot_plan": PilotPlan.model_validate_json(row["pilot_plan"]) if row["pilot_plan"] else None,
                "discovery_answers": DiscoverySheet.model_validate_json(row["discovery_answers"]) if row["discovery_answers"] else None,
                "research_context": OpportunityContext.model_validate_json(row["research_context"]) if row["research_context"] else None,
                "demo_preparation": SharedDemoPreparation.model_validate_json(row["demo_preparation"]) if row["demo_preparation"] else None,
                "pilot_outcome": PilotOutcome.model_validate_json(row["pilot_outcome"]) if row["pilot_outcome"] else None,
            }
            for row in opportunities
        ],
    }


@router.put("/opportunities/{opportunity_id}/demo-preparation")
def save_demo_preparation(opportunity_id: int, update: DemoPreparationUpdate):
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone():
            raise HTTPException(404, "Opportunité introuvable.")
        row = db.execute(
            "SELECT revision FROM opportunity_demo_preparation WHERE opportunity_id = ?", (opportunity_id,),
        ).fetchone()
        revision = row["revision"] if row else None
        if update.revision != revision:
            raise HTTPException(409, "Cette fiche a changé depuis son ouverture. Rouvrez-la avant de modifier la version partagée.")
        next_revision = (revision or 0) + 1
        db.execute("""
            INSERT INTO opportunity_demo_preparation (opportunity_id, preparation, revision)
            VALUES (?, ?, ?)
            ON CONFLICT(opportunity_id) DO UPDATE SET
                preparation = excluded.preparation, revision = excluded.revision
        """, (opportunity_id, update.model_dump_json(exclude={"revision"}), next_revision))
    return {"success": True, "revision": next_revision}


@router.put("/opportunities/{opportunity_id}/research-context")
def save_research_context(opportunity_id: int, update: OpportunityContext):
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone():
            raise HTTPException(404, "Opportunité introuvable.")
        row = db.execute(
            "SELECT revision FROM opportunity_research_context WHERE opportunity_id = ?", (opportunity_id,),
        ).fetchone()
        revision = row["revision"] if row else None
        if update.revision != revision:
            raise HTTPException(409, "Ce contexte a changé. Actualisez l’opportunité avant de l’enregistrer.")
        saved = update.model_copy(update={"revision": (revision or 0) + 1})
        db.execute("""
            INSERT INTO opportunity_research_context VALUES (?, ?, ?)
            ON CONFLICT(opportunity_id) DO UPDATE SET context = excluded.context, revision = excluded.revision
        """, (opportunity_id, saved.model_dump_json(), saved.revision))
    return {"success": True, "context": saved}


@router.put("/product")
def save_product(product: Product):
    with sales_db() as db:
        db.execute("""
            INSERT INTO product (id, profile) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET profile = excluded.profile
        """, (product.model_dump_json(),))
    return {"success": True, "presentation_url": product.presentation_url}


@router.post("/opportunities", status_code=201)
def create_opportunity(opportunity: Opportunity):
    with sales_db() as db:
        opportunity_id = _create_opportunity_in(db, opportunity.company, opportunity.next_action)
    return {"id": opportunity_id}


def _create_opportunity_in(db: sqlite3.Connection, company: str, next_action: str) -> int:
    return db.execute("""
        INSERT INTO opportunity (company, next_action, stage)
        VALUES (?, ?, 'qualified')
    """, (company, next_action)).lastrowid


class QualifiedCompany(BaseModel):
    company: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    next_action: ActionText = ""
    industry: ActionText = ""
    use_case: ActionText = ""
    research_context: OpportunityContext | None = None
    acquisition_channel: Literal["internet", "salesforce"] | None = None
    signal_label: ActionText = ""
    signal_url: HttpUrl | None = None


@router.post("/opportunities/from-search")
def qualify_company(candidate: QualifiedCompany):
    """Keep retries and duplicate contacts from creating duplicate opportunities."""
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        company_key = " ".join(candidate.company.casefold().split())
        for opportunity in db.execute("SELECT id, company FROM opportunity ORDER BY id DESC"):
            if " ".join(opportunity["company"].casefold().split()) == company_key:
                return {"id": opportunity["id"], "created": False, "context_saved": False}
        next_action = candidate.next_action or "Vérifier le besoin métier avant de proposer une démo"
        created = _create_opportunity_in(db, candidate.company, next_action)
        if candidate.industry or candidate.use_case:
            db.execute(
                "INSERT INTO opportunity_market_context VALUES (?, ?, ?)",
                (created, candidate.industry, candidate.use_case),
            )
        if candidate.acquisition_channel:
            db.execute("INSERT INTO opportunity_acquisition VALUES (?, ?)", (created, candidate.acquisition_channel))
        if candidate.signal_label and candidate.signal_url:
            db.execute("INSERT INTO opportunity_acquisition_signal VALUES (?, ?, ?)",
                       (created, candidate.signal_label, str(candidate.signal_url)))
        context = candidate.research_context
        if context is not None:
            saved = context.model_copy(update={"revision": 1})
            db.execute("""
                INSERT INTO opportunity_research_context (opportunity_id, context, revision)
                VALUES (?, ?, 1)
            """, (created, saved.model_dump_json()))
        return {"id": created, "created": True, "context_saved": context is not None}


@router.patch("/opportunities/{opportunity_id}")
def update_stage(opportunity_id: int, update: StageUpdate):
    with sales_db() as db:
        cursor = db.execute(
            "UPDATE opportunity SET stage = ? WHERE id = ?", (update.stage, opportunity_id)
        )
        if not cursor.rowcount:
            raise HTTPException(status_code=404, detail="Opportunité introuvable")
    return {"success": True}


@router.put("/opportunities/{opportunity_id}/next-action")
def update_next_action(opportunity_id: int, update: NextActionUpdate):
    with sales_db() as db:
        cursor = db.execute(
            "UPDATE opportunity SET next_action = ? WHERE id = ?",
            (update.next_action, opportunity_id),
        )
        if not cursor.rowcount:
            raise HTTPException(status_code=404, detail="Opportunité introuvable")
        if "follow_up_on" in update.model_fields_set:
            if update.follow_up_on is None:
                db.execute("DELETE FROM opportunity_follow_up WHERE opportunity_id = ?", (opportunity_id,))
            else:
                db.execute("""
                    INSERT INTO opportunity_follow_up (opportunity_id, due_on) VALUES (?, ?)
                    ON CONFLICT(opportunity_id) DO UPDATE SET due_on = excluded.due_on
                """, (opportunity_id, update.follow_up_on.isoformat()))
        due = db.execute(
            "SELECT due_on FROM opportunity_follow_up WHERE opportunity_id = ?", (opportunity_id,),
        ).fetchone()
    return {"success": True, "next_action": update.next_action, "follow_up_on": due["due_on"] if due else None}


# A booked meeting is a scheduled demo, never evidence of a won sale.
_SIGNAL_STAGES = {"meeting_booked": "demo", "proposal": "proposal", "won": "won"}
_STAGE_ORDER = {name: rank for rank, name in enumerate(("qualified", "demo", "trial", "proposal", "won"))}
_NEXT_ACTION = {
    "qualified": "Proposer une démo sur le cas d’usage du prospect",
    "demo": "Préparer la démo sur le cas d’usage du prospect",
    "trial": "Suivre le pilote et ses critères de réussite",
    "proposal": "Suivre la proposition commerciale",
    "won": "",
}


async def sync_product_sales(state, product_name: str):
    profile = await asyncio.to_thread(get_saved_product)
    if profile is None or profile.name.casefold() != product_name.strip().casefold():
        return
    is_youcraft = product_name.strip().casefold() == "youcraft"
    signals = await state.product_sales_signals()
    companies = {}
    for signal in signals:
        company = signal["company"]
        key = signal["company_id"] or "name:" + " ".join(company.casefold().split())
        stage = _SIGNAL_STAGES.get(signal["stage"], "qualified")
        previous = companies.get(key)
        if previous:
            stage = max(stage, previous[1], key=_STAGE_ORDER.__getitem__)
        brief = previous[2] if previous else None
        if brief is None and signal["positive_thread"] is not None and is_youcraft:
            brief = _youcraft_demo_brief(signal)
        recipient = previous[3] if previous else None
        if recipient is None and ((brief and signal["positive_thread"] is not None) or signal["stage"] == "meeting_booked"):
            recipient = signal["prospect_id"]
        discovery = previous[4] if previous else None
        if discovery is None and is_youcraft and signal["positive_thread"]:
            thread = Conversation.thread_from_json(signal["positive_thread"])
            for message in reversed(thread):
                if message.sender == "prospect":
                    discovery = parse_discovery_reply(message.content)
                    if discovery:
                        break
        booked = signal["stage"] == "meeting_booked" or bool(previous and previous[5])
        companies[key] = (company.strip(), stage, brief, recipient, discovery, booked)
    if companies:
        await asyncio.to_thread(_sync_companies, companies)


_DEMO_FOCUS = {
    "Finance": (("achats", "factures", "budget"), "Qui valide selon le montant, et comment retrouver une décision ?"),
    "RH": (("onboarding", "integration des recrues"), "Quelles étapes et quels responsables faut-il coordonner ?"),
    "Opérations": (("incidents", "maintenance", "interventions"), "Comment attribuez-vous un incident et suivez-vous sa résolution ?"),
    "DSI": (("droits d'acces", "securite", "gouvernance"), "Quels rôles et niveaux d’accès la DSI doit-elle valider ?"),
}


def _youcraft_demo_brief(signal):
    thread = Conversation.thread_from_json(signal["positive_thread"])
    reply = next((message.content for message in reversed(thread) if message.sender == "prospect"), "")
    audience = next((
        label
        for field in (reply, signal["title"], signal["industry"])
        for label, words in AUDIENCES.items()
        if any(re.search(r"\b" + re.escape(word) + r"\b", normalized(field)) for word in (*words, *_DEMO_FOCUS[label][0]))
    ), None)
    use_case = USE_CASES.get(audience, "Une application de suivi des demandes internes et de leurs validations.")
    if audience == "Finance" and re.search(r"\bfactures?\b", normalized(reply)):
        use_case = "Circuit de validation des factures fournisseurs avec attribution et historique des décisions."
    question = _DEMO_FOCUS[audience][1] if audience else "Quel processus aimeriez-vous simplifier en priorité ?"
    greeting = f"Bonjour {signal['first_name']}, merci pour votre intérêt." if signal["first_name"] else "Merci pour votre intérêt."
    context = " · ".join(filter(None, (signal["title"], signal["industry"], signal["domain"])))
    return "\n\n".join(filter(None, [
        f"Démo YouCraft — {signal['company']}",
        f"Contexte : {context}" if context else "",
        f"Activité relevée : {signal['activity'][:450]}" if signal["activity"] else "",
        f"Extrait de la réponse : « {' '.join(reply.split())[:600]} »" if reply else "",
        f"Ouverture : {greeting} {question}",
        f"Cas d’usage à valider : {use_case}",
        "Argumentaire : Partons d’un seul processus. YouCraft permet de le transformer en application métier "
        "et de rendre visibles les demandes, les responsabilités et les décisions. Vérifions ensemble si ce "
        "parcours correspond à votre façon de travailler.",
        "Démo : 1. Créer un dossier avec des données fictives. 2. Le traiter avec un deuxième rôle et montrer "
        "ses droits d’accès. 3. Vérifier le statut, l’historique et le résultat.",
        "Conclusion : Si ce scénario vous paraît utile, quel processus choisir pour un pilote et quel résultat "
        "vous ferait décider de poursuivre ?",
    ]))


def _sync_companies(companies):
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        for key, (company, stage, brief, recipient, discovery, booked) in companies.items():
            source = db.execute(
                "SELECT opportunity_id, last_stage FROM opportunity_source WHERE company_key = ?",
                (key,),
            ).fetchone()
            if source is None:
                # Reuse an existing manually entered opportunity for this company.
                entry = db.execute("""
                    SELECT id FROM opportunity
                    WHERE LOWER(TRIM(company)) = LOWER(?)
                      AND id NOT IN (SELECT opportunity_id FROM opportunity_source)
                    ORDER BY id DESC LIMIT 1
                """, (company,)).fetchone()
                if entry:
                    opportunity_id = entry["id"]
                    db.execute(
                        "UPDATE opportunity SET stage = ? WHERE id = ? AND stage = 'qualified'",
                        (stage, opportunity_id),
                    )
                else:
                    opportunity_id = db.execute("""
                        INSERT INTO opportunity (company, stage, next_action) VALUES (?, ?, ?)
                    """, (company, stage, _NEXT_ACTION[stage])).lastrowid
                    delay = {"qualified": 2, "proposal": 3}.get(stage)
                    if delay is not None:
                        due_on = date.today() + timedelta(days=delay)
                        db.execute(
                            "INSERT INTO opportunity_follow_up (opportunity_id, due_on) VALUES (?, ?)",
                            (opportunity_id, due_on.isoformat()),
                        )
                db.execute("INSERT INTO opportunity_source VALUES (?, ?, ?)", (key, opportunity_id, stage))
            else:
                opportunity_id = source["opportunity_id"]
            if booked:
                db.execute("INSERT OR IGNORE INTO opportunity_milestone VALUES (?, 'booking')", (opportunity_id,))
            if brief:
                db.execute("""
                    INSERT INTO opportunity_demo_brief (opportunity_id, brief) VALUES (?, ?)
                    ON CONFLICT(opportunity_id) DO UPDATE SET brief = excluded.brief
                    WHERE opportunity_demo_brief.brief <> excluded.brief
                """, (opportunity_id, brief))
            if recipient:
                db.execute("""
                    INSERT INTO opportunity_demo_contact (opportunity_id, prospect_id) VALUES (?, ?)
                    ON CONFLICT(opportunity_id) DO UPDATE SET prospect_id = excluded.prospect_id
                    WHERE opportunity_demo_contact.prospect_id <> excluded.prospect_id
                """, (opportunity_id, recipient))
            if discovery:
                past_answers = discovery.model_dump_json()
                db.execute("""
                    INSERT INTO opportunity_discovery (opportunity_id, answers, verified)
                    VALUES (?, ?, 0)
                    ON CONFLICT(opportunity_id) DO UPDATE SET answers = excluded.answers
                    WHERE opportunity_discovery.verified = 0 AND opportunity_discovery.answers <> excluded.answers
                """, (opportunity_id, past_answers))
            if source is None:
                continue
            previous = source["last_stage"]
            if _STAGE_ORDER[stage] <= _STAGE_ORDER[previous]:
                continue
            db.execute("""
                UPDATE opportunity
                SET stage = ?,
                    next_action = CASE WHEN next_action = ? THEN ? ELSE next_action END
                WHERE id = ? AND stage = ?
            """, (stage, _NEXT_ACTION[previous], _NEXT_ACTION[stage], source["opportunity_id"], previous))
            db.execute("UPDATE opportunity_source SET last_stage = ? WHERE company_key = ?", (stage, key))


class MilestoneUpdate(BaseModel):
    milestone: Literal["demo_held", "pilot_started"]


@router.post("/opportunities/{opportunity_id}/milestones")
def record_opportunity_milestone(opportunity_id: int, update: MilestoneUpdate):
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone():
            raise HTTPException(404, "Opportunité introuvable.")
        db.execute("INSERT OR IGNORE INTO opportunity_milestone VALUES (?, ?)", (opportunity_id, update.milestone))
    return {"success": True}


@router.post("/events")
def record_sales_event(event: SalesEvent):
    """Accept a milestone from a trusted local integration."""
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT opportunity_id, stage, applied FROM sales_event WHERE event_id = ?",
            (event.event_id,),
        ).fetchone()
        if previous:
            if (previous["opportunity_id"], previous["stage"]) != (event.opportunity_id, event.stage):
                raise HTTPException(status_code=409, detail="Identifiant d’événement déjà utilisé")
            return {"applied": bool(previous["applied"]), "duplicate": True}

        opportunity = db.execute(
            "SELECT stage FROM opportunity WHERE id = ?", (event.opportunity_id,),
        ).fetchone()
        if opportunity is None:
            raise HTTPException(status_code=404, detail="Opportunité introuvable")
        old_stage = opportunity["stage"]
        applied = old_stage != "lost" and _STAGE_ORDER[event.stage] > _STAGE_ORDER[old_stage]
        if applied:
            if event.stage == "trial":
                db.execute("INSERT OR IGNORE INTO opportunity_milestone VALUES (?, 'pilot_started')", (event.opportunity_id,))
            db.execute("""
                UPDATE opportunity
                SET stage = ?,
                    next_action = CASE WHEN next_action IN ('', ?) THEN ? ELSE next_action END
                WHERE id = ?
            """, (event.stage, _NEXT_ACTION[old_stage], _NEXT_ACTION[event.stage], event.opportunity_id))
            db.execute(
                "UPDATE opportunity_source SET last_stage = ? WHERE opportunity_id = ?",
                (event.stage, event.opportunity_id),
            )
        db.execute(
            "INSERT INTO sales_event (event_id, opportunity_id, stage, applied) VALUES (?, ?, ?, ?)",
            (event.event_id, event.opportunity_id, event.stage, applied),
        )
    return {"applied": applied, "duplicate": False}


@router.put("/opportunities/{opportunity_id}/pilot-plan")
def save_pilot_plan(opportunity_id: int, plan: PilotPlan):
    with sales_db() as db:
        cursor = db.execute("""
            INSERT INTO opportunity_pilot (opportunity_id, plan)
            SELECT id, ? FROM opportunity WHERE id = ?
            ON CONFLICT(opportunity_id) DO UPDATE SET plan = excluded.plan
        """, (plan.model_dump_json(), opportunity_id))
        if not cursor.rowcount:
            raise HTTPException(status_code=404, detail="Opportunité introuvable")
    return {"success": True, "pilot_plan": plan}


@router.put("/opportunities/{opportunity_id}/pilot-outcome")
def save_pilot_outcome(opportunity_id: int, outcome: PilotOutcome):
    with sales_db() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT stage FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone()
        if not existing:
            raise HTTPException(404, "Opportunité introuvable")
        stage = existing["stage"]
        if outcome.decision != "pending":
            if stage in {"won", "lost"} and stage != outcome.decision:
                raise HTTPException(409, "Modifiez d’abord l’étape si vous souhaitez rouvrir ce dossier.")
            stage = outcome.decision
            db.execute("UPDATE opportunity SET stage = ? WHERE id = ?", (stage, opportunity_id))
        db.execute("""
            INSERT INTO opportunity_pilot_outcome (opportunity_id, outcome) VALUES (?, ?)
            ON CONFLICT(opportunity_id) DO UPDATE SET outcome = excluded.outcome
        """, (opportunity_id, outcome.model_dump_json()))
    return {"success": True, "pilot_outcome": outcome, "stage": stage}


class DemoRecap(BaseModel):
    to_email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=320)]
    subject: ShortText
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]


def _demo_prospect_id(opportunity_id: int) -> str | None:
    with sales_db() as db:
        row = db.execute(
            "SELECT prospect_id FROM opportunity_demo_contact WHERE opportunity_id = ?", (opportunity_id,),
        ).fetchone()
    return row["prospect_id"] if row else None


@router.get("/mail-failures")
async def list_demo_mail_failures():
    state = StateManager(current_home().db_path)
    await state.init_db()
    failures = []
    for mail in await state.failed_demo_mails():
        prefix, _, raw_id = mail["key"].partition(":")
        if raw_id.isdecimal():
            failures.append({
                "opportunity_id": int(raw_id),
                "kind": {"product-first":"intro", "product-demo-booking":"booking"}.get(prefix, "recap"),
                "subject": mail["subject"],
                "reason": mail["reason"],
            })
    queued = await state.queued_booking_opportunity_ids()
    with sales_db() as db:
        booked = db.execute("""
            SELECT m.opportunity_id FROM opportunity_milestone m
            JOIN opportunity_demo_contact c ON c.opportunity_id = m.opportunity_id
            JOIN opportunity o ON o.id = m.opportunity_id
            WHERE m.milestone = 'booking' AND o.stage NOT IN ('won', 'lost')
        """).fetchall()
    return {"failures": failures, "booking_pending": [
        row["opportunity_id"] for row in booked if row["opportunity_id"] not in queued
    ]}


@router.post("/opportunities/{opportunity_id}/intro-email")
async def approve_opportunity_intro(opportunity_id: int, message: DemoRecap):
    with sales_db() as db:
        opportunity = db.execute("SELECT company, stage FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone()
    if not opportunity:
        raise HTTPException(404, "Opportunité introuvable.")
    state = StateManager(current_home().db_path)
    await state.init_db()
    prospect = await state.get_prospect_by_email(message.to_email)
    company_key = lambda name: " ".join(name.casefold().split())
    if (opportunity["stage"] != "qualified" or not prospect or prospect.status not in {"new", "queued"}
            or company_key(prospect.company) != company_key(opportunity["company"])
            or prospect.email_status != "verified" or await state.is_suppressed(message.to_email)):
        raise HTTPException(409, "Utilisez un contact vérifié de cette entreprise, encore éligible à un premier envoi.")
    try:
        email = load_config().channels.email
    except ConfigFileNotFoundError:
        raise HTTPException(409, "Configurez d’abord Sellbird.") from None
    if not email.enabled or email.provider not in NATIVE_PROVIDERS:
        raise HTTPException(409, "Activez une boîte Gmail, Microsoft ou SMTP dans Sellbird.")
    item_id, created = await state.queue_opportunity_intro(
        opportunity_id, prospect, message.subject, message.body, email.provider
    )
    return {"success": True, "id": item_id, "created": created}


@router.get("/opportunities/{opportunity_id}/mail-history")
async def opportunity_mail_history(opportunity_id: int):
    with sales_db() as db:
        exists = db.execute("SELECT 1 FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone()
    if not exists:
        raise HTTPException(404, "Opportunité introuvable.")
    state = StateManager(current_home().db_path)
    await state.init_db()
    prospect_id = await asyncio.to_thread(_demo_prospect_id, opportunity_id)
    outgoing, threads, meeting = await state.opportunity_mail_history(opportunity_id, prospect_id)
    messages = []
    for row in outgoing:
        mail = dict(row)
        retryable = bool(mail["status"] == "failed" and mail["no_sent_at"] and mail["no_message_id"]
                         and mail["error"] and not mail["error"].startswith(MAYBE_SENT_PREFIX))
        messages.append({**mail, "retryable":retryable})
    incoming = []
    for row in threads:
        incoming.extend(message for message in Conversation.thread_from_json(row["thread_json"])
                        if message.sender == "prospect")
    incoming.sort(key=lambda message: message.timestamp.isoformat(), reverse=True)
    reply = next((message for message in incoming if discovery_reply_fields(message.content)), None)
    fields = discovery_reply_fields(reply.content) if reply else {}
    return {"outgoing": messages, "incoming": incoming[:5],
            "questionnaire_reply": reply, "questionnaire_fields": fields,
            "meeting": dict(meeting) if meeting else None}


@router.post("/opportunities/{opportunity_id}/mail-history/{item_id}/review")
async def return_failed_mail_to_review(opportunity_id: int, item_id: str):
    state = StateManager(current_home().db_path)
    if not await state.return_known_failed_mail_to_review(opportunity_id,item_id):
        raise HTTPException(409, "Ce message a déjà été envoyé ou son expédition reste incertaine.")
    return {"success": True}


@router.get("/opportunities/{opportunity_id}/demo-recap")
async def demo_recap_recipient(opportunity_id: int):
    return await _demo_mail_recipient(opportunity_id)


@router.get("/opportunities/{opportunity_id}/booking-email")
async def demo_booking_recipient(opportunity_id: int):
    return await _demo_mail_recipient(opportunity_id, booking=True)


async def _demo_mail_recipient(opportunity_id: int, *, booking: bool = False):
    state = StateManager(current_home().db_path)
    prospect_id = await asyncio.to_thread(_demo_prospect_id, opportunity_id)
    prospect = await state.get_prospect(prospect_id) if prospect_id else None
    if not prospect or not prospect.email or prospect.status in {"lost", "opted_out"}:
        raise HTTPException(409, "Aucun destinataire disponible pour ce suivi.")
    delivery = await state.demo_mail_delivery(opportunity_id, booking=booking)
    return {
        "email": prospect.email,
        "first_name": prospect.first_name,
        "outbox_status": delivery["status"] if delivery else None,
        "sent_at": delivery["sent_at"] if delivery else None,
    }


@router.post("/opportunities/{opportunity_id}/demo-recap")
async def confirm_demo_recap(opportunity_id: int, recap: DemoRecap):
    return await _queue_demo_mail(opportunity_id, recap)


@router.post("/opportunities/{opportunity_id}/booking-email")
async def confirm_demo_booking_email(opportunity_id: int, message: DemoRecap):
    return await _queue_demo_mail(opportunity_id, message, booking=True)


async def _queue_demo_mail(opportunity_id: int, recap: DemoRecap, *, booking: bool = False):
    state = StateManager(current_home().db_path)
    prospect_id = await asyncio.to_thread(_demo_prospect_id, opportunity_id)
    prospect = await state.get_prospect(prospect_id) if prospect_id else None
    if (not prospect or not prospect.email or prospect.status in {"lost", "opted_out"}
            or prospect.email != recap.to_email or await state.is_suppressed(prospect.email)):
        raise HTTPException(409, "Le destinataire du suivi a changé ou n’est plus joignable.")
    try:
        email = load_config().channels.email
    except ConfigFileNotFoundError:
        raise HTTPException(409, "Configurez d’abord Sellbird.") from None
    if not email.enabled or email.provider not in NATIVE_PROVIDERS:
        raise HTTPException(409, "Activez une boîte Gmail, Microsoft ou SMTP dans Sellbird.")
    item_id, created = await state.queue_demo_recap(
        opportunity_id, prospect, recap.subject, recap.body, email.provider, booking=booking,
    )
    return {"success": True, "id": item_id, "created": created}


@router.get("/opportunities/{opportunity_id}/presentation.pptx")
async def download_youcraft_deck(
    opportunity_id: int,
    kind: Literal["standard", "use-cases", "meeting"] = "standard",
):
    from sellbird.youcraft_deck import build_youcraft_deck

    with sales_db() as db:
        row = db.execute("""
            SELECT o.company, pilot.plan, demo.brief, contact.prospect_id, market.industry, market.use_case, discovery.answers, discovery.verified
            FROM opportunity o
            LEFT JOIN opportunity_pilot pilot ON pilot.opportunity_id = o.id
            LEFT JOIN opportunity_demo_brief demo ON demo.opportunity_id = o.id
            LEFT JOIN opportunity_demo_contact contact ON contact.opportunity_id = o.id
            LEFT JOIN opportunity_market_context market ON market.opportunity_id = o.id
            LEFT JOIN opportunity_discovery discovery ON discovery.opportunity_id = o.id
            WHERE o.id = ?
        """, (opportunity_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Opportunité introuvable")

    industry = row["industry"] or ""
    activity = ""
    if row["prospect_id"]:
        state = StateManager(current_home().db_path)
        prospect = await state.get_prospect(row["prospect_id"])
        if prospect:
            industry = prospect.industry or industry
            company = await state.get_company(prospect.company_id) if prospect.company_id else None
            if company:
                industry = company.industry or industry
                activity = company.description

    pilot = PilotPlan.model_validate_json(row["plan"]).model_dump(mode="json") if row["plan"] else {}
    prefix = "Cas d’usage à valider : "
    use_case = next((line[len(prefix):] for line in (row["brief"] or "").splitlines()
                     if line.startswith(prefix)), row["use_case"] or "")
    if kind != "standard" and not row["verified"]:
        raise HTTPException(409, "Validez d’abord la fiche client.")
    sheet = DiscoverySheet.model_validate_json(row["answers"]) if row["verified"] else None
    content = await asyncio.to_thread(
        build_youcraft_deck, row["company"], industry, activity, pilot.get("process") or use_case,
        pilot, kind=kind, discovery=sheet,
    )
    filename = f"YouCraft-{'demo' if kind == 'standard' else kind}-{opportunity_id}.pptx"
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.put("/opportunities/{opportunity_id}/discovery")
def verify_discovery_sheet(opportunity_id: int, sheet: DiscoverySheet):
    with sales_db() as db:
        cursor = db.execute("""
            INSERT INTO opportunity_discovery (opportunity_id, answers, verified)
            SELECT id, ?, 1 FROM opportunity WHERE id = ?
            ON CONFLICT(opportunity_id) DO UPDATE SET answers = excluded.answers, verified = 1
        """, (sheet.model_dump_json(), opportunity_id))
        if not cursor.rowcount:
            raise HTTPException(404, "Opportunité introuvable")
        company = db.execute("SELECT company FROM opportunity WHERE id = ?", (opportunity_id,)).fetchone()["company"]
    return {"success": True, "answers": sheet, "prompt": build_discovery_prompt(company, sheet)}


@router.get("/opportunities/{opportunity_id}/discovery/prompt")
def get_discovery_prompt(opportunity_id: int):
    with sales_db() as db:
        row = db.execute("""
            SELECT o.company, discovery.answers FROM opportunity o
            JOIN opportunity_discovery discovery ON discovery.opportunity_id = o.id
            WHERE o.id = ? AND discovery.verified = 1
        """, (opportunity_id,)).fetchone()
    if not row:
        raise HTTPException(409, "Validez d’abord la fiche client.")
    return {"prompt": build_discovery_prompt(row["company"], DiscoverySheet.model_validate_json(row["answers"]))}
