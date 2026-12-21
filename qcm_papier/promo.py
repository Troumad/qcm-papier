"""Devoirs d'une promo : reconnaître les fichiers d'un ou plusieurs sujets.

Un **devoir** est le dossier d'un sujet : son projet qcm-papier (``.json``
avec variantes), son corrigé expliqué (PDF, facultatif : voir ``feedback``)
et les scans de ses copies (PDF ou images), en général dans ``scans/``.
QCM Python le prépare dans ``devoirs/<sujet>/``.

``sort_files`` range les fichiers d'un dossier (un devoir, ou plusieurs) :
sujets, corrigés expliqués, scans. Un corrigé est rendu au sujet dont il a
les bonnes réponses ; quand deux sujets conviendraient, celui du même
dossier l'emporte. Les copies, elles, sont rendues à leur sujet à la
correction, par leur code-barres (``web.session``).
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field

import pymupdf

from . import feedback
from . import project as project_mod
from .model import Project

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp")
# Fichiers écartés sans rien signaler : un dossier de série contient aussi les sujets, leurs sources
# et les corrigés de l'enseignant, dont la correction n'a pas besoin.
NOT_A_PROJECT = "ce n'est pas un projet qcm-papier"
NO_VARIANTS = "projet sans variantes (charger celui qui a servi à imprimer les feuilles)"
NOT_A_SCAN = "PDF sans image : ni un scan de copies, ni un corrigé expliqué"
UNUSED_TYPE = "type de fichier non utilisé"
QUIET = frozenset({NOT_A_PROJECT, NO_VARIANTS, NOT_A_SCAN, UNUSED_TYPE})


@dataclass
class Subject(feedback.Packet):
    """Un sujet de la promo et ses copies."""

    path: str = ""
    advice_file: str = ""
    files: list[str] = field(default_factory=list)


@dataclass
class Promo:
    subjects: list[Subject] = field(default_factory=list)
    # (fichier, raison) des fichiers laissés de côté.
    ignored: list[tuple[str, str]] = field(default_factory=list)
    # Empreintes des projets déjà vus : le même fichier donné deux fois ne compte qu'une fois.
    seen: set[str] = field(default_factory=set)


def _has_variants(project: Project) -> bool:
    return any(k not in ("p", "l") for k in project.variants)


def _load_project(path: str) -> Project | str:
    """Projet avec variantes, ou la raison pour laquelle le fichier est écarté."""
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or "structure" not in data:
            return NOT_A_PROJECT
        project = project_mod.load_project(data)
    except Exception as e:  # noqa: BLE001 - tout JSON étranger est simplement écarté
        return f"projet illisible ({e})"
    if not _has_variants(project):
        return NO_VARIANTS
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
                    promo.ignored.append((name, NOT_A_SCAN))
        elif ext in IMAGE_EXT:
            scans.append(path)
        else:
            promo.ignored.append((name, UNUSED_TYPE))
    _unique_names(promo.subjects)
    _pair_advices(promo, advices)
    return promo, advices, scans
