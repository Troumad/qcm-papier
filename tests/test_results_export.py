"""Export Excel « par défaut » des résultats : notes, réponses question par question et corrigé."""

import io
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from qcm_papier import cli
from qcm_papier.web.server import create_app
from qcm_papier.web.session import Session

OUI, NON = 0, 1  # « Oui » est la bonne réponse (A), « Non » la mauvaise (B).
GREEN, RED, GREY = "C8E6C9", "F8C9C4", "E6E6E6"


def wait(client):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = client.get("/api/correction").json()
        if not state["job"]["running"]:
            assert state["job"]["error"] == ""
            return state
        time.sleep(0.05)
    raise AssertionError("Correction trop longue")


@pytest.fixture
def client(project_path, tmp_path):
    """Sujet synthétique vierge (une question) corrigé deux fois : deux copies de la variante 42."""
    pdf = tmp_path / "sujet.pdf"
    cli.main(["generate", "-p", project_path, "-o", str(pdf), "--save-project", project_path])
    (tmp_path / "session").mkdir()
    session = Session(work_dir=str(tmp_path / "session"))
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as c:
        c.post("/api/project/open", files={"file": ("projet.json", Path(project_path).read_bytes())})
        files = [("files", (name, pdf.read_bytes(), "application/pdf")) for name in ("a.pdf", "b.pdf")]
        c.post("/api/copies", files=files)
        c.post("/api/correction/start")
        wait(c)
        yield c


def toggle(client, page, c, joker=False):
    assert client.post(f"/api/pages/{page}/boxes", json={"e": 0, "q": 0, "c": c, "joker": joker}).status_code == 200


def workbook(client, **params):
    response = client.get("/api/results/export", params=params)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert 'filename="resultats' in response.headers["content-disposition"]
    assert response.headers["content-disposition"].endswith('.xlsx"')
    return load_workbook(io.BytesIO(response.content))


def rows(sheet):
    return [list(r) for r in sheet.iter_rows(values_only=True)]


def test_feuilles_notes_reponses_et_corrige(client):
    client.post("/api/pages/0/student", json={"student_id": "p1234567"})
    toggle(client, 0, OUI)  # copie 1 : bonne réponse A
    wb = workbook(client)
    assert wb.sheetnames == ["Notes", "Réponses", "Corrigé"]
    notes = rows(wb["Notes"])
    assert notes[0] == ["N° étudiant", "Nom", "Prénom", "Note", "Remarque"]
    # Copie identifiée d'abord, puis la copie au n° illisible (malus de 1, note -1).
    assert notes[1][0] == "p1234567" and notes[1][3] == 0  # 1 point, malus 1
    assert notes[2][0] is None and notes[2][3] == -1 and "n° étudiant non trouvé" in notes[2][4]
    answers = wb["Réponses"]
    assert rows(answers)[0] == ["N° étudiant", "Nom", "Prénom", "Variante", "Q1", "Note"]
    assert rows(answers)[1][3:] == [42, "A", 0] and answers["E2"].fill.fgColor.rgb.endswith(GREEN)
    assert rows(answers)[2][3:] == [42, "vide", -1] and answers["E3"].fill.fgColor.rgb.endswith(GREY)
    assert answers["E1"].comment.text == "Exercice — Question"
    assert rows(wb["Corrigé"])[:2] == [["Variante", "Q1"], [42, "A"]]


def test_mauvaise_reponse_et_seconde_chance(client):
    toggle(client, 0, NON)
    toggle(client, 1, NON)
    toggle(client, 1, OUI, joker=True)  # copie 2 : B puis A en seconde chance
    answers = workbook(client)["Réponses"]
    by_note = sorted(rows(answers)[1:], key=lambda r: r[5])
    assert [r[4] for r in by_note] == ["B", "B → A"]
    cells = {answers.cell(row=i, column=5).value: answers.cell(row=i, column=5) for i in (2, 3)}
    assert cells["B"].fill.fgColor.rgb.endswith(RED)
    assert cells["B → A"].fill.fgColor.rgb.endswith(GREEN)


def test_doublon_signale_et_notes_negatives_a_zero(client):
    for page in (0, 1):
        client.post(f"/api/pages/{page}/student", json={"student_id": "p1234567"})
    notes = rows(workbook(client, min0="true")["Notes"])[1:]
    assert [r[3] for r in notes] == [0, 0]  # -1 ramené à 0
    assert all("doublon" in r[4] for r in notes)


def test_sans_copie_corrigee(tmp_path):
    with TestClient(create_app(Session(work_dir=str(tmp_path))), base_url="http://127.0.0.1:8060") as c:
        response = c.get("/api/results/export")
    assert response.status_code == 400 and "corrigez d'abord" in response.json()["detail"]


def test_ligne_de_commande_xlsx(project_path, tmp_path, capsys):
    pdf = tmp_path / "sujet.pdf"
    cli.main(["generate", "-p", project_path, "-o", str(pdf), "--save-project", project_path])
    output = tmp_path / "resultats.xlsx"
    assert cli.main(["correct", "-p", project_path, "-c", str(pdf), "-o", str(output)]) == 0
    assert "Résultats exportés" in capsys.readouterr().out
    wb = load_workbook(output)
    assert wb.sheetnames == ["Notes", "Réponses", "Corrigé"]
    assert rows(wb["Réponses"])[1][3:5] == [42, "vide"]
