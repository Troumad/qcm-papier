"""Cases corrigées à la souris : le choix du correcteur remplace la détection automatique."""

import io
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from qcm_papier import cli, scanner
from qcm_papier.web.server import create_app
from qcm_papier.web.session import Session

OUI, NON = 0, 1  # « Oui » rapporte 1 point, « Non » en retire 1 (valeurs par défaut).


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
def corrected(project_path, tmp_path):
    """Sujet synthétique vierge corrigé : aucune case détectée, note de base -1 (malus)."""
    pdf = tmp_path / "sujet.pdf"
    cli.main(["generate", "-p", project_path, "-o", str(pdf), "--save-project", project_path])
    session = Session(work_dir=str(tmp_path / "session"))
    (tmp_path / "session").mkdir()
    with TestClient(create_app(session), base_url="http://127.0.0.1:8060") as client:
        client.post("/api/project/open", files={"file": ("projet.json", Path(project_path).read_bytes())})
        client.post("/api/copies", files=[("files", ("sujet.pdf", pdf.read_bytes(), "application/pdf"))])
        client.post("/api/correction/start")
        wait(client)
        yield client, session


def answer_box(client, c, joker=False):
    boxes = client.get("/api/pages/0/boxes").json()["boxes"]
    return next(b for b in boxes if b["c"] == c and b["joker"] == joker)


def toggle(client, c, **extra):
    return client.post("/api/pages/0/boxes", json={"e": 0, "q": 0, "c": c, **extra})


# -- Règles sur une case ----------------------------------------------------------


def test_bascule_puis_retour_a_la_detection():
    mark = {"e": 0, "q": 0, "c": 0, "r": 2.0, "checked": False, "auto": False}
    assert scanner.toggle_mark(mark) is True
    assert mark["forced"] is True and mark["checked"] is True
    assert scanner.toggle_mark(mark) is False
    assert "forced" not in mark and mark["checked"] is False and mark["auto"] is False


def test_bascule_d_une_sauvegarde_ancienne_sans_lecture_auto():
    mark = {"e": 0, "q": 0, "c": 0, "r": 2.0, "checked": True}
    scanner.toggle_mark(mark)
    assert (mark["auto"], mark["forced"], mark["checked"]) == (True, False, False)


def test_cadre_de_reponse_libre_refuse():
    with pytest.raises(ValueError):
        scanner.toggle_mark({"e": 0, "q": 1, "w": 60, "h": 25, "value": None})


# -- Visionneuse web ----------------------------------------------------------------


def test_positions_des_cases_dans_l_image_corrigee(corrected):
    client, _ = corrected
    data = client.get("/api/pages/0/boxes").json()
    image = Image.open(io.BytesIO(client.get("/api/pages/0/image").content))
    assert (data["width"], data["height"]) == image.size
    boxes = sorted(data["boxes"], key=lambda b: (b["joker"], b["c"]))
    # Ligne de réponse puis ligne « seconde chance » (joker), toutes vides.
    assert [(b["joker"], b["c"], b["checked"], b["forced"]) for b in boxes] == [
        (False, OUI, False, None),
        (False, NON, False, None),
        (True, OUI, False, None),
        (True, NON, False, None),
    ]
    assert boxes[0]["y"] != boxes[2]["y"] or boxes[0]["x"] != boxes[2]["x"]
    for box in boxes:
        assert 0 < box["x"] < image.width and 0 < box["y"] < image.height and box["r"] > 3
        # Le cercle jaune « case non cochée » est dessiné autour de cette position.
        ring = [
            image.getpixel((round(box["x"] + dx), round(box["y"])))
            for dx in range(-round(box["r"]) - 2, round(box["r"]) + 3)
        ]
        assert any(p[0] > 200 and p[1] > 200 and p[2] < 80 for p in ring)


def test_case_ajoutee_compte_dans_la_note_et_se_voit_sur_la_copie(corrected):
    client, session = corrected
    base = client.get("/api/pages/0").json()["note"]
    page = toggle(client, OUI).json()
    assert page["checked"] is True and page["forced"] == 1
    assert page["note"] == base + 1
    assert session.results()[0]["note"] == base + 1
    box = answer_box(client, OUI)
    assert (box["checked"], box["forced"]) == (True, True)
    image = Image.open(io.BytesIO(client.get("/api/pages/0/image").content)).convert("RGB")
    assert image.getpixel((round(box["x"]), round(box["y"]))) == scanner.FORCED_COLOR  # centre de la croix
    # Second clic : retour à la détection, plus aucune trace.
    page = toggle(client, OUI).json()
    assert (page["checked"], page["forced"], page["note"]) == (False, 0, base)


def test_case_penalisante_et_retablissement(corrected):
    client, _ = corrected
    base = client.get("/api/pages/0").json()["note"]
    toggle(client, OUI)
    assert toggle(client, NON).json()["note"] == base - 1  # la mauvaise réponse annule le point
    page = client.post("/api/pages/0/boxes/reset").json()
    assert (page["reset"], page["forced"], page["note"]) == (2, 0, base)


def test_choix_du_correcteur_garde_a_la_sauvegarde_et_a_la_relecture(corrected):
    client, session = corrected
    note = toggle(client, OUI).json()["note"]
    archive = client.get("/api/state/save").content
    client.post("/api/copies/remove", json={"indices": [0]})
    client.post("/api/state/load", files={"file": ("correction.zip", archive)})
    after = wait(client)["results"][0]
    assert (after["note"], after["forced"]) == (note, 1)
    # Relecture avec un autre seuil de gris (fenêtre GTK) : la case forcée ne bouge pas.
    page = session.pages[0].page
    scanner.auto_marks(page, page.matrix_inv, clair=250)
    assert answer_box(client, OUI)["checked"] is True


def test_requetes_invalides(corrected):
    client, _ = corrected
    assert client.post("/api/pages/0/boxes", json={"e": 0, "q": 0}).status_code == 400
    assert toggle(client, 7).status_code == 400
    assert toggle(client, 7, joker=True).status_code == 400


def test_seconde_chance_cochee_a_la_souris(corrected):
    client, _ = corrected
    base = client.get("/api/pages/0").json()["note"]
    toggle(client, NON)  # première réponse fausse…
    assert toggle(client, OUI, joker=True).json()["note"] == base + 1  # …corrigée en seconde chance
    assert client.post("/api/pages/5/boxes", json={"e": 0, "q": 0, "c": 0}).status_code == 404
