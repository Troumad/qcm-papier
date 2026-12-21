"""Export Excel des résultats de la correction (fichier « par défaut », sans ScoDoc).

Le classeur a trois feuilles :

* **Notes** : n° étudiant, nom, prénom, note, remarque (copie non lue, n°
  étudiant illisible, copie incomplète, doublon) ;
* **Réponses** : n° étudiant, nom, prénom, variante, puis une colonne par
  question (dans l'ordre du sujet) et la note. Une question à cocher vaut les
  lettres cochées telles qu'imprimées sur la copie de l'étudiant (« A »,
  « AC »…), « vide » sans réponse, et « A → C » quand la seconde chance est
  utilisée ; une réponse libre vaut les points saisis. La cellule est verte
  pour une réponse juste, jaune pour une réponse en partie juste, rouge pour
  une réponse fausse et grise pour une réponse vide ;
* **Corrigé** : les bonnes lettres de chaque variante (les propositions
  peuvent être mélangées d'une variante à l'autre).
"""

from __future__ import annotations

import io
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import marking, scanner
from .model import Project

EMPTY = "vide"
TO_GRADE = "à noter"

_FILLS = {
    "right": PatternFill("solid", fgColor="C8E6C9"),
    "partial": PatternFill("solid", fgColor="FFF3B0"),
    "wrong": PatternFill("solid", fgColor="F8C9C4"),
    "empty": PatternFill("solid", fgColor="E6E6E6"),
}
_HEADER_FILL = PatternFill("solid", fgColor="DCE3F5")


@dataclass
class _Row:
    student_id: str
    name: str
    firstname: str
    variant: int | None
    note: float | None
    remark: str
    answers: list[tuple[str | float, str | None]]  # (valeur, style)


def _questions(project: Project) -> list[tuple[int, int, str]]:
    """(e, q, titre complet) de chaque question, dans l'ordre du sujet."""
    out = []
    for e, exercise in enumerate(project.structure):
        for q, question in enumerate(exercise.questions):
            out.append((e, q, f"{exercise.name} — {question.name}".strip(" —")))
    return out


def _labels(project: Project, variant_id: int) -> dict[tuple[int, int, int, bool], str]:
    """Lettre imprimée sur la feuille de la variante pour chaque case (e, q, c, joker)."""
    variant = project.variants.variant(variant_id)
    if variant is None:
        return {}
    printed = {(t["x"], t["y"]): str(t["t"]) for t in variant.texts if len(str(t.get("t", ""))) == 1}
    labels = {}
    for m in variant.marks:
        if m.get("r") is None or m.get("c") is None:
            continue
        labels[(m["e"], m["q"], m["c"], bool(m.get("joker")))] = printed.get((m["x"], m["y"]), chr(65 + m["c"]))
    return labels


def _letters(labels: dict, e: int, q: int, choices: Iterable[int], joker: bool) -> str:
    return "".join(sorted(labels.get((e, q, c, joker), chr(65 + c)) for c in choices))


def _answer(
    project: Project, page: scanner.ScannedPage, labels: dict, e: int, q: int
) -> tuple[str | float, str | None]:
    question = project.structure[e].questions[q]
    if question.manual:
        mark = marking.find_question_mark(page.marks, e, q)
        if mark is None or mark.get("value") is None:
            return TO_GRADE, None
        value = float(mark["value"])
        return value, "right" if value >= float(question.gain) else ("partial" if value > 0 else "wrong")
    checked = {False: [], True: []}
    for m in page.marks:
        if scanner.is_box(m) and (m["e"], m["q"]) == (e, q) and m.get("checked"):
            checked[bool(m.get("j"))].append(m["c"])
    main = _letters(labels, e, q, checked[False], False) or EMPTY
    text = f"{main} → {_letters(labels, e, q, checked[True], True)}" if checked[True] else main
    if not checked[False] and not checked[True]:
        return EMPTY, "empty"
    if not question.check:
        return text, None
    value, total, _ok = marking.question_score(question, page.marks, e, q)
    if total > 0 and value >= total:
        return text, "right"
    return text, "partial" if value > 0 else "wrong"


def _remark(page: scanner.ScannedPage, duplicated: bool) -> str:
    if page.matrix_inv is None or page.variant_id is None:
        return "copie non lue"
    notes = []
    if page.student_id is None:
        notes.append("n° étudiant non trouvé")
    if not page.complete:
        notes.append("incomplète")
    if duplicated:
        notes.append("doublon")
    return ", ".join(notes)


def build_rows(project: Project, pages: list[scanner.ScannedPage], min0: bool = False) -> list[_Row]:
    """Une ligne par page, triées par nom, prénom puis n° étudiant (pages non identifiées à la fin)."""
    questions = _questions(project)
    seen = Counter(p.student_eid or p.student_id for p in pages if p.student_id)
    rows = []
    for page in pages:
        read = page.matrix_inv is not None and page.variant_id is not None
        note = scanner.final_value(page) if read else None
        if note is not None:
            note = round(max(note, 0.0) if min0 else note, 2)
        labels = _labels(project, page.variant_id) if read else {}
        answers = [_answer(project, page, labels, e, q) if read else ("", None) for e, q, _ in questions]
        key = page.student_eid or page.student_id
        rows.append(
            _Row(
                student_id=page.student_id or "",
                name=page.student_name or "",
                firstname=page.student_firstname or "",
                variant=page.variant_id,
                note=note,
                remark=_remark(page, bool(key) and seen[key] > 1),
                answers=answers,
            )
        )
    rows.sort(key=lambda r: (not r.student_id, r.name.lower(), r.firstname.lower(), r.student_id))
    return rows


def _header(ws, titles: list[str]) -> None:
    ws.append(titles)
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")


def _widths(ws, widths: dict[int, float]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = width


def _answers_sheet(ws, rows: list[_Row], questions: list[tuple[int, int, str]]) -> None:
    """Feuille « Réponses » : une ligne par copie, une colonne colorée par question."""
    titles = [f"Q{n}" for n in range(1, len(questions) + 1)]
    _header(ws, ["N° étudiant", "Nom", "Prénom", "Variante", *titles, "Note"])
    for n, (_e, _q, title) in enumerate(questions):
        ws.cell(row=1, column=5 + n).comment = Comment(title, "QCM-Papier")
    for r in rows:
        ws.append([r.student_id, r.name, r.firstname, r.variant, *(v for v, _ in r.answers), r.note])
        line = ws.max_row
        for n, (_v, style) in enumerate(r.answers):
            cell = ws.cell(row=line, column=5 + n)
            cell.alignment = Alignment(horizontal="center")
            if style:
                cell.fill = _FILLS[style]
        ws.cell(row=line, column=5 + len(questions)).number_format = "0.00"
    _widths(ws, {1: 13, 2: 22, 3: 18, 4: 9, **{5 + n: 7 for n in range(len(questions))}})
    ws.freeze_panes = "E2"
    ws.auto_filter.ref = ws.dimensions


def _key_lines(project: Project, rows: list[_Row], questions: list[tuple[int, int, str]]) -> list[list]:
    """Bonnes lettres de chaque variante rencontrée : [variante, Q1, Q2…]."""
    lines = []
    for vid in sorted({r.variant for r in rows if r.variant is not None}):
        labels = _labels(project, vid)
        line: list = [vid]
        for e, q, _ in questions:
            question = project.structure[e].questions[q]
            if question.manual:
                line.append(f"/{float(question.gain):g}")
                continue
            line.append(_letters(labels, e, q, [c for c, ch in enumerate(question.choices) if ch.correct], False))
        lines.append(line)
    return lines


def _sheet_title(name: str, used: set[str]) -> str:
    """Nom d'onglet valable pour Excel (31 caractères, sans / \\ ? * [ ] :), unique."""
    base = "".join("-" if c in "/\\?*[]:" else c for c in name).strip().strip("'") or "Sujet"
    title, n = base[:31], 1
    while title.lower() in used:
        n += 1
        suffix = f" ({n})"
        title = base[: 31 - len(suffix)] + suffix
    used.add(title.lower())
    return title


def export_promo(subjects: list[tuple[str, Project, list[scanner.ScannedPage]]], min0: bool = False) -> bytes:
    """Classeur d'une promo corrigée sur plusieurs sujets.

    ``subjects`` : (nom, projet, pages) de chaque sujet. Feuille **Notes** : tous les étudiants, avec leur
    sujet. Puis **un onglet par sujet** : les réponses question par question (les questions diffèrent d'un sujet
    à l'autre) et, dessous, les bonnes réponses de chaque variante.
    """
    wb = Workbook()
    notes = wb.active
    notes.title = "Notes"
    _header(notes, ["N° étudiant", "Nom", "Prénom", "Sujet", "Note", "Remarque"])
    used = {"notes"}
    all_rows = []
    sheets = []
    for name, project, pages in subjects:
        rows = build_rows(project, pages, min0=min0)
        sheets.append((_sheet_title(name, used), project, rows))
        all_rows += [(r, sheets[-1][0]) for r in rows]
    # Un étudiant présent dans deux sujets (copie mal rangée, rattrapage) : signalé sur ses deux lignes.
    seen = Counter(r.student_id for r, _ in all_rows if r.student_id)
    all_rows.sort(
        key=lambda item: (not item[0].student_id, item[0].name.lower(), item[0].firstname.lower(), item[0].student_id)
    )
    for r, title in all_rows:
        remark = r.remark
        if r.student_id and seen[r.student_id] > 1 and "doublon" not in remark:
            remark = ", ".join(filter(None, [remark, "doublon"]))
        notes.append([r.student_id, r.name, r.firstname, title, r.note, remark])
        notes.cell(row=notes.max_row, column=5).number_format = "0.00"
    _widths(notes, {1: 13, 2: 24, 3: 20, 4: 28, 5: 8, 6: 34})
    notes.freeze_panes = "A2"
    notes.auto_filter.ref = notes.dimensions
    for title, project, rows in sheets:
        ws = wb.create_sheet(title)
        questions = _questions(project)
        _answers_sheet(ws, rows, questions)
        ws.append([])
        for line in _key_lines(project, rows, questions):
            ws.append(["Corrigé", "", "", *line])
            for cell in ws[ws.max_row]:
                cell.font = Font(bold=True)
                cell.alignment = Alignment(horizontal="center")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_results(project: Project, pages: list[scanner.ScannedPage], min0: bool = False) -> bytes:
    """Classeur Excel (.xlsx) des résultats : feuilles Notes, Réponses et Corrigé."""
    rows = build_rows(project, pages, min0=min0)
    questions = _questions(project)
    wb = Workbook()

    notes = wb.active
    notes.title = "Notes"
    _header(notes, ["N° étudiant", "Nom", "Prénom", "Note", "Remarque"])
    for r in rows:
        notes.append([r.student_id, r.name, r.firstname, r.note, r.remark])
        notes.cell(row=notes.max_row, column=4).number_format = "0.00"
    _widths(notes, {1: 13, 2: 24, 3: 20, 4: 8, 5: 34})
    notes.freeze_panes = "A2"
    notes.auto_filter.ref = notes.dimensions

    answers = wb.create_sheet("Réponses")
    titles = [f"Q{n}" for n in range(1, len(questions) + 1)]
    _answers_sheet(answers, rows, questions)

    key = wb.create_sheet("Corrigé")
    _header(key, ["Variante", *titles])
    for line in _key_lines(project, rows, questions):
        key.append(line)
    key.append([])
    key.append(["Questions :"])
    for n, (_e, _q, title) in enumerate(questions, 1):
        key.append([f"Q{n}", title])
    _widths(key, {1: 10, **{2 + n: 7 for n in range(len(questions))}})
    key.freeze_panes = "B2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
