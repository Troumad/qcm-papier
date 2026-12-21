"""Copies commentées, statistiques et correction d'une promo, sur des sujets synthétiques."""

import io
import json
import time
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from qcm_papier import cli, feedback, mailing, model, promo, scanner
from qcm_papier import project as project_mod
from qcm_papier.marking import score_page
from qcm_papier.web.server import create_app
from qcm_papier.web.session import Session


def make_subject(folder: Path, variant: int, correct: int = 0, name: str = "QCM") -> tuple[Path, Path]:
    """Projet à deux questions (Q1, Q2 : A ou B) avec une variante, et sa feuille « scannée » (PNG)."""
    folder.mkdir(parents=True, exist_ok=True)
    value = model.Project()
    value.settings.generate_variants = str(variant)
    value.settings.generate_count = 1
    value.settings.evaluation_full = name
    value.structure = [
        model.Exercise(
            name="Ex. 1",
            index=0,
            questions=[
                model.Question(
                    name=f"Q{q + 1}",
                    index=q,
                    choices=[
                        model.Choice(name="A", index=0, correct=correct == 0, penalty=correct != 0, neutral=False),
                        model.Choice(name="B", index=1, correct=correct == 1, penalty=correct != 1, neutral=False),
                    ],
                )
                for q in range(2)
            ],
        )
    ]
    path = folder / f"sujet_{variant}.json"
    project_mod.save_project(value, str(path))
    pdf = folder / f"feuille_{variant}.pdf"
    cli.main(["generate", "-p", str(path), "-o", str(pdf), "--save-project", str(path)])
    scan = folder / f"scan_{variant}.png"
    with pymupdf.open(str(pdf)) as doc:
        doc[0].get_pixmap(dpi=150).save(str(scan))
    return path, scan


def make_advice(folder: Path, project: model.Project, name: str = "corrige_etudiants.pdf") -> Path:
    """Corrigé expliqué minimal : un cadre par question, repères en pièce jointe."""
    doc = pymupdf.open()
    page = doc.new_page()
    questions = []
    y = 60.0
    for e, exercise in enumerate(project.structure):
        for q, question in enumerate(exercise.questions):
            frame = [50.0, y, 540.0, y + 80]
            page.draw_rect(pymupdf.Rect(frame), color=(0, 0, 0))
            page.insert_text((56, y + 14), f"Question {question.name}", fontsize=10)
            choices = {}
            for c, choice in enumerate(question.choices):
                page.insert_text((58, y + 32 + 14 * c), f"{choice.name}.", fontsize=10)
                choices[choice.name] = [58, y + 23 + 14 * c, 70, y + 35 + 14 * c]
            answer = "".join(ch.name for ch in question.choices if ch.correct)
            questions.append(
                {"e": e, "q": q, "page": 0, "cadre": frame, "choix": choices, "reponse": answer, "explication": "Car."}
            )
            y += 100
    content = {"format": feedback.ADVICE_FORMAT, "version": 1, "titre": "Corrigé", "questions": questions}
    doc.embfile_add(feedback.ADVICE_ATTACHMENT, json.dumps(content).encode())
    path = folder / name
    doc.save(str(path))
    doc.close()
    return path


def corrected(project_path: Path, scan: Path, answers: dict[int, int], student: str = "p1234567"):
    """Page lue, avec les cases ``{question: proposition}`` cochées et un étudiant identifié."""
    project = project_mod.load_project(str(project_path))
    [page] = scanner.load_pages_from_file(str(scan), dpi=150)
    assert scanner.auto_check(page, project)
    for m in page.marks:
        if scanner.is_box(m) and m["e"] == 0 and m["q"] in answers:
            m["checked"] = m["c"] == answers[m["q"]]
    score = score_page(project, page.marks, variant_id=page.variant_id, student_id=student)
    page.value, page.total, page.complete = score.value, score.total, score.complete
    page.student_id, page.student_name, page.student_firstname, page.malus = student, "DUPONT", "Jean", 0.0
    return project, page


def pdf_text(data: bytes) -> list[str]:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return [page.get_text() for page in doc]


def test_reponses_question_par_question(tmp_path):
    path, scan = make_subject(tmp_path, 42)
    project, page = corrected(path, scan, {0: 0, 1: 1})
    first, second = feedback.outcomes(project, page)
    assert (first.title, first.status, first.answer, first.expected) == ("Q1", feedback.RIGHT, "A", "A")
    assert (second.status, second.answer, second.expected) == (feedback.WRONG, "B", "A")
    _project, blank = corrected(path, scan, {})
    assert [o.status for o in feedback.outcomes(project, blank)] == [feedback.EMPTY, feedback.EMPTY]


def test_corrige_explique_lu_et_verifie(tmp_path):
    path, _scan = make_subject(tmp_path, 42)
    project = project_mod.load_project(str(path))
    advice = feedback.load_advice(make_advice(tmp_path, project).read_bytes())
    assert len(advice.questions) == 2 and advice.title == "Corrigé"
    feedback.check_advice(advice, project)
    # Le corrigé d'un autre sujet (autres bonnes réponses) est refusé.
    other, _ = make_subject(tmp_path / "autre", 43, correct=1)
    with pytest.raises(ValueError, match="ne correspond pas"):
        feedback.check_advice(advice, project_mod.load_project(str(other)))
    # Un PDF ordinaire n'est pas un corrigé expliqué.
    with pytest.raises(ValueError, match="corrigé expliqué"):
        feedback.load_advice((tmp_path / "feuille_42.pdf").read_bytes())
    with pytest.raises(ValueError, match="PDF"):
        feedback.load_advice(b"pas un pdf")


def test_copie_commentee_erreurs_et_notes(tmp_path):
    path, scan = make_subject(tmp_path, 42)
    project, page = corrected(path, scan, {0: 0, 1: 1})
    advice = feedback.load_advice(make_advice(tmp_path, project).read_bytes())
    packet = feedback.Packet(project, [page], advice, name="QCM test")
    pages = pdf_text(feedback.copies_pdf([packet]))
    assert len(pages) == 2 and "DUPONT Jean (p1234567)" in pages[0] and "Note :" in pages[0]
    # Seule la question ratée est reprise, avec le cadre du corrigé.
    assert "Q2" in pages[1] and "Votre réponse : B" in pages[1] and "Bonne réponse : A" in pages[1]
    assert "Question Q2" in pages[1] and "Question Q1" not in pages[1] and "pt" in pages[1]
    everything = pdf_text(feedback.copies_pdf([packet], scope="all", show_marks=False))
    assert "Question Q1" in everything[1] and "Note" not in "".join(everything) and " pt" not in everything[1]
    # Sans corrigé expliqué : les réponses seules.
    plain = pdf_text(feedback.copies_pdf([feedback.Packet(project, [page])]))
    assert "Votre réponse : B" in plain[1] and "Question Q2" not in plain[1]
    with pytest.raises(ValueError, match="Aucune copie"):
        feedback.copies_pdf([feedback.Packet(project, [])])


def test_statistiques_par_question(tmp_path):
    path, scan = make_subject(tmp_path, 42)
    project, a = corrected(path, scan, {0: 0, 1: 1}, "p0000001")
    _p, b = corrected(path, scan, {0: 0}, "p0000002")
    q1, q2 = feedback.question_statistics(project, [a, b])
    assert (q1.count, q1.right, q1.wrong, q1.empty) == (2, 2, 0, 0)
    assert (q2.right, q2.wrong, q2.empty) == (0, 1, 1)
    assert [(c.label, c.count, c.correct) for c in q2.choices] == [("A", 0, True), ("B", 1, False)]
    advice = feedback.load_advice(make_advice(tmp_path, project).read_bytes())
    text = "".join(pdf_text(feedback.statistics_pdf([feedback.Packet(project, [a, b], advice, name="QCM test")])))
    assert "2 copie(s) lue(s)" in text and "100 %" in text and "Détail par question" in text


def promo_files(tmp_path) -> list[Path]:
    first, scan_a = make_subject(tmp_path / "sujet_a", 42, correct=0, name="Sujet A")
    second, scan_b = make_subject(tmp_path / "sujet_b", 43, correct=1, name="Sujet B")
    advice_a = make_advice(tmp_path / "sujet_a", project_mod.load_project(str(first)), "a_corrige_etudiants.pdf")
    advice_b = make_advice(tmp_path / "sujet_b", project_mod.load_project(str(second)), "b_corrige_etudiants.pdf")
    return [first, scan_a, advice_a, tmp_path / "sujet_a" / "feuille_42.pdf", second, scan_b, advice_b]


def test_promo_rend_chaque_copie_et_chaque_corrige_a_son_sujet(tmp_path):
    files = promo_files(tmp_path)
    # Rangement à plat et dans le désordre : le code-barres et les bonnes réponses suffisent.
    flat = tmp_path / "vrac"
    flat.mkdir()
    paths = []
    for f in files:
        target = flat / f.name
        target.write_bytes(f.read_bytes())
        paths.append(str(target))
    result = promo.correct(paths)
    assert [(s.title, s.advice_file, s.files, len(s.pages)) for s in result.subjects] == [
        ("Sujet A", "a_corrige_etudiants.pdf", ["scan_42.png"], 1),
        ("Sujet B", "b_corrige_etudiants.pdf", ["scan_43.png"], 1),
    ]
    assert result.unread == [] and [name for name, _ in result.ignored] == ["feuille_42.pdf"]
    state = promo.summary(result)
    assert state["copies"] == 2 and state["subjects"][0]["unidentified"] == 1
    book = load_workbook(io.BytesIO(promo.export_notes(result)))
    assert book.sheetnames == ["Notes", "Sujet A", "Sujet B"]
    assert [row[3].value for row in book["Notes"].iter_rows(min_row=2)] == ["Sujet A", "Sujet B"]
    assert book["Sujet A"]["E1"].value == "Q1" and book["Sujet B"]["A4"].value == "Corrigé"
    assert len(pdf_text(feedback.copies_pdf(list(result.subjects)))) == 4
    assert len(pdf_text(feedback.statistics_pdf(list(result.subjects)))) >= 2


def test_promo_sans_projet_ou_sans_scan(tmp_path):
    path, scan = make_subject(tmp_path, 42)
    with pytest.raises(ValueError, match="Aucun projet"):
        promo.correct([str(scan)])
    # Un devoir dont les copies ne sont pas encore scannées entre dans la promo, sans copie.
    empty = promo.correct([str(path)])
    assert len(empty.subjects) == 1 and empty.pages == []
    # Ajouté deux fois, rien n'est doublé ; les copies arrivent ensuite.
    promo.extend(empty, [str(path), str(scan)])
    promo.extend(empty, [str(path), str(scan)])
    assert len(empty.subjects) == 1 and len(empty.pages) == 1
    assert [reason for _f, reason in empty.ignored][-2:] == [
        "sujet déjà dans la promo",
        "scan déjà corrigé dans cette promo",
    ]


@pytest.fixture
def smtp(monkeypatch, tmp_path):
    monkeypatch.setenv("QCM_PAPIER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(mailing, "PACING_DELAY", 0)
    sent = []

    class Server:
        def send_message(self, msg):
            sent.append(msg)

        def quit(self):
            pass

    monkeypatch.setattr(mailing, "smtp_connection", lambda password=None: Server())
    return sent


def wait(client, url, key="running"):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = client.get(url).json()
        if not state[key]:
            return state
        time.sleep(0.05)
    raise AssertionError("Tâche trop longue")


def test_interface_copies_commentees_et_mail(tmp_path, smtp):
    path, scan = make_subject(tmp_path, 42)
    advice = make_advice(tmp_path, project_mod.load_project(str(path)))
    (tmp_path / "work").mkdir()
    session = Session(work_dir=str(tmp_path / "work"))
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        c.post("/api/project/open", files={"file": ("projet.json", path.read_bytes())})
        c.post("/api/copies", files=[("files", ("scan.png", scan.read_bytes(), "image/png"))])
        c.post("/api/correction/start")
        while c.get("/api/correction").json()["job"]["running"]:
            time.sleep(0.05)
        page = session.pages[0].page
        page.student_id, page.student_name, page.student_email = "p1234567", "DUPONT", "jean@etu.x.fr"
        assert c.get("/api/feedback").json() == {"loaded": False, "name": "", "title": "", "questions": 0, "copies": 1}
        # Un PDF ordinaire est refusé avec un message, le corrigé expliqué est accepté.
        refused = c.post("/api/feedback/advice", files={"file": ("f.pdf", (tmp_path / "feuille_42.pdf").read_bytes())})
        assert refused.status_code == 400 and "corrigé expliqué" in refused.json()["detail"]
        loaded = c.post("/api/feedback/advice", files={"file": ("corrige.pdf", advice.read_bytes())}).json()
        assert loaded["loaded"] and loaded["questions"] == 2
        info = c.get("/api/pages/0/feedback?scope=all").json()
        assert info["pages"] == 2
        assert c.get("/api/pages/0/feedback/1?scope=all").content.startswith(b"\x89PNG")
        whole = c.get("/api/feedback/copies.pdf")
        assert whole.status_code == 200 and "Question Q1" in pdf_text(whole.content)[1]
        assert c.get("/api/feedback/copies.pdf?index=0&marks=false").status_code == 200
        assert "Statistiques" in pdf_text(c.get("/api/feedback/statistics.pdf").content)[0]
        # La sauvegarde de la correction emporte le corrigé expliqué.
        saved = c.get("/api/state/save").content
        c.delete("/api/feedback/advice")
        assert not c.get("/api/feedback").json()["loaded"]
        c.post("/api/state/load", files={"file": ("correction.zip", saved)})
        while c.get("/api/correction").json()["job"]["running"]:
            time.sleep(0.05)
        assert c.get("/api/feedback").json()["loaded"]
        # Mail : copie commentée en PDF, sans note ni décompte quand les notes sont provisoires.
        session.pages[0].page.student_email = "jean@etu.x.fr"
        c.put("/api/settings/mail", json={"host": "smtp.x.fr", "port": 587, "username": "prof", "sender": "prof@x.fr"})
        assert c.get("/api/mail").json()["advice"] is True
        c.post("/api/mail/send", json={"password": "x", "commented": True, "show_marks": False})
        wait(c, "/api/mail")
        [msg] = smtp
        [attachment] = list(msg.iter_attachments())
        assert attachment.get_filename() == "copie_commentee.pdf" and attachment.get_content_type() == "application/pdf"
        assert "Décompte" not in msg.get_body().get_content()
        assert "Note" not in "".join(pdf_text(attachment.get_content()))


def test_interface_promo(tmp_path, smtp):
    files = promo_files(tmp_path)
    (tmp_path / "work").mkdir()
    session = Session(work_dir=str(tmp_path / "work"))
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        assert c.get("/api/promo").json()["loaded"] is False
        assert c.get("/api/promo/notes.xlsx").status_code == 400
        upload = [("files", (f"promo/{f.parent.name}/{f.name}", f.read_bytes())) for f in files]
        assert c.post("/api/promo", files=upload).status_code == 200
        state = wait(c, "/api/promo")
        assert state["job"]["error"] == "" and state["loaded"] and state["copies"] == 2
        assert [s["name"] for s in state["subjects"]] == ["Sujet A", "Sujet B"]
        assert [s["advice"] for s in state["subjects"]] == ["a_corrige_etudiants.pdf", "b_corrige_etudiants.pdf"]
        # La promo ne touche ni au projet ouvert ni à sa correction.
        work = c.get("/api/work").json()
        assert not work["project_dirty"] and not work["correction_dirty"]
        assert len(pdf_text(c.get("/api/promo/copies.pdf?scope=all").content)) == 4
        assert c.get("/api/promo/statistics.pdf").status_code == 200
        book = load_workbook(io.BytesIO(c.get("/api/promo/notes.xlsx").content))
        assert book.sheetnames == ["Notes", "Sujet A", "Sujet B"]
        # Envoi : un mail par étudiant, sa copie commentée en pièce jointe.
        for n, page in enumerate(session.promo.pages):
            page.student_id, page.student_email = f"p000000{n}", f"etu{n}@etu.x.fr"
        c.put("/api/settings/mail", json={"host": "smtp.x.fr", "port": 587, "username": "prof", "sender": "prof@x.fr"})
        assert c.get("/api/promo/mail").json()["recipients"] == 2
        c.post("/api/promo/mail/send", json={"password": "x"})
        wait(c, "/api/promo/mail")
        assert sorted(m["To"] for m in smtp) == ["etu0@etu.x.fr", "etu1@etu.x.fr"]
        assert all(next(m.iter_attachments()).get_filename() == "copie_commentee.pdf" for m in smtp)
        assert c.get("/api/promo").json()["mailed"] == 2
        assert c.delete("/api/promo").json()["loaded"] is False


def test_interface_ouvrir_un_devoir_puis_completer_la_promo(tmp_path):
    files = promo_files(tmp_path)
    devoir_a = [f for f in files if f.parent.name == "sujet_a"]
    devoir_b = [f for f in files if f.parent.name == "sujet_b"]
    (tmp_path / "work").mkdir()
    session = Session(work_dir=str(tmp_path / "work"))

    def upload(group, scans="scans/"):
        return [
            ("files", (f"{f.parent.name}/{scans if f.suffix == '.png' else ''}{f.name}", f.read_bytes())) for f in group
        ]

    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        # Ouvrir un devoir remplit le projet, les copies et le corrigé expliqué.
        opened = c.post("/api/devoir/open", files=upload(devoir_a))
        assert opened.status_code == 200, opened.text
        assert opened.json()["devoir"] == {
            "project": "sujet_42.json",
            "copies": 1,
            "advice": "a_corrige_etudiants.pdf",
            "ignored": [{"file": "feuille_42.pdf", "reason": opened.json()["devoir"]["ignored"][0]["reason"]}],
        }
        assert opened.json()["variants"] == ["42"]
        state = c.get("/api/correction").json()
        assert [copy["name"] for copy in state["copies"]] == ["scan_42.png"] and state["results"] == []
        assert c.get("/api/feedback").json()["loaded"]
        work = c.get("/api/work").json()
        assert not work["project_dirty"] and not work["correction_dirty"]
        c.post("/api/correction/start")
        while c.get("/api/correction").json()["job"]["running"]:
            time.sleep(0.05)
        assert len(c.get("/api/correction").json()["results"]) == 1
        # Un dossier à plusieurs sujets n'est pas un devoir.
        refused = c.post("/api/devoir/open", files=upload(devoir_a + devoir_b))
        assert refused.status_code == 400 and "2 sujets" in refused.json()["detail"]
        # La promo se complète devoir après devoir.
        c.post("/api/promo", files=upload(devoir_a))
        assert [s["name"] for s in wait(c, "/api/promo")["subjects"]] == ["Sujet A"]
        c.post("/api/promo", files=upload(devoir_b))
        state = wait(c, "/api/promo")
        assert [(s["name"], s["copies"]) for s in state["subjects"]] == [("Sujet A", 1), ("Sujet B", 1)]
