"""Build a client-facing, editable YouCraft demonstration deck."""

from io import BytesIO

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR
from pptx.util import Inches, Pt

from sellbird.youcraft_discovery import DiscoverySheet

INK = RGBColor.from_string("142B2A")
GREEN = RGBColor.from_string("14634E")
LIGHT = RGBColor.from_string("F2F7F4")
WHITE = RGBColor.from_string("FFFFFF")
MINT = RGBColor.from_string("AEEBCC")


def _text(slide, value, x, y, width, height, *, size, color=INK, bold=False):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(height))
    frame = shape.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = Pt(0)
    frame.margin_top = frame.margin_bottom = Pt(0)
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    paragraph = frame.paragraphs[0]
    paragraph.text = value
    paragraph.font.name = "Aptos"
    paragraph.font.size = Pt(size)
    paragraph.font.bold = bold
    paragraph.font.color.rgb = color
    return paragraph


def _panel(slide, x, y, width, height, color):
    shape = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(width), Inches(height)
    )
    shape.fill.solid()
    shape.fill.fore_color.rgb = color
    shape.line.fill.background()


def _short(value: str, limit: int) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def build_youcraft_deck(
    company: str, industry: str, activity: str, use_case: str, pilot: dict,
    *, kind: str = "standard", discovery: DiscoverySheet | None = None,
) -> bytes:
    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    deck.core_properties.title = f"YouCraft | Démonstration pour {company}"
    blank = deck.slide_layouts[6]
    cover = deck.slides.add_slide(blank)
    _panel(cover, 0, 0, 13.333, 7.5, INK)
    _panel(cover, 0.72, 0.78, 0.66, 0.1, MINT)
    _text(cover, "YOUCRAFT", 0.72, 1.32, 11.8, 0.45, size=25, color=MINT, bold=True)
    title = "Cas d’usage YouCraft pour votre équipe" if kind == "use-cases" else "Un outil métier à partir de votre processus"
    _text(cover, title, 0.72, 2.0, 11.8, 2.05,
          size=43, color=WHITE, bold=True)
    _text(cover, f"Démonstration pour {_short(company, 110)}", 0.72, 4.45, 11.7, 0.95,
          size=25, color=MINT)

    if discovery:
        activity = discovery.activity
        use_case = discovery.process
    context = _short(activity, 190) or "Activité et périmètre à confirmer ensemble."
    scenario = _short(use_case, 170) or "Suivi d’une demande métier, de sa saisie à la décision."
    process = _short((discovery.process if discovery else None) or pilot.get("process") or "", 135) or "Choisir un seul processus avec l’équipe métier."
    criterion = _short((discovery.outcome if discovery else None) or pilot.get("success_criterion") or "", 145) or "Définir ensemble un résultat observable."
    decision = pilot.get("decision_on") or "Date à convenir ensemble."

    slides = [
        ("Votre contexte", [
            ("Secteur", _short(industry, 110) or "À confirmer pendant le rendez-vous."),
            ("Activité", context),
            ("Piste à valider", scenario),
        ]),
        ("Ce que permet YouCraft", [
            ("Décrire", "L’équipe explique le résultat attendu et les étapes du processus en langage naturel."),
            ("Construire", "YouCraft transforme ce besoin en application, agent IA ou workflow. L’équipe teste et affine le résultat."),
            ("Déployer", "L’organisation peut partager la solution et examiner les options d’accès et d’hébergement adaptées à son offre."),
        ]),
        ("Fonctionnalités à examiner", [
            ("Applications métier", "Écrans, formulaires, données et étapes de traitement adaptés au processus."),
            ("Agents et workflows", "Assistance sur une tâche précise, puis passage d’une étape ou d’un rôle à l’autre."),
            ("Gouvernance", "Accès par rôle et options d’hébergement régional ou souverain, selon l’offre et les exigences de la DSI."),
        ]),
        ("Démonstration en trois étapes", [
            ("1 · Créer", f"Saisir un dossier avec des données fictives. {scenario}"),
            ("2 · Traiter", "Passer au rôle qui traite ou valide le dossier et vérifier les droits d’accès de chacun."),
            ("3 · Vérifier", "Afficher le résultat, le statut et l’historique. Identifier ce qui doit être ajusté avant le pilote."),
        ]),
        ("Prochain pas : le pilote", [
            ("Périmètre", process),
            ("Réussite", criterion),
            ("Décision", decision),
        ]),
    ]
    if kind == "use-cases":
        slides = slides[:3] + [
            ("Trois façons de traiter votre besoin", [
                ("Application métier", f"Formulaire et suivi du processus : {scenario}"),
                ("Agent IA", "Préparer une synthèse des demandes à partir de documents fictifs, avec validation par l’équipe."),
                ("Workflow", "Acheminer le dossier au rôle compétent et suivre les validations et les exceptions."),
            ]),
            ("Quel cas tester en premier ?", [
                ("Processus", scenario),
                ("Résultat attendu", criterion),
                ("Prochaine étape", "Choisir ensemble le scénario à montrer en réunion et le résultat à observer."),
            ]),
        ]
    elif kind == "meeting" and discovery:
        slides.insert(3, ("Ce que nous devons valider ensemble", [
            ("Processus convenu", process),
            ("Résultat attendu", criterion),
            ("Contraintes", _short(discovery.constraints, 180) or "Valider les accès, les données et les intégrations avec le client."),
        ]))
    for number, (title, rows) in enumerate(slides, start=2):
        slide = deck.slides.add_slide(blank)
        _panel(slide, 0, 0, 13.333, 7.5, WHITE)
        _text(slide, title, 0.72, 0.62, 11.8, 0.85, size=34, bold=True)
        for index, (label, detail) in enumerate(rows):
            y = 1.73 + index * 1.52
            _panel(slide, 0.72, y, 11.9, 1.28, LIGHT)
            _text(slide, label, 0.99, y + 0.1, 2.2, 1.08, size=20, color=GREEN, bold=True)
            _text(slide, detail, 3.34, y + 0.1, 8.96, 1.08, size=21)
        footer = _text(slide, "YouCraft · Présentation du produit", 0.72, 7.0, 10, 0.25, size=11, color=GREEN)
        footer.runs[0].hyperlink.address = "https://youcraft.tech/fr"
        _text(slide, f"{number} / {len(slides) + 1}", 11.85, 7.0, 0.78, 0.25, size=11, color=GREEN)
    stream = BytesIO()
    deck.save(stream)
    return stream.getvalue()
