// "Analiza": start an analysis (one link, a file, or several links) and follow the running ones.
import { api } from "../api.js";
import { jobs, stageProgress } from "../jobs.js";
import { t, tr } from "../i18n.js";
import { icon, title } from "../icons.js";
import { $, clock, esc, popup } from "../ui.js";

const STAGES = [["download", "Pobieranie", "Download"], ["decode", "Odczyt dźwięku", "Reading audio"],
  ["models", "Przygotowanie", "Preparing"], ["asr", "Rozpoznawanie mowy", "Speech recognition"], ["done", "Wyniki", "Results"]];
let unsubscribe = null;
let shape = "";             // ids and states of the cards on screen

export function render(root) {
  root.innerHTML = `
    <section class="card">
      <h1>${t("Nowa analiza", "New analysis")}</h1>
      <p class="muted">${t("Program słucha nagrania na tym komputerze i liczy, ile nauczyciel i uczniowie mówią po angielsku.", "The program listens to the recording on this computer and measures how much English the teacher and the students speak.")}</p>
      <label class="lbl" for="url">${t("Link do nagrania", "Link to the recording")}</label>
      <div class="row">
        <div class="input-ic">${icon("link")}<input type="text" id="url" placeholder="https://….sharepoint.com/:v:/…" autocomplete="off"></div>
        <input type="text" id="password" class="pass" placeholder="${t("Hasło (jeśli jest)", "Password (if any)")}" aria-label="${t("Hasło do nagrania", "Recording password")}" autocomplete="off" spellcheck="false">
      </div>
      <div class="row actions">
        <button class="btn" id="startBtn" type="button">${icon("play", 16)}${t("Rozpocznij analizę", "Start analysis")}</button>
        <button class="btn2" id="soundBtn" type="button">${icon("download", 16)}${t("Pobierz dźwięk", "Download sound")}</button>
        <button class="btn2" id="videoBtn" type="button">${icon("download", 16)}${t("Pobierz wideo", "Download video")}</button>
      </div>
      <p class="hint">${t("Nagranie nie jest nigdzie przechowywane – po analizie program je usuwa.", "The recording is not stored anywhere – it is deleted after the analysis.")}
        <button class="link" id="fileBtn" type="button">${icon("file", 14)}${t("…albo wybierz plik z komputera", "…or choose a file from your computer")}</button>
        <input type="file" id="file" accept="video/*,audio/*" hidden></p>
      <details class="more">
        <summary>${icon("queue", 16)}${t("Kilka nagrań naraz", "Several recordings at once")}</summary>
        <label class="lbl" for="batch">${t("W każdym wierszu link, spacja i hasło – program przeanalizuje je po kolei", "On each line: link, space, password – they are analysed one after another")}</label>
        <textarea id="batch" rows="3" placeholder="https://….sharepoint.com/:v:/… ${t("hasło", "password")}"></textarea>
        <button class="btn2" id="batchBtn" type="button">${icon("queue", 16)}${t("Dodaj do kolejki", "Add to queue")}</button>
      </details>
      <p class="err" id="formErr" hidden></p>
    </section>
    <section id="queue"></section>`;

  $("startBtn").onclick = () => startOne();
  $("soundBtn").onclick = () => downloadOne("sound");
  $("videoBtn").onclick = () => downloadOne("video");
  $("url").addEventListener("keydown", e => { if (e.key === "Enter") startOne(); });
  $("password").addEventListener("keydown", e => { if (e.key === "Enter") startOne(); });
  $("fileBtn").onclick = () => $("file").click();
  $("file").onchange = () => { if ($("file").files[0]) startOne($("file").files[0]); };
  $("batchBtn").onclick = startBatch;
  unsubscribe = jobs.subscribe(paintQueue);
  paintQueue(jobs.list);
  $("url").focus();
}

export function leave() {
  shape = "";
  if (unsubscribe) unsubscribe();
}

function showError(message) {
  $("formErr").textContent = tr(message);
  $("formErr").hidden = !message;
}

/** The address of an opened recording (copied from the address bar) instead of the link from the spreadsheet. */
function isPlayerAddress(text) {
  let u;
  try { u = new URL(text.trim().split(/\s/)[0]); } catch (e) { return false; }
  return u.hostname.endsWith(".sharepoint.com") && !/^\/:\w:\//.test(u.pathname) && !u.search.includes("share=");
}

function explainLink() {
  return popup(`<h2>${t("To nie ten link", "This is the wrong link")}</h2>
    <p>${t("Wklejony adres pochodzi z paska przeglądarki, po otwarciu nagrania. Hasło działa tylko z oryginalnym linkiem.", "The pasted address comes from the browser's address bar, after the recording was opened. The password only works with the original link.")}</p>
    <ol><li>${t("Wróć do arkusza i znajdź tę lekcję.", "Go back to the spreadsheet and find this lesson.")}</li>
      <li>${t("Skopiuj link <b>bez otwierania go</b>. Prawidłowy link zawiera <code>/:v:/</code>", "Copy the link <b>without opening it</b>. The right link contains <code>/:v:/</code>")}</li>
      <li>${t("Wklej go tutaj, a hasło wpisz w polu obok.", "Paste it here and put the password in the box next to it.")}</li></ol>`,
    [{ value: "ok", label: t("Rozumiem", "OK"), main: true }]);
}

/** True when there is a folder for downloaded files; asks for one the first time. */
async function haveFolder() {
  if ((await api.downloadFolder()).folder) return true;
  const answer = await popup(`<h2>${t("Gdzie zapisywać pobrane pliki?", "Where should downloaded files be saved?")}</h2>
    <p>${t("Program zapamięta wybór. Możesz go zmienić w Ustawieniach.", "The program remembers your choice. You can change it in Settings.")}</p>`,
    [{ value: "system", label: t("Folder Pobrane", "Downloads folder") }, { value: "pick", label: t("Wybierz folder…", "Choose a folder…"), main: true }]);
  if (!answer) return false;
  return Boolean((await api.chooseFolder(answer === "system" ? "system" : "")).folder);
}

async function startOne(file) {
  showError("");
  const url = $("url").value.trim();
  if (!file && !url) { showError("Wklej link do nagrania."); return; }
  if (!file && isPlayerAddress(url)) { explainLink(); return; }
  $("startBtn").disabled = true;
  try {
    await jobs.start(file ? { file } : { url, password: $("password").value.trim() });
    $("password").value = "";
    $("url").value = "";
  } catch (e) { showError(e.message); }
  $("startBtn").disabled = false;
  $("file").value = "";
}

/** Only save the recording's sound or video in the chosen folder, without analysing it. */
async function downloadOne(kind) {
  showError("");
  const url = $("url").value.trim();
  if (!url) { showError("Wklej link do nagrania."); return; }
  if (isPlayerAddress(url)) { explainLink(); return; }
  $("soundBtn").disabled = $("videoBtn").disabled = true;
  try {
    if (await haveFolder()) {
      await jobs.start({ url, kind, password: $("password").value.trim() }, false);
      $("password").value = "";
      $("url").value = "";
    }
  } catch (e) { showError(e.message); }
  $("soundBtn").disabled = $("videoBtn").disabled = false;
}

async function startBatch() {
  showError("");
  const links = $("batch").value.split(/(?=https?:\/\/)/).map(l => l.trim()).filter(l => /^https?:\/\//.test(l));
  if (!links.length) { showError("Wklej link do nagrania."); return; }
  const wrong = links.filter(isPlayerAddress);
  for (const url of links.filter(l => !wrong.includes(l))) {
    try { await jobs.start({ url }, false); } catch (e) { showError(e.message); }
  }
  $("batch").value = wrong.join("\n");       // the ones to correct stay in the field
  if (wrong.length) explainLink();
}

function paintQueue(list) {
  const box = $("queue");
  if (!box) return;
  const now = list.map(j => `${j.id}:${j.status}`).join(",");
  if (now === shape && list.length) { list.forEach(updateCard); return; }
  shape = now;
  if (!list.length) { box.innerHTML = howItWorks(); return; }
  box.innerHTML = title("queue", t("Analizy w tej sesji", "Analyses in this session")) +
    list.map(jobCard).join("");
  box.querySelectorAll("[data-cancel]").forEach(b => { b.onclick = () => jobs.cancel(b.dataset.cancel); });
}

function jobCard(job) {
  const state = { queued: ["w kolejce", "queued"], running: ["trwa", "running"], done: ["gotowa", "done"],
    error: ["błąd", "error"], cancelled: ["przerwana", "cancelled"] }[job.status] || [job.status, job.status];
  const stageIndex = STAGES.findIndex(s => s[0] === job.stage);
  const file = Boolean(job.kind);      // only a download
  const busy = job.status === "queued" || job.status === "running";
  return `<article class="card job ${job.status}" data-job="${esc(job.id)}">
    <div class="job-head">
      <div class="job-name">${esc(job.label || t("nagranie", "recording"))}</div>
      <span class="chip ${job.status}">${t(...state)}</span>
    </div>
    ${busy ? `<div class="bar"><div style="width:${Math.max(2, 100 * stageProgress(job))}%"></div></div>
      ${file ? "" : `<div class="steps">${STAGES.map((s, i) => `<span class="${i < stageIndex ? "ok" : i === stageIndex ? "on" : ""}">${t(s[1], s[2])}</span>`).join("")}</div>`}
      <div class="job-foot"><span class="muted msg-line">${job.status === "running" ? '<span class="spinner" aria-hidden="true"></span>' : ""}<span class="msg">${statusLine(job)}</span></span>
        <button class="btn2 small" type="button" data-cancel="${esc(job.id)}">${icon("close", 15)}${t("Przerwij", "Cancel")}</button></div>` : ""}
    ${job.status === "done" && file ? `<p class="muted">${esc(tr(job.message))}</p>` : ""}
    ${job.status === "done" && !file ? `<div class="job-foot"><span class="muted">${job.elapsed_s ? t("czas analizy ", "analysis time ") + clock(job.elapsed_s) : ""}</span>
      <a class="btn small" href="#/wynik/${esc(job.id)}">${icon("chart", 15)}${t("Zobacz wynik", "See the result")}</a></div>` : ""}
    ${job.status === "error" || job.status === "cancelled" ? `<p class="err">${esc(tr(job.error) || "")}</p>` : ""}
  </article>`;
}

function statusLine(job) {
  return (job.status === "queued" && job.queue_position ? t(`W kolejce przed tą analizą: ${job.queue_position}`, `Ahead of this one: ${job.queue_position}`)
    : esc(tr(job.message) || "")) + (job.elapsed_s ? ` · ${clock(job.elapsed_s)}` : "");
}

/** Move the bar, the stage and the message of a card that is already on screen. */
function updateCard(job) {
  const card = document.querySelector(`[data-job="${CSS.escape(job.id)}"]`);
  if (!card || (job.status !== "running" && job.status !== "queued")) return;
  const bar = card.querySelector(".bar > div");
  if (bar) bar.style.width = `${Math.max(2, 100 * stageProgress(job))}%`;
  const msg = card.querySelector(".msg");
  if (msg) msg.innerHTML = statusLine(job);
  const stageIndex = STAGES.findIndex(s => s[0] === job.stage);
  card.querySelectorAll(".steps span").forEach((el, i) => { el.className = i < stageIndex ? "ok" : i === stageIndex ? "on" : ""; });
}

function howItWorks() {
  const step = (n, pl, en) => `<li><span class="n">${n}</span><span>${t(pl, en)}</span></li>`;
  return `<section class="card soft">${title("info", t("Jak to działa", "How it works"))}<ol class="how">
    ${step(1, "Wklej link do nagrania z arkusza i kliknij <b>Rozpocznij analizę</b>.", "Paste the recording link from the spreadsheet and click <b>Start analysis</b>.")}
    ${step(2, "Program pobiera nagranie i analizuje je na tym komputerze – trwa to zwykle 2–4 minuty. W tym czasie możesz przejść do innych zakładek.", "The program downloads the recording and listens to it on this computer – usually 2–4 minutes. You can use other tabs meanwhile.")}
    ${step(3, "Wynik otworzy się sam i trafi do <b>Historii</b>.", "The result opens by itself and is saved in <b>History</b>.")}
  </ol></section>`;
}
