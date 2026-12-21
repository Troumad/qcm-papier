"use strict";
// Correction d'une promo : plusieurs sujets (projets) et leurs paquets de copies,
// envoyés d'un coup au serveur local, qui rend chaque copie à son sujet.

(() => {
  const { $, api, guard, download, el, showTab, applyProject } = window.QCM;
  const dialog = $("#dlg-promo");
  let pollTimer = null;

  const query = () => `scope=${$("#promo-scope").value}&marks=${$("#promo-marks").checked}`;

  function status(text, cls = "status") {
    const node = $("#promo-status");
    node.className = cls;
    node.textContent = text;
  }

  function render(state) {
    const busy = Boolean(state.running);
    for (const id of ["#promo-folder", "#promo-files"]) $(id).disabled = busy;
    $("#promo-clear").hidden = !state.loaded || busy;
    $("#promo-result").hidden = !state.loaded || busy;
    const job = state.job || {};
    if (busy) {
      status(`${job.message || "Lecture des fichiers…"} (${job.done}/${job.total})`);
      return;
    }
    if (job.error) status(`Erreur : ${job.error}`, "status error");
    if (!state.loaded) {
      if (!job.error) status("");
      return;
    }
    if (!job.error) {
      status(`${state.copies} copie(s) corrigée(s) sur ${state.subjects.length} sujet(s). `
        + (state.students ? `${state.recipients} étudiant(s) avec une adresse mail.` : "Table étudiants non chargée : copies anonymes, pas d'envoi par mail."),
      "status ok");
    }
    $("#promo-subjects tbody").replaceChildren(...state.subjects.map((s) => el("tr", {},
      el("td", {}, s.name),
      el("td", {}, s.project),
      el("td", {}, s.advice || "aucun"),
      el("td", {}, s.files.join(", ") || "aucun"),
      el("td", {}, `${s.copies}${s.unidentified ? ` (dont ${s.unidentified} sans n° étudiant)` : ""}`),
      el("td", {}, s.mean === null ? "" : `${s.mean} / ${s.total}`))));
    const issues = [
      ...state.unread.map((u) => `Page non lue : ${u.file}, page ${u.page} (${u.reason})`),
      ...state.ignored.map((i) => `Fichier écarté : ${i.file} (${i.reason})`),
    ];
    $("#promo-issues").replaceChildren(...issues.map((text) => el("li", {}, text)));
    $("#promo-mail").disabled = !state.recipients;
  }

  async function refresh() {
    const state = await api("GET", "/api/promo");
    render(state);
    clearTimeout(pollTimer);
    if (state.running) pollTimer = setTimeout(() => guard(refresh), 600);
    return state;
  }

  function send(input) {
    input.addEventListener("change", () => guard(async () => {
      const files = [...input.files];
      input.value = "";
      if (!files.length) return;
      const body = new FormData();
      // Le chemin relatif garde les sous-dossiers : à choix égal, une copie va au sujet de son dossier.
      for (const file of files) body.append("files", file, file.webkitRelativePath || file.name);
      status(`Envoi de ${files.length} fichier(s) au correcteur…`);
      try {
        render(await api("POST", "/api/promo", body));
      } catch (error) {
        status(error.message, "status error");
        return;
      }
      await refresh();
    }));
  }
  send($("#input-promo-folder"));
  send($("#input-promo-files"));
  $("#promo-folder").addEventListener("click", () => $("#input-promo-folder").click());
  $("#promo-files").addEventListener("click", () => $("#input-promo-files").click());
  $("#promo-clear").addEventListener("click", () => guard(async () => render(await api("DELETE", "/api/promo"))));
  // La table étudiants est celle de l'onglet Correction : même dialogue, puis l'état de la promo est relu.
  $("#promo-students").addEventListener("click", () => {
    dialog.close();
    $("#dlg-students").addEventListener("close", () => { dialog.showModal(); guard(refresh); }, { once: true });
    $("#btn-students").click();
  });

  async function save(url, name) {
    try {
      await download(url, name);
    } catch (error) {
      status(error.message, "status error");
    }
  }
  $("#promo-copies").addEventListener("click", () => save(`/api/promo/copies.pdf?${query()}`, "copies_commentees_promo.pdf"));
  $("#promo-stats").addEventListener("click", () => save("/api/promo/statistics.pdf", "statistiques_promo.pdf"));
  $("#promo-notes").addEventListener("click", () => save(`/api/promo/notes.xlsx?min0=${$("#promo-min0").checked}`, "notes_promo.xlsx"));
  $("#promo-mail").addEventListener("click", () => {
    dialog.close();
    window.QCMMail.open(null, { promo: true, scope: $("#promo-scope").value, marks: $("#promo-marks").checked });
  });
  document.addEventListener("qcm:mail-done", () => { if (dialog.open) guard(refresh); });

  const show = () => guard(async () => {
    if (!dialog.open) dialog.showModal();
    await refresh();
  });
  $("#btn-promo").addEventListener("click", show);
  $("#btn-show-promo").addEventListener("click", show);
  // Onglet Fichier : le dossier d'un devoir complète la promo.
  $("#btn-add-devoir").addEventListener("click", () => { show(); $("#input-promo-folder").click(); });

  // Ouvrir un devoir : projet, copies et corrigé expliqué d'un sujet, d'un seul geste.
  $("#btn-open-devoir").addEventListener("click", () => $("#input-devoir").click());
  $("#input-devoir").addEventListener("change", (event) => guard(async () => {
    const files = [...event.target.files];
    event.target.value = "";
    if (!files.length || !(await window.QCMSave.beforeReplace())) return;
    const body = new FormData();
    for (const file of files) body.append("files", file, file.webkitRelativePath || file.name);
    $("#file-status").textContent = "Lecture du devoir…";
    let data;
    try {
      data = await api("POST", "/api/devoir/open", body);
    } catch (error) {
      $("#file-status").textContent = "";
      throw error;
    }
    applyProject(data);
    await window.QCMSave.resetPath();
    document.dispatchEvent(new CustomEvent("project-reset"));
    const { devoir } = data;
    $("#file-status").textContent = `Devoir chargé : ${devoir.project}, ${devoir.copies} fichier(s) de copies, `
      + (devoir.advice ? `corrigé expliqué ${devoir.advice}.` : "sans corrigé expliqué.")
      + (devoir.copies ? " Onglet Correction : « Lancer la correction »." : " Aucun scan dans ce dossier (sous-dossier scans/).");
    if (devoir.copies) showTab("correct");
  }));
})();
