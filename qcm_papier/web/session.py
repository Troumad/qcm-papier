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


@dataclass
class MarkedPage:
    """Une page lue, corrigée ou non."""

    page: scanner.ScannedPage
    file_name: str
    restored: bool = False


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
        # Correction d'une promo : plusieurs sujets, indépendants du projet ouvert.
        self.promo: promo.Promo | None = None
        self.promo_mailed: set[str] = set()
        self.saved_project_token = self.project_token()
        self.correction_revision = 0
        self.saved_correction_revision = 0

    def project_token(self) -> str:
        return hashlib.sha256(self.project_json().encode("utf-8")).hexdigest()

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
            self.copies = []
            self.pages = []
            self.notes = {}
            self.preview_pdf = None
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

    def _correct(self, to_correct: list[CopyFile]) -> None:
        with self.lock:
            self.pages = []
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
                if scanner.auto_check(page, self.project, clair=self.clair):
                    copy.n_ok += 1
                    n_ok += 1
                else:
                    copy.n_err += 1
                    n_err += 1
                with self.lock:
                    self.pages.append(MarkedPage(page=page, file_name=copy.name))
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
            "student_id": page.student_id,
            "student": name or page.student_id or "",
            "email": page.student_email or "",
            "mailed": bool(page.student_email) and page.student_email in self.project.mailed,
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

    def _promo_recipients(self) -> list[mailing.Recipient]:
        """Destinataires de la promo : les copies d'un étudiant, tous sujets confondus."""
        if self.promo is None:
            raise ValueError("Aucune promo corrigée.")
        self._promo_students()
        return mailing.group_by_email([("", page) for page in self.promo.pages])

    def mail_state(self, for_promo: bool = False) -> dict[str, Any]:
        """Résumé avant envoi, progression et compte-rendu du dernier envoi."""
        with self.lock:
            if for_promo:
                recipients = self._promo_recipients()
                mailed: set[str] = self.promo_mailed
                ds_name = ""
            else:
                recipients = mailing.group_by_email(self._marked_pages())
                mailed = self.project.mailed
                ds_name = self._ds_name()
            already = [r for r in recipients if r.email in mailed]
            pending = [r for r in recipients if r.email not in mailed] or recipients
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
                "advice": self.advice is not None,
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
        for_promo: bool = False,
    ) -> None:
        """Envoie les copies en arrière-plan (toutes, ou celle de la page ``index``).

        Le mot de passe ne sert qu'à cet envoi : il n'est ni stocké ni renvoyé.
        ``commented`` : la pièce jointe est la copie commentée en PDF (copie, erreurs et corrigé
        expliqué, étendue ``scope``) au lieu de l'image de la copie. Sans ``show_marks``, ni note
        ni points ne partent (notes provisoires). ``for_promo`` : copies de la promo corrigée,
        toujours commentées.
        """
        if not password:
            raise ValueError("Mot de passe SMTP manquant : il est demandé à chaque envoi, jamais mémorisé.")
        if scope not in feedback.SCOPES:
            raise ValueError("Étendue inconnue : « errors » ou « all ».")
        include_breakdown = include_breakdown and show_marks
        with self.lock:
            if for_promo:
                recipients = self._promo_recipients()
                mailed_target: set[str] = self.promo_mailed
                if not resend:
                    recipients = [r for r in recipients if r.email not in mailed_target] or recipients
                packets: list[feedback.Packet] = list(self.promo.subjects) if self.promo else []
                commented = True
            elif index is not None:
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
                    recipients = [r for r in recipients if r.email not in self.project.mailed] or recipients
            if not for_promo:
                mailed_target = self.project.mailed
                packets = [self._packet()]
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
            ds_name = "" if for_promo else self._ds_name()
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
                    mailed_target.update(sent)

        def progress(i, total, ok, failed, retry=0, seconds=0) -> None:
            remember()
            self.mail_retrying = bool(retry)
            self.job.done = i - 1
            message = f"Envoi des copies {i}/{total} ({ok} envoyé(s), {failed} échec(s))"
            if retry:
                message += f" — essai {retry + 1} refusé" + (f", nouvel essai dans {seconds} s" if seconds else "")
            self.job.message = message

        def attach() -> None:
            """Copie commentée de chaque destinataire, et son décompte quand les sujets diffèrent."""
            for n, recipient in enumerate(recipients, 1):
                self.job.message = f"Préparation des copies commentées {n}/{len(recipients)}"
                with self.lock:
                    data = feedback.copies_pdf(packets, scope=scope, show_marks=show_marks, only=recipient.pages)
                    recipient.attachments = [("copie_commentee.pdf", "application/pdf", data)]
                    if for_promo:
                        wanted = {id(p) for p in recipient.pages}
                        recipient.breakdown = "\n\n".join(
                            filter(
                                None,
                                (
                                    mailing.pages_breakdown(pk.project, [p for p in pk.pages if id(p) in wanted])
                                    for pk in packets
                                ),
                            )
                        )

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
    def set_advice(self, name: str, data: bytes) -> None:
        """Charge le corrigé expliqué du projet ouvert (refusé s'il n'a pas les mêmes bonnes réponses)."""
        advice = feedback.load_advice(data)
        with self.lock:
            feedback.check_advice(advice, self.project)
            self.advice, self.advice_name = advice, _safe_name(name)
            self._feedback_cache = None

    def clear_advice(self) -> None:
        with self.lock:
            self.advice, self.advice_name = None, ""
            self._feedback_cache = None

    def feedback_state(self) -> dict[str, Any]:
        with self.lock:
            advice = self.advice
            return {
                "loaded": advice is not None,
                "name": self.advice_name,
                "title": advice.title if advice else "",
                "questions": len(advice.questions) if advice else 0,
                "copies": sum(1 for m in self.pages if feedback.is_read(m.page)),
            }

    def _packet(self) -> feedback.Packet:
        return feedback.Packet(self.project, [m.page for m in self.pages], self.advice, name=self._ds_name())

    def _file_stem(self) -> str:
        stem = os.path.splitext(os.path.basename(self.project_path or ""))[0]
        return _safe_name(stem or self.project.settings.evaluation_short or "qcm")

    def copies_pdf(self, scope: str = "errors", show_marks: bool = True, index: int | None = None) -> tuple[str, bytes]:
        """Copies commentées de la promo (ou de la page ``index``) en un seul PDF."""
        with self.lock:
            only = None if index is None else [self.pages[index].page]
            data = feedback.copies_pdf([self._packet()], scope=scope, show_marks=show_marks, only=only)
            if index is None:
                return f"copies_commentees_{self._file_stem()}.pdf", data
            page = self.pages[index].page
            return f"copie_commentee_{_safe_name(page.student_name or page.student_id or str(index + 1))}.pdf", data

    def statistics_pdf(self) -> tuple[str, bytes]:
        with self.lock:
            return f"statistiques_{self._file_stem()}.pdf", feedback.statistics_pdf([self._packet()])

    def _feedback_preview(self, index: int, scope: str, show_marks: bool) -> bytes:
        """Copie commentée de la page affichée, gardée tant que rien ne change."""
        with self.lock:
            key = (index, scope, show_marks, self.correction_revision, id(self.advice), id(self.pages[index].page))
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
        """Écrit des fichiers téléversés dans un dossier de travail en gardant leurs sous-dossiers."""
        folder = tempfile.mkdtemp(prefix=prefix, dir=self.work_dir)
        paths = []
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

    def open_devoir(self, files: list[tuple[str, bytes]]) -> dict[str, Any]:
        """Ouvre un devoir : le projet, ses scans (prêts à corriger) et son corrigé expliqué.

        ``files`` : (chemin relatif, contenu) du dossier d'un sujet. Remplace le projet et la
        correction en cours.
        """
        if not files:
            raise ValueError("Dossier vide : choisissez le dossier d'un devoir.")
        with self.lock:
            if self.job.running:
                raise RuntimeError("Une tâche est déjà en cours.")
        found, _advices, scans = promo.sort_files(self._store_files("devoir-", files))
        if not found.subjects:
            raise ValueError("Ce dossier ne contient aucun projet qcm-papier avec variantes.")
        if len(found.subjects) > 1:
            raise ValueError(
                f"Ce dossier contient {len(found.subjects)} sujets : ouvrez le dossier d'un seul devoir, "
                "ou utilisez « Ajouter un devoir à la promo »."
            )
        subject = found.subjects[0]
        with self.lock:
            self.load_project(subject.path)
            self.project_path = None  # fichiers téléversés : pas de chemin d'origine
            self.copies, self.pages, self.notes = [], [], {}
            self.advice, self.advice_name = subject.advice, subject.advice_file
            self._feedback_cache = None
            for path in scans:
                with open(path, "rb") as stream:
                    self.add_copy(os.path.basename(path), stream.read())
            self.correction_revision += 1
            self.saved_correction_revision = self.correction_revision
            return {
                "project": os.path.basename(subject.path),
                "copies": len(self.copies),
                "advice": self.advice_name,
                "ignored": [{"file": f, "reason": r} for f, r in found.ignored],
            }

    def start_promo(self, files: list[tuple[str, bytes]]) -> None:
        """Ajoute des devoirs à la promo et corrige leurs copies en arrière-plan.

        ``files`` : (chemin relatif, contenu) de projets, scans et corrigés expliqués. Les dossiers
        sont conservés : à choix égal, une copie ou un corrigé va au sujet de son dossier.
        """
        if not files:
            raise ValueError("Aucun fichier : choisissez le dossier d'un devoir.")
        with self.lock:
            if self.job.running:
                raise RuntimeError("Une tâche est déjà en cours.")
        paths = self._store_files("promo-", files)
        students = dict(self.project.students) or None
        clair = self.clair

        def progress(done: int, total: int, message: str) -> None:
            self.job.done, self.job.total, self.job.message = done, total, message

        def work() -> None:
            with self.lock:
                if self.promo is None:
                    self.promo = promo.Promo()
                result = self.promo
            try:
                promo.extend(result, paths, students=students, clair=clair, progress=progress)
            finally:
                with self.lock:
                    if not result.subjects:
                        self.promo = None
            self.job.message = f"{len(result.pages)} copie(s) corrigée(s) sur {len(result.subjects)} sujet(s)."

        self._start_job("promo", len(paths), work)

    def clear_promo(self) -> None:
        with self.lock:
            self.promo = None
            self.promo_mailed = set()

    def _promo_students(self) -> None:
        """Levée d'anonymat de la promo avec la table étudiants chargée dans l'interface."""
        if self.promo is not None and self.project.students:
            promo.apply_students(self.promo, self.project.students)

    def promo_state(self) -> dict[str, Any]:
        with self.lock:
            self._promo_students()
            running = self.job.running and self.job.kind == "promo"
            return {
                "loaded": self.promo is not None,
                "running": running,
                "job": vars(self.job).copy() if self.job.kind == "promo" else None,
                "students": len(self.project.students),
                "mailed": len(self.promo_mailed),
                **(promo.summary(self.promo) if self.promo is not None else {}),
            }

    def _promo(self) -> promo.Promo:
        if self.promo is None:
            raise ValueError("Aucune promo corrigée : choisissez d'abord le dossier de la promo.")
        self._promo_students()
        return self.promo

    def promo_copies_pdf(self, scope: str = "errors", show_marks: bool = True) -> bytes:
        with self.lock:
            return feedback.copies_pdf(list(self._promo().subjects), scope=scope, show_marks=show_marks)

    def promo_statistics_pdf(self) -> bytes:
        with self.lock:
            return feedback.statistics_pdf(list(self._promo().subjects))

    def promo_notes(self, min0: bool = False) -> bytes:
        with self.lock:
            return promo.export_notes(self._promo(), min0=min0)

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
            self.project.students = students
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
        """Classeur Excel des résultats (notes, réponses question par question, corrigé)."""
        with self.lock:
            if not self.pages:
                raise ValueError("Aucune copie corrigée à exporter : corrigez d'abord.")
            data = results_export.export_results(self.project, [m.page for m in self.pages], min0=min0)
            stem = os.path.splitext(os.path.basename(self.project_path or ""))[0] or getattr(
                self.project.settings, "evaluation_short", ""
            )
        return f"resultats_{_safe_name(stem)}.xlsx" if stem else "resultats.xlsx", data

    # ------------------------------------------------------------------
    # Visionneuse : n° étudiant, alignement manuel, images
    # ------------------------------------------------------------------
    def set_student_id(self, index: int, student_id: str) -> None:
        student_id = student_id.strip()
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
            score = score_page(self.project, page.marks, variant_id=page.variant_id, student_id=page.student_id)
            page.value, page.total, page.complete = score.value, score.total, score.complete
            self.notes = self._collect_notes()

    def set_variant(self, index: int, variant_id: str | int) -> None:
        variant_id = str(variant_id).strip()
        if not variant_id:
            raise ValueError("Variante vide.")
        try:
            vid = int(variant_id)
        except ValueError:
            vid = -1
        with self.lock:
            page = self.pages[index].page
            if self.project.variants.variant(vid) is None:
                raise ValueError(f"Variante inconnue : {variant_id}")
            if not scanner.correct_with_variant(page, self.project, vid, clair=self.clair):
                raise ValueError("Correction impossible : page non alignée.")
            self.notes = self._collect_notes()

    # ------------------------------------------------------------------
    # Cases corrigées à la souris : le choix du correcteur remplace la détection
    # ------------------------------------------------------------------
    def _rescore(self, page: scanner.ScannedPage) -> None:
        score = score_page(self.project, page.marks, variant_id=page.variant_id, student_id=page.student_id)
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
            page = self.pages[index].page
            ok = scanner.correct_with_manual_align(page, self.project, points, clair=self.clair)
            if ok:
                page.manual_marks = list(points)  # type: ignore[attr-defined]
                self.notes = self._collect_notes()
            return ok

    # ------------------------------------------------------------------
    # Questions à réponse libre : points saisis par le correcteur
    # ------------------------------------------------------------------
    def manual_grading(self) -> list[dict[str, Any]]:
        """Questions à réponse libre avec, pour chacune, les copies où le cadre a été repéré."""
        with self.lock:
            questions = []
            for e, q, exercise, question in manual_grading.open_questions(self.project):
                rows = []
                for index, marked in enumerate(self.pages):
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
            manual_grading.manual_question(self.project, e, q)
            crop = manual_grading.crop_answer(self.pages[index].page, e, q)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return buf.getvalue()

    def set_manual_value(self, index: int, e: int, q: int, value: Any) -> None:
        """Points d'une réponse libre (None efface la saisie), bornés par le gain de la question."""
        with self.lock:
            manual_grading.set_answer_value(self.project, self.pages[index].page, e, q, value)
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
            self.copies = [
                CopyFile(path=os.path.join(copies_dir, n), name=n, checked=bool(meta.get("checked", {}).get(n, False)))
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
                        self.pages.append(MarkedPage(page=page, file_name=copy.name, restored=True))
                else:
                    copy.n_err += 1
                    n_err += 1
            self.job.done = i
        with self.lock:
            self.notes = self._collect_notes()
        self.job.message = f"{n_ok} page(s) restaurée(s), {n_err} non trouvée(s) dans la sauvegarde."
