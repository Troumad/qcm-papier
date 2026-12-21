"use strict";
// Copies commentées : corrigé expliqué du projet, aperçu sous la copie affichée,
// PDF de la promo ou d'une copie, statistiques des réponses.

(() => {
  const { $, api, guard, download, el } = window.QCM;
  const dialog = $("#dlg-feedback");
  let current = -1; // page affichée dans l'onglet Correction
  let version = 0;

  const options = () => ({ scope: $("#feedback-scope").value, marks: $("#feedback-marks").checked });
  const query = () => `scope=${options().scope}&marks=${options().marks}`;

  function status(text, cls = "status") {
    const node = $("#feedback-status");
    node.className = cls;
    node.textContent = text;
  }

  async function refreshState() {
    const state = await api("GET", "/api/feedback");
    const line = $("#feedback-advice");
    const [first] = state.subjects;
    const several = state.subjects.length > 1;
    line.className = state.complete ? "status ok" : "status";
    if (several) {
      line.textContent = state.complete ? "Chaque sujet a son corrigé expliqué." : "Corrigé expliqué de chaque sujet :";
    } else {
      line.textContent = state.loaded
        ? `Corrigé expliqué chargé : ${first.advice}`
        : "Aucun corrigé expliqué : les copies commentées donnent seulement la réponse de l'étudiant et la bonne réponse.";
    }
    $("#feedback-subjects").replaceChildren(...(several ? state.subjects : []).map((s) => el("li", {},
      `${s.name} : ${s.advice || "aucun (réponse de l'étudiant et bonne réponse seulement)"}`)));
    $("#feedback-remove").hidden = !state.loaded;
    for (const id of ["#feedback-class", "#feedback-stats", "#feedback-report"]) $(id).disabled = !state.copies;
    $("#feedback-one").disabled = current < 0;
    return state;
  }

  // Aperçu : les pages de la copie commentée (sans la copie scannée, déjà affichée au-dessus).
  async function renderPreview() {
    const mine = ++version;
    const box = $("#feedback-pages");
    const note = $("#feedback-preview-status");
    if (!$("#feedback-show").checked || current < 0) {
      box.hidden = true;
      note.hidden = true;
      return;
    }
    let info;
    try {
      info = await api("GET", `/api/pages/${current}/feedback?${query()}`);
    } catch (error) {
      if (mine !== version) return;
      box.hidden = true;
      note.hidden = false;
      note.className = "status muted";
      note.textContent = `Pas de copie commentée pour cette page : ${error.message}`;
      return;
    }
    if (mine !== version) return;
    note.hidden = true;
    const stamp = Date.now();
    box.replaceChildren(...Array.from({ length: info.pages - 1 }, (_unused, k) => el("img", {
      alt: `Copie commentée, page ${k + 2}`,
      loading: "lazy",
      src: `/api/pages/${current}/feedback/${k + 1}?${query()}&dpi=130&t=${stamp}`,
    })));
    box.hidden = false;
  }

  document.addEventListener("qcm:page-shown", (event) => { current = event.detail.index; guard(renderPreview); });
  for (const name of ["qcm:correction-changed", "qcm:correction-refreshed"]) {
    document.addEventListener(name, () => guard(renderPreview));
  }
  document.addEventListener("project-reset", () => { current = -1; guard(renderPreview); });
  $("#feedback-show").addEventListener("change", () => guard(renderPreview));
  $("#feedback-scope").addEventListener("change", () => guard(renderPreview));
  $("#feedback-marks").addEventListener("change", () => guard(renderPreview));

  $("#btn-feedback").addEventListener("click", () => guard(async () => {
    status("");
    await refreshState();
    dialog.showModal();
  }));

  $("#feedback-load").addEventListener("click", () => $("#input-advice").click());
  $("#input-advice").addEventListener("change", (event) => guard(async () => {
    const [file] = event.target.files;
    event.target.value = "";
    if (!file) return;
    const body = new FormData();
    body.append("file", file, file.name);
    try {
      const loaded = await api("POST", "/api/feedback/advice", body);
      status(`Corrigé expliqué chargé pour « ${loaded.subject} ».`, "status ok");
      $("#feedback-show").checked = true;
    } catch (error) {
      status(error.message, "status error");
    }
    await refreshState();
    await renderPreview();
  }));
  $("#feedback-remove").addEventListener("click", () => guard(async () => {
    await api("DELETE", "/api/feedback/advice");
    status("");
    await refreshState();
    await renderPreview();
  }));

  async function save(url, name, label) {
    status(`${label} : préparation…`);
    try {
      const response = await download(url, name);
      status(response ? `${label} : enregistré.` : "", "status ok");
    } catch (error) {
      status(error.message, "status error");
    }
  }
  $("#feedback-class").addEventListener("click", () => save(`/api/feedback/copies.pdf?${query()}`, "copies_commentees.pdf", "Copies commentées de la promo"));
  $("#feedback-one").addEventListener("click", () => save(`/api/feedback/copies.pdf?${query()}&index=${current}`, "copie_commentee.pdf", "Copie commentée"));
  $("#feedback-report").addEventListener("click", () => save(`/api/feedback/report.pdf?${query()}`, "dossier_correction.pdf", "Dossier complet"));
  $("#feedback-stats").addEventListener("click", () => save("/api/feedback/statistics.pdf", "statistiques.pdf", "Statistiques des réponses"));

  window.QCMFeedback = { options };
})();
