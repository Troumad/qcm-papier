"""Copies commentées et statistiques des réponses.

Trois documents PDF sont produits à partir des copies corrigées :

* la **copie commentée** d'un étudiant : sa copie scannée (cases en vert ou
  rouge), puis ses réponses question par question, la bonne réponse et, si un
  corrigé expliqué est chargé, l'énoncé corrigé et son explication ;
* le **PDF de la promo** : les copies commentées de tous les étudiants, à la
  suite, avec un signet par étudiant ;
* les **statistiques** pour l'enseignant : pour chaque question, la part de
  réponses justes, en partie justes, fausses et vides, et la part de chaque
  proposition ;
* le **dossier complet** : pour chaque sujet, ses statistiques, le sujet
  corrigé et les copies commentées, en un seul PDF.

Corrigé expliqué
----------------
C'est un PDF ordinaire (une question par cadre : énoncé, bonne réponse,
explication) qui porte en pièce jointe ``conseils.json`` : la page et le
cadre de chaque question. qcm-papier ne met pas en page le texte du corrigé :
il découpe ces cadres dans le PDF. Format (version 1), positions en points
PDF, origine en haut à gauche de la page ::

    {"format": "qcm-papier-conseils", "version": 1, "titre": "…",
     "questions": [{"e": 0, "q": 0,          exercice et question du projet (à partir de 0)
                    "page": 0, "cadre": [x0, y0, x1, y1],
                    "choix": {"A": [x0, y0, x1, y1]},   facultatif : lettre de chaque proposition
                    "reponse": "A",          facultatif : bonnes réponses, pour vérifier le projet
                    "banque": "E01-003",     facultatif : identifiant de la question dans la banque ; une même
                                             question posée dans plusieurs sujets est alors regroupée
                    "explication": "…"}]}    facultatif

L'application « QCM Python » produit ce fichier (``*_corrige_etudiants.pdf``).
"""

from __future__ import annotations

import io
import json
import statistics as stats_mod
from dataclasses import dataclass, field

import pymupdf

from . import marking, scanner
from .model import Project

ADVICE_FORMAT = "qcm-papier-conseils"
ADVICE_ATTACHMENT = "conseils.json"
SCOPES = ("errors", "all")

A4 = (595.28, 841.89)
MARGIN = 40.0
WIDTH = A4[0] - 2 * MARGIN
BOTTOM = A4[1] - MARGIN

RIGHT, PARTIAL, WRONG, EMPTY, MANUAL = "right", "partial", "wrong", "empty", "manual"
STATUS_LABEL = {
    RIGHT: "Juste",
    PARTIAL: "En partie juste",
    WRONG: "Faux",
    EMPTY: "Sans réponse",
    MANUAL: "Réponse libre",
}
_TINT = {
    RIGHT: (0.84, 0.94, 0.84),
    PARTIAL: (1.0, 0.94, 0.70),
    WRONG: (0.98, 0.82, 0.80),
    EMPTY: (0.90, 0.90, 0.90),
    MANUAL: (0.86, 0.89, 0.96),
}
_INK = {
    RIGHT: (0.0, 0.50, 0.10),
    PARTIAL: (0.75, 0.50, 0.0),
    WRONG: (0.80, 0.05, 0.05),
    EMPTY: (0.45, 0.45, 0.45),
    MANUAL: (0.20, 0.30, 0.60),
}
BLACK = (0.0, 0.0, 0.0)
GREY = (0.40, 0.40, 0.40)
GREEN = _INK[RIGHT]
RED = _INK[WRONG]


# ---------------------------------------------------------------------------
# Corrigé expliqué
# ---------------------------------------------------------------------------


@dataclass
class AdviceQuestion:
    e: int
    q: int
    page: int
    frame: tuple[float, float, float, float]
    choices: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)
    answer: str = ""
    explanation: str = ""
    bank: str = ""


@dataclass
class Advice:
    """Corrigé expliqué : le PDF et le cadre de chaque question."""

    pdf: bytes
    title: str = ""
    questions: dict[tuple[int, int], AdviceQuestion] = field(default_factory=dict)


def _rect(value) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = (float(v) for v in value)
    if not (x1 > x0 and y1 > y0):
        raise ValueError("cadre vide")
    return x0, y0, x1, y1


def load_advice(data: bytes) -> Advice:
    """Lit un corrigé expliqué (PDF avec ``conseils.json`` en pièce jointe)."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:  # noqa: BLE001 - tout fichier illisible donne le même message
        raise ValueError(f"Corrigé illisible : ce n'est pas un PDF ({e}).") from e
    with doc:
        if ADVICE_ATTACHMENT not in doc.embfile_names():
            raise ValueError(
                "Ce PDF n'est pas un corrigé expliqué : il lui manque les repères des questions "
                "(pièce jointe conseils.json). Dans QCM Python, c'est le fichier « *_corrige_etudiants.pdf »."
            )
        try:
            content = json.loads(doc.embfile_get(ADVICE_ATTACHMENT).decode("utf-8"))
            if content.get("format") != ADVICE_FORMAT:
                raise ValueError("format inconnu")
            if int(content.get("version", 0)) != 1:
                raise ValueError(f"version {content.get('version')} non prise en charge")
            advice = Advice(pdf=data, title=str(content.get("titre") or ""))
            for item in content["questions"]:
                question = AdviceQuestion(
                    e=int(item["e"]),
                    q=int(item["q"]),
                    page=int(item["page"]),
                    frame=_rect(item["cadre"]),
                    choices={str(k): _rect(v) for k, v in (item.get("choix") or {}).items()},
                    answer=str(item.get("reponse") or ""),
                    explanation=str(item.get("explication") or ""),
                    bank=str(item.get("banque") or ""),
                )
                if not 0 <= question.page < doc.page_count:
                    raise ValueError(f"page {question.page + 1} absente du PDF")
                advice.questions[(question.e, question.q)] = question
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as e:
            raise ValueError(f"Repères du corrigé illisibles ({e}).") from e
    if not advice.questions:
        raise ValueError("Le corrigé ne décrit aucune question.")
    return advice


def choice_label(question, c: int) -> str:
    """Nom d'une proposition tel que le sujet la désigne (« A », « B »…)."""
    name = (question.choices[c].name or "").strip()
    return name or chr(65 + c)


def join_labels(labels: list[str]) -> str:
    """« AC » pour des lettres, « Oui, Non » pour des noms."""
    return "".join(labels) if all(len(label) == 1 for label in labels) else ", ".join(labels)


def advice_mismatch(advice: Advice, project: Project) -> str | None:
    """Raison pour laquelle le corrigé ne correspond pas au projet, ou None."""
    expected = 0
    for e, exercise in enumerate(project.structure):
        for q, question in enumerate(exercise.questions):
            if question.manual or not question.check:
                continue
            expected += 1
            item = advice.questions.get((e, q))
            name = question.name or f"question {q + 1} de l'exercice {e + 1}"
            if item is None:
                return f"le corrigé ne contient pas {name}"
            correct = join_labels([choice_label(question, c) for c, ch in enumerate(question.choices) if ch.correct])
            if item.answer and item.answer != correct:
                return f"{name} : bonne réponse « {item.answer} » dans le corrigé, « {correct} » dans le projet"
    if not expected:
        return "le projet n'a aucune question à cocher"
    return None


def check_advice(advice: Advice, project: Project) -> None:
    reason = advice_mismatch(advice, project)
    if reason:
        raise ValueError(f"Ce corrigé ne correspond pas au projet ouvert : {reason}.")


# ---------------------------------------------------------------------------
# Réponses d'une copie, question par question
# ---------------------------------------------------------------------------


@dataclass
class Outcome:
    e: int
    q: int
    title: str
    status: str
    checked: list[int]
    answer: str
    expected: str
    value: float
    total: float


def is_read(page: scanner.ScannedPage) -> bool:
    return page.matrix_inv is not None and page.variant_id is not None


def outcomes(project: Project, page: scanner.ScannedPage) -> list[Outcome]:
    """Réponse, bonne réponse et points de chaque question de la copie (ordre du sujet)."""
    result = []
    number = 0
    for e, exercise in enumerate(project.structure):
        for q, question in enumerate(exercise.questions):
            number += 1
            title = question.name or f"Q{number}"
            if question.manual:
                value, total, _ok = marking.question_score(question, page.marks, e, q)
                result.append(Outcome(e, q, title, MANUAL, [], "", "", value, total))
                continue
            if not question.check:
                continue
            checked: dict[bool, set[int]] = {False: set(), True: set()}
            for m in page.marks:
                if (
                    scanner.is_box(m)
                    and (m["e"], m["q"]) == (e, q)
                    and m.get("checked")
                    and 0 <= m["c"] < len(question.choices)
                ):
                    checked[bool(m.get("j"))].add(m["c"])
            # La seconde chance, si elle est utilisée, remplace la première réponse.
            effective = sorted(checked[True] or checked[False])
            value, total, _ok = marking.question_score(question, page.marks, e, q)
            if not effective:
                status = EMPTY
            elif total > 0 and value >= total - 1e-9:
                status = RIGHT
            elif value > 0:
                status = PARTIAL
            else:
                status = WRONG
            result.append(
                Outcome(
                    e,
                    q,
                    title,
                    status,
                    effective,
                    join_labels([choice_label(question, c) for c in effective]),
                    join_labels([choice_label(question, c) for c, ch in enumerate(question.choices) if ch.correct]),
                    value,
                    total,
                )
            )
    return result


# ---------------------------------------------------------------------------
# Outils de dessin
# ---------------------------------------------------------------------------


def _text(page, x: float, y: float, text: str, size: float = 9, bold: bool = False, color=BLACK) -> None:
    page.insert_text((x, y), text, fontsize=size, fontname="hebo" if bold else "helv", color=color)


def _width(text: str, size: float = 9, bold: bool = False) -> float:
    return pymupdf.get_text_length(text, fontname="hebo" if bold else "helv", fontsize=size)


def _text_right(page, x: float, y: float, text: str, size: float = 9, bold: bool = False, color=BLACK) -> None:
    _text(page, x - _width(text, size, bold), y, text, size, bold, color)


def _fit(text: str, width: float, size: float = 9, bold: bool = False) -> str:
    if _width(text, size, bold) <= width:
        return text
    while text and _width(text + "…", size, bold) > width:
        text = text[:-1]
    return text + "…"


def _num(value: float) -> str:
    """Nombre à deux décimales au plus, sans zéros inutiles."""
    return f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def _pct(count: int, total: int) -> str:
    return f"{round(100 * count / total)} %" if total else "-"


def student_label(page: scanner.ScannedPage) -> str:
    name = f"{page.student_name or ''} {page.student_firstname or ''}".strip()
    if name and page.student_id:
        return f"{name} ({page.student_id})"
    return name or page.student_id or "Étudiant non identifié"


def note_text(page: scanner.ScannedPage) -> str:
    note = scanner.final_value(page)
    if note is None or page.total is None:
        return ""
    text = f"Note : {_num(note)}/{_num(float(page.total))}"
    malus = float(getattr(page, "malus", 0.0) or 0.0)
    if malus:
        text += f" (dont malus {_num(malus)})"
    return text


class _Writer:
    """Écrit des blocs de haut en bas et ouvre une page quand la place manque."""

    def __init__(self, doc, running_title: str = ""):
        self.doc = doc
        self.running_title = running_title
        self.page = None
        self.y = 0.0
        self.first: int | None = None

    def new_page(self):
        self.page = self.doc.new_page(width=A4[0], height=A4[1])
        if self.first is None:
            self.first = self.page.number
        self.y = MARGIN
        if self.running_title:
            _text(self.page, MARGIN, MARGIN - 14, _fit(self.running_title, WIDTH, 8), 8, color=GREY)
        return self.page

    def room(self, height: float):
        """Page courante si ``height`` y tient encore, sinon une nouvelle page."""
        if self.page is None or self.y + height > BOTTOM:
            self.new_page()
        return self.page


def _scan_jpeg(page: scanner.ScannedPage) -> tuple[bytes, int, int] | None:
    img = scanner.render_marked_page(page)
    if img is None:
        return None
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=72, optimize=True)
    return buf.getvalue(), img.width, img.height


# ---------------------------------------------------------------------------
# Copie commentée
# ---------------------------------------------------------------------------


@dataclass
class Packet:
    """Un sujet : son projet, ses copies lues et, s'il existe, son corrigé expliqué."""

    project: Project
    pages: list[scanner.ScannedPage]
    advice: Advice | None = None
    name: str = ""

    @property
    def title(self) -> str:
        settings = self.project.settings
        return self.name or settings.evaluation_full or settings.evaluation_short or "QCM"


def _place_clip(page, advice_doc, item: AdviceQuestion, x: float, y: float, scale: float) -> tuple[float, float]:
    """Dessine le cadre d'une question du corrigé ; renvoie (largeur, hauteur) occupées."""
    x0, y0, x1, y1 = item.frame
    w, h = (x1 - x0) * scale, (y1 - y0) * scale
    page.show_pdf_page(pymupdf.Rect(x, y, x + w, y + h), advice_doc, item.page, clip=pymupdf.Rect(item.frame))
    return w, h


def _mark_choices(page, item: AdviceQuestion, question, outcome: Outcome, x: float, y: float, scale: float) -> None:
    """Entoure, dans le cadre du corrigé, les propositions cochées par l'étudiant."""
    fx0, fy0 = item.frame[0], item.frame[1]
    for c in outcome.checked:
        rect = item.choices.get(choice_label(question, c))
        if rect is None:
            continue
        color = GREEN if question.choices[c].correct else RED
        cx = x + ((rect[0] + rect[2]) / 2 - fx0) * scale
        cy = y + ((rect[1] + rect[3]) / 2 - fy0) * scale
        radius = max(rect[2] - rect[0], rect[3] - rect[1]) * scale * 0.62 + 2
        page.draw_circle((cx, cy), radius, color=color, width=1.4)
        # Repère dans la marge : la proposition cochée se voit d'un coup d'œil.
        tip = x - 2
        page.draw_polyline(
            [(tip - 9, cy - 4.5), (tip, cy), (tip - 9, cy + 4.5), (tip - 9, cy - 4.5)], color=color, fill=color
        )


def _question_block(writer: _Writer, packet: Packet, advice_doc, outcome: Outcome, show_marks: bool) -> None:
    question = packet.project.structure[outcome.e].questions[outcome.q]
    item = packet.advice.questions.get((outcome.e, outcome.q)) if packet.advice else None
    strip = 17.0
    scale = clip_h = 0.0
    if item is not None and advice_doc is not None:
        scale = min(
            1.0,
            WIDTH / (item.frame[2] - item.frame[0]),
            (BOTTOM - MARGIN - strip - 12) / (item.frame[3] - item.frame[1]),
        )
        clip_h = (item.frame[3] - item.frame[1]) * scale + 3
    page = writer.room(strip + clip_h + 9)
    y = writer.y
    page.draw_rect(pymupdf.Rect(MARGIN, y, MARGIN + WIDTH, y + strip), color=None, fill=_TINT[outcome.status])
    page.draw_rect(pymupdf.Rect(MARGIN, y, MARGIN + 5, y + strip), color=None, fill=_INK[outcome.status])
    x = MARGIN + 11
    base = y + 12
    _text(page, x, base, outcome.title, 9.5, bold=True)
    x += _width(outcome.title, 9.5, True) + 10
    _text(page, x, base, STATUS_LABEL[outcome.status], 9.5, bold=True, color=_INK[outcome.status])
    x += _width(STATUS_LABEL[outcome.status], 9.5, True) + 12
    points = ""
    if show_marks and outcome.total:
        points = f"{_num(outcome.value)} / {_num(outcome.total)} pt"
        _text_right(page, MARGIN + WIDTH - 6, base, points, 9.5, bold=True)
    if outcome.status != MANUAL:
        detail = f"Votre réponse : {outcome.answer or 'aucune'}     Bonne réponse : {outcome.expected}"
        room = MARGIN + WIDTH - 12 - x - (_width(points, 9.5, True) + 8 if points else 0)
        _text(page, x, base, _fit(detail, room, 9.5), 9.5)
    y += strip + 3
    if item is not None and advice_doc is not None:
        _place_clip(page, advice_doc, item, MARGIN, y, scale)
        _mark_choices(page, item, question, outcome, MARGIN, y, scale)
        y += clip_h
    writer.y = y + 6


def _summary(results: list[Outcome]) -> str:
    counts = {status: sum(1 for r in results if r.status == status) for status in STATUS_LABEL}
    parts = [
        f"{counts[RIGHT]} juste(s)",
        f"{counts[PARTIAL]} en partie juste(s)",
        f"{counts[WRONG]} fausse(s)",
        f"{counts[EMPTY]} sans réponse",
    ]
    if counts[MANUAL]:
        parts.append(f"{counts[MANUAL]} réponse(s) libre(s)")
    return f"{len(results)} questions : " + ", ".join(parts) + "."


def _append_copy(doc, packet: Packet, page: scanner.ScannedPage, advice_doc, scope: str, show_marks: bool) -> int:
    """Ajoute la copie commentée d'une page scannée ; renvoie l'indice de sa première page."""
    label = student_label(page)
    note = note_text(page) if show_marks else ""
    sheet = doc.new_page(width=A4[0], height=A4[1])
    first = sheet.number
    _text(sheet, MARGIN, 27, _fit(label, WIDTH * 0.5, 12, True), 12, bold=True)
    if note:
        _text_right(sheet, MARGIN + WIDTH, 27, note, 12, bold=True)
    _text(sheet, MARGIN, 40, _fit(packet.title, WIDTH, 8.5), 8.5, color=GREY)
    scan = _scan_jpeg(page)
    if scan is not None:
        data, w, h = scan
        box = pymupdf.Rect(18, 48, A4[0] - 18, A4[1] - 16)
        ratio = min(box.width / w, box.height / h)
        x = box.x0 + (box.width - w * ratio) / 2
        sheet.insert_image(pymupdf.Rect(x, box.y0, x + w * ratio, box.y0 + h * ratio), stream=data)

    results = outcomes(packet.project, page)
    selected = [r for r in results if scope == "all" or r.status not in (RIGHT, MANUAL)]
    writer = _Writer(doc, f"{label} - {packet.title}")
    out = writer.new_page()
    heading = "Vos réponses, question par question" if scope == "all" else "Vos erreurs, question par question"
    _text(out, MARGIN, writer.y + 12, heading, 13, bold=True)
    if note:
        _text_right(out, MARGIN + WIDTH, writer.y + 12, note, 11, bold=True)
    _text(out, MARGIN, writer.y + 28, _summary(results), 9.5)
    legend = "Dans chaque cadre : la bonne réponse est sur fond noir ; vos réponses sont entourées"
    legend += " (vert : juste, rouge : faux)." if packet.advice else "."
    if packet.advice:
        _text(out, MARGIN, writer.y + 41, legend, 8, color=GREY)
    writer.y += 52
    if not selected:
        _text(
            out, MARGIN, writer.y + 12, "Aucune erreur : toutes vos réponses sont justes.", 11, bold=True, color=GREEN
        )
    for outcome in selected:
        _question_block(writer, packet, advice_doc, outcome, show_marks)
    return first


def _sort_key(page: scanner.ScannedPage):
    return (
        not (page.student_name or page.student_id),
        (page.student_name or "").lower(),
        (page.student_firstname or "").lower(),
        page.student_id or "",
    )


def copies_pdf(
    packets: list[Packet],
    scope: str = "errors",
    show_marks: bool = True,
    only: list[scanner.ScannedPage] | None = None,
    progress=None,
) -> bytes:
    """PDF des copies commentées de ``packets`` (ou des seules pages ``only``), un signet par étudiant.

    ``scope`` : « errors » (questions ratées ou sans réponse) ou « all » ;
    ``show_marks`` : sans lui, ni note ni points n'apparaissent (notes encore provisoires).
    """
    if scope not in SCOPES:
        raise ValueError("Étendue inconnue : « errors » ou « all ».")
    wanted = None if only is None else {id(p) for p in only}
    jobs = [
        (packet, page)
        for packet in packets
        for page in packet.pages
        if is_read(page) and (wanted is None or id(page) in wanted)
    ]
    if not jobs:
        raise ValueError("Aucune copie corrigée : rien à mettre dans le PDF.")
    jobs.sort(key=lambda job: _sort_key(job[1]))
    doc = pymupdf.open()
    advice_docs: dict[int, pymupdf.Document] = {}
    toc = []
    try:
        for i, (packet, page) in enumerate(jobs, 1):
            if progress is not None:
                progress(i, len(jobs))
            advice_doc = None
            if packet.advice is not None:
                advice_doc = advice_docs.get(id(packet.advice))
                if advice_doc is None:
                    advice_doc = advice_docs[id(packet.advice)] = pymupdf.open(stream=packet.advice.pdf, filetype="pdf")
            first = _append_copy(doc, packet, page, advice_doc, scope, show_marks)
            toc.append([1, student_label(page), first + 1])
        if len(toc) > 1:
            doc.set_toc(toc)
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()
        for advice_doc in advice_docs.values():
            advice_doc.close()


# ---------------------------------------------------------------------------
# Statistiques
# ---------------------------------------------------------------------------


@dataclass
class ChoiceStats:
    label: str
    count: int
    correct: bool


@dataclass
class QuestionStats:
    e: int
    q: int
    title: str
    manual: bool
    count: int
    right: int = 0
    partial: int = 0
    wrong: int = 0
    empty: int = 0
    mean: float = 0.0
    total: float = 0.0
    expected: str = ""
    choices: list[ChoiceStats] = field(default_factory=list)


def question_statistics(project: Project, pages: list[scanner.ScannedPage]) -> list[QuestionStats]:
    """Répartition des réponses de chaque question sur les copies lues."""
    read = [p for p in pages if is_read(p)]
    per_page = [outcomes(project, p) for p in read]
    result = []
    for n, first in enumerate(per_page[0] if per_page else []):
        question = project.structure[first.e].questions[first.q]
        column = [rows[n] for rows in per_page]
        item = QuestionStats(first.e, first.q, first.title, question.manual, len(column), total=first.total)
        item.mean = sum(r.value for r in column) / len(column)
        item.expected = first.expected
        if not question.manual:
            for status in (RIGHT, PARTIAL, WRONG, EMPTY):
                setattr(item, status, sum(1 for r in column if r.status == status))
            item.choices = [
                ChoiceStats(choice_label(question, c), sum(1 for r in column if c in r.checked), bool(ch.correct))
                for c, ch in enumerate(question.choices)
            ]
        result.append(item)
    return result


@dataclass
class BankStats:
    """Une question de la banque sur toute la promo : où elle a été posée, et les réponses."""

    bank: str
    # (n° du sujet, nom de la question dans ce sujet, statistiques dans ce sujet), dans l'ordre des sujets.
    asked: list[tuple[int, str, QuestionStats]] = field(default_factory=list)

    def total(self, name: str) -> int:
        return sum(getattr(item, name) for _n, _title, item in self.asked)


def promo_statistics(packets: list[Packet]) -> tuple[list[BankStats], list[BankStats]]:
    """Statistiques de la promo, question de banque par question de banque.

    ``packets`` : tous les sujets, dans leur ordre (le n° de sujet est leur rang, à partir de 1). Renvoie
    les questions identifiées par la banque, rangées par identifiant, puis celles des sujets sans
    identifiant (corrigé expliqué absent ou sans banque), chacune seule dans son sujet.
    """
    known: dict[str, BankStats] = {}
    others: list[BankStats] = []
    for number, packet in enumerate(packets, 1):
        if not any(is_read(page) for page in packet.pages):
            continue
        for item in question_statistics(packet.project, packet.pages):
            if item.manual:
                continue
            advice = packet.advice.questions.get((item.e, item.q)) if packet.advice else None
            if advice is not None and advice.bank:
                known.setdefault(advice.bank, BankStats(advice.bank)).asked.append((number, item.title, item))
            else:
                others.append(BankStats("", [(number, item.title, item)]))
    return [known[key] for key in sorted(known)], others


def _promo_table(writer: _Writer, packets: list[Packet]) -> None:
    """Toutes les questions posées à la promo, rangées par numéro de banque."""
    known, others = promo_statistics(packets)
    numbers = [n for n, p in enumerate(packets, 1) if any(is_read(page) for page in p.pages)]
    page = writer.new_page()
    _text(page, MARGIN, writer.y + 14, "Statistiques de la promo, par question de la banque", 16, bold=True)
    writer.y += 26
    for n in numbers:
        packet = packets[n - 1]
        count = sum(1 for p in packet.pages if is_read(p))
        _text(writer.page, MARGIN, writer.y + 9, _fit(f"S{n} : {packet.title} ({count} copies)", WIDTH, 9), 9)
        writer.y += 12
    shared = sum(1 for item in known if len(item.asked) > 1)
    line = f"{len(known) + len(others)} questions posées, dont {shared} dans plusieurs sujets."
    if others:
        line += f" {len(others)} sans numéro de banque (sujet sans corrigé expliqué), en fin de tableau."
    _text(writer.page, MARGIN, writer.y + 11, line, 9, color=GREY)
    writer.y += 18

    x_bank, x_refs, x_bar = MARGIN, MARGIN + 54, MARGIN + 176
    bar_w = 58.0
    x_count = x_bar + bar_w + 5
    x_detail = x_count + 70
    x_wrong, x_empty = MARGIN + WIDTH - 34, MARGIN + WIDTH
    row = 12.4

    def header() -> None:
        page = writer.room(row * 3)
        y = writer.y + 9
        _text(page, x_bank, y, "Banque", 8, True)
        _text(page, x_refs, y, "Sujet et n° de la question", 8, True)
        _text(page, x_bar, y, "Réponses justes sur la promo", 8, True)
        _text(page, x_detail, y, "Par sujet (justes / copies)", 8, True)
        _text_right(page, x_wrong, y, "Faux", 8, True)
        _text_right(page, x_empty, y, "Vide", 8, True)
        page.draw_line((MARGIN, y + 4), (MARGIN + WIDTH, y + 4), color=BLACK, width=0.6)
        writer.y = y + 7

    header()
    for item in [*known, *others]:
        if writer.y + row > BOTTOM:
            writer.new_page()
            header()
        page, y = writer.page, writer.y
        base = y + 9
        right, count = item.total("right"), item.total("count")
        weak = bool(count) and right / count < 0.5
        if weak:
            page.draw_rect(pymupdf.Rect(MARGIN, y, MARGIN + WIDTH, y + row - 1), color=None, fill=(1.0, 0.95, 0.93))
        _text(page, x_bank, base, _fit(item.bank or "-", 50, 8.5, True), 8.5, True)
        refs = " ; ".join(f"S{n}-{title}" for n, title, _stats in item.asked)
        _text(page, x_refs, base, _fit(refs, x_bar - x_refs - 6, 8.5), 8.5)
        _bar(page, x_bar, y + 2.2, bar_w, 7.5, right / count if count else 0, RED if weak else GREEN)
        _text(page, x_count, base, f"{right} / {count}", 8.5, True)
        _text(page, x_count + 36, base, _pct(right, count), 8.5, color=GREY)
        detail = "   ".join(f"S{n} : {stats.right}/{stats.count}" for n, _title, stats in item.asked)
        _text(page, x_detail, base, _fit(detail, x_wrong - 30 - x_detail, 8.5), 8.5)
        _text_right(page, x_wrong, base, _pct(item.total("wrong") + item.total("partial"), count), 8.5)
        _text_right(page, x_empty, base, _pct(item.total("empty"), count), 8.5)
        page.draw_line((MARGIN, y + row - 0.5), (MARGIN + WIDTH, y + row - 0.5), color=(0.85, 0.85, 0.85), width=0.3)
        writer.y = y + row
    page = writer.room(24)
    _text(
        page,
        MARGIN,
        writer.y + 11,
        "« 10 / 24 » : 10 copies ont entièrement juste sur les 24 qui ont eu la question. Faux : réponses fausses "
        "ou en partie justes.",
        7.5,
        color=GREY,
    )
    _text(
        page, MARGIN, writer.y + 20, "En rouge : questions réussies par moins de la moitié des copies.", 7.5, color=GREY
    )
    writer.y += 26


def _bar(page, x: float, y: float, w: float, h: float, share: float, color) -> None:
    page.draw_rect(pymupdf.Rect(x, y, x + w, y + h), color=None, fill=(0.93, 0.93, 0.93))
    if share > 0:
        page.draw_rect(pymupdf.Rect(x, y, x + w * min(share, 1.0), y + h), color=None, fill=color)


def _notes_summary(writer: _Writer, packet: Packet) -> None:
    read = [p for p in packet.pages if is_read(p)]
    notes = [float(v) for v in (scanner.final_value(p) for p in read) if v is not None]
    total = next((float(p.total) for p in read if p.total), 0.0)
    page = writer.room(110)
    y = writer.y
    unread = len(packet.pages) - len(read)
    line = f"{len(read)} copie(s) lue(s)" + (f", {unread} non lue(s) (hors statistiques)" if unread else "")
    _text(page, MARGIN, y + 10, line + ".", 10)
    if notes:
        spread = stats_mod.pstdev(notes) if len(notes) > 1 else 0.0
        _text(
            page,
            MARGIN,
            y + 24,
            f"Notes sur {total:g} : moyenne {stats_mod.mean(notes):.2f}, médiane {stats_mod.median(notes):.2f}, "
            f"écart-type {spread:.2f}, minimum {_num(min(notes))}, maximum {_num(max(notes))}.",
            10,
        )
    y += 34
    if notes and total > 0:
        bins = [0] * 10
        for note in notes:
            bins[min(9, max(0, int(note / total * 10)))] += 1
        top = max(bins)
        base, bw, bh = y + 52, 30.0, 40.0
        for k, count in enumerate(bins):
            x = MARGIN + k * (bw + 4)
            height = bh * count / top if top else 0
            page.draw_rect(pymupdf.Rect(x, base - height, x + bw, base), color=None, fill=(0.35, 0.50, 0.80))
            if count:
                _text(page, x + bw / 2 - _width(str(count), 7.5) / 2, base - height - 2, str(count), 7.5)
            tick = f"{total * k / 10:g}-{total * (k + 1) / 10:g}"
            _text(page, x + bw / 2 - _width(tick, 6.5) / 2, base + 8, tick, 6.5, color=GREY)
        _text(page, MARGIN + 10 * (bw + 4) + 6, base - 14, "Répartition des notes", 8, color=GREY)
        _text(page, MARGIN + 10 * (bw + 4) + 6, base - 4, "(nombre de copies par tranche)", 8, color=GREY)
        y = base + 16
    writer.y = y + 4


_COLS = (("Juste", RIGHT), ("Partiel", PARTIAL), ("Faux", WRONG), ("Vide", EMPTY))


def _stats_table(writer: _Writer, items: list[QuestionStats]) -> None:
    n_choices = min(8, max((len(i.choices) for i in items), default=0))
    x_q, x_exp, x_bar = MARGIN, MARGIN + 62, MARGIN + 104
    bar_w = 62.0
    x_cols = x_bar + bar_w + 34
    col_w = 31.0
    x_choices = x_cols + 3 * col_w + 6
    x_mean = MARGIN + WIDTH
    choice_w = min(32.0, max(20.0, (x_mean - 48 - x_choices) / max(n_choices, 1)))
    row = 13.5

    def header() -> None:
        page = writer.room(row * 3)
        y = writer.y + 9
        _text(page, x_q, y, "Question", 8, True)
        _text(page, x_exp, y, "Bonne", 8, True)
        _text(page, x_bar, y, "Réponses justes", 8, True)
        for k, (title, _status) in enumerate(_COLS[1:]):
            _text_right(page, x_cols + (k + 1) * col_w - 3, y, title, 8, True)
        if n_choices:
            _text(page, x_choices + 4, y, "Part de chaque proposition", 8, True)
        _text_right(page, x_mean, y, "Moy. pts", 8, True)
        page.draw_line((MARGIN, y + 4), (MARGIN + WIDTH, y + 4), color=BLACK, width=0.6)
        writer.y = y + 7

    header()
    for item in items:
        if writer.y + row > BOTTOM:
            writer.new_page()
            header()
        page, y = writer.page, writer.y
        base = y + 9.5
        weak = not item.manual and item.count and item.right / item.count < 0.5
        if weak:
            page.draw_rect(pymupdf.Rect(MARGIN, y, MARGIN + WIDTH, y + row - 1), color=None, fill=(1.0, 0.95, 0.93))
        _text(page, x_q, base, _fit(item.title, 58, 8.5, True), 8.5, True)
        mean = f"{item.mean:.2f} / {item.total:g}"
        _text_right(page, x_mean, base, mean, 8.5)
        if item.manual:
            _text(page, x_exp, base, "réponse libre", 8.5, color=GREY)
        else:
            _text(page, x_exp, base, _fit(item.expected, 38, 8.5, True), 8.5, True)
            share = item.right / item.count if item.count else 0
            _bar(page, x_bar, y + 2.5, bar_w, 8, share, GREEN if not weak else RED)
            _text(page, x_bar + bar_w + 4, base, _pct(item.right, item.count), 8.5, True)
            for k, (_title, status) in enumerate(_COLS[1:]):
                _text_right(page, x_cols + (k + 1) * col_w - 3, base, _pct(getattr(item, status), item.count), 8.5)
            best_wrong = max((c.count for c in item.choices if not c.correct), default=0)
            best_right = max((c.count for c in item.choices if c.correct), default=0)
            for k, choice in enumerate(item.choices[:n_choices]):
                trap = not choice.correct and choice.count and choice.count >= best_right and choice.count == best_wrong
                color = GREEN if choice.correct else (RED if trap else BLACK)
                text = f"{_fit(choice.label, 10, 8)} {_pct(choice.count, item.count)}"
                _text(
                    page,
                    x_choices + 4 + k * choice_w,
                    base,
                    text.replace(" %", "%"),
                    8,
                    choice.correct or bool(trap),
                    color,
                )
        page.draw_line((MARGIN, y + row - 0.5), (MARGIN + WIDTH, y + row - 0.5), color=(0.85, 0.85, 0.85), width=0.3)
        writer.y = y + row
    page = writer.room(30)
    _text(
        page,
        MARGIN,
        writer.y + 11,
        "En vert : bonnes réponses. En rouge : questions réussies par moins de la moitié des copies, et proposition",
        7.5,
        color=GREY,
    )
    _text(
        page,
        MARGIN,
        writer.y + 20,
        "fausse choisie au moins autant que la bonne. Les parts sont calculées sur les copies lues ; une copie peut "
        "cocher plusieurs propositions.",
        7.5,
        color=GREY,
    )
    writer.y += 28


def _stats_details(writer: _Writer, packet: Packet, items: list[QuestionStats], advice_doc) -> None:
    assert packet.advice is not None
    writer.new_page()
    _text(writer.page, MARGIN, writer.y + 12, "Détail par question", 13, bold=True)
    writer.y += 24
    for item in items:
        clip = packet.advice.questions.get((item.e, item.q))
        if clip is None or item.manual:
            continue
        line = 11.5
        scale = min(0.82, WIDTH / (clip.frame[2] - clip.frame[0]))
        clip_h = (clip.frame[3] - clip.frame[1]) * scale
        bars_h = line * len(item.choices) + 6
        scale = min(scale, scale * (BOTTOM - MARGIN - bars_h - 30) / clip_h) if clip_h else scale
        clip_h = (clip.frame[3] - clip.frame[1]) * scale
        page = writer.room(clip_h + bars_h + 26)
        y = writer.y
        summary = (
            f"{item.title} : {_pct(item.right, item.count)} de réponses justes, {_pct(item.partial, item.count)} en "
            f"partie, {_pct(item.wrong, item.count)} fausses, {_pct(item.empty, item.count)} vides "
            f"({item.count} copies)"
        )
        _text(page, MARGIN, y + 10, summary, 9, bold=True)
        y += 15
        _place_clip(page, advice_doc, clip, MARGIN, y, scale)
        y += clip_h + 5
        for choice in item.choices:
            share = choice.count / item.count if item.count else 0
            color = GREEN if choice.correct else (0.55, 0.55, 0.55)
            _text(
                page,
                MARGIN + 4,
                y + 8,
                _fit(choice.label, 28, 8.5, True),
                8.5,
                True,
                GREEN if choice.correct else BLACK,
            )
            _bar(page, MARGIN + 36, y + 1.5, 260, 7.5, share, color)
            _text(page, MARGIN + 302, y + 8, f"{_pct(choice.count, item.count)}  ({choice.count})", 8.5)
            y += line
        writer.y = y + 12


def statistics_pdf(packets: list[Packet], details: bool = True) -> bytes:
    """Document enseignant : statistiques des réponses, sujet par sujet.

    Avec ``details`` et un corrigé expliqué, chaque question est reprise avec son énoncé corrigé.
    """
    useful = [p for p in packets if any(is_read(page) for page in p.pages)]
    if not useful:
        raise ValueError("Aucune copie corrigée : pas de statistiques.")
    doc = pymupdf.open()
    toc = []
    advice_docs = []
    try:
        if len(useful) > 1:
            # Plusieurs sujets : d'abord la promo entière, question de banque par question de banque.
            _promo_table(_Writer(doc, "Statistiques de la promo - document enseignant"), packets)
            toc.append([1, "Promo : questions de la banque", 1])
        for packet in useful:
            writer = _Writer(doc, f"Statistiques des réponses - {packet.title} - document enseignant")
            page = writer.new_page()
            toc.append([1, packet.title, page.number + 1])
            _text(page, MARGIN, writer.y + 14, "Statistiques des réponses", 16, bold=True)
            _text(page, MARGIN, writer.y + 31, _fit(packet.title, WIDTH, 11), 11)
            writer.y += 42
            _notes_summary(writer, packet)
            items = question_statistics(packet.project, packet.pages)
            _stats_table(writer, items)
            if details and packet.advice is not None:
                advice_doc = pymupdf.open(stream=packet.advice.pdf, filetype="pdf")
                advice_docs.append(advice_doc)
                _stats_details(writer, packet, items, advice_doc)
        if len(toc) > 1:
            doc.set_toc(toc)
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()
        for advice_doc in advice_docs:
            advice_doc.close()


def report_pdf(packets: list[Packet], scope: str = "errors", show_marks: bool = True) -> bytes:
    """Dossier complet de la correction, en un seul PDF.

    Pour chaque sujet : les statistiques des réponses, le sujet corrigé (le corrigé expliqué en
    entier, s'il est chargé), puis la copie commentée de chaque étudiant. Les signets suivent ce plan.
    """
    useful = [p for p in packets if any(is_read(page) for page in p.pages)]
    if not useful:
        raise ValueError("Aucune copie corrigée : rien à mettre dans le dossier.")
    doc = pymupdf.open()
    toc: list[list] = []
    try:
        if len(useful) > 1:
            # La promo entière d'abord : toutes les questions posées, par numéro de banque.
            _promo_table(_Writer(doc, "Statistiques de la promo - document enseignant"), packets)
            toc.append([1, "Promo : questions de la banque", 1])
        for packet in useful:
            toc.append([1, packet.title, doc.page_count + 1])
            parts = [("Statistiques des réponses", statistics_pdf([packet]), False)]
            if packet.advice is not None:
                parts.append(("Sujet corrigé", packet.advice.pdf, False))
            parts.append(("Copies commentées", copies_pdf([packet], scope=scope, show_marks=show_marks), True))
            for title, data, keep_toc in parts:
                start = doc.page_count
                toc.append([2, title, start + 1])
                with pymupdf.open(stream=data, filetype="pdf") as part:
                    inner = part.get_toc() if keep_toc else []
                    if keep_toc and not inner:  # une seule copie : pas de signets dans le PDF des copies
                        inner = [[1, student_label(next(p for p in packet.pages if is_read(p))), 1]]
                    doc.insert_pdf(part)
                toc += [[3, label, start + number] for _level, label, number, *_rest in inner]
        doc.set_toc(toc)
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()
