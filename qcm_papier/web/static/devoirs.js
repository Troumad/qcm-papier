"use strict";
// Devoirs : le dossier d'un sujet (projet, scans, corrigé expliqué), ou un dossier qui en
// contient plusieurs. « Ouvrir » remplace le projet et la correction ; « Ajouter » complète
// les sujets déjà chargés. Tout se corrige ensuite dans l'onglet Correction.

(() => {
  const { $, api, guard, el, showTab, applyProject, clearSelection, onTab } = window.QCM;
  // Onglets qui montrent un sujet à la fois : ils reçoivent les sous-onglets.
  const PER_SUBJECT = new Set(["info", "header-footer", "structure", "generate"]);
  let tab = "structure";
  let subjects = [];

  function renderTabs() {
    const bar = $("#subject-tabs");
    bar.hidden = subjects.length < 2 || !PER_SUBJECT.has(tab);
    bar.replaceChildren(...subjects.map((s) => el("button", {
      type: "button", role: "tab", "aria-selected": String(s.open), title: s.project,
      onclick: () => guard(() => activate(s.rank)),
    }, `${s.number}. ${s.name}`)));
  }

  async function activate(rank) {
    await window.QCMSave.settle();
    const data = await api("POST", "/api/devoirs/active", { rank });
    clearSelection();
    applyProject(data);
    await window.QCMSave.resetPath(); // « Enregistrer » redemande où écrire ce sujet
    render(data.subjects);
  }
  document.addEventListener("qcm:tab", (event) => { tab = event.detail.name; renderTabs(); });

  function status(text, cls = "status") {
    const node = $("#devoir-status");
    node.className = cls;
    node.textContent = text;
  }

  function render(list) {
    subjects = list;
    renderTabs();
    const several = subjects.length > 1;
    const shown = several || subjects.some((s) => s.advice || s.variants);
    $("#devoirs-wrap").hidden = !shown;
    $("#devoirs-note").hidden = !several;
    $("#devoirs tbody").replaceChildren(...(shown ? subjects : []).map((s) => el("tr", {},
      el("td", {}, String(s.number)),
      el("td", {}, s.name + (several && s.open ? " (affiché)" : "")),
      el("td", {}, s.project || "projet ouvert"),
      el("td", {}, String(s.variants)),
      el("td", {}, s.advice || "aucun"),
      el("td", {}, String(s.copies)))));
  }
  const refresh = () => guard(async () => render((await api("GET", "/api/devoirs")).subjects));

  function summary(devoir) {
    const parts = [];
    if (devoir.projects.length) parts.push(`${devoir.projects.length} sujet(s) chargé(s) : ${devoir.projects.join(", ")}`);
    if (devoir.already.length) parts.push(`déjà chargé(s) : ${devoir.already.join(", ")}`);
    parts.push(`${devoir.copies} fichier(s) de copies ajouté(s)`);
    parts.push(`${devoir.advices} corrigé(s) expliqué(s)`);
    return `${parts.join(" ; ")}. `
      + (devoir.copies ? "Onglet Correction : « Lancer la correction »." : "Aucun nouveau scan : déposez les copies dans le dossier scans/ du devoir, puis ajoutez-le de nouveau.");
  }

  async function take(input, url) {
    const files = [...input.files];
    input.value = "";
    if (!files.length) return;
    if (url.endsWith("/open") && !(await window.QCMSave.beforeReplace())) return;
    const body = new FormData();
    // Le chemin relatif garde les sous-dossiers : à choix égal, un corrigé va au sujet de son dossier.
    for (const file of files) body.append("files", file, file.webkitRelativePath || file.name);
    status(`Lecture de ${files.length} fichier(s)…`);
    let data;
    try {
      data = await api("POST", url, body);
    } catch (error) {
      status(error.message, "status error");
      return;
    }
    applyProject(data);
    const { devoir } = data;
    if (devoir.replaced) {
      await window.QCMSave.resetPath();
      $("#file-status").textContent = `Projet chargé : ${devoir.projects[0]}`;
    }
    // L'onglet Correction relit ses copies ; sans remplacement, les pages déjà corrigées restent.
    document.dispatchEvent(new CustomEvent(devoir.replaced ? "project-reset" : "qcm:correction-changed"));
    status(summary(devoir), "status ok");
    render(devoir.subjects);
    if (devoir.copies) showTab("correct");
  }

  $("#input-devoir").addEventListener("change", (event) => guard(() => take(event.target, "/api/devoir/open")));
  $("#input-devoir-add").addEventListener("change", (event) => guard(() => take(event.target, "/api/devoir/add")));
  $("#btn-open-devoir").addEventListener("click", () => $("#input-devoir").click());
  $("#btn-add-devoir").addEventListener("click", () => $("#input-devoir-add").click());
  // Depuis l'onglet Correction : même geste, le compte rendu s'affiche dans l'onglet Fichier.
  $("#btn-add-devoir-correct").addEventListener("click", () => $("#input-devoir-add").click());

  onTab("file", refresh);
  document.addEventListener("project-reset", refresh);
  refresh();
})();
