"""État d'une session de l'interface web (une personne, sur sa machine).

Regroupe les actions de l'interface GTK (``ui/app.py``) sans code
d'interface : projet, copies à corriger, pages corrigées, levée d'anonymat,
export Scodoc, alignement manuel, sauvegarde et reprise d'une correction.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .. import (
    editing,
    feedback,
    generator,
    mail_config,
    mailing,
    manual_grading,
    pdf_preview,
    pdf_writer,
    promo,
    results_export,
    scanner,
    scodoc,
    scodoc_api,
    scodoc_config,
)
from .. import project as project_mod
from ..marking import score_page
from ..model import Project

CLAIR_DEFAULT = 140


@dataclass
class CopyFile:
    """Un fichier de copies (PDF ou image) chargé dans la session."""

    path: str
    name: str
    checked: bool = True
    n_ok: int = 0
    n_err: int = 0
    n_pages: int = 0
    # Sujet du devoir avec lequel le fichier est arrivé : il est essayé d'abord, ce qui départage
    # deux sujets qui portent les mêmes numéros de variante.
    project: Project | None = None


@dataclass
class MarkedPage:
    """Une page lue, corrigée ou non. ``project`` : le sujet qui l'a lue (None : aucun)."""

    page: scanner.ScannedPage
    file_name: str
    restored: bool = False
    project: Project | None = None


@dataclass
class Devoir:
    """Un sujet ajouté à côté du projet ouvert : son projet et son corrigé expliqué."""

    project: Project
    file: str = ""
    advice: feedback.Advice | None = None
    advice_name: str = ""
    # Chemin du projet dans le dossier donné (« série/devoirs/sujet/projet.json ») : il distingue
    # deux sujets de même nom venus de deux séries.
    origin: str = ""
    # Rang du sujet (ordre de chargement) : il ne change pas quand on affiche un autre sujet.
    rank: int = 0
    # État d'enregistrement du projet, gardé pendant qu'un autre sujet est affiché.
    saved_token: str = ""
    stale: bool = False


@dataclass
class Job:
    """Tâche longue en arrière-plan (correction, rechargement)."""

    kind: str = ""
    running: bool = False
    done: int = 0
    total: int = 0
    message: str = ""
    error: str = ""


def _safe_name(name: str) -> str:
    base = os.path.basename(name or "fichier")
    return re.sub(r"[^\w.\-]+", "_", base) or "fichier"


def failure_reason(page: scanner.ScannedPage) -> str | None:
    """Raison d'échec affichée pour une page, ou None si elle est corrigée."""
    if page.matrix_inv is not None and page.variant_id is not None and page.student_id is not None:
        return None
    if page.variant_id is not None and page.student_id is None:
        return "N° étudiant non trouvé"
    if page.variant_id is None:
        return "Code-barres non trouvé"
    return "Échec alignement"


def _label_font(size: int = 16):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


class Session:
    def __init__(self, work_dir: str | None = None):
        self.lock = threading.RLock()
        self.work_dir = work_dir or tempfile.mkdtemp(prefix="qcm-papier-")
        self.project = Project()
        self.project_path: str | None = None
        self.copies: list[CopyFile] = []
        self.pages: list[MarkedPage] = []
        self.notes: dict[str, float] = {}
        self.clair = CLAIR_DEFAULT
        self.job = Job()
        self.scodoc_client: scodoc_api.ScoDocClient | None = None
        # Envoi des copies par mail : commandes et compte-rendu du dernier envoi.
        self.mail_control: mailing.SendControl | None = None
        self.mail_reports: list[dict[str, Any]] = []
        self.mail_retrying = False
        # Sujet rendu pour l'aperçu, gardé entre deux pages affichées.
        self.preview_pdf: bytes | None = None
        self.variants_stale = False
        # Corrigé expliqué du projet (copies commentées) et dernière copie commentée affichée.
        self.advice: feedback.Advice | None = None
        self.advice_name = ""
        self._feedback_cache: tuple[tuple, bytes] | None = None
        # Promo à plusieurs sujets : les devoirs ajoutés au projet ouvert. Leurs copies sont
        # corrigées avec celles du projet, chaque page étant rendue au sujet de son code-barres.
        self.devoirs: list[Devoir] = []
        self.project_file = ""
        self.project_origin = ""
        self.project_rank = 0
        self.saved_project_token = self.project_token()
        self.correction_revision = 0
        self.saved_correction_revision = 0

    def project_token(self) -> str:
        return hashlib.sha256(self.project_json().encode("utf-8")).hexdigest()

    @staticmethod
    def _token_of(project: Project, stale: bool = False) -> str:
        """Jeton d'un projet qui n'est pas affiché (même calcul que ``project_token``)."""
        data = json.loads(project_mod.project_to_json(project))
        if stale:
            data["web_variants_stale"] = True
        return hashlib.sha256(json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")).hexdigest()

    def work_state(self) -> dict[str, Any]:
        with self.lock:
            token = self.project_token()
            return {
                "project_token": token,
                "correction_token": self.correction_revision,
                "project_dirty": token != self.saved_project_token,
                "correction_dirty": self.correction_revision != self.saved_correction_revision,
                "running": self.job.running,
                "variants_stale": self.variants_stale,
            }

    def acknowledge_save(self, project_token: str | None, correction_token: int | None) -> None:
        # Une sauvegarde ancienne ne valide pas les modifications faites pendant l'écriture.
        with self.lock:
            if project_token == self.project_token():
                self.saved_project_token = project_token
            if correction_token == self.correction_revision and not self.job.running:
                self.saved_correction_revision = correction_token

    def subject_bundle(self) -> bytes:
        with self.lock:
            pdf = self.generate_pdf()
            name = _safe_name(self.project.settings.evaluation_short or "sujet")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(f"{name}.pdf", pdf)
                archive.writestr(f"{name}.json", self.project_json())
            return buf.getvalue()

    # ------------------------------------------------------------------
    # Projet
    # ------------------------------------------------------------------
    def new_project(self) -> None:
        with self.lock:
            self.project = Project()
            self.variants_stale = False
            self.project_path = None
            self.project_file = self.project_origin = ""
            self.project_rank = 0
            self.copies = []
            self.pages = []
            self.notes = {}
            self.preview_pdf = None
            self.devoirs = []
            self.clear_advice()

    def load_project(self, path: str) -> None:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        project = project_mod.load_project(data)
        editing.apply_info_defaults(project.settings)
        with self.lock:
            self.project = project
            self.variants_stale = bool(data.get("web_variants_stale", False))
            self.project_path = path
            self.preview_pdf = None
            self.saved_project_token = self.project_token()

    def project_json(self) -> str:
        data = json.loads(project_mod.project_to_json(self.project))
        if self.variants_stale:
            data["web_variants_stale"] = True
        return json.dumps(data, indent=2, ensure_ascii=False)

    def save_project(self) -> str:
        """Enregistre dans le fichier d'origine (projet ouvert depuis un chemin)."""
        if not self.project_path:
            raise ValueError("Projet sans fichier d'origine : utilisez « Télécharger ».")
        with open(self.project_path, "w", encoding="utf-8") as stream:
            stream.write(self.project_json())
        return self.project_path

    def variant_ids(self) -> list[str]:
        return [k for k in self.project.variants if k not in ("p", "l")]

    def generate_variants(self) -> tuple[list[int], list[int]]:
        with self.lock:
            success, failed = generator.generate_all(self.project, retry=True)
            self.project.settings.generate_variants = ";".join(str(i) for i in success + failed)
            self.variants_stale = False
            self.preview_pdf = None
        return success, failed

    def generate_pdf(self) -> bytes:
        if self.variants_stale:
            raise ValueError(
                "Le sujet a été modifié : cliquez sur « Générer les variantes » avant d'exporter le PDF, puis enregistrez le JSON à jour."
            )
        if not self.variant_ids():
            raise ValueError("Aucune variante : générez d'abord les variantes.")
        return pdf_writer.generate_pdf(self.project)

    def refresh_preview(self) -> list[tuple[float, float]]:
        """Régénère le sujet pour l'aperçu et renvoie la taille de ses pages."""
        with self.lock:
            self.preview_pdf = self.generate_pdf()
            return pdf_preview.page_sizes(self.preview_pdf)

    def preview_image(self, index: int, dpi: int) -> bytes:
        """PNG d'une page du sujet, rendu à la demande."""
        with self.lock:
            if self.preview_pdf is None:
                self.preview_pdf = self.generate_pdf()
            pdf = self.preview_pdf
        return pdf_preview.render_page(pdf, index, dpi)

    # ------------------------------------------------------------------
    # Copies
    # ------------------------------------------------------------------
    def add_copy(self, filename: str, data: bytes) -> CopyFile:
        folder = os.path.join(self.work_dir, "copies")
        os.makedirs(folder, exist_ok=True)
        name = _safe_name(filename)
        stem, ext = os.path.splitext(name)
        path = os.path.join(folder, name)
        n = 1
        while os.path.exists(path):
            path = os.path.join(folder, f"{stem}_{n}{ext}")
            n += 1
        with open(path, "wb") as f:
            f.write(data)
        copy = CopyFile(path=path, name=os.path.basename(path))
        with self.lock:
            self.copies.append(copy)
        return copy

    def remove_copies(self, indices: list[int]) -> None:
        with self.lock:
            removed = {self.copies[i].path for i in indices if 0 <= i < len(self.copies)}
            self.copies = [c for c in self.copies if c.path not in removed]
            self.pages = [p for p in self.pages if p.page.copy_path not in removed]
            self.notes = self._collect_notes()

    def set_copy_checked(self, index: int, checked: bool) -> None:
        with self.lock:
            self.copies[index].checked = checked

    # ------------------------------------------------------------------
    # Correction
    # ------------------------------------------------------------------
    def _start_job(self, kind: str, total: int, work: Callable[[], None]) -> None:
        with self.lock:
            if self.job.running:
                raise RuntimeError("Une tâche est déjà en cours.")
            self.job = Job(kind=kind, running=True, total=total)

        def run() -> None:
            try:
                work()
            except Exception as e:  # noqa: BLE001 - l'erreur est affichée dans l'interface
                self.job.error = str(e)
            finally:
                with self.lock:
                    if kind not in ("mail", "promo"):  # ni les mails ni la promo ne modifient la correction
                        self.correction_revision += 1
                    if kind == "reprise" and not self.job.error:
                        self.saved_project_token = self.project_token()
                        self.saved_correction_revision = self.correction_revision
                    self.job.running = False

        threading.Thread(target=run, daemon=True).start()

    def start_correction(self) -> None:
        if not self.variant_ids():
            raise ValueError("Aucune variante : chargez un projet avec variantes générées.")
        to_correct = [c for c in self.copies if c.checked]
        if not to_correct:
            raise ValueError("Aucune copie à corriger (cochez les fichiers souhaités).")
        self._start_job("correction", len(to_correct), lambda: self._correct(to_correct))

    # -- Sujets : le projet affiché et les autres devoirs ----------------
    def _slots(self) -> list[Devoir]:
        """Tous les sujets dans l'ordre de chargement, le projet affiché compris."""
        shown = Devoir(
            self.project,
            self.project_file or os.path.basename(self.project_path or ""),
            self.advice,
            self.advice_name,
            self.project_origin,
            self.project_rank,
        )
        return sorted([shown, *self.devoirs], key=lambda d: d.rank)

    def _projects(self) -> list[Project]:
        return [slot.project for slot in self._slots()]

    def _project_of(self, marked: MarkedPage) -> Project:
        """Sujet d'une page ; le projet affiché pour une page qu'aucun sujet n'a lue."""
        if marked.project is not None and any(marked.project is p for p in self._projects()):
            return marked.project
        return self.project

    def _project_for(self, page: scanner.ScannedPage) -> Project:
        marked = next((m for m in self.pages if m.page is page), None)
        return self._project_of(marked) if marked is not None else self.project

    def _advice_of(self, project: Project) -> feedback.Advice | None:
        if project is self.project:
            return self.advice
        return next((d.advice for d in self.devoirs if d.project is project), None)

    def _mailed(self) -> set[str]:
        """Adresses déjà servies, quel que soit le sujet affiché."""
        return set().union(*(p.mailed for p in self._projects()))

    def _titles(self) -> list[str]:
        """Nom de chaque sujet, dans l'ordre de ``_projects``.

        Deux sujets de même nom sont distingués par le premier dossier (ou fichier) de leur
        chemin qui diffère, à défaut par leur rang.
        """
        slots = self._slots()
        names = [
            d.project.settings.evaluation_full
            or d.project.settings.evaluation_short
            or os.path.splitext(d.file)[0]
            or "QCM"
            for d in slots
        ]
        titles = list(names)
        for name in {n for n in names if names.count(n) > 1}:
            same = [k for k, other in enumerate(names) if other == name]
            paths = {
                k: [os.path.splitext(part)[0] for part in re.split(r"[\\/]+", slots[k].origin or slots[k].file) if part]
                for k in same
            }
            marks = {
                k: next(
                    (part for i, part in enumerate(paths[k]) if any(paths[j][i : i + 1] != [part] for j in same)),
                    "",
                )
                for k in same
            }
            distinct = all(marks.values()) and len(set(marks.values())) == len(same)
            for rank, k in enumerate(same, 1):
                titles[k] = f"{name} - {marks[k]}" if distinct else f"{name} ({rank})"
        return titles

    def activate(self, rank: int) -> None:
        """Affiche le sujet de rang ``rank`` dans les onglets Informations, Structure et Génération.

        Le projet affiché jusque-là devient un devoir comme les autres ; la correction n'est pas
        touchée (chaque page garde son sujet).
        """
        with self.lock:
            if self.job.running:
                raise RuntimeError("Attendez la fin de la tâche en cours pour changer de sujet.")
            if rank == self.project_rank:
                return
            position = next((i for i, d in enumerate(self.devoirs) if d.rank == rank), None)
            if position is None:
                raise ValueError("Sujet inconnu.")
            incoming = self.devoirs[position]
            self.devoirs[position] = Devoir(
                self.project,
                self.project_file or os.path.basename(self.project_path or ""),
                self.advice,
                self.advice_name,
                self.project_origin,
                self.project_rank,
                self.saved_project_token,
                self.variants_stale,
            )
            self.project, self.project_file, self.project_origin = incoming.project, incoming.file, incoming.origin
            self.advice, self.advice_name, self.project_rank = incoming.advice, incoming.advice_name, incoming.rank
            self.variants_stale = incoming.stale
            self.saved_project_token = incoming.saved_token or self.project_token()
            self.project_path = None
            self.preview_pdf = None
            self._feedback_cache = None

    def _packets(self) -> list[feedback.Packet]:
        """Un paquet par sujet : son projet, ses pages et son corrigé expliqué."""
        return [
            feedback.Packet(
                project,
                [m.page for m in self.pages if self._project_of(m) is project],
                self._advice_of(project),
                name=title,
            )
            for project, title in zip(self._projects(), self._titles(), strict=True)
        ]

    def _read_page(
        self, page: scanner.ScannedPage, order: list[Project], hint: Project | None = None
    ) -> Project | None:
        """Corrige la page avec le premier sujet qui reconnaît son code-barres.

        ``hint`` (le sujet du devoir d'où vient le fichier) est essayé d'abord : deux sujets peuvent
        porter les mêmes numéros de variante. ``order`` est réordonné : le sujet trouvé sera essayé
        d'abord pour la page suivante (un scan est en général un paquet d'un même sujet).
        """
        tries = order if hint is None else [hint, *(p for p in order if p is not hint)]
        for n, project in enumerate(tries):
            if n:
                page.clear_marks()
                page.matrix = page.matrix_inv = None
            if scanner.auto_check(page, project, clair=self.clair):
                order.remove(project)
                order.insert(0, project)
                return project
        return None

    def _correct(self, to_correct: list[CopyFile]) -> None:
        with self.lock:
            # Les pages des fichiers non recorrigés restent : on peut ajouter un devoir après coup.
            redo = {copy.path for copy in to_correct}
            self.pages = [m for m in self.pages if m.page.copy_path not in redo]
            order = self._projects()
        n_ok = n_err = 0
        for i, copy in enumerate(to_correct, 1):
            self.job.message = f"Correction {i}/{len(to_correct)} : {copy.name}"
            copy.n_ok = copy.n_err = 0
            try:
                pages = scanner.load_pages_from_file(copy.path, dpi=150)
            except Exception as e:  # noqa: BLE001
                copy.n_err, copy.n_pages = 1, 1
                n_err += 1
                self.job.message = f"{copy.name} : erreur ({e})"
                continue
            copy.n_pages = len(pages)
            for page in pages:
                page.copy_path = copy.path
                hint = copy.project if any(copy.project is p for p in order) else None
                project = self._read_page(page, order, hint)
                if project is not None:
                    copy.n_ok += 1
                    n_ok += 1
                else:
                    copy.n_err += 1
                    n_err += 1
                with self.lock:
                    self.pages.append(MarkedPage(page=page, file_name=copy.name, project=project))
            copy.checked = False
            self.job.done = i
        with self.lock:
            self.notes = self._collect_notes()
        self.job.message = f"{n_ok} corrigée(s), {n_err} en erreur sur {len(to_correct)} fichier(s)."

    def _collect_notes(self) -> dict[str, float]:
        """Notes par EID après levée d'anonymat, sinon par n° étudiant."""
        notes: dict[str, float] = {}
        for marked in self.pages:
            page = marked.page
            key = page.student_eid or page.student_id
            if key and page.value is not None and failure_reason(page) is None:
                notes.setdefault(key, float(scanner.final_value(page)))
        return notes

    def page_info(self, index: int) -> dict[str, Any]:
        marked = self.pages[index]
        page = marked.page
        reason = "Non lue" if marked.restored and page.variant_id is None and not page.marks else failure_reason(page)
        name = f"{page.student_name or ''} {page.student_firstname or ''}".strip()
        return {
            "index": index,
            "file": marked.file_name,
            "variant": page.variant_id,
            "subject": self._titles()[self._subject_number(marked) - 1] if self.devoirs else "",
            "subject_number": self._subject_number(marked) if self.devoirs else None,
            "student_id": page.student_id,
            "student": name or page.student_id or "",
            "email": page.student_email or "",
            "mailed": bool(page.student_email) and page.student_email in self._mailed(),
            "note": scanner.final_value(page) if page.matrix_inv is not None else None,
            "total": page.total,
            "complete": page.complete,
            "malus": page.malus,
            "status": reason or ("complète" if page.complete else "incomplète"),
            "failed": reason is not None,
            "aligned": page.matrix_inv is not None,
            "identified": bool(page.student_eid),
            "forced": sum(1 for m in page.marks if "forced" in m),
        }

    def _subject_number(self, marked: MarkedPage) -> int:
        """Numéro du sujet d'une page (1 pour le premier chargé)."""
        owner = self._project_of(marked)
        return next(n for n, p in enumerate(self._projects(), 1) if p is owner)

    def results(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self.page_info(i) for i in range(len(self.pages))]

    # ------------------------------------------------------------------
    # Envoi des copies par mail
    # ------------------------------------------------------------------
    def _marked_pages(self) -> list[tuple[str, scanner.ScannedPage]]:
        return [(m.file_name, m.page) for m in self.pages]

    def _ds_name(self) -> str:
        settings = self.project.settings
        return settings.evaluation_full or settings.evaluation_short

    def mail_state(self) -> dict[str, Any]:
        """Résumé avant envoi, progression et compte-rendu du dernier envoi."""
        with self.lock:
            recipients = mailing.group_by_email(self._marked_pages())
            mailed = self._mailed()
            already = [r for r in recipients if r.email in mailed]
            pending = [r for r in recipients if r.email not in mailed] or recipients
            ds_name = self._ds_name()
            try:
                loaded = mail_config.load_account()
                account = {**vars(loaded), "complete": loaded.complete}
            except mail_config.MailConfigError as e:
                account = {"complete": False, "error": str(e)}
            running = self.job.running and self.job.kind == "mail"
            return {
                "recipients": len(pending),
                "pages": sum(len(r.pages) for r in pending),
                "already": len(already),
                "total": len(recipients),
                "account": account,
                "ds_name": ds_name,
                "subject": f"Votre copie corrigée — {ds_name}" if ds_name else "Votre copie corrigée",
                "body": mailing.DEFAULT_BODY,
                "advice": any(p.advice is not None for p in self._packets()),
                "running": running,
                "retrying": running and self.mail_retrying,
                "job": vars(self.job).copy() if self.job.kind == "mail" else None,
                "reports": list(self.mail_reports),
            }

    def start_mail(
        self,
        password: str,
        subject: str = "",
        body: str = "",
        include_breakdown: bool = True,
        selftest: bool = False,
        resend: bool = False,
        index: int | None = None,
        address: str = "",
        commented: bool = False,
        scope: str = "errors",
        show_marks: bool = True,
    ) -> None:
        """Envoie les copies en arrière-plan (toutes, ou celle de la page ``index``).

        Le mot de passe ne sert qu'à cet envoi : il n'est ni stocké ni renvoyé.
        ``commented`` : la pièce jointe est la copie commentée en PDF (copie, erreurs et corrigé
        expliqué, étendue ``scope``) au lieu de l'image de la copie. Sans ``show_marks``, ni note
        ni points ne partent (notes provisoires).
        """
        if not password:
            raise ValueError("Mot de passe SMTP manquant : il est demandé à chaque envoi, jamais mémorisé.")
        if scope not in feedback.SCOPES:
            raise ValueError("Étendue inconnue : « errors » ou « all ».")
        include_breakdown = include_breakdown and show_marks
        with self.lock:
            if index is not None:
                page = self.pages[index].page
                email = (address or "").strip() or (page.student_email or "")
                if not email:
                    raise ValueError("Aucune adresse pour cette copie : levez l'anonymat ou saisissez une adresse.")
                if page.matrix_inv is None or page.variant_id is None:
                    raise ValueError("Copie non corrigée : rien à envoyer.")
                name = f"{page.student_name or ''} {page.student_firstname or ''}".strip()
                recipients = [mailing.Recipient(email=email, name=name, pages=[page])]
            else:
                recipients = mailing.group_by_email(self._marked_pages())
                if not resend:
                    mailed = self._mailed()
                    recipients = [r for r in recipients if r.email not in mailed] or recipients
            if selftest:
                account = mail_config.load_account()
                recipients = [
                    mailing.Recipient(
                        email=account.sender or account.username, name=f"[Test → {r.display}]", pages=r.pages
                    )
                    for r in recipients
                ]
            if not recipients:
                raise ValueError("Aucun destinataire : chargez la table étudiants (levée d'anonymat) puis corrigez.")
            project = self.project
            projects = self._projects()
            packets = self._packets()
            ds_name = self._ds_name() if len(packets) == 1 else ""
            if len(packets) > 1:
                # Plusieurs sujets : le décompte de chaque copie se calcule avec son propre projet.
                for recipient in recipients:
                    wanted = {id(p) for p in recipient.pages}
                    parts = (
                        mailing.pages_breakdown(pk.project, [p for p in pk.pages if id(p) in wanted]) for pk in packets
                    )
                    recipient.breakdown = "\n\n".join(filter(None, parts))
            control = mailing.SendControl()
            self.mail_control = control
            self.mail_reports = []
            self.mail_retrying = False
        # Envoyés de cet envoi, reportés dans le projet sous verrou (le projet
        # est lu par d'autres requêtes pendant l'envoi).
        sent: set[str] = set()

        def remember() -> None:
            if not selftest:
                with self.lock:
                    # Dans chaque sujet : l'envoi est retenu quel que soit le projet enregistré.
                    for each in projects:
                        each.mailed |= sent

        def progress(i, total, ok, failed, retry=0, seconds=0) -> None:
            remember()
            self.mail_retrying = bool(retry)
            self.job.done = i - 1
            message = f"Envoi des copies {i}/{total} ({ok} envoyé(s), {failed} échec(s))"
            if retry:
                message += f" — essai {retry + 1} refusé" + (f", nouvel essai dans {seconds} s" if seconds else "")
            self.job.message = message

        def attach() -> None:
            """Copie commentée de chaque destinataire, à la place de l'image de sa copie."""
            for n, recipient in enumerate(recipients, 1):
                self.job.message = f"Préparation des copies commentées {n}/{len(recipients)}"
                with self.lock:
                    data = feedback.copies_pdf(packets, scope=scope, show_marks=show_marks, only=recipient.pages)
                recipient.attachments = [("copie_commentee.pdf", "application/pdf", data)]

        def work() -> None:
            if commented:
                attach()
            try:
                reports = mailing.send_all(
                    recipients,
                    subject or "Votre copie corrigée",
                    body or mailing.DEFAULT_BODY,
                    progress=progress,
                    project=project,
                    password=password,
                    ds_name=ds_name,
                    include_breakdown=include_breakdown,
                    mailed=sent,
                    control=control,
                )
                error = ""
            except mailing.MailingError as e:
                reports, error = e.reports, str(e)
            remember()
            ok = sum(1 for r in reports if r.sent)
            with self.lock:
                self.mail_reports = [
                    {
                        "email": r.recipient.email,
                        "name": r.recipient.display,
                        "sent": r.sent,
                        "error": r.error,
                        "kind": r.error_kind,
                    }
                    for r in reports
                ]
                self.mail_control = None
                self.mail_retrying = False
            self.job.done = len(reports)
            remaining = len(recipients) - len(reports)
            message = f"{ok} mail(s) envoyé(s), {len(reports) - ok} échec(s)"
            if remaining:
                message += f", {remaining} non contacté(s)"
            self.job.message = message + (" — envoi annulé." if control.cancelled else ".")
            if error:
                raise mailing.MailingError(error)

        self._start_job("mail", len(recipients), work)

    def mail_cancel(self) -> None:
        control = self.mail_control
        if control is not None:
            control.cancel()

    def mail_skip(self) -> None:
        control = self.mail_control
        if control is not None:
            control.skip()

    # ------------------------------------------------------------------
    # Copies commentées et statistiques (corrigé expliqué facultatif)
    # ------------------------------------------------------------------
    def set_advice(self, name: str, data: bytes) -> str:
        """Charge un corrigé expliqué pour le sujet dont il a les bonnes réponses ; renvoie ce sujet."""
        advice = feedback.load_advice(data)
        with self.lock:
            if not self.devoirs:
                feedback.check_advice(advice, self.project)
            for project, title in zip(self._projects(), self._titles(), strict=True):
                if feedback.advice_mismatch(advice, project) is None:
                    self._set_advice(project, advice, _safe_name(name))
                    return title
        raise ValueError("Ce corrigé ne correspond à aucun des sujets chargés (bonnes réponses différentes).")

    def _set_advice(self, project: Project, advice: feedback.Advice | None, name: str) -> None:
        if project is self.project:
            self.advice, self.advice_name = advice, name
        else:
            devoir = next(d for d in self.devoirs if d.project is project)
            devoir.advice, devoir.advice_name = advice, name
        self._feedback_cache = None

    def clear_advice(self) -> None:
        with self.lock:
            self.advice, self.advice_name = None, ""
            for devoir in self.devoirs:
                devoir.advice, devoir.advice_name = None, ""
            self._feedback_cache = None

    def devoirs_state(self) -> list[dict[str, Any]]:
        """Les sujets chargés, dans l'ordre : corrigé expliqué, copies lues, sujet affiché."""
        with self.lock:
            return [
                {
                    "number": n,
                    "rank": slot.rank,
                    "name": packet.title,
                    "project": slot.file,
                    "advice": slot.advice_name if packet.advice is not None else "",
                    "variants": sum(1 for k in packet.project.variants if k not in ("p", "l")),
                    "copies": sum(1 for page in packet.pages if feedback.is_read(page)),
                    "open": slot.project is self.project,
                }
                for n, (packet, slot) in enumerate(zip(self._packets(), self._slots(), strict=True), 1)
            ]

    def feedback_state(self) -> dict[str, Any]:
        with self.lock:
            subjects = self.devoirs_state()
            with_advice = [s for s in subjects if s["advice"]]
            return {
                "loaded": bool(with_advice),
                "complete": len(with_advice) == len(subjects),
                "copies": sum(s["copies"] for s in subjects),
                "subjects": subjects,
            }

    def _file_stem(self) -> str:
        if self.devoirs:
            return "promo"
        stem = os.path.splitext(os.path.basename(self.project_path or self.project_file or ""))[0]
        return _safe_name(stem or self.project.settings.evaluation_short or "qcm")

    def copies_pdf(self, scope: str = "errors", show_marks: bool = True, index: int | None = None) -> tuple[str, bytes]:
        """Copies commentées de la promo (ou de la page ``index``) en un seul PDF."""
        with self.lock:
            only = None if index is None else [self.pages[index].page]
            data = feedback.copies_pdf(self._packets(), scope=scope, show_marks=show_marks, only=only)
            if index is None:
                return f"copies_commentees_{self._file_stem()}.pdf", data
            page = self.pages[index].page
            return f"copie_commentee_{_safe_name(page.student_name or page.student_id or str(index + 1))}.pdf", data

    def statistics_pdf(self) -> tuple[str, bytes]:
        with self.lock:
            return f"statistiques_{self._file_stem()}.pdf", feedback.statistics_pdf(self._packets())

    def report_pdf(self, scope: str = "errors", show_marks: bool = True) -> tuple[str, bytes]:
        """Dossier complet : statistiques, sujet corrigé et copies commentées de chaque sujet."""
        with self.lock:
            data = feedback.report_pdf(self._packets(), scope=scope, show_marks=show_marks)
            return f"dossier_correction_{self._file_stem()}.pdf", data

    def _feedback_preview(self, index: int, scope: str, show_marks: bool) -> bytes:
        """Copie commentée de la page affichée, gardée tant que rien ne change."""
        with self.lock:
            marked = self.pages[index]
            advice = self._advice_of(self._project_of(marked))
            key = (index, scope, show_marks, self.correction_revision, id(advice), id(marked.page))
            if self._feedback_cache is None or self._feedback_cache[0] != key:
                self._feedback_cache = (key, self.copies_pdf(scope, show_marks, index)[1])
            return self._feedback_cache[1]

    def feedback_sizes(self, index: int, scope: str, show_marks: bool) -> list[tuple[float, float]]:
        return pdf_preview.page_sizes(self._feedback_preview(index, scope, show_marks))

    def feedback_image(self, index: int, number: int, scope: str, show_marks: bool, dpi: int) -> bytes:
        return pdf_preview.render_page(self._feedback_preview(index, scope, show_marks), number, dpi)

    # ------------------------------------------------------------------
    # Promo : plusieurs sujets et leurs paquets de copies, corrigés d'un coup
    # ------------------------------------------------------------------
    def _store_files(self, prefix: str, files: list[tuple[str, bytes]]) -> list[str]:
        """Écrit des fichiers téléversés dans un dossier de travail en gardant leurs sous-dossiers.

        Le dossier de travail est le premier élément de la liste renvoyée."""
        folder = tempfile.mkdtemp(prefix=prefix, dir=self.work_dir)
        paths = [folder]
        for name, data in files:
            parts = [_safe_name(part) for part in re.split(r"[\\/]+", name) if part not in ("", ".", "..")]
            if not parts or parts[-1].startswith("."):
                continue
            target = os.path.join(folder, *parts)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as stream:
                stream.write(data)
            paths.append(target)
        return paths

    def _blank(self) -> bool:
        return not self.project.structure and not self.variant_ids() and not self.devoirs

    def take_devoirs(self, files: list[tuple[str, bytes]], replace: bool) -> dict[str, Any]:
        """Charge un ou plusieurs devoirs : projets, scans (prêts à corriger) et corrigés expliqués.

        ``files`` : (chemin relatif, contenu) d'un dossier de devoir, ou d'un dossier qui en contient
        plusieurs. ``replace`` : le premier sujet remplace le projet ouvert et sa correction ; sinon
        les sujets s'ajoutent à ceux déjà chargés. Les copies de tous les sujets se corrigent
        ensemble dans l'onglet Correction : chaque page est rendue au sujet de son code-barres ;
        si deux sujets portent la même variante, au sujet du devoir d'où vient le fichier.
        """
        if not files:
            raise ValueError("Dossier vide : choisissez le dossier d'un devoir.")
        with self.lock:
            if self.job.running:
                raise RuntimeError("Une tâche est déjà en cours.")
        folder, *paths = self._store_files("devoir-", files)
        found, advices, scans = promo.sort_files(paths)

        def origin(subject: promo.Subject) -> str:
            return os.path.relpath(subject.path, folder)

        with self.lock:
            replace = replace or self._blank()
            if replace and not found.subjects:
                raise ValueError("Ce dossier ne contient aucun projet qcm-papier avec variantes.")
            if not found.subjects and not scans and not advices:
                raise ValueError("Ce dossier ne contient ni projet avec variantes, ni scan, ni corrigé expliqué.")
            known = {} if replace else {project_mod.project_to_json(p): p for p in self._projects()}
            new, skipped = [], []
            for subject in found.subjects:
                same = known.get(project_mod.project_to_json(subject.project))
                if same is not None:
                    # Devoir déjà chargé (on y a déposé de nouveaux scans) : ses copies vont au sujet en place.
                    subject.project = same
                    skipped.append(os.path.basename(subject.path))
                    continue
                known[project_mod.project_to_json(subject.project)] = subject.project
                new.append(subject)
            taken = list(new)
            if replace:
                first, *new = new
                self.load_project(first.path)
                first.project = self.project
                self.project_path = None  # fichiers téléversés : pas de chemin d'origine
                self.project_file = os.path.basename(first.path)
                self.project_origin = origin(first)
                self.project_rank = 0
                self.copies, self.pages, self.notes, self.devoirs = [], [], {}, []
                self.advice, self.advice_name = first.advice, first.advice_file
            for subject in new:
                subject.project.students = self.project.students
                self.devoirs.append(
                    Devoir(
                        subject.project,
                        os.path.basename(subject.path),
                        subject.advice,
                        subject.advice_file,
                        origin(subject),
                        max(d.rank for d in self._slots()) + 1,
                        self._token_of(subject.project),
                    )
                )
            # Un corrigé arrivé après coup rejoint le sujet déjà chargé qui l'attendait.
            used = {id(s.advice) for s in found.subjects if s.advice is not None}
            late = 0
            for path, advice in advices:
                if id(advice) in used:
                    continue
                for project in self._projects():
                    if self._advice_of(project) is None and feedback.advice_mismatch(advice, project) is None:
                        self._set_advice(project, advice, os.path.basename(path))
                        late += 1
                        break
            self._feedback_cache = None
            digests = set()
            for copy in self.copies:
                with open(copy.path, "rb") as stream:
                    digests.add(hashlib.sha256(stream.read()).hexdigest())
            added = 0
            for path in scans:
                with open(path, "rb") as stream:
                    data = stream.read()
                if hashlib.sha256(data).hexdigest() in digests:
                    continue
                digests.add(hashlib.sha256(data).hexdigest())
                # Le scan appartient au sujet rangé le plus près de lui (son dossier de devoir).
                owner = max(
                    (subj for subj in found.subjects if os.path.dirname(path).startswith(os.path.dirname(subj.path))),
                    key=lambda subj: len(os.path.dirname(subj.path)),
                    default=found.subjects[0] if len(found.subjects) == 1 else None,
                )
                self.add_copy(os.path.basename(path), data).project = owner.project if owner else None
                added += 1
            if replace:
                self.correction_revision += 1
                self.saved_correction_revision = self.correction_revision
            return {
                "replaced": replace,
                "projects": [os.path.basename(subj.path) for subj in taken],
                "already": skipped,
                "copies": added,
                "advices": sum(1 for subj in taken if subj.advice is not None) + late,
                "subjects": self.devoirs_state(),
            }

    # ------------------------------------------------------------------
    # Scodoc
    # ------------------------------------------------------------------
    def load_students(self, path: str) -> tuple[int, int]:
        """Levée d'anonymat depuis la table étudiants Excel de ScoDoc."""
        return self.apply_students(scodoc.load_students_table(path))

    def scodoc_login(self) -> list[dict[str, str]]:
        """Connexion à l'API ScoDoc avec le compte dédié enregistré (voir scodoc_config)."""
        self.scodoc_logout()
        client = scodoc_config.connect()
        departements = [scodoc_api.departement_view(d) for d in client.departements()]
        with self.lock:
            self.scodoc_client = client
        return departements

    def scodoc_logout(self) -> None:
        with self.lock:
            self.scodoc_client = None

    def _scodoc(self) -> scodoc_api.ScoDocClient:
        if self.scodoc_client is None:
            raise ValueError("Non connecté à ScoDoc.")
        return self.scodoc_client

    def scodoc_formsemestres(self, departement: str) -> list[dict[str, Any]]:
        return [scodoc_api.formsemestre_view(s) for s in self._scodoc().formsemestres_courants(departement)]

    def scodoc_load_students(self, formsemestre_id: int) -> tuple[int, int]:
        """Levée d'anonymat avec les étudiants d'un semestre lus sur ScoDoc."""
        etudiants = self._scodoc().formsemestre_etudiants(formsemestre_id)
        return self.apply_students(scodoc_api.students_from_api(etudiants))

    def apply_students(self, students: dict) -> tuple[int, int]:
        """Associe nom, prénom et EID aux pages corrigées. Renvoie (étudiants, copies identifiées)."""
        with self.lock:
            for project in self._projects():
                project.students = students
            matched = 0
            for marked in self.pages:
                page = marked.page
                student = students.get(page.student_id) if page.student_id else None
                if student is not None:
                    page.student_eid = student.eid
                    page.student_name = student.name
                    page.student_firstname = student.firstname
                    page.student_email = student.email
                    matched += 1
                else:
                    page.student_eid = None
                    page.student_name = None
                    page.student_firstname = None
                    page.student_email = None
            self.notes = self._collect_notes()
        return len(students), matched

    def export_scodoc(self, path_in: str, min0: bool) -> tuple[int, bytes]:
        if not self.notes:
            raise ValueError("Aucune note à exporter : corrigez d'abord.")
        path_out = os.path.join(tempfile.mkdtemp(dir=self.work_dir), "notes_scodoc.xlsx")
        count = scodoc.export_scodoc_notes(path_in, path_out, self.notes, min0=min0)
        with open(path_out, "rb") as f:
            return count, f.read()

    def export_results(self, min0: bool) -> tuple[str, bytes]:
        """Classeur Excel des résultats (notes, réponses question par question, corrigé).

        Avec plusieurs sujets : feuille Notes commune et un onglet de réponses par sujet.
        """
        with self.lock:
            if not self.pages:
                raise ValueError("Aucune copie corrigée à exporter : corrigez d'abord.")
            if self.devoirs:
                subjects = [(p.title, p.project, p.pages) for p in self._packets() if p.pages]
                return "resultats_promo.xlsx", results_export.export_promo(subjects, min0=min0)
            data = results_export.export_results(self.project, [m.page for m in self.pages], min0=min0)
            stem = os.path.splitext(os.path.basename(self.project_path or ""))[0] or getattr(
                self.project.settings, "evaluation_short", ""
            )
        return f"resultats_{_safe_name(stem)}.xlsx" if stem else "resultats.xlsx", data

    # ------------------------------------------------------------------
    # Visionneuse : n° étudiant, alignement manuel, images
    # ------------------------------------------------------------------
    @staticmethod
    def _normal_student_id(text: str) -> str:
        """N° étudiant tel que la table le range : « p » et 7 chiffres.

        Accepte « P1234567 », « 1234567 », « p 123 4567 » et le NIP à 8 chiffres de ScoDoc
        (son premier chiffre est remplacé par « p », comme à la lecture de la table).
        """
        compact = "".join(text.split()).lower()
        if compact.isdigit() and len(compact) == 8:
            return "p" + compact[1:]
        if compact.isdigit() and len(compact) == 7:
            return "p" + compact
        return compact

    def set_student_id(self, index: int, student_id: str) -> None:
        student_id = self._normal_student_id(student_id)
        if not student_id:
            raise ValueError("N° étudiant vide.")
        with self.lock:
            page = self.pages[index].page
            page.student_id = student_id
            student = self.project.students.get(student_id)
            if student is not None:
                page.student_eid = student.eid
                page.student_name = student.name
                page.student_firstname = student.firstname
                page.student_email = student.email
            else:
                page.student_eid = None
                page.student_name = None
                page.student_firstname = None
                page.student_email = None
            project = self._project_of(self.pages[index])
            score = score_page(project, page.marks, variant_id=page.variant_id, student_id=page.student_id)
            page.value, page.total, page.complete = score.value, score.total, score.complete
            self.notes = self._collect_notes()

    def set_variant(self, index: int, variant_id: str | int) -> None:
        """Corrige la page avec une variante saisie : « 3416 », ou « 2:3416 » pour le sujet n° 2."""
        text = str(variant_id).strip()
        if not text:
            raise ValueError("Variante vide.")
        number, _, last = text.rpartition(":")
        try:
            vid = int(last)
            wanted = int(number) if number else None
        except ValueError:
            vid, wanted = -1, None
        with self.lock:
            marked = self.pages[index]
            page = marked.page
            projects = self._projects()
            if wanted is not None and not 1 <= wanted <= len(projects):
                raise ValueError(f"Sujet inconnu : {wanted} (de 1 à {len(projects)}).")
            holders = [(n, p) for n, p in enumerate(projects, 1) if p.variants.variant(vid) is not None]
            if wanted is not None:
                holders = [(n, p) for n, p in holders if n == wanted]
            if not holders:
                raise ValueError(f"Variante inconnue : {variant_id}")
            if len(holders) > 1:
                # Le sujet actuel de la page, puis celui du devoir d'où vient son fichier, départagent.
                copy = next((c for c in self.copies if c.path == page.copy_path), None)
                for favourite in (marked.project, copy.project if copy else None):
                    if any(p is favourite for _n, p in holders):
                        holders = [(n, p) for n, p in holders if p is favourite]
                        break
            if len(holders) > 1:
                numbers = ", ".join(f"{n}:{vid}" for n, _p in holders)
                raise ValueError(f"Plusieurs sujets portent la variante {vid} : précisez le sujet ({numbers}).")
            project = holders[0][1]
            if not scanner.correct_with_variant(page, project, vid, clair=self.clair):
                raise ValueError("Correction impossible : page non alignée.")
            marked.project = project
            self.notes = self._collect_notes()

    # ------------------------------------------------------------------
    # Cases corrigées à la souris : le choix du correcteur remplace la détection
    # ------------------------------------------------------------------
    def _rescore(self, page: scanner.ScannedPage) -> None:
        project = self._project_for(page)
        score = score_page(project, page.marks, variant_id=page.variant_id, student_id=page.student_id)
        page.value, page.total, page.complete = score.value, score.total, score.complete
        self.notes = self._collect_notes()

    def page_boxes(self, index: int) -> dict[str, Any]:
        """Cases de la page, en pixels de l'image corrigée, pour le mode clic de la visionneuse."""
        with self.lock:
            page = self.pages[index].page
            width, height = scanner.upright_image(page).size if page.img is not None else (0, 0)
            return {"width": width, "height": height, "boxes": scanner.box_positions(page)}

    def toggle_box(self, index: int, e: int, q: int, c: int, joker: bool = False) -> bool:
        """Coche ou décoche une case de la copie à la place de la détection ; la note est recalculée."""
        with self.lock:
            page = self.pages[index].page
            if page.matrix_inv is None or page.variant_id is None:
                raise ValueError("Page non corrigée : alignez-la ou choisissez sa variante d'abord.")
            mark = next(
                (
                    m
                    for m in page.marks
                    if scanner.is_box(m) and (m["e"], m["q"], m["c"]) == (e, q, c) and bool(m.get("j")) == joker
                ),
                None,
            )
            if mark is None:
                raise ValueError("Case introuvable sur cette page.")
            checked = scanner.toggle_mark(mark)
            self._rescore(page)
            return checked

    def reset_boxes(self, index: int) -> int:
        """Rend les cases de la page à la détection automatique."""
        with self.lock:
            page = self.pages[index].page
            count = scanner.reset_forced_marks(page)
            if count:
                self._rescore(page)
            return count

    def set_malus(self, index: int, malus: float) -> None:
        with self.lock:
            page = self.pages[index].page
            page.malus = max(0.0, float(malus))
            page.malus_manual = True
            self.notes = self._collect_notes()

    def manual_align(self, index: int, points: list[tuple[float, float]]) -> bool:
        with self.lock:
            marked = self.pages[index]
            page = marked.page
            first = self._project_of(marked)
            ok = False
            for project in [first, *(p for p in self._projects() if p is not first)]:
                ok = scanner.correct_with_manual_align(page, project, points, clair=self.clair)
                if ok:
                    marked.project = project
                    break
            if ok:
                page.manual_marks = list(points)  # type: ignore[attr-defined]
                self.notes = self._collect_notes()
            return ok

    # ------------------------------------------------------------------
    # Questions à réponse libre : points saisis par le correcteur
    # ------------------------------------------------------------------
    def manual_grading(self) -> list[dict[str, Any]]:
        """Questions à réponse libre de chaque sujet avec les copies où le cadre a été repéré."""
        with self.lock:
            questions = []
            several = bool(self.devoirs)
            for number, (project, title) in enumerate(zip(self._projects(), self._titles(), strict=True), 1):
                for e, q, exercise, question in manual_grading.open_questions(project):
                    rows = []
                    for index, marked in enumerate(self.pages):
                        if self._project_of(marked) is not project:
                            continue
                        mark = manual_grading.answer_mark(marked.page, e, q)
                        if mark is None:
                            continue
                        info = self.page_info(index)
                        rows.append(
                            {
                                "index": index,
                                "student": info["student"],
                                "file": info["file"],
                                "value": mark.get("value"),
                            }
                        )
                    questions.append(
                        {
                            "subject_number": number,
                            "subject": title if several else "",
                            "e": e,
                            "q": q,
                            "exercise": exercise.name,
                            "name": question.name,
                            "gain": float(question.gain),
                            "expected": question.expected,
                            "grading_notes": question.grading_notes,
                            "remaining": sum(1 for row in rows if row["value"] is None),
                            "rows": rows,
                        }
                    )
            return questions

    def manual_image(self, index: int, e: int, q: int) -> bytes:
        """PNG du cadre de réponse découpé dans le scan."""
        with self.lock:
            manual_grading.manual_question(self._project_of(self.pages[index]), e, q)
            crop = manual_grading.crop_answer(self.pages[index].page, e, q)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return buf.getvalue()

    def set_manual_value(self, index: int, e: int, q: int, value: Any) -> None:
        """Points d'une réponse libre (None efface la saisie), bornés par le gain de la question."""
        with self.lock:
            marked = self.pages[index]
            manual_grading.set_answer_value(self._project_of(marked), marked.page, e, q, value)
            self.notes = self._collect_notes()
            self.correction_revision += 1

    def page_image(self, index: int, raw: bool = False) -> bytes:
        """PNG de la page : brute (alignement manuel) ou corrigée avec repères bleus."""
        with self.lock:
            page = self.pages[index].page
            if raw or page.matrix_inv is None and not getattr(page, "manual_marks", None):
                img = page.img.img.convert("RGBA") if page.img is not None else None
            else:
                img = scanner.render_marked_page(page)
            if img is None:
                raise ValueError("Aucune image pour cette page.")
            if not raw:
                img = self._draw_reference_marks(page, img)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    @staticmethod
    def _draw_reference_marks(page: scanner.ScannedPage, img: Image.Image) -> Image.Image:
        """Repères d'orientation en bleu numérotés (comme la fenêtre GTK agrandie)."""
        marks = []
        if page.matrix_inv is not None:
            marks = [(float(s["canvas_x"]), float(s["canvas_y"])) for s in page.shapes if "canvas_x" in s]
        if len(marks) != 5:
            marks = list(getattr(page, "manual_marks", []))
        if not marks:
            return img
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = _label_font(16)
        r = 8
        for i, (px, py) in enumerate(marks, 1):
            draw.ellipse((px - r - 3, py - r - 3, px + r + 3, py + r + 3), outline=(255, 255, 255, 255), width=3)
            draw.ellipse((px - r, py - r, px + r, py + r), fill=(0, 120, 255, 230), outline=(255, 255, 255, 255))
            tw, th = draw.textbbox((0, 0), str(i), font=font)[2:]
            bx, by = px + r + 2, py - th / 2 - 2
            draw.rectangle((bx, by, bx + tw + 6, by + th + 4), fill=(0, 120, 255, 230), outline=(255, 255, 255, 255))
            draw.text((bx + 3, by + 1), str(i), font=font, fill=(255, 255, 255, 255))
        return Image.alpha_composite(img.convert("RGBA"), overlay)

    # ------------------------------------------------------------------
    # Sauvegarde et reprise (archive zip : état, images corrigées, copies)
    # ------------------------------------------------------------------
    def save_state_zip(self) -> bytes:
        with self.lock:
            tmp = tempfile.mkdtemp(dir=self.work_dir)
            state_path = os.path.join(tmp, "correction.json")
            pages = [m.page for m in self.pages]
            scanner.save_correction_state(pages, [p.copy_path or "" for p in pages], state_path)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("project.json", self.project_json())
                zf.writestr(
                    "session.json",
                    json.dumps(
                        {
                            "clair": self.clair,
                            "checked": {copy.name: copy.checked for copy in self.copies},
                            "restored_files": sorted({marked.file_name for marked in self.pages}),
                            "advice_name": self.advice_name,
                            "project_file": self.project_file,
                            "project_origin": self.project_origin,
                            "project_rank": self.project_rank,
                            "devoirs": [
                                {"file": d.file, "advice_name": d.advice_name, "origin": d.origin, "rank": d.rank}
                                for d in self.devoirs
                            ],
                            # Rang du sujet de chaque fichier de copies (devoir d'origine).
                            "copy_subjects": {
                                copy.name: next(d.rank for d in self._slots() if d.project is copy.project)
                                for copy in self.copies
                                if any(d.project is copy.project for d in self._slots())
                            },
                        }
                    ),
                )
                zf.write(state_path, "correction.json")
                images = os.path.join(tmp, "correction_images")
                for name in sorted(os.listdir(images)):
                    zf.write(os.path.join(images, name), f"correction_images/{name}")
                for copy in self.copies:
                    zf.write(copy.path, f"copies/{copy.name}")
                if self.advice is not None:
                    zf.writestr("corrige_explique.pdf", self.advice.pdf)
                for n, devoir in enumerate(self.devoirs):
                    zf.writestr(f"devoirs/{n}/project.json", project_mod.project_to_json(devoir.project))
                    if devoir.advice is not None:
                        zf.writestr(f"devoirs/{n}/corrige_explique.pdf", devoir.advice.pdf)
        shutil.rmtree(tmp, ignore_errors=True)
        return buf.getvalue()

    def start_load_state_zip(self, data: bytes) -> None:
        if self.job.running:
            raise RuntimeError("Une tâche est déjà en cours.")
        folder = tempfile.mkdtemp(prefix="reprise-", dir=self.work_dir)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for member in zf.namelist():
                target = os.path.realpath(os.path.join(folder, member))
                if not target.startswith(os.path.realpath(folder) + os.sep):
                    raise ValueError(f"Chemin interdit dans l'archive : {member}")
            zf.extractall(folder)
        state_path = os.path.join(folder, "correction.json")
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        copies_dir = os.path.join(folder, "copies")
        for entry in state.get("copies", []):
            entry["file"] = os.path.join(copies_dir, os.path.basename(entry["file"]))
        state["image_dir"] = os.path.join(folder, "correction_images")
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        names = sorted(os.listdir(copies_dir)) if os.path.isdir(copies_dir) else []
        metadata_path = os.path.join(folder, "session.json")
        meta = {}
        if os.path.exists(metadata_path):
            with open(metadata_path, encoding="utf-8") as stream:
                meta = json.load(stream)
        clair = int(meta.get("clair", self.clair))
        if not 50 <= clair <= 255:
            raise ValueError("Seuil invalide dans la sauvegarde.")
        with self.lock:
            project_path = os.path.join(folder, "project.json")
            if os.path.exists(project_path):
                self.load_project(project_path)
                self.project_path = None
            self.clair = clair
            self.clear_advice()
            advice_path = os.path.join(folder, "corrige_explique.pdf")
            if os.path.exists(advice_path):
                with open(advice_path, "rb") as stream:
                    self.advice = feedback.load_advice(stream.read())
                self.advice_name = str(meta.get("advice_name") or "corrige_explique.pdf")
            self.project_file = str(meta.get("project_file") or "")
            self.project_origin = str(meta.get("project_origin") or "")
            self.project_rank = int(meta.get("project_rank") or 0)
            self.devoirs = []
            for n, entry in enumerate(meta.get("devoirs", [])):
                with open(os.path.join(folder, "devoirs", str(n), "project.json"), encoding="utf-8") as stream:
                    devoir = Devoir(project_mod.load_project(json.load(stream)), str(entry.get("file") or ""))
                devoir.origin = str(entry.get("origin") or "")
                devoir.rank = int(entry.get("rank") or n + 1)
                devoir.saved_token = self._token_of(devoir.project)
                devoir.project.students = self.project.students
                advice_path = os.path.join(folder, "devoirs", str(n), "corrige_explique.pdf")
                if os.path.exists(advice_path):
                    with open(advice_path, "rb") as stream:
                        devoir.advice = feedback.load_advice(stream.read())
                    devoir.advice_name = str(entry.get("advice_name") or "corrige_explique.pdf")
                self.devoirs.append(devoir)
            by_rank = {d.rank: d.project for d in self._slots()}
            self.copies = [
                CopyFile(
                    path=os.path.join(copies_dir, n),
                    name=n,
                    checked=bool(meta.get("checked", {}).get(n, False)),
                    project=by_rank.get(meta.get("copy_subjects", {}).get(n)),
                )
                for n in names
            ]
        restored_files = set(meta["restored_files"]) if "restored_files" in meta else None
        self._start_job("reprise", len(self.copies), lambda: self._load_state(state_path, restored_files))

    def _load_state(self, state_path: str, restored_files: set[str] | None = None) -> None:
        with self.lock:
            self.pages = []
        n_ok = n_err = 0
        for i, copy in enumerate(self.copies, 1):
            if restored_files is not None and copy.name not in restored_files:
                self.job.done = i
                continue
            self.job.message = f"Rechargement {i}/{len(self.copies)} : {copy.name}"
            pages = scanner.load_pages_from_file(copy.path, dpi=150)
            copy.n_pages, copy.n_ok, copy.n_err = len(pages), 0, 0
            for page_index, page in enumerate(pages):
                page.copy_path = copy.path
                if scanner.load_correction_state(copy.path, page, state_path, page_index=page_index):
                    copy.n_ok += 1
                    n_ok += 1
                    with self.lock:
                        # La variante restaurée dit de quel sujet est la page ; le devoir d'où vient
                        # le fichier départage deux sujets qui la portent tous les deux.
                        holders = [
                            p
                            for p in self._projects()
                            if page.variant_id is not None and p.variants.variant(page.variant_id) is not None
                        ]
                        owner = next((p for p in holders if p is copy.project), holders[0] if holders else None)
                        self.pages.append(MarkedPage(page=page, file_name=copy.name, restored=True, project=owner))
                else:
                    copy.n_err += 1
                    n_err += 1
            self.job.done = i
        with self.lock:
            self.notes = self._collect_notes()
        self.job.message = f"{n_ok} page(s) restaurée(s), {n_err} non trouvée(s) dans la sauvegarde."
