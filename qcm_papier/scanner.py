"""Correction automatique des copies scannées.

Reproduit les méthodes de la classe ``Page`` du code JavaScript original
(index.html lignes ~2155-3645) :

* **Chargement** d'un PDF ou d'une image (PyMuPDF / Pillow).
* **Alignement** : localisation des 5 repères noirs (``alignAuto`` +
  ``alignAdjustShape``), calcul d'une matrice de transformation page→canvas
  (``computeViewport``) et détermination de l'orientation/rotation
  (``alignViewer``).
* **Lecture du code-barres** Code 39 par corrélation (``readBarcode`` +
  ``readBarcodeLine``) via un tracé de Bresenham.
* **Lecture du numéro étudiant** (``readStudentId`` + ``readMark``).
* **Détection des cases cochées** (``autoMarks``).
* **Calcul de la note** via :mod:`qcm_papier.marking`.

Les accès pixels utilisent Pillow (mode ``RGBA``) ; les calculs sur des zones
entières (repères, cases, recherche globale) utilisent numpy. La matrice de transformation
est une matrice affine 2×3 (a, b, c, d, e, f) comme ``DOMMatrix`` du JS.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field

import numpy as np
from PIL import Image

from .code39 import CODE39
from .marking import score_page
from .model import Layout, Project, VariantStore

CLAIR = 140  # variable globale du JS (index.html ligne 4)


def _variant_store(variants) -> VariantStore:
    if isinstance(variants, VariantStore):
        return variants
    return VariantStore.from_plain_dict(variants)


def _layout_of(variants, orientation):
    store = _variant_store(variants)
    v = store.get(orientation)
    if v is None:
        return None
    return v if isinstance(v, Layout) else Layout.from_dict(v)


# ---------------------------------------------------------------------------
# Matrice affine 2×3 (équivalent DOMMatrix)
# ---------------------------------------------------------------------------


@dataclass
class Matrix:
    """Matrice affine 2D (a, b, c, d, e, f) au format DOMMatrix.

    Transformation : ``[x', y'] = [a*x + c*y + e, b*x + d*y + f]``.
    """

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    e: float = 0.0
    f: float = 0.0

    def apply(self, x: float, y: float) -> tuple[float, float]:
        return (self.a * x + self.c * y + self.e, self.b * x + self.d * y + self.f)

    def inverse(self) -> Matrix:
        det = self.a * self.d - self.b * self.c
        if det == 0:
            return Matrix()
        ia = self.d / det
        ib = -self.b / det
        ic = -self.c / det
        id_ = self.a / det
        ie = (self.c * self.f - self.d * self.e) / det
        if_ = (self.b * self.e - self.a * self.f) / det
        return Matrix(a=ia, b=ib, c=ic, d=id_, e=ie, f=if_)

    @staticmethod
    def compose(cx2: float, cy2: float, scale: float, rotate_deg: float, cx1: float, cy1: float) -> Matrix:
        """Construit la matrice translate(cx2,cy2) * scale * rotate *
        translate(-cx1,-cy1) comme ``computeViewport`` du JS."""
        m = Matrix()
        # translateSelf(cx2, cy2)
        m.e = cx2
        m.f = cy2
        # scaleSelf(scale)
        m.a *= scale
        m.d *= scale
        # rotateSelf(rotate)
        rad = math.radians(rotate_deg)
        cos_r = math.cos(rad)
        sin_r = math.sin(rad)
        a, b, c, d = m.a, m.b, m.c, m.d
        m.a = a * cos_r - b * sin_r
        m.b = a * sin_r + b * cos_r
        m.c = c * cos_r - d * sin_r
        m.d = c * sin_r + d * cos_r
        # translateSelf(-cx1, -cy1)
        m.e += -m.a * cx1 - m.c * cy1
        m.f += -m.b * cx1 - m.d * cy1
        return m


# ---------------------------------------------------------------------------
# Accès pixels via Pillow
# ---------------------------------------------------------------------------


class PixelImage:
    """Encapsule un Pillow Image RGBA pour l'accès aux pixels (x, y)."""

    def __init__(self, img: Image.Image):
        self.img = img.convert("RGBA")
        self.width = self.img.width
        self.height = self.img.height
        self._pixels = None

    @property
    def pixels(self):
        if self._pixels is None:
            self._pixels = self.img.load()
        return self._pixels

    def get_grey(self, x: int, y: int) -> tuple[float, float]:
        """Retourne (grey, alpha) d'un pixel. grey = 0.299R + 0.587G + 0.114B."""
        if 0 <= x < self.width and 0 <= y < self.height:
            r, g, b, a = self.pixels[x, y]
        else:
            r, g, b, a = 255, 255, 255, 255
        grey = 0.299 * r + 0.587 * g + 0.114 * b
        return grey, a

    def get_mark_grey(self, x: int, y: int) -> tuple[float, float]:
        """Retourne (grey, alpha) d'un pixel avec la formule de readMark du JS.

        ``grey = 2*min(r,g,b)/3 + (0.299*r + 0.587*g + 0.114*b)/3`` :
        donne plus de poids au canal le plus faible (noir/gris foncé), pour
        mieux distinguer les cases cochées des contours imprimés.
        """
        if 0 <= x < self.width and 0 <= y < self.height:
            r, g, b, a = self.pixels[x, y]
        else:
            r, g, b, a = 255, 255, 255, 255
        grey = 2 * min(r, g, b) / 3 + (0.299 * r + 0.587 * g + 0.114 * b) / 3
        return grey, a

    def get_region(self, x: int, y: int, w: int, h: int) -> list[tuple[int, int, int, int]]:
        """Retourne les pixels RGBA d'une région (liste linéaire)."""
        region = []
        for yy in range(y, y + h):
            for xx in range(x, x + w):
                region.append(
                    self.pixels[xx, yy] if 0 <= xx < self.width and 0 <= yy < self.height else (255, 255, 255, 255)
                )
        return region

    def region(self, left: int, top: int, w: int, h: int) -> np.ndarray:
        """Pixels RGBA d'une région, tableau float64 de forme (h, w, 4).

        Les pixels hors de l'image valent blanc opaque, comme dans
        ``get_grey`` et ``get_mark_grey``. Seule la zone demandée est lue :
        aucune copie de la page entière n'est gardée en mémoire.
        """
        out = np.full((max(h, 0), max(w, 0), 4), 255.0)
        x0, y0 = max(left, 0), max(top, 0)
        x1, y1 = min(left + w, self.width), min(top + h, self.height)
        if x1 > x0 and y1 > y0:
            crop = self.img.crop((x0, y0, x1, y1))
            out[y0 - top : y1 - top, x0 - left : x1 - left] = np.asarray(crop, dtype=np.float64)
        return out

    def grey_region(self, left: int, top: int, w: int, h: int) -> tuple[np.ndarray, np.ndarray]:
        """(gris, opaque) d'une région, avec la formule de ``get_grey``."""
        px = self.region(left, top, w, h)
        r, g, b = px[..., 0], px[..., 1], px[..., 2]
        return 0.299 * r + 0.587 * g + 0.114 * b, px[..., 3] == 255

    def mark_grey_region(self, left: int, top: int, w: int, h: int) -> tuple[np.ndarray, np.ndarray]:
        """(gris, opaque) d'une région, avec la formule de ``get_mark_grey``."""
        px = self.region(left, top, w, h)
        r, g, b = px[..., 0], px[..., 1], px[..., 2]
        grey = 2 * np.minimum(np.minimum(r, g), b) / 3 + (0.299 * r + 0.587 * g + 0.114 * b) / 3
        return grey, px[..., 3] == 255


# ---------------------------------------------------------------------------
# Page corrigée
# ---------------------------------------------------------------------------


@dataclass
class ScannedPage:
    """Une page de copie scannée en cours de correction.

    Reproduit la classe ``Page`` du code original (index.html ~2155).
    """

    img: PixelImage | None = None
    rotate: int = 0
    ignore: bool = False
    shapes: list[dict] = field(default_factory=list)
    adjust: dict | None = None
    barcode: str = ""
    variant_id: int | None = None
    student_id: str | None = None
    student_eid: str | None = None
    student_name: str | None = None
    student_firstname: str | None = None
    student_email: str | None = None
    marks: list[dict] = field(default_factory=list)
    matrix: Matrix | None = None
    matrix_inv: Matrix | None = None
    value: float | None = None
    total: float | None = None
    complete: bool = False
    malus: float = 0.0
    malus_manual: bool = False
    copy_path: str | None = None

    def clear_marks(self) -> None:
        self.shapes = []
        self.adjust = None
        self.barcode = ""
        self.variant_id = None
        self.student_id = None
        self.student_eid = None
        self.student_name = None
        self.student_firstname = None
        self.student_email = None
        self.marks = []
        self.value = None
        self.total = None
        self.complete = False


# ---------------------------------------------------------------------------
# Calcul du viewport (matrice page→canvas)
# ---------------------------------------------------------------------------


def compute_viewport(page: ScannedPage, variants: dict, dest_x: int, dest_y: int) -> dict:
    """Calcule la matrice de transformation page→canvas.

    Reprend ``Page.computeViewport`` (index.html ~2200-2280).
    """
    orientation = "p" if dest_x <= dest_y else "l"
    if page.adjust is None and page.rotate in (90, 270):
        orientation = "l" if orientation == "p" else "p"

    layout_p = _layout_of(variants, "p")
    layout_l = _layout_of(variants, "l")

    value: dict = {}
    layout = _layout_of(variants, orientation)
    if layout is not None:
        value = {"width": layout.page_width, "height": layout.page_height, "rotate": page.rotate}
    elif orientation == "p" and layout_l is not None:
        value = {"width": layout_l.page_height, "height": layout_l.page_width, "rotate": page.rotate}
    elif orientation == "l" and layout_p is not None:
        value = {"width": layout_p.page_height, "height": layout_p.page_width, "rotate": page.rotate}
    elif orientation == "p":
        value = {"width": 210, "height": 297, "rotate": page.rotate}
    else:
        value = {"width": 297, "height": 210, "rotate": page.rotate}

    value["scale"] = max(value["width"], value["height"]) / max(dest_x, dest_y)

    if page.adjust is not None:
        value["cx1"] = page.adjust["canvas_center_x"]
        value["cy1"] = page.adjust["canvas_center_y"]
        value["rotate"] = page.adjust["rotate_mean"] * 180 / math.pi
        value["scale"] = page.adjust["scale_mean"]
        value["cx2"] = page.adjust["center_x"]
        value["cy2"] = page.adjust["center_y"]
        rm = page.adjust["rotate_mean"]
        if 0.25 * math.pi <= rm <= 0.75 * math.pi or 1.25 * math.pi <= rm <= 1.75 * math.pi:
            value["width"], value["height"] = value["height"], value["width"]
    else:
        value["cx1"] = dest_x / 2
        value["cy1"] = dest_y / 2
        value["cx2"] = value["width"] / 2
        value["cy2"] = value["height"] / 2

    value["matrix"] = Matrix.compose(
        value["cx2"], value["cy2"], value["scale"], value["rotate"], value["cx1"], value["cy1"]
    )
    return value


# ---------------------------------------------------------------------------
# Ajustement d'un repère (centrage sur le centre de gravité sombre)
# ---------------------------------------------------------------------------


def align_adjust_shape(
    pimg: PixelImage, matrix: Matrix, page_x: float, page_y: float, range_mm: float, clair: float
) -> dict:
    """Ajuste la position d'un repère en cherchant le centre de gravité sombre.

    Reprend ``Page.alignAdjustShape`` (index.html ~2284-2325).
    """
    mi = matrix.inverse()
    canvas_x = mi.a * page_x + mi.c * page_y + mi.e
    canvas_y = mi.b * page_x + mi.d * page_y + mi.f
    shape_rect_w = range_mm
    shape_rect_h = range_mm
    canvas_rect_w = round(abs(mi.a * shape_rect_w + mi.c * shape_rect_h))
    canvas_rect_h = round(abs(mi.b * shape_rect_w + mi.d * shape_rect_h))
    canvas_rect_w = max(canvas_rect_w, 1)
    canvas_rect_h = max(canvas_rect_h, 1)
    canvas_left = int(canvas_x - canvas_rect_w / 2)
    canvas_top = int(canvas_y - canvas_rect_h / 2)

    grey, opaque = pimg.grey_region(canvas_left, canvas_top, canvas_rect_w, canvas_rect_h)
    # Pixels sombres opaques ; (dy, dx) = décalage depuis le coin haut-gauche.
    dy, dx = np.nonzero(opaque & (grey < clair))
    sum_c = int(dx.size)
    sum_x = float(dx.sum())
    sum_y = float(dy.sum())

    canvas_radius = canvas_rect_w / shape_rect_w * 2 if shape_rect_w else 0
    if sum_c != 0:
        canvas_x = canvas_left + (sum_x / sum_c)
        canvas_y = canvas_top + (sum_y / sum_c)

    px, py = matrix.apply(canvas_x, canvas_y)
    score = sum_c / (math.pi * canvas_radius * canvas_radius) if canvas_radius else 0.0
    return {
        "page_x": px,
        "page_y": py,
        "canvas_x": canvas_x,
        "canvas_y": canvas_y,
        "score": score,
    }


def _score_ok(score: float) -> bool:
    return 0.85 <= score <= 1.2


# ---------------------------------------------------------------------------
# Alignement automatique (recherche des 5 repères + orientation)
# ---------------------------------------------------------------------------


def align_auto(page: ScannedPage, variants: dict) -> bool:
    """Localise les 5 repères et détermine l'orientation/rotation.

    Reprend ``Page.alignAuto`` (index.html ~2660-2805). Teste les 4 rotations
    possibles (0°, 90°, 180°, 270°) en miroir portrait/paysage, et plusieurs
    seuils de clarté (clair de 0 à 220 par pas de 10).
    """
    if page.img is None:
        return False
    pimg = page.img
    matrix = compute_viewport(page, variants, pimg.width, pimg.height)["matrix"]
    success = False

    def test_shapes(shapes_x, shapes_y, clair):
        page.shapes = []
        val = 0
        val1 = 0
        for i in range(5):
            adj = align_adjust_shape(pimg, matrix, shapes_x[i], shapes_y[i], 10, clair)
            if _score_ok(adj["score"]):
                page.shapes.append(adj)
                val += 1
                if i == 1:
                    val1 = 2
            else:
                # Recherche dans une plage plus large.
                adj = align_adjust_shape(pimg, matrix, shapes_x[i], shapes_y[i], 15, clair)
                adj = align_adjust_shape(pimg, matrix, adj["page_x"], adj["page_y"], 10, clair)
                page.shapes.append(adj)
                if _score_ok(adj["score"]):
                    val += 1
                    if i == 1:
                        val1 = 1
        if (val1 == 2 and val > 3) or (val1 == 1 and val > 4):
            try:
                align_viewer(page, variants)
            except RuntimeError:
                page.adjust = None
                return False
            return True
        return False

    p = _layout_of(variants, "p")
    landscape = _layout_of(variants, "l")
    if pimg.height > pimg.width:
        for clair in range(0, 220, 10):
            if not success and p is not None:
                success = test_shapes(p.shapes_x, p.shapes_y, clair)
            if not success and p is not None:
                sx = [p.page_width - x for x in p.shapes_x]
                sy = [p.page_height - y for y in p.shapes_y]
                success = test_shapes(sx, sy, clair)
            if not success and landscape is not None:
                sx = list(landscape.shapes_y)
                sy = [landscape.page_width - x for x in landscape.shapes_x]
                success = test_shapes(sx, sy, clair)
            if not success and landscape is not None:
                sx = [landscape.page_height - y for y in landscape.shapes_y]
                sy = list(landscape.shapes_x)
                success = test_shapes(sx, sy, clair)
            if success:
                clair = 230
                break
    else:
        for clair in range(0, 220, 10):
            if not success and landscape is not None:
                success = test_shapes(landscape.shapes_x, landscape.shapes_y, clair)
            if not success and landscape is not None:
                sx = [p.page_height - x for x in landscape.shapes_x] if p else [0] * 5
                sy = [p.page_width - y for y in landscape.shapes_y] if p else [0] * 5
                success = test_shapes(sx, sy, clair)
            if not success and p is not None:
                sx = list(p.shapes_y)
                sy = [p.page_width - x for x in p.shapes_x]
                success = test_shapes(sx, sy, clair)
            if not success and p is not None:
                sx = [p.page_height - y for y in p.shapes_y]
                sy = list(p.shapes_x)
                success = test_shapes(sx, sy, clair)
            if success:
                clair = 230
                break
    if success:
        return True
    # Repli : recherche globale des 5 repères (page fortement décalée/rotée
    # que la recherche locale ne peut pas récupérer).
    return align_auto_global(page, variants)


def _connected_components(mask):
    """
    Étiquetage des composantes connexes sur un masque booléen.

        Renvoie la liste des composantes : (cx, cy, area, bbox_w, bbox_h) où
        (cx, cy) est le centroïde et area le nombre de pixels True.

        Utilise un BFS en Python pur optimisé avec NumPy pour les calculs finaux.
    """
    from collections import deque

    sh, sw = mask.shape
    labels = {}
    out = []
    cur = 0
    for sy in range(sh):
        row = mask[sy]
        for sx in range(sw):
            if row[sx] and (sy, sx) not in labels:
                cur += 1
                q = deque([(sy, sx)])
                labels[(sy, sx)] = cur
                # Stocker les coordonnées pour calcul vectorisé à la fin
                ys_list = []
                xs_list = []
                minx = sw
                miny = sh
                maxx = 0
                maxy = 0
                while q:
                    y, x = q.popleft()
                    ys_list.append(y)
                    xs_list.append(x)
                    if x < minx:
                        minx = x
                    if x > maxx:
                        maxx = x
                    if y < miny:
                        miny = y
                    if y > maxy:
                        maxy = y
                    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        ny, nx = y + dy, x + dx
                        if 0 <= ny < sh and 0 <= nx < sw and mask[ny, nx] and (ny, nx) not in labels:
                            labels[(ny, nx)] = cur
                            q.append((ny, nx))
                # Calcul vectorisé du centroïde
                cnt = len(xs_list)
                if cnt > 0:
                    cx = float(np.sum(xs_list) / cnt)
                    cy = float(np.sum(ys_list) / cnt)
                    bbox_w = maxx - minx + 1
                    bbox_h = maxy - miny + 1
                    out.append((cx, cy, cnt, bbox_w, bbox_h))
    return out


def align_auto_global(page: ScannedPage, variants: dict) -> bool:
    """Recherche globale des 5 repères quand l'alignement local échoue.

    Contrairement à ``align_auto`` (qui cherche les repères près de leurs
    positions théoriques via ``align_adjust_shape``), cette fonction détecte
    tous les blobs sombres de l'image, puis cherche une transformation de
    similarité (translation + rotation + échelle) qui aligne le motif des 5
    repères du layout sur 5 des blobs détectés. Permet de corriger une page
    mal scannée (fortement décalée/rotée/redimensionnée) que la recherche
    locale ne peut pas récupérer.

    Renvoie True si les 5 repères ont été localisés et ``page.adjust`` calculé.
    """
    if page.img is None:
        return False

    layout_p = _layout_of(variants, "p")
    layout_l = _layout_of(variants, "l")
    if layout_p is None and layout_l is None:
        return False

    # Modèles des 5 repères en coordonnées page (mm) pour les 8 orientations
    # possibles (4 rotations × portrait/paysage), reproduits comme dans
    # align_auto (combinaisons de shapes_x/shapes_y avec symétries).
    pw = layout_p.page_width if layout_p else 210
    ph = layout_p.page_height if layout_p else 297
    lw = layout_l.page_width if layout_l else 297
    lh = layout_l.page_height if layout_l else 210
    models = []
    if layout_p is not None:
        models.append(list(zip(layout_p.shapes_x, layout_p.shapes_y, strict=False)))  # p0°
        models.append([(pw - x, ph - y) for x, y in zip(layout_p.shapes_x, layout_p.shapes_y, strict=False)])  # p180°
    if layout_l is not None:
        models.append(list(zip(layout_l.shapes_y, [lw - x for x in layout_l.shapes_x], strict=False)))  # l90°
        models.append(list(zip([lh - y for y in layout_l.shapes_y], layout_l.shapes_x, strict=False)))  # l270°
        models.append(list(zip(layout_l.shapes_x, layout_l.shapes_y, strict=False)))  # l0°
    if layout_l is not None and layout_p is not None:
        models.append(
            list(zip([ph - x for x in layout_l.shapes_x], [pw - y for y in layout_l.shapes_y], strict=False))
        )  # l180°
    if layout_p is not None:
        models.append(list(zip(layout_p.shapes_y, [pw - x for x in layout_p.shapes_x], strict=False)))  # p90°
        models.append(list(zip([ph - y for y in layout_p.shapes_y], layout_p.shapes_x, strict=False)))  # p270°
    if not models:
        return False

    img = np.asarray(page.img.img.convert("L"))
    H, W = img.shape

    # Échelle attendue (px/mm) et rayon des repères (2 mm).
    scale_ref = max(W, H) / max(pw, ph, lw, lh)
    # seuil de binarisation ; on prend un seuil modéré pour garder les repères
    mask = img < 140
    # sous-échantillonnage pour accélérer l'étiquetage (facteur 2)
    step = 2 if min(W, H) > 800 else 1
    if step > 1:
        mask = mask[::step, ::step]
    comps = _connected_components(mask)
    # Aire attendue d'un repère : π·r² (r=2mm) à l'échelle, avec une marge large
    # pour tolérer scans redimensionnés. On filtre aussi la circularité
    # (ratio largeur/hauteur proche de 1, remplissage ~π/4).
    area_ref = math.pi * (2.0 * scale_ref) ** 2 / (step * step)
    area_lo = max(20, area_ref * 0.25)
    area_hi = area_ref * 3.0
    blobs = []
    for cx, cy, area, bw, bh in comps:
        if area < area_lo or area > area_hi:
            continue
        if bw < 2 or bh < 2:
            continue
        ratio = bw / bh
        if not (0.5 <= ratio <= 2.0):
            continue
        fill = area / (bw * bh)
        if not (0.4 <= fill <= 1.6):
            continue
        blobs.append((cx * step, cy * step))
    if len(blobs) < 5:
        return False
    blobs = np.array(blobs, dtype=float)

    best = None  # (mean_err, model_pts, blob_idx)
    tol = 18.0  # tolérance de position (px)
    n_blobs = len(blobs)

    def try_match(model, ai, mv, ml, bi, bj):
        """Teste la paire de blobs (bi, bj) comme image de la paire du modèle
        d'origine ``model[ai]`` et de vecteur ``mv`` (longueur ``ml``).

        Renvoie (erreur moyenne, appariement) ou None.
        """
        dv = blobs[bj] - blobs[bi]
        dl = math.hypot(float(dv[0]), float(dv[1]))
        if dl < 5:
            return None
        scale = dl / ml
        if not (scale_ref * 0.4 <= scale <= scale_ref * 2.5):
            return None
        ang = math.atan2(float(dv[1]), float(dv[0])) - math.atan2(float(mv[1]), float(mv[0]))
        cs, sn = math.cos(ang), math.sin(ang)
        # similarité : pred = blobs[bi] + scale·R·(model - model[ai])
        rel = model - model[ai]
        pred = blobs[bi] + scale * (rel @ np.array([[cs, sn], [-sn, cs]]))
        # appariement greedy au plus proche
        used = set()
        assign = []
        for k in range(5):
            d = np.hypot(blobs[:, 0] - pred[k, 0], blobs[:, 1] - pred[k, 1])
            order = np.argsort(d)
            found = False
            for idx in order:
                idx = int(idx)
                if idx in used:
                    continue
                if d[idx] <= tol:
                    used.add(idx)
                    assign.append((k, idx, float(d[idx])))
                    found = True
                break
            if not found:
                return None
        return sum(a[2] for a in assign) / 5, assign

    # Pré-filtre vectorisé : pour chaque paire du modèle, on écarte d'un coup
    # les paires de blobs qui ne peuvent pas réussir (distance trop courte,
    # échelle hors plage, ou un repère prédit sans aucun blob à moins de
    # ``tol``). Les candidats restants passent, dans le même ordre, par
    # ``try_match`` qui refait le calcul d'origine : le résultat est identique
    # à la boucle complète. La marge ``eps`` couvre les écarts d'arrondi entre
    # calcul vectorisé et calcul scalaire.
    eps = 1e-6
    pair_bi, pair_bj = np.nonzero(~np.eye(n_blobs, dtype=bool))
    pair_dv = blobs[pair_bj] - blobs[pair_bi]
    pair_dl = np.hypot(pair_dv[:, 0], pair_dv[:, 1])
    pair_angle = np.arctan2(pair_dv[:, 1], pair_dv[:, 0])
    # Taille des lots : tableaux intermédiaires (lot × 5 × n_blobs) bornés.
    chunk = max(1, 1_000_000 // (5 * n_blobs))
    for model_pts in models:
        model = np.array(model_pts, dtype=float)
        # pour chaque paire (i,j) du modèle comme ancre, on essaie chaque paire
        # de blobs comme cible et on vérifie la transformation de similarité.
        for ai in range(5):
            for aj in range(5):
                if ai == aj:
                    continue
                mv = model[aj] - model[ai]
                ml = math.hypot(float(mv[0]), float(mv[1]))
                if ml < 1e-3:
                    continue
                pair_scale = pair_dl / ml
                keep = np.nonzero(
                    (pair_dl >= 5 - eps) & (pair_scale >= scale_ref * 0.4 - eps) & (pair_scale <= scale_ref * 2.5 + eps)
                )[0]
                rel = model - model[ai]
                model_angle = math.atan2(float(mv[1]), float(mv[0]))
                for start in range(0, len(keep), chunk):
                    cand = keep[start : start + chunk]
                    ang = pair_angle[cand] - model_angle
                    cs = np.cos(ang)[:, None]
                    sn = np.sin(ang)[:, None]
                    s = pair_scale[cand][:, None]
                    pred_x = blobs[pair_bi[cand], 0][:, None] + s * (rel[:, 0] * cs - rel[:, 1] * sn)
                    pred_y = blobs[pair_bi[cand], 1][:, None] + s * (rel[:, 0] * sn + rel[:, 1] * cs)
                    # Distance de chaque repère prédit au blob le plus proche.
                    nearest = np.hypot(pred_x[:, :, None] - blobs[:, 0], pred_y[:, :, None] - blobs[:, 1]).min(axis=2)
                    for c in cand[(nearest <= tol + eps).all(axis=1)]:
                        res = try_match(model, ai, mv, ml, int(pair_bi[c]), int(pair_bj[c]))
                        if res is not None and (best is None or res[0] < best[0]):
                            best = (res[0], model_pts, res[1])
    if best is None:
        return False
    _err, model_pts, assign = best
    # On construit page.shapes dans l'ordre du modèle (0..4).
    order = [None] * 5
    for k, idx, _d in assign:
        order[k] = idx
    page.clear_marks()
    page.shapes = [{"canvas_x": float(blobs[order[k]][0]), "canvas_y": float(blobs[order[k]][1])} for k in range(5)]
    try:
        align_viewer(page, variants)
    except RuntimeError:
        return False
    return page.adjust is not None


def align_viewer(page: ScannedPage, variants: dict) -> None:
    """Détermine l'orientation et calcule ``page.adjust`` (rotation + échelle).

    Reprend ``Page.alignViewer`` (index.html ~2328-2660). Les 5 repères sont
    classés (haut-gauche, intérieur, bas-gauche, bas-droit, haut-droit) puis on
    calcule la rotation et l'échelle moyennes par rapport au layout de référence.
    """
    if len(page.shapes) != 5:
        return

    # 1. Les deux repères les plus proches (i1, i2).
    i1 = i2 = -1
    dist_min = float("inf")
    for i in range(5):
        for j in range(i + 1, 5):
            dx = page.shapes[i]["canvas_x"] - page.shapes[j]["canvas_x"]
            dy = page.shapes[i]["canvas_y"] - page.shapes[j]["canvas_y"]
            d = dx * dx + dy * dy
            if d < dist_min:
                i1, i2, dist_min = i, j, d

    # 2. Parmi les 3 autres, on cherche le plus éloigné d'un des deux (bottom_right)
    #    et le plus proche de l'autre (inner).
    others = [i for i in range(5) if i not in (i1, i2)]
    dist_max = 0
    i3 = i4 = i5 = -1
    for i in others:
        dx1 = page.shapes[i]["canvas_x"] - page.shapes[i1]["canvas_x"]
        dy1 = page.shapes[i]["canvas_y"] - page.shapes[i1]["canvas_y"]
        dist1 = dx1 * dx1 + dy1 * dy1
        dx2 = page.shapes[i]["canvas_x"] - page.shapes[i2]["canvas_x"]
        dy2 = page.shapes[i]["canvas_y"] - page.shapes[i2]["canvas_y"]
        dist2 = dx2 * dx2 + dy2 * dy2
        if dist1 > dist2:
            if dist1 > dist_max:
                i3, i5, i4, dist_max = i1, i2, i, dist1
        else:
            if dist2 > dist_max:
                i3, i5, i4, dist_max = i2, i1, i, dist2

    inner = i5
    top_left = i3
    bottom_right = i4
    # Les deux points restants → bottom_left et top_right (assignation puis vérif).
    remaining = [i for i in range(5) if i not in (inner, bottom_right, top_left)]
    if len(remaining) != 2:
        return
    bottom_left, top_right = remaining[0], remaining[1]

    # Vérification de l'assignation.
    def dist2(a, b):
        dx = page.shapes[a]["canvas_x"] - page.shapes[b]["canvas_x"]
        dy = page.shapes[a]["canvas_y"] - page.shapes[b]["canvas_y"]
        return dx * dx + dy * dy

    d1 = dist2(bottom_left, inner)
    d2 = dist2(bottom_left, top_left)
    if d2 < d1:
        bottom_left, top_right = top_right, bottom_left
        d1 = dist2(bottom_left, inner)
        d2 = dist2(bottom_left, top_left)
        if d2 < d1:
            return  # invalid shapes

    canvas_cx = (
        page.shapes[top_left]["canvas_x"]
        + page.shapes[top_right]["canvas_x"]
        + page.shapes[bottom_left]["canvas_x"]
        + page.shapes[bottom_right]["canvas_x"]
    ) / 4
    canvas_cy = (
        page.shapes[top_left]["canvas_y"]
        + page.shapes[top_right]["canvas_y"]
        + page.shapes[bottom_left]["canvas_y"]
        + page.shapes[bottom_right]["canvas_y"]
    ) / 4

    def delta_angle(idx):
        dx = page.shapes[idx]["canvas_x"] - canvas_cx
        dy = page.shapes[idx]["canvas_y"] - canvas_cy
        return math.atan2(dy, dx), math.sqrt(dx * dx + dy * dy)

    angles = {}
    dists = {}
    for name, idx in (("tl", top_left), ("tr", top_right), ("bl", bottom_left), ("br", bottom_right)):
        angles[name], dists[name] = delta_angle(idx)

    def adjust_orientation(orientation):
        layout = _layout_of(variants, orientation)
        if layout is None:
            return None
        center_x = (layout.shapes_x[0] + layout.shapes_x[2] + layout.shapes_x[3] + layout.shapes_x[4]) / 4
        center_y = (layout.shapes_y[0] + layout.shapes_y[2] + layout.shapes_y[3] + layout.shapes_y[4]) / 4
        l_angles = {}
        l_dists = {}
        for name, idx in (("tl", 0), ("tr", 4), ("bl", 2), ("br", 3)):
            dx = layout.shapes_x[idx] - center_x
            dy = layout.shapes_y[idx] - center_y
            l_angles[name] = math.atan2(dy, dx)
            l_dists[name] = math.sqrt(dx * dx + dy * dy)

        M_2PI = 2.0 * math.pi
        M_M_PI_4 = -0.25 * math.pi
        M_9PI_4 = 2.25 * math.pi

        def norm(r):
            while r < M_M_PI_4:
                r += M_2PI
            while r >= M_9PI_4:
                r -= M_2PI
            return r

        rot = {}
        for name in ("tl", "tr", "bl", "br"):
            rot[name] = norm(l_angles[name] - angles[name])
        rotate_mean = sum(rot.values()) / 4
        sigma = math.sqrt(sum((rot[n] - rotate_mean) ** 2 for n in rot))
        scales = [l_dists[n] / dists[n] if dists[n] else 0 for n in dists]
        scale_mean = sum(scales) / 4
        scale_sigma = math.sqrt(sum((s - scale_mean) ** 2 for s in scales))
        return {
            "orientation": orientation,
            "center_x": center_x,
            "center_y": center_y,
            "canvas_center_x": canvas_cx,
            "canvas_center_y": canvas_cy,
            "rotate_mean": rotate_mean,
            "rotate_sigma": sigma,
            "scale_mean": scale_mean,
            "scale_sigma": scale_sigma,
        }

    ap = adjust_orientation("p")
    al = adjust_orientation("l")
    if ap is None and al is None:
        raise RuntimeError("Charger le projet avant de lancer la correction.")
    if al is None:
        page.adjust = ap
    elif ap is None:
        page.adjust = al
    elif ap["rotate_sigma"] < al["rotate_sigma"] and ap["scale_sigma"] < al["scale_sigma"]:
        page.adjust = ap
    elif al["rotate_sigma"] < ap["rotate_sigma"] and al["scale_sigma"] < ap["scale_sigma"]:
        page.adjust = al
    else:
        raise RuntimeError("Copie invalide.")


# ---------------------------------------------------------------------------
# Alignement manuel (placement des 5 repères à la main)
# ---------------------------------------------------------------------------


def align_manual(page: ScannedPage, variants: dict, points: list[tuple[float, float]]) -> bool:
    """Alignement manuel : l'utilisateur clique 5 repères sur l'image scannée.

    ``points`` est la liste des 5 positions (x, y) en pixels canvas. On
    construit les ``page.shapes`` (au même format que ``align_adjust_shape`` :
    ``canvas_x``, ``canvas_y``) puis on appelle ``align_viewer`` pour calculer
    ``page.adjust`` (rotation + échelle moyennes → transformation affine de la
    page). Reprend le placement manuel du code JS (``navigate_align_manual`` +
    ``page.alignViewer()`` après 5 clics, index.html ~4000-4020).

    Renvoie True si ``page.adjust`` a pu être calculé.
    """
    if page.img is None or len(points) != 5:
        return False
    page.clear_marks()
    # On conserve uniquement les positions cliquées (canvas_x, canvas_y).
    page.shapes = [{"canvas_x": float(x), "canvas_y": float(y)} for (x, y) in points]
    try:
        align_viewer(page, variants)
    except RuntimeError:
        return False
    return page.adjust is not None


def correct_with_variant(
    page: ScannedPage,
    project: Project,
    variant_id: int,
    check_manual_active: bool = False,
    clair: float = CLAIR,
) -> bool:
    """Force la variante d'une page puis relance la correction.

    Utilise quand le code-barres est illisible : la variante est donnee par
    l'utilisateur, on verifie qu'elle existe, puis on reprend la correction
    (n etudiant, cases, note) avec l'alignement deja calcule.
    """
    if page.ignore:
        return False
    if project.variants.variant(variant_id) is None:
        return False
    manual_marks = getattr(page, "manual_marks", None)
    if page.matrix_inv is None:
        matrix = compute_viewport(page, project.variants, page.img.width, page.img.height)["matrix"]
        page.matrix = matrix
        page.matrix_inv = matrix.inverse()
    page.clear_marks()
    page.variant_id = int(variant_id)
    page.manual_marks = manual_marks
    read_student_id(page, project.variants, page.matrix_inv, 41, 241)
    apply_auto_malus(page)
    if page.student_id is not None:
        student = project.students.get(page.student_id)
        if student is not None:
            page.student_eid = student.eid
            page.student_name = student.name
            page.student_firstname = student.firstname
            page.student_email = student.email
    show_marks(page, project)
    auto_marks(page, page.matrix_inv, clair=clair)
    score = score_page(
        project,
        page.marks,
        variant_id=page.variant_id,
        student_id=page.student_id,
        check_manual_active=check_manual_active,
    )
    page.value = score.value
    page.total = score.total
    page.complete = score.complete
    return True


def correct_with_manual_align(
    page: ScannedPage,
    project: Project,
    points: list[tuple[float, float]],
    check_manual_active: bool = False,
    clair: float = CLAIR,
) -> bool:
    """Alignement manuel des 5 repères puis correction de la page.

    Utilisé quand l'alignement automatique échoue (repères introuvables) :
    l'utilisateur place les 5 repères à la main, on calcule la transformation
    affine de la page, puis on reprend la correction (code-barres, n° étudiant,
    cases, note).
    """
    if page.ignore:
        return False
    if not align_manual(page, project.variants, points):
        return False
    return _apply_correction(page, project, check_manual_active=check_manual_active, clair=clair)


# ---------------------------------------------------------------------------
# Lecture du code-barres
# ---------------------------------------------------------------------------


def _bresenham_pixels(
    pimg: PixelImage, x1: int, y1: int, x2: int, y2: int, scale: float, origin_x: float, origin_y: float
) -> tuple[np.ndarray, np.ndarray]:
    """Parcourt le segment (x1,y1)→(x2,y2) et collecte les pixels (x, g).

    Version optimisée qui retourne des tableaux NumPy au lieu d'une liste de dicts.
    Chaque pixel est enregistré avec sa position ``x`` (distance mm depuis
    l'origine) et ``g`` (niveau de gris inversé : 128 - grey, positif = sombre).
    """
    x_coords = []
    g_values = []
    dx = abs(x2 - x1)
    dy = abs(y2 - y1)
    sx = 1 if x1 < x2 else -1
    sy = 1 if y1 < y2 else -1
    err = dx - dy
    x, y = x1, y1
    while True:
        grey, a = pimg.get_grey(x, y)
        if a != 255:
            grey = 255
        # distance depuis l'extrémité (x2, y2)
        delta_x = x - x2
        delta_y = y - y2
        dist = math.sqrt(delta_x * delta_x + delta_y * delta_y)
        x_coords.append(scale * dist)
        g_values.append(128 - grey)
        if x == x2 and y == y2:
            break
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy
        if x < 0 or y < 0 or x >= pimg.width or y >= pimg.height:
            break
    return np.array(x_coords, dtype=np.float64), np.array(g_values, dtype=np.float64)


def _correlate_character(
    x_coords: np.ndarray, g_values: np.ndarray, char: str, start: int, barcode_resolution: float
) -> float:
    """Corrélation d'un caractère Code 39 avec les pixels à partir de ``start``.

    Version vectorisée utilisant NumPy pour les calculs.
    """
    code = CODE39.get(char)
    if code is None or start >= len(x_coords):
        return 0.0

    # Calculer les poids (w) comme dans l'original
    # pixels[i]["w"] = abs(pixels[i-1]["x"] - pixels[i+1]["x"]) / 2
    # On pré-calcule les poids pour tous les pixels
    n = len(x_coords)
    weights = np.zeros(n, dtype=np.float64)
    if n > 2:
        weights[1:-1] = np.abs(x_coords[:-2] - x_coords[2:]) / 2
    weights[0] = 0.0
    weights[-1] = 0.0

    # Calculer les contributions pour chaque barre du code
    s = x_coords[start]
    res3 = 3 * barcode_resolution
    value = 0.0
    i = start
    length = len(x_coords)

    for j, bit in enumerate(code):
        bar_width = res3 if bit == "1" else barcode_resolution
        if j % 2 == 0:  # barre noire : contribution positive
            while i < length and (s - x_coords[i]) <= bar_width:
                value += weights[i] * g_values[i]
                i += 1
        else:  # barre blanche : contribution négative
            while i < length and (s - x_coords[i]) <= bar_width:
                value -= weights[i] * g_values[i]
                i += 1
        if i >= length:
            return 0.0
        s -= bar_width

    # Petite barre blanche finale
    while i < length and (s - x_coords[i]) <= barcode_resolution:
        value -= weights[i] * g_values[i]
        i += 1

    return value


def read_barcode_line(
    pimg: PixelImage,
    matrix: Matrix,
    layout: Layout,
    left_x: float,
    left_y: float,
    right_x: float,
    right_y: float,
) -> str:
    """Lit une ligne de code-barres et renvoie le texte decode.

    Essaie plusieurs resolutions de barres (nominale, puis ajustee de +/-6 %
    et +/-12 %) : un scan legerement flou ou etale change la largeur des
    barres etroites et fait echouer la correlation a la resolution nominale.
    Renvoie le premier decodage valide (gardes '*' aux deux extremites, bonne
    longueur), sinon le decodage nominal.
    """
    dist_x = right_x - left_x
    dist_y = right_y - left_y
    dist = math.sqrt(dist_x * dist_x + dist_y * dist_y)
    mi = matrix.inverse()
    cl_x, cl_y = mi.apply(left_x, left_y)
    cr_x, cr_y = mi.apply(right_x, right_y)
    cl_x, cl_y = round(cl_x), round(cl_y)
    cr_x, cr_y = round(cr_x), round(cr_y)
    canvas_w = abs(cr_x - cl_x) + 1
    canvas_h = abs(cr_y - cl_y) + 1
    canvas_dist = math.sqrt(canvas_w * canvas_w + canvas_h * canvas_h)
    scale = dist / canvas_dist if canvas_dist else 1.0
    x_coords, g_values = _bresenham_pixels(pimg, cl_x, cl_y, cr_x, cr_y, scale, cl_x, cl_y)
    if len(x_coords) < 2:
        return ""

    # Rogner les extremites de la ligne qui tombent dans une zone massivement
    # noire (bord du scanner) : une longue serie de pixels sombres deborde la
    # correlation des gardes '*' et empeche la detection du code-barres.
    n = len(x_coords)
    dark_run = g_values > 64
    lo = 0
    while lo < n and dark_run[lo]:
        lo += 1
    hi = n
    while hi > lo and dark_run[hi - 1]:
        hi -= 1
    if hi - lo < n:
        x_coords = x_coords[lo:hi]
        g_values = g_values[lo:hi]
        if len(x_coords) < 2:
            return ""

    barcode_angle = math.atan2(left_y - right_y, left_x - right_x)
    cos_a = math.cos(barcode_angle)
    res_nominal = abs(layout.barcode_resolution / cos_a) if cos_a != 0 else layout.barcode_resolution

    best = ""
    for factor in (1.0, 0.94, 1.06, 0.88, 1.12):
        res = res_nominal * factor
        val = _decode_barcode_res(x_coords, g_values, layout, res, res_nominal)
        if val and val.startswith("*") and val.endswith("*") and len(val) == layout.barcode_length:
            return val
        if not best and val:
            best = val
    return best


def _decode_barcode_res(
    x_coords: np.ndarray,
    g_values: np.ndarray,
    layout: Layout,
    res: float,
    res_nominal: float,
) -> str:
    """Decode la ligne a la resolution ``res`` donnee (recherche des gardes '*')."""
    correlate_threshold = 16 * res_nominal * 128 * 0.5
    # Recherche du '*' de début.
    first_pos = None
    first_weight = None
    for i in range(len(x_coords) // 2 - 1):
        c = _correlate_character(x_coords, g_values, "*", i, res)
        if c >= correlate_threshold:
            if first_weight is None or c > first_weight:
                first_pos = i
                first_weight = c
        elif first_pos is not None:
            break

    # Recherche du '*' de fin.
    last_pos = None
    last_weight = None
    for i in range(len(x_coords) - 1, len(x_coords) // 2 + 1, -1):
        c = _correlate_character(x_coords, g_values, "*", i, res)
        if c >= correlate_threshold:
            if last_weight is None or c > last_weight:
                last_pos = i
                last_weight = c
        elif last_pos is not None:
            break

    if first_pos is None or last_pos is None:
        return ""

    characters = list(CODE39.keys())
    first_x = x_coords[first_pos]
    last_x = x_coords[last_pos]
    nb_chars = layout.barcode_length
    result = ""
    left = 0
    for i in range(nb_chars):
        position = (first_x * (nb_chars - 1 - i) + last_x * i) / (nb_chars - 1)
        right = len(x_coords) - 1
        # Recherche dichotomique du pixel le plus proche de ``position``.
        while left < right:
            middle = (left + right) // 2
            middle_pos = x_coords[middle]
            if middle_pos == position:
                left = middle
                break
            elif middle_pos > position:
                left = middle + 1
            else:
                right = middle
        max_weight = 0.0
        max_char = ""
        for ch in characters:
            c = _correlate_character(x_coords, g_values, ch, left, res)
            if c > max_weight:
                max_weight = c
                max_char = ch
        if max_weight == 0:
            if g_values[left] > 0:
                left -= 1
            else:
                left += 1
            for ch in characters:
                c = _correlate_character(x_coords, g_values, ch, left, res)
                if c > max_weight:
                    max_weight = c
                    max_char = ch
        result += max_char
    return result


def read_barcode(page: ScannedPage, variants: dict, matrix: Matrix) -> bool:
    """Lit le code-barres de la page (teste 4 orientations de ligne).

    Reprend ``Page.readBarcode`` (index.html ~2806-2870).
    """
    layout = _layout_of(variants, page.adjust["orientation"]) if page.adjust else None
    if layout is None:
        return False
    bl_x = layout.shapes_x[2] + 3
    bl_y = layout.shapes_y[2]
    br_x = layout.shapes_x[3] - 3
    br_y = layout.shapes_y[3]
    pimg = page.img

    variant_ids = [k for k in variants if k not in ("p", "l")]

    def check_result(val: str) -> bool:
        for vid in variant_ids:
            variant = variants[vid]
            ref = "".join(c if c in CODE39 else " " for c in variant.barcode_text)
            if ref == val:
                page.barcode = val
                page.variant_id = variant.id
                return True
            if ref[-5:] == val[-5:]:
                page.barcode = val
                page.variant_id = variant.id
                return True
        return False

    for lx, ly, rx, ry in [
        (bl_x, bl_y, br_x, br_y),
        (bl_x, br_y, br_x, bl_y),
        (bl_x, bl_y, br_x, bl_y),
        (bl_x, br_y, br_x, br_y),
    ]:
        if check_result(read_barcode_line(pimg, matrix, layout, lx, ly, rx, ry)):
            return True
    return False


# ---------------------------------------------------------------------------
# Lecture d'une case (mark)
# ---------------------------------------------------------------------------


def read_mark(pimg: PixelImage, matrix_inv: Matrix, page_x: float, page_y: float, radius: float, clair: float) -> bool:
    """Détermine si une case (cercle) est cochée.

    Reprend ``Page.readMark`` (index.html ~3220-3270). Compte les pixels
    sombres/moyens/clairs dans le cercle et applique les seuils du code original.
    """
    canvas_radius = abs(round(matrix_inv.a * radius + matrix_inv.b * radius))
    canvas_radius = max(canvas_radius, 1)
    cx, cy = matrix_inv.apply(page_x, page_y)
    canvas_left = int(cx - canvas_radius)
    canvas_top = int(cy - canvas_radius)
    canvas_w = 2 * canvas_radius + 1
    canvas_h = 2 * canvas_radius + 1

    grey, opaque = pimg.mark_grey_region(canvas_left, canvas_top, canvas_w, canvas_h)
    # Seuils du code original : sombre si grey < 2*clair/3, moyen si
    # grey < clair, sinon clair ; un pixel non opaque compte comme clair.
    is_dark = grey < 2 * clair / 3
    dark = int(np.count_nonzero(opaque & is_dark))
    medium = int(np.count_nonzero(opaque & ~is_dark & (grey < clair)))
    bright = canvas_w * canvas_h - dark - medium

    total = dark + medium + bright
    if total == 0:
        return False
    if dark >= 0.28 * total:
        return True
    return (dark + medium) >= 0.31 * total


# ---------------------------------------------------------------------------
# Lecture du numéro étudiant
# ---------------------------------------------------------------------------


def read_student_id(
    page: ScannedPage, variants: dict, matrix_inv: Matrix, clair_start: int = 10, clair_max: int = 241
) -> bool:
    """Lit le numéro étudiant (7 chiffres) à partir des cases d'identification.

    Reprend ``Page.readStudentId`` (index.html ~3294-3365).
    """
    variant = variants.get(str(page.variant_id)) if page.variant_id is not None else None
    if variant is None:
        return False
    page.student_id = None
    id_val = 0
    pimg = page.img

    if len(variant.id_columns) > len(variant.id_lines):
        # haut→bas puis gauche→droite.
        for digit in range(7):
            id_val *= 10
            found = False
            for clair in range(20, clair_max, 10):
                for value in range(10):
                    if read_mark(pimg, matrix_inv, variant.id_columns[value + 1], variant.id_lines[digit], 2.3, clair):
                        if found:
                            return False
                        found = True
                        clair = 250
                        id_val += value
                        value = 11  # sortir de la boucle
                        break
                if found:
                    break
            if not found:
                return False
    else:
        # gauche→droite puis haut→bas.
        for digit in range(7):
            id_val *= 10
            found = False
            for clair in range(clair_start, clair_max, 10):
                for value in range(10):
                    if read_mark(pimg, matrix_inv, variant.id_columns[digit], variant.id_lines[value + 1], 2.3, clair):
                        if found:
                            return False
                        found = True
                        clair = 250
                        id_val += value
                        value = 11
                        break
                if found:
                    break
            if not found:
                return False

    if id_val != 0:
        n_zeros = 7 - (len(str(id_val)))
        page.student_id = "p" + "0" * n_zeros + str(id_val)
    else:
        page.student_id = "p0000000"
    return True


# ---------------------------------------------------------------------------
# Détection automatique des cases cochées
# ---------------------------------------------------------------------------


def auto_marks(page: ScannedPage, matrix_inv: Matrix, clair: float = CLAIR) -> None:
    """Détecte les cases cochées parmi les marks de la page.

    Reprend ``Page.autoMarks`` (index.html ~3365-3375).
    """
    if page.img is None:
        return
    pimg = page.img
    for mark in page.marks:
        if (
            mark.get("e") is not None
            and mark.get("q") is not None
            and mark.get("c") is not None
            and mark.get("r") is not None
        ):
            mark["auto"] = read_mark(pimg, matrix_inv, mark["x"], mark["y"], mark["r"], clair)
            # Une case forcée par le correcteur garde son état à la relecture (autre seuil de gris).
            mark["checked"] = mark["forced"] if "forced" in mark else mark["auto"]


def show_marks(page: ScannedPage, project: Project) -> None:
    """Initialise les marks d'une page à partir de la variante correspondante.

    Reprend ``Page.showMarks`` (index.html ~3583-3630).
    """
    if page.variant_id is None:
        return
    variant = project.variants.variant(page.variant_id)
    if variant is None:
        return
    for vmark in variant.marks:
        mark = {"x": vmark["x"], "y": vmark["y"], "e": vmark["e"], "q": vmark["q"]}
        if "r" in vmark and vmark["r"] is not None:
            mark["r"] = vmark["r"]
            mark["c"] = vmark["c"]
            mark["j"] = vmark.get("joker")
            choice = project.structure[mark["e"]].questions[mark["q"]].choices[mark["c"]]
            mark["correct"] = choice.correct
            mark["neutral"] = choice.neutral
            mark["penalty"] = choice.penalty
            mark["checked"] = False
        elif "w" in vmark and vmark["w"] is not None:
            mark["w"] = vmark["w"]
            mark["h"] = vmark["h"]
            question = project.structure[mark["e"]].questions[mark["q"]]
            mark["gain"] = float(question.gain)
            mark["penalty"] = float(question.penalty)
            mark["value"] = None
        page.marks.append(mark)


# ---------------------------------------------------------------------------
# Correction automatique complète d'une page
# ---------------------------------------------------------------------------


def apply_auto_malus(page: ScannedPage) -> None:
    """Malus automatique : 1 si le n etudiant est illisible, sauf malus saisi a la main."""
    if not page.malus_manual:
        page.malus = 1.0 if page.student_id is None else 0.0


def final_value(page) -> float | None:
    """Note finale d'une page : note brute moins le malus eventuel."""
    if page.value is None:
        return None
    return float(page.value) - float(getattr(page, "malus", 0.0) or 0.0)


def _apply_correction(
    page: ScannedPage, project: Project, check_manual_active: bool = False, clair: float = CLAIR
) -> bool:
    """Étape de correction post-alignement : calcule la matrice de
    transformation affine page→canvas (via ``compute_viewport`` à partir de
    ``page.adjust``), lit le code-barres, le n° étudiant, détecte les cases
    et calcule la note.

    Suppose que ``page.adjust`` est déjà calculé (alignement auto ou manuel).
    Renvoie True si le code-barres a pu être lu.
    """
    vs = project.variants
    matrix = compute_viewport(page, vs, page.img.width, page.img.height)["matrix"]
    matrix_inv = matrix.inverse()
    page.matrix = matrix
    page.matrix_inv = matrix_inv
    if not read_barcode(page, vs, matrix):
        return False
    read_student_id(page, vs, matrix_inv, 41, 241)
    apply_auto_malus(page)
    if page.student_id is not None:
        student = project.students.get(page.student_id)
        if student is not None:
            page.student_eid = student.eid
            page.student_name = student.name
            page.student_firstname = student.firstname
            page.student_email = student.email
    show_marks(page, project)
    auto_marks(page, matrix_inv, clair=clair)
    score = score_page(
        project,
        page.marks,
        variant_id=page.variant_id,
        student_id=page.student_id,
        check_manual_active=check_manual_active,
    )
    page.value = score.value
    page.total = score.total
    page.complete = score.complete
    return True


def auto_check(page: ScannedPage, project: Project, check_manual_active: bool = False, clair: float = CLAIR) -> bool:
    """Corrige automatiquement une page : aligne, lit code-barres, n° étudiant,
    détecte les cases, calcule la note.

    Reprend ``Page.autoCheck`` (index.html ~3631-3645). Renvoie True si la
    correction a réussi (alignement + code-barres lus).
    """
    if page.ignore:
        return False
    if not align_auto(page, project.variants):
        return False
    return _apply_correction(page, project, check_manual_active=check_manual_active, clair=clair)


# ---------------------------------------------------------------------------
# Rendu d'une page corrigée (overlay vert/rouge/jaune sur les cases)
# ---------------------------------------------------------------------------

_MARK_COLORS = {
    "yellow": (255, 255, 0),
    "green": (0, 255, 0),
    "red": (255, 0, 0),
    "blue": (0, 0, 255),
}


def _mark_color(mark: dict) -> str:
    """Couleur d'une mark selon la logique de updateUserInterface (index.html
    ~4634-4655) : jaune par défaut, vert si correcte cochée, rouge si
    pénalisante cochée, bleu si neutre cochée ou mark manuelle nulle."""
    if mark.get("value") is not None:
        v = mark["value"]
        if v > 0:
            return "green"
        if v < 0:
            return "red"
        return "blue"
    if mark.get("checked"):
        if mark.get("neutral"):
            return "blue"
        if mark.get("correct"):
            return "green"
        if mark.get("penalty"):
            return "red"
    return "yellow"


# ---------------------------------------------------------------------------
# Cases forcées par le correcteur (clic sur la copie)
# ---------------------------------------------------------------------------

FORCED_COLOR = (190, 0, 190)


def is_box(mark: dict) -> bool:
    """Case à cocher (par opposition au cadre d'une réponse libre)."""
    return all(mark.get(k) is not None for k in ("e", "q", "c", "r"))


def toggle_mark(mark: dict) -> bool:
    """Coche ou décoche une case à la place de la détection ; renvoie le nouvel état.

    ``auto`` garde la lecture du scan, ``forced`` le choix du correcteur. Revenir à
    l'état détecté efface le forçage : la case redevient automatique.
    """
    if not is_box(mark):
        raise ValueError("Ce n'est pas une case à cocher.")
    mark.setdefault("auto", bool(mark.get("checked")))
    checked = not bool(mark.get("checked"))
    mark["checked"] = checked
    if checked == bool(mark["auto"]):
        mark.pop("forced", None)
    else:
        mark["forced"] = checked
    return checked


def reset_forced_marks(page: ScannedPage) -> int:
    """Rend toutes les cases de la page à la détection automatique ; renvoie leur nombre."""
    count = 0
    for mark in page.marks:
        if "forced" in mark:
            mark["checked"] = bool(mark.get("auto", not mark["forced"]))
            del mark["forced"]
            count += 1
    return count


def upright_point(page: ScannedPage, x: float, y: float) -> tuple[float, float]:
    """Position (pixels de l'image brute) ramenée dans l'image redressée de ``render_marked_page``."""
    w, h = page.img.img.size
    quarter = upright_quarter_turn(page)
    if quarter == 1:  # ROTATE_90 : quart de tour anti-horaire
        return y, w - x
    if quarter == 2:
        return w - x, h - y
    if quarter == 3:  # ROTATE_270
        return h - y, x
    return x, y


def box_positions(page: ScannedPage) -> list[dict]:
    """Cases de la page en pixels de l'image corrigée (redressée, pleine taille), pour le clic."""
    m = page.matrix_inv
    if m is None or page.img is None:
        return []
    boxes = []
    for mark in page.marks:
        if not is_box(mark):
            continue
        cx, cy = upright_point(page, *m.apply(mark["x"], mark["y"]))
        boxes.append(
            {
                "e": mark["e"],
                "q": mark["q"],
                "c": mark["c"],
                "joker": bool(mark.get("j")),
                "x": cx,
                "y": cy,
                "r": max(abs(m.a * mark["r"] + m.b * mark["r"]), 1.0),
                "checked": bool(mark.get("checked")),
                "forced": mark.get("forced"),
            }
        )
    return boxes


def _draw_forced(draw, mark: dict, bbox: list[float], canvas_r: int) -> None:
    """Croix violette : coche ajoutée par le correcteur ; cercle barré : coche retirée."""
    color = FORCED_COLOR + (255,)
    width = max(2, canvas_r // 4)
    x0, y0, x1, y1 = bbox
    if mark["forced"]:
        draw.line([(x0, y0), (x1, y1)], fill=color, width=width)
        draw.line([(x0, y1), (x1, y0)], fill=color, width=width)
    else:
        pad = canvas_r * 0.35
        draw.ellipse([x0 - pad, y0 - pad, x1 + pad, y1 + pad], outline=color, width=width)
        draw.line([(x0 - pad / 2, y1 + pad / 2), (x1 + pad / 2, y0 - pad / 2)], fill=color, width=width)


def upright_quarter_turn(page: ScannedPage) -> int:
    """Quart(s) de tour à appliquer à l'image pour la redresser (0, 1, 2 ou 3).

    L'orientation est portée par la matrice page→canvas : on y lit le
    vecteur image du bord « bas » de la page (Ox page). Si ce vecteur
    pointe vers le haut de l'image, la page est droite ; vers la
    droite/gauche/bas, il faut tourner l'image de 1/2/3 quarts.
    """
    m = page.matrix_inv
    if m is None:
        return 0
    # Vecteur image du vecteur (1, 0) page : (a, b) de la matrice inverse.
    ax, ay = m.a, m.b
    if abs(ay) <= abs(ax):
        return 0 if ax > 0 else 2  # droite ou tête en bas
    # Le bord bas de la page pointe verticalement dans l'image.
    # Pillow : ROTATE_90 = 90° anti-horaire ; le quart retourné est
    # déduit du sens dans lequel la page est penchée.
    if ay > 0:
        # Bas de page vers le bas de l'image : tourner de 90° horaire.
        return 1
    # Bas de page vers le haut de l'image : tourner de 90° anti-horaire.
    return 3


def upright_image(page: ScannedPage):
    """Renvoie l'image brute de la page redressée (repères 3 points à gauche).

    Si la matrice est absente, l'image est renvoyée telle quelle.
    """
    base = page.img.img if page.img is not None else None
    if base is None:
        return None
    from PIL import Image as PILImage

    q = upright_quarter_turn(page)
    if q == 0:
        return base
    return base.transpose(
        PILImage.Transpose.ROTATE_90
        if q == 1
        else (PILImage.Transpose.ROTATE_180 if q == 2 else PILImage.Transpose.ROTATE_270)
    )


def render_marked_page(page: ScannedPage, max_width: int = 0):
    """Renvoie une image Pillow de la page avec l'overlay des cases.

    Reprend le rendu SVG de ``updateUserInterface`` (index.html ~4518-4655) :
    chaque mark (case à cocher ou zone manuelle) est dessinée par-dessus
    l'image scannée, colorée selon la logique vert/rouge/jaune/bleu.
    Les coordonnées des marks sont en mm (système page) et converties en
    pixels canvas via ``matrix_inv``.

    ``max_width`` (si > 0) limite la largeur de l'image renvoyée (pour
    l'affichage dans le GUI) en conservant les proportions.
    """
    from PIL import Image as PILImage
    from PIL import ImageDraw

    base = page.img.img if page.img is not None else None
    if base is None:
        return None
    img = base.convert("RGBA")
    overlay = PILImage.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")

    matrix_inv = page.matrix_inv
    if matrix_inv is None:
        return img

    for mark in page.marks:
        color = _MARK_COLORS[_mark_color(mark)]
        outline = color + (255,)
        fill = color + (26,)
        r = mark.get("r")
        if r is not None:
            cx, cy = matrix_inv.apply(mark["x"], mark["y"])
            canvas_r = abs(round(matrix_inv.a * r + matrix_inv.b * r))
            canvas_r = max(canvas_r, 1)
            bbox = [cx - canvas_r, cy - canvas_r, cx + canvas_r, cy + canvas_r]
            draw.ellipse(bbox, outline=outline, fill=fill, width=2)
            if "forced" in mark:
                _draw_forced(draw, mark, bbox, canvas_r)
        else:
            w = mark.get("w")
            h = mark.get("h")
            if w is not None and h is not None:
                cx, cy = matrix_inv.apply(mark["x"], mark["y"])
                cw = abs(round(matrix_inv.a * w + matrix_inv.b * w))
                ch = abs(round(matrix_inv.c * h + matrix_inv.d * h))
                bbox = [cx, cy, cx + cw, cy + ch]
                draw.rectangle(bbox, outline=outline, fill=fill, width=2)

    img = PILImage.alpha_composite(img, overlay)
    # Redresser l'image finale (repères 3 points à gauche) : l'overlay a été
    # dessiné sur l'image brute, on pivote l'ensemble d'un même quart de tour.
    quarter = upright_quarter_turn(page)
    if quarter == 1:
        img = img.transpose(PILImage.Transpose.ROTATE_90)
    elif quarter == 2:
        img = img.transpose(PILImage.Transpose.ROTATE_180)
    elif quarter == 3:
        img = img.transpose(PILImage.Transpose.ROTATE_270)

    if max_width and max_width > 0 and img.width > max_width:
        ratio = max_width / img.width
        img = img.resize((max_width, int(img.height * ratio)), PILImage.LANCZOS)
    return img


# ---------------------------------------------------------------------------
# Chargement d'un fichier (PDF ou image)
# ---------------------------------------------------------------------------


def load_pages_from_file(path: str, dpi: int = 150) -> list[ScannedPage]:
    """Charge les pages d'un fichier PDF ou d'une image.

    Renvoie une liste de ``ScannedPage`` (une par page du PDF, ou une seule
    pour une image). Utilise **PyMuPDF** de préférence ; sinon **pdf2image**
    (nécessite ``poppler-utils``) comme repli pour les PDF.
    """
    ext = os.path.splitext(path)[1].lower()
    pages: list[ScannedPage] = []
    if ext == ".pdf":
        loaded = False
        # 1) PyMuPDF (préférable : pas de dépendance système).
        try:
            import pymupdf

            # Lire le fichier en bytes pour éviter tout cache de PyMuPDF ou
            # de l'OS : un PDF modifié entre deux corrections est bien relu.
            with open(path, "rb") as _f:
                pdf_bytes = _f.read()
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            for pdf_page in doc:
                pix = pdf_page.get_pixmap(dpi=dpi)
                img = Image.frombytes("RGB" if pix.alpha == 0 else "RGBA", (pix.width, pix.height), pix.samples)
                pages.append(ScannedPage(img=PixelImage(img)))
            doc.close()
            loaded = True
        except ImportError:
            pass
        # 2) Repli : pdf2image (nécessite poppler-utils installé).
        if not loaded:
            try:
                from pdf2image import convert_from_path

                images = convert_from_path(path, dpi=dpi)
                for img in images:
                    pages.append(ScannedPage(img=PixelImage(img)))
                loaded = True
            except ImportError:
                pass
        if not loaded:
            raise RuntimeError(
                "Aucune bibliothèque de rendu PDF disponible. Installez "
                "PyMuPDF (``pip install --user pymupdf``) ou pdf2image + "
                "poppler-utils (``urpmi python3-pdf2image poppler``)."
            )
    else:
        img = Image.open(path)
        img.load()  # Forcer la lecture en mémoire (sinon Pillow est paresseux
        # et peut relire un fichier modifié trop tard).
        # Appliquer l'orientation EXIF (photos de téléphone) : sans ça, les
        # pixels restent « tournés » et les images sauvegardées dans la
        # correction apparaissent de travers.
        from PIL import ImageOps

        img = ImageOps.exif_transpose(img)
        pages.append(ScannedPage(img=PixelImage(img)))
    return pages


# ---------------------------------------------------------------------------
# Sauvegarde / rechargement d'un état de correction
# ---------------------------------------------------------------------------


def _matrix_to_dict(m: Matrix) -> dict:
    return {"a": m.a, "b": m.b, "c": m.c, "d": m.d, "e": m.e, "f": m.f}


def _matrix_from_dict(d: dict) -> Matrix:
    return Matrix(
        a=d.get("a", 1.0), b=d.get("b", 0.0), c=d.get("c", 0.0), d=d.get("d", 1.0), e=d.get("e", 0.0), f=d.get("f", 0.0)
    )


def _page_to_state(page: ScannedPage) -> dict:
    state = {
        "variant_id": page.variant_id,
        "student_id": page.student_id,
        "student_eid": page.student_eid,
        "student_name": page.student_name,
        "student_firstname": page.student_firstname,
        "student_email": page.student_email,
        "barcode": page.barcode,
        "value": page.value,
        "total": page.total,
        "complete": page.complete,
        "malus": page.malus,
        "malus_manual": page.malus_manual,
        "matrix": _matrix_to_dict(page.matrix) if page.matrix else None,
        "matrix_inv": _matrix_to_dict(page.matrix_inv) if page.matrix_inv else None,
        "marks": [],
    }
    for mark in page.marks:
        m = {
            k: v
            for k, v in mark.items()
            if k
            in (
                "x",
                "y",
                "r",
                "e",
                "q",
                "c",
                "w",
                "h",
                "checked",
                "auto",
                "forced",
                "correct",
                "neutral",
                "penalty",
                "value",
                "total",
                "gain",
            )
        }
        state["marks"].append(m)
    return state


def _page_from_state(page: ScannedPage, state: dict) -> None:
    page.variant_id = state.get("variant_id")
    page.student_id = state.get("student_id")
    page.student_eid = state.get("student_eid")
    page.student_name = state.get("student_name")
    page.student_firstname = state.get("student_firstname")
    page.student_email = state.get("student_email")
    page.barcode = state.get("barcode", "")
    page.value = state.get("value")
    page.total = state.get("total")
    page.complete = state.get("complete", False)
    page.malus = float(state.get("malus", 0.0) or 0.0)
    page.malus_manual = bool(state.get("malus_manual", False))
    if state.get("matrix"):
        page.matrix = _matrix_from_dict(state["matrix"])
    if state.get("matrix_inv"):
        page.matrix_inv = _matrix_from_dict(state["matrix_inv"])
    page.marks = list(state.get("marks", []))


def save_correction_state(pages: list[ScannedPage], copy_paths: list[str], path: str, project_path: str = "") -> None:
    """Sauvegarde l'état de correction des pages dans un fichier JSON.

    Les images des copies sont sauvegardées dans un dossier portant le
    même nom que le fichier JSON (sans extension) à côté de celui-ci.
    ``project_path`` : chemin du fichier QCM lié à la correction, pour
    pouvoir rouvrir les deux d'un seul geste.
    """
    import json

    base = os.path.splitext(path)[0]
    img_dir = base + "_images"
    os.makedirs(img_dir, exist_ok=True)
    data = {"copies": [], "image_dir": img_dir}
    if project_path:
        data["project"] = project_path
    used_names: set[str] = set()
    # Index de page relatif au fichier (pour distinguer les pages d'un
    # même PDF lors du rechargement).
    _file_page_idx: dict[str, int] = {}
    for _i, (copy_path, page) in enumerate(zip(copy_paths, pages, strict=False)):
        page_index = _file_page_idx.get(copy_path, 0)
        _file_page_idx[copy_path] = page_index + 1
        corrected = page.variant_id is not None or page.student_id is not None or bool(page.marks)
        img_name = None
        if page.img is not None and page.img.img is not None:
            base_name = os.path.splitext(os.path.basename(copy_path))[0]
            # Nommer l'image avec l'ID étudiant et le nom du fichier source
            # (paquet) pour distinguer deux étudiants de paquets différents
            # qui auraient le même numéro (ex: p8789999_sujet_6.png).
            # Sans ID étudiant, numérotation simple à partir de 1.
            if page.student_id:
                img_name = f"{page.student_id}_{base_name}_{page_index + 1}.png"
            else:
                img_name = f"{base_name}_{page_index + 1}.png"
            n = 1
            while img_name in used_names:
                if page.student_id:
                    img_name = f"{page.student_id}_{base_name}_{page_index + 1}_{n}.png"
                else:
                    img_name = f"{base_name}_{page_index + 1}_{n}.png"
                n += 1
            used_names.add(img_name)
            rendered = render_marked_page(page)
            save_img = rendered if rendered is not None else page.img.img
            save_img.save(os.path.join(img_dir, img_name))
        entry = {
            "file": copy_path,
            "page": _page_to_state(page),
            "page_index": page_index,
            "corrected": corrected,
        }
        if img_name:
            entry["image"] = img_name
        data["copies"].append(entry)
    for fname in os.listdir(img_dir):
        if fname.endswith(".png") and fname not in used_names:
            try:
                os.remove(os.path.join(img_dir, fname))
            except OSError:
                pass
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _repair_joker_flags(page: ScannedPage, project) -> None:
    """Restaure les drapeaux « j » (joker) perdus par les anciennes sauvegardes.

    Les sauvegardes faites avant la correction du bug omettaient la clé
    « j » des marks : les cases de la ligne seconde chance n'étaient plus
    reconnues au rechargement et le scoring ne comptait que la première
    ligne. On identifie chaque case par (e, q, c) + position (x, y) dans
    la variante du projet, puis on recalcule la note de la page.
    """
    if project is None or page.variant_id is None:
        return
    variant = project.variants.variant(page.variant_id)
    if variant is None:
        return
    index: dict[tuple, bool] = {}
    for vm in variant.marks:
        if vm.get("r") is None:
            continue
        key = (vm.get("e"), vm.get("q"), vm.get("c"), round(float(vm.get("x", 0)), 1), round(float(vm.get("y", 0)), 1))
        index[key] = bool(vm.get("joker"))
    changed = False
    for mark in page.marks:
        if mark.get("r") is None or "j" in mark:
            continue
        key = (
            mark.get("e"),
            mark.get("q"),
            mark.get("c"),
            round(float(mark.get("x", 0)), 1),
            round(float(mark.get("y", 0)), 1),
        )
        if key in index and index[key]:
            # Convention : une case de première ligne n'a PAS de clé « j »
            # (mark.get("j") is None). Seuls les vrais jokers portent j=True.
            mark["j"] = True
            changed = True
    if not changed:
        return
    score = score_page(project, page.marks, variant_id=page.variant_id, student_id=page.student_id)
    page.value = score.value
    page.total = score.total
    page.complete = score.complete


def load_all_pages_from_state(state_path: str, project=None) -> dict[str, list[ScannedPage]]:
    """Charge toutes les pages corrigées depuis une sauvegarde d'état.

    Renvoie un dict {chemin de copie: [pages]} avec, pour chaque page,
    l'état restauré (marks, matrices, note) et l'image enregistrée.
    Aucun rescan des copies : les images de la sauvegarde sont
    directement réutilisées. La clé « file » de chaque entrée est
    ramenée en chemin absolu.

    Avec ``project``, les sauvegardes anciennes sont réparées : les
    drapeaux joker perdus sont restaurés depuis la variante et la note
    de la page est recalculée (voir ``_repair_joker_flags``).
    """
    import json

    with open(state_path, encoding="utf-8") as f:
        data = json.load(f)
    img_dir = data.get("image_dir")
    base_dir = os.path.dirname(state_path)
    if img_dir and not os.path.isabs(img_dir):
        img_dir = os.path.join(base_dir, img_dir)
    out: dict[str, list[ScannedPage]] = {}
    for entry in data.get("copies", []):
        cp = str(entry.get("file", ""))
        if not cp:
            continue
        if not os.path.isabs(cp):
            cp = os.path.join(base_dir, cp)
        page = ScannedPage()
        page.copy_path = cp
        _page_from_state(page, entry["page"])
        img_name = entry.get("image")
        if img_name and img_dir:
            img_path = os.path.join(img_dir, img_name)
            if os.path.exists(img_path):
                page.img = PixelImage(Image.open(img_path))
        _repair_joker_flags(page, project)
        out.setdefault(cp, []).append(page)
    return out


def load_correction_state(copy_path: str, page: ScannedPage, state_path: str, page_index: int = 0) -> bool:
    """Recharge l'état de correction d'une copie depuis un fichier JSON.

    Retourne True si l'état a été trouvé et appliqué.

    ``page_index`` (index de la page dans le fichier, 0 = première) permet de
    distinguer les pages d'un même PDF lors du rechargement.
    """
    import json

    if not os.path.exists(state_path):
        return False
    with open(state_path, encoding="utf-8") as f:
        data = json.load(f)
    img_dir = data.get("image_dir")
    abs_copy = os.path.abspath(copy_path)
    for entry in data.get("copies", []):
        if os.path.abspath(entry["file"]) != abs_copy:
            continue
        # page_index présent dans les nouvelles sauvegardes ; pour les anciennes
        # (sans page_index), on tombe sur 0 = première page.
        entry_idx = entry.get("page_index", 0)
        if entry_idx != page_index:
            continue
        _page_from_state(page, entry["page"])
        img_name = entry.get("image")
        if img_name and img_dir:
            img_path = os.path.join(os.path.dirname(state_path), img_dir, img_name)
            if os.path.exists(img_path):
                img = Image.open(img_path)
                page.img = PixelImage(img)
        return True
    return False
