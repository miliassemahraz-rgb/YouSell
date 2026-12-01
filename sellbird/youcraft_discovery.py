"""YouCraft's reply-by-email questionnaire and reviewable answers."""

import re
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, StringConstraints, ValidationError

DEMO_INVITATION = "Souhaitez-vous que je vous montre ce parcours lors d’une courte démo ?"

QUESTIONNAIRE = (
    "Pour préparer une démo utile, pouvez-vous répondre en complétant cette fiche courte ? "
    "Quelques mots suffisent, sans données confidentielles.\n"
    "Activité :\nProcessus :\nRésultat attendu :\nContraintes (facultatif) :"
)

Answer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
OptionalAnswer = Annotated[str, StringConstraints(strip_whitespace=True, max_length=400)]


class DiscoverySheet(BaseModel):
    activity: Answer
    process: Answer
    outcome: Answer
    constraints: OptionalAnswer = ""


_FIELDS = {
    "activité": "activity",
    "processus": "process",
    "résultat attendu": "outcome",
    "contraintes (facultatif)": "constraints",
    "contraintes": "constraints",
}
_QUOTE = re.compile(r"^(?:>|-{2,}\s*(?:message|original)|on .+ wrote:|le .+ a écrit\s*:)", re.I)


def discovery_reply_fields(text: str) -> dict[str, str]:
    """Read filled labels, ignoring quoted originals and blank placeholders."""
    answers = {}
    ambiguous = set()
    for line in text.splitlines():
        line = line.strip()
        if _QUOTE.match(line):
            break
        label, separator, value = line.partition(":")
        key = _FIELDS.get(label.strip().casefold())
        value = value.strip()
        if separator and key and value:
            if key in answers and answers[key] != value:
                ambiguous.add(key)
            answers.setdefault(key, value)
    return {key: value for key, value in answers.items() if key not in ambiguous}


def parse_discovery_reply(text: str) -> DiscoverySheet | None:
    try:
        return DiscoverySheet.model_validate(discovery_reply_fields(text))
    except ValidationError:
        return None


def build_discovery_prompt(company: str, sheet: DiscoverySheet) -> str:
    return "\n".join([
        f"Crée une application de démonstration YouCraft en français pour {company}.",
        f"Activité : {sheet.activity}",
        f"Processus à tester : {sheet.process}",
        f"Résultat attendu : {sheet.outcome}",
        f"Contraintes à respecter : {sheet.constraints}" if sheet.constraints else
        "Contraintes : demander confirmation des accès, des intégrations et de l’hébergement.",
        "",
        "Propose les rôles, leurs permissions et les écrans nécessaires. Construis un parcours en trois étapes : "
        "saisir un dossier, le traiter avec un autre rôle, puis contrôler le résultat attendu.",
        "Utilise des données fictives et simule les intégrations. Indique ce qui reste à valider avec le client.",
    ])


def _mail_field(value: str) -> str:
    """Keep the reply focused on short business descriptions."""
    line = " ".join(value.split())
    if re.search(r"https?[:/]|www\.|[@<>{}]|[\w-]+\.(?:com|fr|net|org|io|tech)\b", line, re.I):
        return ""
    if len(line) > 140:
        return line[:140].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    return line


def build_discovery_demo_email(sheet: DiscoverySheet) -> str:
    """Draft a miniature demo without claiming an application already exists."""
    process = _mail_field(sheet.process)
    outcome = _mail_field(sheet.outcome)
    constraints = _mail_field(sheet.constraints)
    if re.search(r"\bfactures?\b", sheet.process, re.I):
        scenario = [
            "D’abord, un collaborateur ajoute une facture fictive avec le fournisseur et le montant.",
            "Ensuite, la personne chargée de la validation reçoit le dossier et rend sa décision.",
            "Enfin, l’équipe retrouve le statut et l’historique des décisions dans une seule vue.",
        ]
    elif re.search(r"\bachats?\b", sheet.process, re.I):
        scenario = [
            "D’abord, un demandeur renseigne un achat fictif et son montant.",
            "Ensuite, le circuit attribue la demande au valideur prévu pour ce montant.",
            "Enfin, l’équipe consulte les demandes en attente et l’historique des décisions.",
        ]
    elif re.search(r"\bonboarding\b|intégration des (?:recrues|salariés)", sheet.process, re.I):
        scenario = [
            "D’abord, l’équipe crée un dossier fictif pour une arrivée.",
            "Ensuite, les tâches sont réparties entre les responsables métier.",
            "Enfin, une vue de suivi montre les étapes terminées et celles à compléter.",
        ]
    else:
        scenario = [
            "D’abord, l’équipe saisit un dossier fictif avec les informations nécessaires.",
            "Ensuite, la personne qui traite le dossier le reçoit et enregistre sa décision.",
            "Enfin, l’équipe vérifie le statut, le résultat et la trace des étapes.",
        ]
    intro = f"Sur le processus « {process} », voici ce que nous pourrions montrer dans YouCraft." if process else (
        "Voici comment nous pourrions illustrer votre processus dans YouCraft."
    )
    return "\n\n".join(filter(None, [
        "Bonjour,",
        "Merci pour votre fiche. " + intro,
        " ".join(scenario),
        f"Nous pourrions ainsi vérifier le résultat attendu : {outcome}." if outcome else "",
        f"Point à valider ensemble : {constraints}." if constraints else "",
        DEMO_INVITATION,
    ]))


_DEMO_ACCEPTANCE = re.compile(
    r"\b(?:(?:je (?:souhaite|veux bien)|nous (?:souhaitons|voulons bien)) (?:une |voir la )démo"
    r"|pouvez-vous (?:m[’']|nous )envoyer (?:le lien|vos disponibilités)"
    r"|(?:réserver|planifier|organiser) (?:une démo|un créneau|un rendez-vous))\b", re.I,
)
_SHORT_ACCEPTANCE = re.compile(
    r"^\s*(?:oui(?:[, ]+(?:avec plaisir|volontiers|merci))?|avec plaisir|volontiers)[.!\s]*$", re.I,
)
_DEMO_HESITATION = re.compile(
    r"\b(?:mais|sauf|pas|plus tard|si|avant|ultérieurement|sans engagement)\b", re.I,
)


def accepts_demo_invitation(reply: str) -> bool:
    if _DEMO_HESITATION.search(reply):
        return False
    lines = [line.strip() for line in reply.splitlines() if line.strip()]
    if lines and re.match(r"^(?:bonjour|bonsoir)\b", lines[0], re.I):
        lines = lines[1:]
    return bool(lines and (_SHORT_ACCEPTANCE.fullmatch(lines[0]) or _DEMO_ACCEPTANCE.search(" ".join(lines))))


def build_demo_booking_email(config) -> str:
    offer = getattr(config.product, "offer", None)
    url = str(getattr(offer, "booking_url", "") or "").strip()
    if getattr(offer, "booking_method", "calendar_link") == "calendar_link" and not re.search(r"\s", url):
        try:
            parsed = urlsplit(url)
            if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
                return (
                    "Bonjour,\n\nPour voir le cas d’usage dont nous avons parlé, "
                    "vous pouvez choisir votre créneau ici :\n" + url
                )
        except ValueError:
            pass
    return (
        "Bonjour,\n\nPour vous montrer le cas d’usage dont nous avons parlé, "
        "quel créneau vous conviendrait cette semaine ou la suivante ?"
    )
