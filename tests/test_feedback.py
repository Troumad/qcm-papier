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


def make_advice(
    folder: Path, project: model.Project, name: str = "corrige_etudiants.pdf", bank: list[str] | None = None
) -> Path:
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
            entry = {"e": e, "q": q, "page": 0, "cadre": frame, "choix": choices, "reponse": answer}
            if bank:
                entry["banque"] = bank[len(questions)]
            questions.append(entry)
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


def test_statistiques_de_promo_par_question_de_la_banque(tmp_path):
    """Une même question de la banque posée dans deux sujets : ses réponses sont additionnées."""
    first, scan_a = make_subject(tmp_path / "a", 42, correct=0, name="Sujet A")
    second, scan_b = make_subject(tmp_path / "b", 43, correct=1, name="Sujet B")
    # E01-003 est Q1 du sujet A et Q2 du sujet B ; les deux autres questions ne sont posées qu'une fois.
    project_a, a1 = corrected(first, scan_a, {0: 0, 1: 0}, "p0000001")  # Q1 juste, Q2 juste
    _pa, a2 = corrected(first, scan_a, {0: 1}, "p0000002")  # Q1 faux, Q2 vide
    project_b, b1 = corrected(second, scan_b, {0: 0, 1: 1}, "p0000003")  # Q1 faux, Q2 juste
    advice_a = feedback.load_advice(make_advice(tmp_path / "a", project_a, bank=["E01-003", "E02-001"]).read_bytes())
    advice_b = feedback.load_advice(make_advice(tmp_path / "b", project_b, bank=["E05-007", "E01-003"]).read_bytes())
    packets = [
        feedback.Packet(project_a, [a1, a2], advice_a, name="Sujet A"),
        feedback.Packet(project_b, [b1], advice_b, name="Sujet B"),
    ]
    known, others = feedback.promo_statistics(packets)
    assert others == [] and [item.bank for item in known] == ["E01-003", "E02-001", "E05-007"]
    shared = known[0]
    assert [(n, title, stats.right, stats.count) for n, title, stats in shared.asked] == [
        (1, "Q1", 1, 2),
        (2, "Q2", 1, 1),
    ]
    assert (shared.total("right"), shared.total("count"), shared.total("wrong")) == (2, 3, 1)
    text = pdf_text(feedback.statistics_pdf(packets))[0]
    assert "par question de la banque" in text and "S1-Q1 ; S2-Q2" in text and "2 / 3" in text
    assert "S1 : 1/2" in text and "S2 : 1/1" in text and "3 questions posées, dont 1 dans plusieurs sujets" in text
    # Un sujet sans numéros de banque : ses questions restent seules, en fin de tableau.
    packets[1].advice = None
    known, others = feedback.promo_statistics(packets)
    assert [item.bank for item in known] == ["E01-003", "E02-001"] and len(others) == 2
    # Un seul sujet : pas de page de promo.
    assert "par question de la banque" not in pdf_text(feedback.statistics_pdf(packets[:1]))[0]


def promo_files(tmp_path) -> list[Path]:
    first, scan_a = make_subject(tmp_path / "sujet_a", 42, correct=0, name="Sujet A")
    second, scan_b = make_subject(tmp_path / "sujet_b", 43, correct=1, name="Sujet B")
    advice_a = make_advice(tmp_path / "sujet_a", project_mod.load_project(str(first)), "a_corrige_etudiants.pdf")
    advice_b = make_advice(tmp_path / "sujet_b", project_mod.load_project(str(second)), "b_corrige_etudiants.pdf")
    return [first, scan_a, advice_a, tmp_path / "sujet_a" / "feuille_42.pdf", second, scan_b, advice_b]


def test_fichiers_d_une_promo_ranges_par_sujet(tmp_path):
    files = promo_files(tmp_path)
    # Rangement à plat et dans le désordre : les bonnes réponses suffisent à rendre chaque corrigé à son sujet.
    flat = tmp_path / "vrac"
    flat.mkdir()
    paths = []
    for f in files:
        target = flat / f.name
        target.write_bytes(f.read_bytes())
        paths.append(str(target))
    found, advices, scans = promo.sort_files(paths)
    assert [(s.title, s.advice_file) for s in found.subjects] == [
        ("Sujet A", "a_corrige_etudiants.pdf"),
        ("Sujet B", "b_corrige_etudiants.pdf"),
    ]
    assert len(advices) == 2 and [Path(scan).name for scan in scans] == ["scan_42.png", "scan_43.png"]
    assert found.ignored == [("feuille_42.pdf", promo.NOT_A_SCAN)]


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
        state = c.get("/api/feedback").json()
        assert (state["loaded"], state["copies"], len(state["subjects"])) == (False, 1, 1)
        # Un PDF ordinaire est refusé avec un message, le corrigé expliqué est accepté.
        refused = c.post("/api/feedback/advice", files={"file": ("f.pdf", (tmp_path / "feuille_42.pdf").read_bytes())})
        assert refused.status_code == 400 and "corrigé expliqué" in refused.json()["detail"]
        loaded = c.post("/api/feedback/advice", files={"file": ("corrige.pdf", advice.read_bytes())}).json()
        assert loaded["loaded"] and loaded["complete"] and loaded["subjects"][0]["advice"] == "corrige.pdf"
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


def upload(group, scans="scans/"):
    """Fichiers d'un dossier de devoirs tels que le navigateur les envoie (chemin relatif)."""
    return [
        ("files", (f"{f.parent.name}/{scans if f.suffix == '.png' else ''}{f.name}", f.read_bytes())) for f in group
    ]


def correct_all(client):
    assert client.post("/api/correction/start").status_code == 200
    while client.get("/api/correction").json()["job"]["running"]:
        time.sleep(0.05)
    state = client.get("/api/correction").json()
    assert state["job"]["error"] == ""
    return state


def test_interface_plusieurs_devoirs_dans_l_onglet_correction(tmp_path, smtp):
    files = promo_files(tmp_path)
    devoir_a = [f for f in files if f.parent.name == "sujet_a"]
    devoir_b = [f for f in files if f.parent.name == "sujet_b"]
    (tmp_path / "work").mkdir()
    session = Session(work_dir=str(tmp_path / "work"))
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        # Ouvrir un devoir remplit le projet, les copies et le corrigé expliqué.
        opened = c.post("/api/devoir/open", files=upload(devoir_a))
        assert opened.status_code == 200, opened.text
        devoir = opened.json()["devoir"]
        assert (devoir["replaced"], devoir["projects"], devoir["copies"], devoir["advices"]) == (
            True,
            ["sujet_42.json"],
            1,
            1,
        )
        assert opened.json()["variants"] == ["42"]
        state = c.get("/api/correction").json()
        assert [copy["name"] for copy in state["copies"]] == ["scan_42.png"] and state["results"] == []
        work = c.get("/api/work").json()
        assert not work["project_dirty"] and not work["correction_dirty"]
        results = correct_all(c)["results"]
        assert len(results) == 1 and results[0]["subject"] == ""  # un seul sujet : pas de colonne Sujet
        # Ajouter le deuxième devoir : son sujet, ses copies et son corrigé rejoignent l'onglet Correction.
        added = c.post("/api/devoir/add", files=upload(devoir_b)).json()["devoir"]
        assert (added["replaced"], added["projects"], added["copies"]) == (False, ["sujet_43.json"], 1)
        assert [(s["name"], s["advice"], s["open"]) for s in added["subjects"]] == [
            ("Sujet A", "a_corrige_etudiants.pdf", True),
            ("Sujet B", "b_corrige_etudiants.pdf", False),
        ]
        assert c.get("/api/work").json()["correction_dirty"]
        # Ajouté deux fois, rien n'est doublé.
        again = c.post("/api/devoir/add", files=upload(devoir_b)).json()["devoir"]
        assert (again["projects"], again["already"], again["copies"]) == ([], ["sujet_43.json"], 0)
        # Seul le nouveau fichier est coché : la première copie garde sa correction.
        results = correct_all(c)["results"]
        assert sorted((r["file"], r["subject"], r["variant"]) for r in results) == [
            ("scan_42.png", "Sujet A", 42),
            ("scan_43.png", "Sujet B", 43),
        ]
        # Les outils de l'onglet travaillent avec le sujet de chaque page.
        b = next(r["index"] for r in results if r["subject"] == "Sujet B")
        boxes = c.get(f"/api/pages/{b}/boxes").json()["boxes"]
        right = next(box for box in boxes if (box["e"], box["q"], box["c"]) == (0, 0, 1))
        toggled = c.post(f"/api/pages/{b}/boxes", json={"e": 0, "q": 0, "c": 1}).json()
        assert (
            right and toggled["checked"] and toggled["note"] > results[b]["note"]
        )  # B est la bonne réponse du sujet B
        assert c.post(f"/api/pages/{b}/student", json={"student_id": "p0000002"}).json()["subject"] == "Sujet B"
        # Le numéro se saisit sans le « p », en majuscule ou avec des espaces : même étudiant.
        for typed in ("0000002", "P0000002", " p 000 0002 ", "10000002"):
            assert c.post(f"/api/pages/{b}/student", json={"student_id": typed}).json()["student_id"] == "p0000002"
        # Documents : un PDF pour tous, statistiques par sujet, classeur à un onglet par sujet.
        assert len(pdf_text(c.get("/api/feedback/copies.pdf?scope=all").content)) == 4
        stats = "".join(pdf_text(c.get("/api/feedback/statistics.pdf").content))
        assert "Sujet A" in stats and "Sujet B" in stats
        # Dossier complet : par sujet, statistiques, sujet corrigé puis copies commentées, avec signets.
        report = c.get("/api/feedback/report.pdf")
        assert "dossier_correction_promo.pdf" in report.headers["content-disposition"]
        with pymupdf.open(stream=report.content, filetype="pdf") as doc:
            plan = [(level, title) for level, title, _page in doc.get_toc()]
        assert [title for level, title in plan if level == 1] == [
            "Promo : questions de la banque",
            "Sujet A",
            "Sujet B",
        ]
        assert [title for level, title in plan if level == 2][:3] == [
            "Statistiques des réponses",
            "Sujet corrigé",
            "Copies commentées",
        ]
        assert sum(1 for level, _title in plan if level == 3) == 2  # une copie par sujet
        exported = c.get("/api/results/export")
        assert "resultats_promo.xlsx" in exported.headers["content-disposition"]
        assert load_workbook(io.BytesIO(exported.content)).sheetnames == ["Notes", "Sujet A", "Sujet B"]
        # Mail : chaque étudiant reçoit la copie commentée de son sujet.
        for n, marked in enumerate(session.pages):
            marked.page.student_id, marked.page.student_email = f"p000000{n}", f"etu{n}@etu.x.fr"
        c.put("/api/settings/mail", json={"host": "smtp.x.fr", "port": 587, "username": "prof", "sender": "prof@x.fr"})
        c.post("/api/mail/send", json={"password": "x", "commented": True})
        wait(c, "/api/mail")
        assert sorted(m["To"] for m in smtp) == ["etu0@etu.x.fr", "etu1@etu.x.fr"]
        texts = {m["To"]: "".join(pdf_text(next(m.iter_attachments()).get_content())) for m in smtp}
        assert all("Sujet A" in t or "Sujet B" in t for t in texts.values()) and len(set(texts.values())) == 2
        # La sauvegarde emporte les devoirs ajoutés ; à la reprise chaque page retrouve son sujet.
        saved = c.get("/api/state/save").content
        c.post("/api/project/new")
        assert len(c.get("/api/devoirs").json()["subjects"]) == 1
        c.post("/api/state/load", files={"file": ("correction.zip", saved)})
        while c.get("/api/correction").json()["job"]["running"]:
            time.sleep(0.05)
        assert [(s["name"], bool(s["advice"]), s["copies"]) for s in c.get("/api/devoirs").json()["subjects"]] == [
            ("Sujet A", True, 1),
            ("Sujet B", True, 1),
        ]
        assert sorted(r["subject"] for r in c.get("/api/correction").json()["results"]) == ["Sujet A", "Sujet B"]


def test_interface_ouvrir_un_dossier_a_plusieurs_devoirs(tmp_path):
    files = promo_files(tmp_path)
    (tmp_path / "work").mkdir()
    session = Session(work_dir=str(tmp_path / "work"))
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        opened = c.post("/api/devoir/open", files=upload(files))
        assert opened.status_code == 200, opened.text
        devoir = opened.json()["devoir"]
        assert (devoir["projects"], devoir["copies"], devoir["advices"]) == (["sujet_42.json", "sujet_43.json"], 2, 2)
        results = correct_all(c)["results"]
        assert sorted((r["subject"], r["variant"]) for r in results) == [("Sujet A", 42), ("Sujet B", 43)]
        # Deux sujets peuvent porter la même variante : chaque scan va au sujet de son devoir.
        clash, scan_c = make_subject(tmp_path / "sujet_c", 42, correct=1, name="Sujet C")
        added = c.post("/api/devoir/add", files=upload([clash, scan_c])).json()["devoir"]
        assert (added["projects"], added["copies"]) == (["sujet_42.json"], 1)
        results = correct_all(c)["results"]
        assert sorted((r["subject"], r["subject_number"], r["variant"]) for r in results) == [
            ("Sujet A", 1, 42),
            ("Sujet B", 2, 43),
            ("Sujet C", 3, 42),
        ]
        # Variante saisie à la main : le sujet de la page est gardé ; « sujet:variante » la change de sujet.
        third = next(r["index"] for r in results if r["subject"] == "Sujet C")
        assert c.post(f"/api/pages/{third}/variant", json={"variant_id": "42"}).json()["subject"] == "Sujet C"
        assert c.post(f"/api/pages/{third}/variant", json={"variant_id": "1:42"}).json()["subject"] == "Sujet A"
        assert c.post(f"/api/pages/{third}/variant", json={"variant_id": "3:42"}).json()["subject"] == "Sujet C"
        assert c.post(f"/api/pages/{third}/variant", json={"variant_id": "2:42"}).status_code == 400
        # Sous-onglets : afficher un autre sujet ne change ni l'ordre, ni la correction, ni l'état enregistré.
        shown = c.post("/api/devoirs/active", json={"rank": 1}).json()
        assert shown["variants"] == ["43"] and shown["settings"]["evaluation_full"] == "Sujet B"
        assert [(s["number"], s["name"], s["open"]) for s in shown["subjects"]] == [
            (1, "Sujet A", False),
            (2, "Sujet B", True),
            (3, "Sujet C", False),
        ]
        assert not c.get("/api/work").json()["project_dirty"]
        assert sorted(r["subject"] for r in c.get("/api/correction").json()["results"]) == [
            "Sujet A",
            "Sujet B",
            "Sujet C",
        ]
        assert c.put("/api/settings", json={"evaluation_full": "Sujet B bis"}).status_code == 200
        assert c.get("/api/work").json()["project_dirty"]
        back = c.post("/api/devoirs/active", json={"rank": 0}).json()
        assert back["settings"]["evaluation_full"] == "Sujet A" and not c.get("/api/work").json()["project_dirty"]
        assert [s["name"] for s in back["subjects"]] == ["Sujet A", "Sujet B bis", "Sujet C"]
        # La sauvegarde garde l'ordre des sujets et le devoir de chaque fichier de copies.
        saved = c.get("/api/state/save").content
        c.post("/api/state/load", files={"file": ("correction.zip", saved)})
        while c.get("/api/correction").json()["job"]["running"]:
            time.sleep(0.05)
        restored = c.get("/api/correction").json()["results"]
        assert sorted((r["subject"], r["variant"]) for r in restored) == [
            ("Sujet A", 42),
            ("Sujet B bis", 43),
            ("Sujet C", 42),
        ]
        # Deux sujets de même nom (deux séries) sont distingués par leur dossier.
        twin, _scan = make_subject(tmp_path / "autre_serie" / "sujet_a", 44, correct=0, name="Sujet A")
        names = c.post(
            "/api/devoir/add", files=[("files", (f"autre_serie/sujet_a/{twin.name}", twin.read_bytes()))]
        ).json()["devoir"]["subjects"]
        assert [s["name"] for s in names] == ["Sujet A - sujet_a", "Sujet B bis", "Sujet C", "Sujet A - autre_serie"]
        # Un dossier sans projet ne s'ouvre pas ; ajouté, il peut n'apporter que des copies.
        assert c.post("/api/devoir/open", files=upload([files[1]])).status_code == 400
