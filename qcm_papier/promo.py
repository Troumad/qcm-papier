"""Correction d'une promo : plusieurs sujets, plusieurs paquets de copies.

On donne en vrac (ou rangés en dossiers) :

* les projets qcm-papier (``.json`` avec variantes), un par sujet ;
* les scans des copies (PDF ou images) ;
* les corrigés expliqués (PDF, facultatifs : voir ``feedback``).

Chaque page scannée est rendue au sujet dont elle porte une variante (lue
dans son code-barres) : inutile de trier les copies ou de dire quel scan va
avec quel projet. Un corrigé est rendu au sujet dont il a les bonnes
réponses. Quand deux sujets conviendraient, celui du même dossier l'emporte.

Un **devoir** est le dossier d'un sujet : son projet, son corrigé expliqué
et un sous-dossier ``scans/`` (QCM Python les produit dans
``devoirs/<sujet>/``). Une promo se complète devoir après devoir
(``extend``).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field

import pymupdf

from . import feedback, results_export, scanner
from . import project as project_mod
from .model import Project

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp")
Progress = Callable[[int, int, str], None]


@dataclass
class Subject(feedback.Packet):
    """Un sujet de la promo et ses copies."""

    path: str = ""
    advice_file: str = ""
    files: list[str] = field(default_factory=list)


@dataclass
class Promo:
    subjects: list[Subject] = field(default_factory=list)
    # (fichier, n° de page, raison) des pages qu'aucun sujet n'a pu lire.
    unread: list[tuple[str, int, str]] = field(default_factory=list)
    # (fichier, raison) des fichiers laissés de côté.
    ignored: list[tuple[str, str]] = field(default_factory=list)
    # Empreintes des scans déjà corrigés et des projets déjà présents : un devoir ajouté deux fois ne double rien.
    seen: set[str] = field(default_factory=set)

    @property
    def pages(self) -> list[scanner.ScannedPage]:
        return [page for subject in self.subjects for page in subject.pages]


def _has_variants(project: Project) -> bool:
    return any(k not in ("p", "l") for k in project.variants)


def _load_project(path: str) -> Project | str:
    """Projet avec variantes, ou la raison pour laquelle le fichier est écarté."""
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or "structure" not in data:
            return "ce n'est pas un projet qcm-papier"
        project = project_mod.load_project(data)
    except Exception as e:  # noqa: BLE001 - tout JSON étranger est simplement écarté
        return f"projet illisible ({e})"
    if not _has_variants(project):
        return "projet sans variantes (charger celui qui a servi à imprimer les feuilles)"
    return project


def _is_scan(path: str) -> bool:
    """Un PDF de scanner porte une image sur sa première page ; un PDF produit par un logiciel, non."""
    try:
        with pymupdf.open(path) as doc:
            return doc.page_count > 0 and bool(doc[0].get_images())
    except Exception:  # noqa: BLE001
        return False


def _near(path: str, other: str) -> int:
    """0 si les deux fichiers sont dans le même dossier, 1 sinon (clé de tri)."""
    return 0 if os.path.dirname(os.path.abspath(path)) == os.path.dirname(os.path.abspath(other)) else 1


def _unique_names(subjects: list[Subject]) -> None:
    names = [s.project.settings.evaluation_full or s.project.settings.evaluation_short for s in subjects]
    for subject, name in zip(subjects, names, strict=True):
        stem = os.path.splitext(os.path.basename(subject.path))[0]
        if not name:
            subject.name = stem
        elif names.count(name) > 1:
            subject.name = f"{name} - {stem}"
        else:
            subject.name = name


def _digest(path: str) -> str:
    with open(path, "rb") as stream:
        return hashlib.sha256(stream.read()).hexdigest()


def _pair_advices(promo: Promo, advices: list[tuple[str, feedback.Advice]]) -> None:
    """Rend chaque corrigé expliqué au sujet (encore sans corrigé) dont il a les bonnes réponses."""
    for subject in promo.subjects:
        if subject.advice is not None:
            continue
        for path, advice in sorted(advices, key=lambda item: _near(item[0], subject.path)):
            if feedback.advice_mismatch(advice, subject.project) is None:
                subject.advice, subject.advice_file = advice, os.path.basename(path)
                break
    used = {id(s.advice) for s in promo.subjects if s.advice is not None}
    for path, advice in advices:
        if id(advice) not in used:
            promo.ignored.append((os.path.basename(path), "corrigé expliqué : aucun sujet n'a ces bonnes réponses"))


def sort_files(
    paths: list[str], promo: Promo | None = None
) -> tuple[Promo, list[tuple[str, feedback.Advice]], list[str]]:
    """Range les fichiers : sujets (ajoutés à ``promo``), corrigés expliqués et scans."""
    promo = promo if promo is not None else Promo()
    advices: list[tuple[str, feedback.Advice]] = []
    scans: list[str] = []
    for path in sorted(paths):
        name = os.path.basename(path)
        ext = os.path.splitext(name)[1].lower()
        if name.startswith("."):
            continue
        if ext == ".json":
            project = _load_project(path)
            if isinstance(project, str):
                promo.ignored.append((name, project))
            elif _digest(path) in promo.seen:
                promo.ignored.append((name, "sujet déjà dans la promo"))
            else:
                promo.seen.add(_digest(path))
                promo.subjects.append(Subject(project=project, pages=[], path=path))
        elif ext == ".pdf":
            try:
                with open(path, "rb") as stream:
                    advices.append((path, feedback.load_advice(stream.read())))
            except ValueError:
                if _is_scan(path):
                    scans.append(path)
                else:
                    promo.ignored.append((name, "PDF sans image : ni un scan de copies, ni un corrigé expliqué"))
        elif ext in IMAGE_EXT:
            scans.append(path)
        else:
            promo.ignored.append((name, "type de fichier non utilisé"))
    _unique_names(promo.subjects)
    _pair_advices(promo, advices)
    return promo, advices, scans


def _reset(page: scanner.ScannedPage) -> None:
    page.clear_marks()
    page.matrix = page.matrix_inv = None
    page.malus, page.malus_manual = 0.0, False


def correct(
    paths: list[str],
    students: dict | None = None,
    clair: float = 140,
    dpi: int = 150,
    progress: Progress | None = None,
) -> Promo:
    """Corrige tous les scans de ``paths`` avec les sujets de ``paths``."""
    return extend(Promo(), paths, students=students, clair=clair, dpi=dpi, progress=progress)


def extend(
    promo: Promo,
    paths: list[str],
    students: dict | None = None,
    clair: float = 140,
    dpi: int = 150,
    progress: Progress | None = None,
) -> Promo:
    """Ajoute à ``promo`` les sujets, corrigés et scans de ``paths`` (un devoir, ou plusieurs).

    Les nouveaux scans sont corrigés avec tous les sujets de la promo, anciens et nouveaux ; un scan
    ou un sujet déjà ajouté est laissé de côté.
    """
    known = len(promo.subjects)
    _promo, _advices, scans = sort_files(paths, promo)
    if not promo.subjects:
        raise ValueError("Aucun projet qcm-papier avec variantes parmi ces fichiers.")
    if not scans and len(promo.subjects) == known:
        raise ValueError("Aucun scan de copies (PDF ou image) parmi ces fichiers.")
    for subject in promo.subjects:
        subject.project.students = students or subject.project.students
    for i, path in enumerate(scans, 1):
        name = os.path.basename(path)
        digest = _digest(path)
        if digest in promo.seen:
            promo.ignored.append((name, "scan déjà corrigé dans cette promo"))
            continue
        promo.seen.add(digest)
        if progress is not None:
            progress(i - 1, len(scans), f"Correction {i}/{len(scans)} : {name}")
        try:
            pages = scanner.load_pages_from_file(path, dpi=dpi)
        except Exception as e:  # noqa: BLE001
            promo.unread.append((name, 0, f"fichier illisible ({e})"))
            continue
        # Le sujet de la page précédente est essayé d'abord : un scan est en général un paquet d'un même sujet.
        order = sorted(promo.subjects, key=lambda s: _near(s.path, path))
        for number, page in enumerate(pages, 1):
            page.copy_path = path
            for subject in order:
                _reset(page)
                if scanner.auto_check(page, subject.project, clair=clair):
                    subject.pages.append(page)
                    if name not in subject.files:
                        subject.files.append(name)
                    order.remove(subject)
                    order.insert(0, subject)
                    break
            else:
                _reset(page)
                promo.unread.append((name, number, "repères ou code-barres illisibles, ou variante d'aucun sujet"))
    if progress is not None:
        progress(len(scans), len(scans), "Correction terminée")
    return promo


def apply_students(promo: Promo, students: dict) -> int:
    """Levée d'anonymat sur toutes les copies ; renvoie le nombre de copies identifiées."""
    matched = 0
    for subject in promo.subjects:
        subject.project.students = students
    for page in promo.pages:
        student = students.get(page.student_id) if page.student_id else None
        page.student_eid = student.eid if student else None
        page.student_name = student.name if student else None
        page.student_firstname = student.firstname if student else None
        page.student_email = student.email if student else None
        matched += student is not None
    return matched


def summary(promo: Promo) -> dict:
    """État affichable : sujets, copies, anomalies."""
    subjects = []
    for subject in promo.subjects:
        read = [p for p in subject.pages if feedback.is_read(p)]
        notes = [v for v in (scanner.final_value(p) for p in read) if v is not None]
        subjects.append(
            {
                "name": subject.title,
                "project": os.path.basename(subject.path),
                "advice": subject.advice_file,
                "files": list(subject.files),
                "copies": len(read),
                "unidentified": sum(1 for p in read if not p.student_id),
                "anonymous": sum(1 for p in read if p.student_id and not p.student_eid),
                "mean": round(sum(notes) / len(notes), 2) if notes else None,
                "total": next((round(float(p.total), 2) for p in read if p.total), None),
            }
        )
    emails = {p.student_email for p in promo.pages if p.student_email and feedback.is_read(p)}
    return {
        "subjects": subjects,
        "copies": sum(s["copies"] for s in subjects),
        "recipients": len(emails),
        "unread": [{"file": f, "page": n, "reason": r} for f, n, r in promo.unread],
        "ignored": [{"file": f, "reason": r} for f, r in promo.ignored],
    }


def export_notes(promo: Promo, min0: bool = False) -> bytes:
    """Classeur des notes de la promo : feuille Notes et un onglet de réponses par sujet."""
    subjects = [(s.title, s.project, s.pages) for s in promo.subjects if s.pages]
    if not subjects:
        raise ValueError("Aucune copie corrigée à exporter.")
    return results_export.export_promo(subjects, min0=min0)
