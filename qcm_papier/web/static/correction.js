"use strict";
// Onglet Correction : copies, correction par lot, résultats, Scodoc,
// sauvegarde/reprise et visionneuse avec alignement manuel.

(() => {
  const { $, api, guard, toast, download, el, onTab } = window.QCM;

  let state = { copies: [], results: [], job: {}, clair: 140, notes: 0 };
  let current = -1; // page affichée
  let sort = { key: null, dir: 1 };
  let pollTimer = null;
  let filter = "all";

  // -------------------------------------------------------------------------
  // Chargement et affichage
  // -------------------------------------------------------------------------
  async function refresh(data) {
    state = data || (await api("GET", "/api/correction"));
    renderCopies();
    renderResults();
    renderStatus();
    await window.QCMSave.refresh();
    $("#btn-export").disabled = Boolean(state.job.running);
    if (document.activeElement !== $("#clair")) $("#clair").value = state.clair;
    if (state.job.running) schedulePoll();
  }

  // Les pages ont changé : la notation des réponses libres se recharge.
  const pagesChanged = () => document.dispatchEvent(new CustomEvent("qcm:correction-refreshed"));
  // Fin d'un envoi de mails : la colonne Envoi et l'état du projet changent.
  document.addEventListener("qcm:mail-done", () => guard(() => refresh()));

  function schedulePoll() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => guard(async () => {
      const wasRunning = state.job.running;
      await refresh();
      if (wasRunning && !state.job.running) {
        if (state.job.error) toast(state.job.error, true);
        if (state.results.length) showPage(Math.max(0, Math.min(current, state.results.length - 1)));
        pagesChanged();
      }
    }), 500);
  }

  function renderStatus() {
    const { job } = state;
    const status = $("#marking-status");
    status.classList.toggle("error", Boolean(job.error));
    if (job.running) status.textContent = `${job.message || "En cours…"} (${job.done}/${job.total})`;
    else if (job.error) status.textContent = `Erreur : ${job.error}`;
    else status.textContent = job.message || `${state.copies.length} copie(s) chargée(s).`;
  }

  function renderCopies() {
    const list = $("#copies");
    list.replaceChildren(...state.copies.map((copy, i) => {
      const rest = Math.max(0, copy.n_pages - copy.n_ok - copy.n_err);
      const total = copy.n_ok + copy.n_err + rest;
      const part = (n, cls) => el("span", { class: cls, style: `width:${total ? (100 * n) / total : 0}%` }, n ? String(n) : "");
      return el("li", {},
        el("input", {
          type: "checkbox", checked: copy.checked, "aria-label": `Corriger ${copy.name}`,
          onchange: (ev) => guard(async () => refresh(await api("PATCH", `/api/copies/${i}`, { checked: ev.target.checked }))),
        }),
        el("span", { class: "name" }, copy.name),
        el("span", { class: "bar", title: `${copy.n_ok} lue(s), ${copy.n_err} en erreur` },
          part(copy.n_ok, "ok"), part(copy.n_err, "err"), part(total ? rest : 0, "rest")));
    }));
  }

  function sortedResults() {
    const rows = state.results.filter((row) => window.QCMReview.matches(row, filter, state.results));
    if (!sort.key) return rows;
    return rows.sort((a, b) => {
      const va = sort.key === "note" ? (a.note ?? -Infinity) : String(a[sort.key] ?? "");
      const vb = sort.key === "note" ? (b.note ?? -Infinity) : String(b[sort.key] ?? "");
      return (va > vb ? 1 : va < vb ? -1 : 0) * sort.dir;
    });
  }

  function pageLabel(r) {
    if (r.failed && r.note === null) return `${r.file} ⚠ ${r.status}`;
    const note = r.note === null ? "" : ` ${r.note.toFixed(2)}`;
    return `${r.file} v${r.variant} ${r.student_id || ""}${note}`;
  }

  // Colonne Envoi : ✓ déjà envoyée, ✉ envoi individuel possible (copie corrigée ;
  // l'adresse est proposée si l'étudiant est identifié, sinon saisie dans la fenêtre).
  function sendCell(r) {
    if (r.mailed) return "✓";
    if (!r.aligned || r.variant === null) return "";
    const to = r.email || "une adresse à saisir";
    return el("button", {
      type: "button",
      title: `Envoyer la copie à ${to}`,
      "aria-label": `Envoyer la copie à ${to}`,
      onclick: (ev) => { ev.stopPropagation(); window.QCMMail.open(r.index); },
    }, "✉");
  }

  function renderResults() {
    const previous = current;
    const visible = sortedResults();
    $("#result-count").textContent = `${visible.length} / ${state.results.length} page(s)`;
    $("#btn-next-issue").disabled = window.QCMReview.nextIssue(state.results, current) === null;
    if (!visible.some((row) => row.index === current)) current = visible[0]?.index ?? -1;
    // Colonne Sujet : seulement quand plusieurs devoirs sont chargés.
    $("#results").classList.toggle("multi", state.results.some((r) => r.subject));
    const body = $("#results tbody");
    body.replaceChildren(...sortedResults().map((r) => {
      const row = el("tr", { onclick: () => showPage(r.index), ondblclick: () => openViewer(r.index) },
        el("td", {}, r.file),
        el("td", { class: "col-subject" }, r.subject || ""),
        el("td", {}, r.variant ?? ""),
        el("td", {}, r.student),
        el("td", {}, r.note === null ? "" : r.note.toFixed(2)),
        el("td", {}, String(r.malus ?? 0)),
        el("td", { class: r.failed ? "failed" : "" }, r.status),
        el("td", { class: "send", title: r.email || "" }, sendCell(r)));
      row.classList.toggle("selected", r.index === current);
      return row;
    }));
    document.querySelectorAll("#results th").forEach((th) => {
      th.classList.toggle("asc", sort.key === th.dataset.sort && sort.dir === 1);
      th.classList.toggle("desc", sort.key === th.dataset.sort && sort.dir === -1);
    });
    const select = $("#page-select");
    select.replaceChildren(...visible.map((r) => el("option", { value: r.index, selected: r.index === current }, pageLabel(r))));
    if (!visible.length) {
      current = -1;
      $("#page-preview").hidden = true;
    } else if (previous !== current) {
      showPage(current);
    }
  }

  function imageUrl(index, raw = false) {
    return `/api/pages/${index}/image?raw=${raw}&t=${Date.now()}`;
  }

  function showPage(index) {
    if (index < 0 || index >= state.results.length) return;
    current = index;
    $("#page-select").value = String(index);
    const img = $("#page-preview");
    img.src = imageUrl(index);
    img.hidden = false;
    document.dispatchEvent(new CustomEvent("qcm:page-shown", { detail: { index } }));
    document.querySelectorAll("#results tbody tr").forEach((tr, i) => {
      tr.classList.toggle("selected", sortedResults()[i].index === index);
    });
  }

  document.querySelectorAll("#results th").forEach((th) => th.addEventListener("click", () => {
    sort = { key: th.dataset.sort, dir: sort.key === th.dataset.sort ? -sort.dir : 1 };
    renderResults();
  }));
  $("#page-select").addEventListener("change", (ev) => showPage(Number(ev.target.value)));
  $("#btn-prev").addEventListener("click", () => showPage(adjacent(current, -1)));
  $("#btn-next").addEventListener("click", () => showPage(adjacent(current, 1)));
  function adjacent(index, delta) {
    const rows = sortedResults();
    const position = rows.findIndex((row) => row.index === index);
    return rows[Math.max(0, Math.min(rows.length - 1, position + delta))]?.index ?? -1;
  }
  $("#result-filter").addEventListener("change", () => {
    filter = $("#result-filter").value;
    renderResults();
    if (current >= 0) showPage(current);
  });
  $("#btn-next-issue").addEventListener("click", () => {
    const index = window.QCMReview.nextIssue(state.results, current);
    if (index === null) return;
    filter = "review"; $("#result-filter").value = filter;
    renderResults(); showPage(index); openViewer(index);
  });
  $("#btn-enlarge").addEventListener("click", () => current >= 0 && openViewer(current));

  // -------------------------------------------------------------------------
  // Copies, correction, sauvegarde
  // -------------------------------------------------------------------------
  function uploadFiles(input, url, field, after) {
    input.addEventListener("change", () => guard(async () => {
      if (!input.files.length) return;
      if (url === "/api/state/load" && !(await window.QCMSave.beforeReplace())) { input.value = ""; return; }
      const body = new FormData();
      for (const file of input.files) body.append(field, file);
      input.value = "";
      const data = await api("POST", url, body);
      if (url === "/api/state/load") {
        await window.QCMSave.resetPath();
        window.QCM.applyProject(await api("GET", "/api/project"));
      }
      await after(data);
    }));
  }

  $("#btn-add-copies").addEventListener("click", () => $("#input-copies").click());
  uploadFiles($("#input-copies"), "/api/copies", "files", refresh);
  $("#btn-run").addEventListener("click", () => guard(async () => refresh(await api("POST", "/api/correction/start"))));
  $("#clair").addEventListener("change", (ev) => guard(async () => refresh(await api("PUT", "/api/correction/clair", { clair: Number(ev.target.value) }))));
  $("#btn-save-state").addEventListener("click", () => guard(async () => {
    await download("/api/state/save", "correction.zip");
  }));
  $("#btn-load-state").addEventListener("click", () => $("#input-state").click());
  uploadFiles($("#input-state"), "/api/state/load", "file", refresh);

  // -------------------------------------------------------------------------
  // Boîtes de dialogue
  // -------------------------------------------------------------------------
  document.querySelectorAll("dialog [data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));

  function loadScodocImages(dialog) {
    dialog.querySelectorAll("img.scodoc").forEach((img) => {
      if (img.src) return;
      img.onerror = () => img.replaceWith(el("p", { class: "muted" },
        `(Capture d'écran ${img.dataset.src} absente — voir qcm_papier/data/scodoc/ pour l'ajouter.)`));
      img.src = `/api/scodoc/images/${img.dataset.src}`;
    });
  }

  $("#btn-students").addEventListener("click", () => {
    loadScodocImages($("#dlg-students"));
    $("#students-status").textContent = "";
    $("#scodoc-status").textContent = "";
    $("#dlg-students").showModal();
    guard(scodocInit);
  });

  // Levée d'anonymat via l'API ScoDoc (compte dédié, onglet Réglages) ----
  function scodocMessage(text, cls = "status") {
    const status = $("#scodoc-status");
    status.className = cls;
    status.textContent = text;
  }

  function showConnected(connected) {
    $("#scodoc-disconnected").hidden = connected;
    $("#scodoc-connected").hidden = !connected;
  }

  function fillSelect(select, items, valueKey, labelKey) {
    select.replaceChildren(...items.map((item) => el("option", { value: item[valueKey] }, item[labelKey])));
  }

  async function scodocInit() {
    const status = await api("GET", "/api/scodoc/api/status");
    $("#scodoc-account").textContent = status.configured
      ? `Compte ${status.username} sur ${status.url} (réseau de l'IUT ou VPN).`
      : "Aucun compte ScoDoc configuré : renseignez-le dans l'onglet Réglages.";
    $("#scodoc-connect").disabled = !status.configured;
    // Connecté côté serveur mais liste des départements perdue (page rechargée) : on repart de zéro.
    if (status.connected && !$("#scodoc-dept").options.length) {
      await api("POST", "/api/scodoc/api/logout");
      status.connected = false;
    }
    showConnected(status.connected);
  }

  async function loadSemesters() {
    const departement = $("#scodoc-dept").value;
    if (!departement) return;
    scodocMessage("Lecture des semestres…");
    const semesters = await api("GET", `/api/scodoc/api/formsemestres?departement=${encodeURIComponent(departement)}`);
    fillSelect($("#scodoc-sem"), semesters, "id", "label");
    scodocMessage(semesters.length ? "" : "Aucun semestre en cours dans ce département.", semesters.length ? "status" : "status error");
  }

  $("#scodoc-connect").addEventListener("click", () => guard(async () => {
    scodocMessage("Connexion à ScoDoc…");
    try {
      const data = await api("POST", "/api/scodoc/api/login");
      fillSelect($("#scodoc-dept"), data.departements, "acronym", "label");
      const geii = data.departements.find((d) => d.acronym.toUpperCase() === "GEII");
      if (geii) $("#scodoc-dept").value = geii.acronym;
      showConnected(true);
      await loadSemesters();
    } catch (error) {
      scodocMessage(error.message, "status error");
    }
  }));

  $("#scodoc-dept").addEventListener("change", () => guard(loadSemesters));
  $("#scodoc-load").addEventListener("click", () => guard(async () => {
    const formsemestreId = Number($("#scodoc-sem").value);
    if (!formsemestreId) {
      scodocMessage("Choisissez un semestre.", "status error");
      return;
    }
    scodocMessage("Lecture des étudiants…");
    try {
      const data = await api("POST", "/api/scodoc/api/students", { formsemestre_id: formsemestreId });
      scodocMessage(data.message, "status ok");
      await refresh(data);
      if (current >= 0) showPage(current);
    } catch (error) {
      scodocMessage(error.message, "status error");
    }
  }));
  $("#scodoc-logout").addEventListener("click", () => guard(async () => {
    await api("POST", "/api/scodoc/api/logout");
    $("#scodoc-dept").replaceChildren();
    $("#scodoc-sem").replaceChildren();
    showConnected(false);
    scodocMessage("Déconnecté de ScoDoc.");
  }));
  uploadFiles($("#input-students"), "/api/scodoc/students", "file", async (data) => {
    const status = $("#students-status");
    status.className = "status ok";
    status.textContent = data.message;
    await refresh(data);
    if (current >= 0) showPage(current);
  });

  let reviewedResults = "";
  function exportSummary() {
    const recap = window.QCMReview.summary(state.results);
    $("#export-summary").textContent = `${recap.pages} page(s), ${state.notes} note(s) disponible(s). ` +
      `${recap.failed} échec(s), ${recap.unknown} étudiant(s) non identifié(s), ` +
      `${recap.incomplete} page(s) incomplète(s), ${recap.negative} note(s) négative(s), ` +
      `${recap.duplicates} numéro(s) étudiant en doublon. ` +
      (exportTarget() === "scodoc"
        ? "Seules les notes correspondant à une ligne du tableur seront exportées ; pour un doublon, la première note est conservée."
        : exportTarget().startsWith("pdf")
          ? "Le PDF reprend toutes les copies lues ; une copie non identifiée y figure sous son n° étudiant, ou sans nom."
          : "Toutes les copies sont exportées ; les anomalies sont signalées dans la colonne Remarque.");
    $("#export-review-label").hidden = !(recap.review || recap.duplicates);
    return Boolean(recap.review || recap.duplicates);
  }
  const exportTarget = () => document.querySelector('input[name="export-target"]:checked').value;
  document.querySelectorAll('input[name="export-target"]').forEach((radio) => radio.addEventListener("change", () => {
    showExportTarget();
    $("#export-status").textContent = "";
    exportSummary();
  }));
  // Documents PDF : ce que chacun contient, et l'adresse qui le produit.
  const PDF_EXPORTS = {
    "pdf-report": ["/api/feedback/report.pdf", "dossier_correction.pdf", true,
      "Un seul PDF, avec des signets. Pour chaque sujet : les statistiques des réponses (part de réponses justes, part de chaque proposition, répartition des notes), le sujet corrigé, puis la copie de chaque étudiant suivie de ses erreurs expliquées."],
    "pdf-stats": ["/api/feedback/statistics.pdf", "statistiques.pdf", false,
      "Pour chaque sujet : notes (moyenne, médiane, répartition), puis pour chaque question la part de réponses justes, en partie justes, fausses et vides, et la part de chaque proposition."],
    "pdf-copies": ["/api/feedback/copies.pdf", "copies_commentees.pdf", true,
      "La copie scannée de chaque étudiant, suivie de ses réponses question par question et, avec le corrigé expliqué, de l'énoncé corrigé et de son explication."],
  };
  function showExportTarget() {
    const target = exportTarget();
    const pdf = PDF_EXPORTS[target];
    $("#export-scodoc").hidden = target !== "scodoc";
    $("#export-excel").hidden = target !== "excel";
    $("#export-pdf").hidden = !pdf;
    $("#export-min0-label").hidden = Boolean(pdf);
    if (target === "scodoc") loadScodocImages($("#dlg-export"));
    if (!pdf) return;
    $("#export-pdf-text").textContent = pdf[3];
    $("#export-pdf-options").hidden = !pdf[2];
    guard(async () => {
      const feedback = await api("GET", "/api/feedback");
      const missing = feedback.subjects.filter((s) => !s.advice).map((s) => s.name);
      $("#export-pdf-advice").textContent = !missing.length ? "Corrigé expliqué chargé pour chaque sujet."
        : `Sans corrigé expliqué pour ${feedback.subjects.length > 1 ? missing.join(", ") : "ce sujet"} : les copies donnent seulement la réponse de l'étudiant et la bonne réponse (« Copies commentées et statistiques… » pour le charger).`;
    });
  }

  $("#btn-export").addEventListener("click", () => guard(async () => {
    await refresh();
    if (!state.results.length || state.job.running) {
      toast("Aucune copie corrigée, ou correction encore en cours.", true); return;
    }
    showExportTarget();
    $("#export-status").textContent = "";
    $("#export-reviewed").checked = false;
    reviewedResults = JSON.stringify(state.results);
    exportSummary();
    $("#dlg-export").showModal();
  }));
  $("#btn-do-export").addEventListener("click", () => guard(async () => {
    await refresh();
    const status = $("#export-status");
    if (state.job.running) throw new Error("Correction encore en cours.");
    if (reviewedResults !== JSON.stringify(state.results)) {
      reviewedResults = JSON.stringify(state.results);
      $("#export-reviewed").checked = false;
      exportSummary();
      status.textContent = "Les résultats ont changé : vérifiez le récapitulatif avant de poursuivre.";
      return;
    }
    if (exportSummary() && !$("#export-reviewed").checked) {
      status.textContent = "Vérifiez les anomalies puis cochez la confirmation."; return;
    }
    const pdf = PDF_EXPORTS[exportTarget()];
    if (pdf) {
      status.className = "status";
      status.textContent = "Préparation du PDF…";
      const query = pdf[2] ? `?scope=${$("#export-scope").value}&marks=${$("#export-marks").checked}` : "";
      const response = await fetch(pdf[0] + query);
      if (!response.ok) throw new Error((await response.json()).detail);
      if (!(await window.QCMSave.deliver(response, pdf[1]))) { status.textContent = ""; return; }
      status.className = "status ok";
      status.textContent = "PDF enregistré.";
      return;
    }
    if (exportTarget() === "excel") {
      const min0 = $("#export-min0").checked;
      const response = await fetch(`/api/results/export?min0=${min0}`);
      if (!response.ok) throw new Error((await response.json()).detail);
      if (!(await window.QCMSave.deliver(response, "resultats.xlsx"))) return;
      status.className = "status ok";
      status.textContent = `${state.results.length} copie(s) exportée(s) dans le fichier Excel des résultats.`;
      return;
    }
    if (!state.notes) {
      status.className = "status error";
      status.textContent = "Aucune note rattachée à un étudiant : chargez d'abord la liste ScoDoc.";
      return;
    }
    const file = $("#input-export").files[0];
    if (!file) {
      status.className = "status error";
      status.textContent = "Choisissez d'abord le fichier tableur.";
      return;
    }
    const body = new FormData();
    body.append("file", file);
    body.append("min0", $("#export-min0").checked ? "true" : "false");
    const response = await fetch("/api/scodoc/export", { method: "POST", body });
    if (!response.ok) throw new Error((await response.json()).detail);
    if (!(await window.QCMSave.deliver(response, "notes_scodoc.xlsx"))) return;
    status.className = "status ok";
    status.textContent = `${response.headers.get("X-Notes-Count")} note(s) exportée(s) → notes_scodoc.xlsx`;
  }));

  $("#btn-remove").addEventListener("click", () => {
    if (!state.copies.length) {
      toast("Aucune copie à supprimer.", true);
      return;
    }
    $("#remove-list").replaceChildren(...state.copies.map((copy, i) => el("li", {},
      el("label", { class: "check" }, el("input", { type: "checkbox", value: i }), copy.name))));
    $("#dlg-remove").showModal();
  });
  $("#btn-do-remove").addEventListener("click", () => guard(async () => {
    const indices = [...$("#remove-list").querySelectorAll("input:checked")].map((c) => Number(c.value));
    $("#dlg-remove").close();
    await refresh(await api("POST", "/api/copies/remove", { indices }));
    if (state.results.length) showPage(0);
    pagesChanged();
  }));

  // -------------------------------------------------------------------------
  // Visionneuse : zoom, n° étudiant, alignement manuel
  // -------------------------------------------------------------------------
  // boxing : mode « corriger les cases à la souris » ; boxes : cases de la page en
  // pixels de l'image corrigée ; hover : case sous le pointeur.
  const viewer = { index: -1, zoom: 1, aligning: false, points: [], boxing: false, boxes: [], hover: null, aligned: false };
  const vImg = $("#viewer-img");
  const canvas = $("#viewer-canvas");

  function setZoom(value) {
    viewer.zoom = Math.max(0.25, Math.min(4, Math.round(value * 4) / 4));
    $("#zoom").value = viewer.zoom;
    $("#zoom-label").textContent = `${Math.round(viewer.zoom * 100)} %`;
    layoutStage();
  }

  function layoutStage() {
    if (!vImg.naturalWidth) return;
    const w = vImg.naturalWidth * viewer.zoom;
    const h = vImg.naturalHeight * viewer.zoom;
    vImg.style.width = `${w}px`;
    vImg.style.height = `${h}px`;
    canvas.width = w;
    canvas.height = h;
    drawPoints();
  }

  function drawPoints() {
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (viewer.boxing && viewer.hover) {
      const { x, y, r } = viewer.hover;
      ctx.strokeStyle = "rgba(190,0,190,0.9)";
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.arc(x * viewer.zoom, y * viewer.zoom, (r * 1.6 + 3) * viewer.zoom, 0, 2 * Math.PI);
      ctx.stroke();
    }
    if (!viewer.aligning) return;
    ctx.font = "14px system-ui, sans-serif";
    viewer.points.forEach(([x, y], i) => {
      const px = x * viewer.zoom;
      const py = y * viewer.zoom;
      ctx.fillStyle = "rgba(255,0,0,0.8)";
      ctx.beginPath();
      ctx.arc(px, py, 10, 0, 2 * Math.PI);
      ctx.fill();
      ctx.strokeStyle = "red";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(px - 14, py); ctx.lineTo(px + 14, py);
      ctx.moveTo(px, py - 14); ctx.lineTo(px, py + 14);
      ctx.stroke();
      ctx.fillText(`${i + 1} (${Math.round(x)},${Math.round(y)})`, px + 14, py - 10);
    });
  }

  function alignLabel(text = "", cls = "status") {
    const label = $("#v-align-label");
    label.className = cls;
    const rest = 5 - viewer.points.length;
    if (text) label.textContent = text;
    else if (!viewer.aligning) label.textContent = "";
    else label.textContent = rest > 1 ? `Cliquer les ${rest} repères restants (à gauche de haut en bas, puis à droite de bas en haut).` : "Cliquer le dernier repère.";
  }

  async function loadViewer(index) {
    viewer.index = index;
    viewer.aligning = false;
    viewer.points = [];
    $("#v-align").setAttribute("aria-pressed", "false");
    $("#viewer-stage").classList.remove("aligning");
    alignLabel();
    const info = await api("GET", `/api/pages/${index}`);
    viewer.aligned = info.aligned && info.variant !== null;
    viewer.forced = info.forced || 0;
    viewer.boxes = viewer.aligned ? (await api("GET", `/api/pages/${index}/boxes`)).boxes : [];
    viewer.hover = null;
    boxesLabel();
    $("#v-index").textContent = `Copie ${index + 1} / ${state.results.length}`;
    $("#v-variant").textContent = `Variante : ${info.variant ?? "—"}`;
    $("#v-student").textContent = info.failed && info.note === null ? `⚠ ${info.status}` : `Étudiant : ${info.student_id || "—"} ${info.student !== info.student_id ? info.student : ""}`;
    $("#v-note").textContent = info.note === null ? "Note : —" : `Note : ${info.note.toFixed(2)} / ${Math.round(info.total ?? 20)}`;
    $("#v-status").textContent = `Statut : ${info.status}`;
    $("#v-status").className = info.failed || !info.complete ? "status error" : "status ok";
    $("#v-student-id").value = info.student_id || "";
    $("#v-variant-id").value = info.variant ?? "";
    $("#v-malus").value = String(info.malus ?? 0);
    $("#v-prev").disabled = adjacent(index, -1) === index;
    $("#v-next").disabled = adjacent(index, 1) === index;
    vImg.onload = layoutStage;
    vImg.src = imageUrl(index);
  }

  async function afterPageChange(index) {
    await refresh();
    pagesChanged();
    if (current < 0) { $("#dlg-viewer").close(); return; }
    showPage(current);
    await loadViewer(current);
  }

  function openViewer(index) {
    $("#dlg-viewer").showModal();
    guard(() => loadViewer(index));
  }

  $("#zoom").addEventListener("input", (ev) => setZoom(Number(ev.target.value)));
  $("#zoom-in").addEventListener("click", () => setZoom(viewer.zoom + 0.25));
  $("#zoom-out").addEventListener("click", () => setZoom(viewer.zoom - 0.25));
  $("#viewer-scroll").addEventListener("wheel", (ev) => {
    if (!ev.ctrlKey) return;
    ev.preventDefault();
    setZoom(viewer.zoom - Math.sign(ev.deltaY) * 0.25);
  }, { passive: false });
  $("#v-prev").addEventListener("click", () => guard(async () => { await loadViewer(adjacent(viewer.index, -1)); showPage(viewer.index); }));
  $("#v-next").addEventListener("click", () => guard(async () => { await loadViewer(adjacent(viewer.index, 1)); showPage(viewer.index); }));
  // Code-barres illisible : la variante saisie relit les cases, le n° étudiant et la note.
  $("#v-apply-student").addEventListener("click", () => guard(async () => {
    const info = await api("POST", `/api/pages/${viewer.index}/student`, { student_id: $("#v-student-id").value });
    await afterPageChange(viewer.index);
    // Numéro enregistré mais inconnu de la table : la copie reste « non identifiée » à l'export.
    if (info.students && !info.identified) {
      toast(`Le n° ${info.student_id} n'est pas dans la table étudiants (${info.students} étudiants) : la copie reste non identifiée. Vérifiez le numéro.`, true);
    } else if (!info.students) {
      toast(`N° ${info.student_id} enregistré. Table étudiants non chargée : le nom viendra avec la levée d'anonymat.`);
    }
  }));
  $("#v-apply-variant").addEventListener("click", () => guard(async () => {
    await api("POST", `/api/pages/${viewer.index}/variant`, { variant_id: $("#v-variant-id").value });
    await afterPageChange(viewer.index);
  }));
  $("#v-apply-malus").addEventListener("click", () => guard(async () => {
    await api("POST", `/api/pages/${viewer.index}/malus`, { malus: Number($("#v-malus").value || 0) });
    await afterPageChange(viewer.index);
  }));

  // -------------------------------------------------------------------------
  // Cases corrigées à la souris : le clic remplace ce que le scan a détecté
  // -------------------------------------------------------------------------
  function boxesLabel(text = "", cls = "status") {
    const label = $("#v-boxes-label");
    label.className = cls;
    const forced = viewer.forced ? ` ${viewer.forced} case(s) corrigée(s) sur cette page.` : "";
    if (text) label.textContent = text;
    else if (!viewer.boxing) label.textContent = forced.trim();
    else if (!viewer.aligned) label.textContent = "Page non corrigée : faites d'abord l'alignement manuel ou donnez la variante.";
    else label.textContent = "Cliquez une case pour la cocher ou la décocher. Croix violette : coche ajoutée ; cercle barré : coche retirée." + forced;
    $("#v-boxes-reset").disabled = !viewer.forced;
  }

  function setBoxing(on) {
    viewer.boxing = on;
    viewer.hover = null;
    $("#v-boxes").setAttribute("aria-pressed", String(on));
    $("#viewer-stage").classList.toggle("boxes", on);
    canvas.classList.remove("over-box");
    boxesLabel();
    drawPoints();
  }

  // Case la plus proche du pointeur, dans un rayon un peu plus large que la case.
  function boxAt(ev) {
    const x = ev.offsetX / viewer.zoom;
    const y = ev.offsetY / viewer.zoom;
    let best = null;
    let bestDistance = Infinity;
    for (const box of viewer.boxes) {
      const distance = Math.hypot(box.x - x, box.y - y);
      if (distance <= box.r * 1.6 + 3 && distance < bestDistance) { best = box; bestDistance = distance; }
    }
    return best;
  }

  $("#v-boxes").addEventListener("click", () => {
    if (viewer.aligning) $("#v-align").click();
    setBoxing(!viewer.boxing);
  });
  $("#v-boxes-reset").addEventListener("click", () => guard(async () => {
    const result = await api("POST", `/api/pages/${viewer.index}/boxes/reset`);
    await afterPageChange(viewer.index);
    toast(`${result.reset} case(s) rendue(s) à la détection automatique.`);
  }));
  canvas.addEventListener("mousemove", (ev) => {
    if (!viewer.boxing) return;
    const box = boxAt(ev);
    if (box === viewer.hover) return;
    viewer.hover = box;
    canvas.classList.toggle("over-box", Boolean(box));
    drawPoints();
  });
  canvas.addEventListener("mouseleave", () => {
    if (!viewer.hover) return;
    viewer.hover = null;
    drawPoints();
  });
  canvas.addEventListener("click", (ev) => guard(async () => {
    if (!viewer.boxing || viewer.aligning) return;
    const box = boxAt(ev);
    if (!box) return;
    const result = await api("POST", `/api/pages/${viewer.index}/boxes`, { e: box.e, q: box.q, c: box.c, joker: box.joker });
    await afterPageChange(viewer.index);
    const note = result.note === null ? "—" : result.note.toFixed(2);
    boxesLabel(`Case ${result.checked ? "cochée" : "décochée"} — note ${note}.`, "status ok");
  }));

  $("#v-align").addEventListener("click", () => {
    if (viewer.boxing) setBoxing(false);
    viewer.aligning = !viewer.aligning;
    viewer.points = [];
    $("#v-align").setAttribute("aria-pressed", String(viewer.aligning));
    $("#viewer-stage").classList.toggle("aligning", viewer.aligning);
    vImg.onload = layoutStage;
    vImg.src = imageUrl(viewer.index, viewer.aligning);
    alignLabel();
  });
  $("#v-align-reset").addEventListener("click", () => {
    if (!viewer.aligning) return;
    viewer.points = [];
    drawPoints();
    alignLabel();
  });
  canvas.addEventListener("click", (ev) => guard(async () => {
    if (!viewer.aligning || viewer.points.length >= 5) return;
    const x = Math.max(0, Math.min(vImg.naturalWidth, ev.offsetX / viewer.zoom));
    const y = Math.max(0, Math.min(vImg.naturalHeight, ev.offsetY / viewer.zoom));
    viewer.points.push([x, y]);
    drawPoints();
    alignLabel();
    if (viewer.points.length < 5) return;
    alignLabel("Alignement terminé ✓ — correction en cours…", "status ok");
    const result = await api("POST", `/api/pages/${viewer.index}/align`, { points: viewer.points });
    if (!result.ok) {
      alignLabel("Alignement impossible (repères mal placés ? Reprendre les 5 repères).", "status error");
      return;
    }
    await afterPageChange(viewer.index);
    const note = result.note === null ? "—" : result.note.toFixed(2);
    toast(`Alignement manuel réussi ✓ — variante ${result.variant ?? "—"}, note ${note} (${result.status})`);
  }));

  // -------------------------------------------------------------------------
  // Démarrage
  // -------------------------------------------------------------------------
  onTab("correct", () => guard(() => refresh()));
  // Points saisis pour une réponse libre : notes et statuts du tableau à jour.
  document.addEventListener("qcm:correction-changed", () => guard(async () => {
    await refresh();
    if (current >= 0) showPage(current);
  }));
  document.addEventListener("project-reset", () => guard(async () => {
    clearTimeout(pollTimer); current = -1;
    $("#dlg-viewer").close();
    await refresh();
    pagesChanged();
  }));
})();
