
"use strict";

const el = id => document.getElementById(id);
const n = (tag, str) => {
  const node = document.createElement(tag);
  if (str) node.textContent = str;
  return node;
};
const classes = [
  ["next", "次駅案内"], ["arrival", "到着案内"], ["announcement", "その他の車内放送"],
  ["door_open", "ドアの開く音"], ["door_close", "ドアの閉まる音"], ["door_warning", "ドアの警告音"],
  ["melody", "発車メロディー"], ["running", "走行音"], ["conversation", "乗客の会話"],
  ["other", "その他の音"], ["no_identifiable_sound", "はっきりした音はない"]
];
const announcement = new Set(["next", "arrival", "announcement"]);
const events = {stop:"停車", departure:"発車", door_open:"ドアが開く音", door_close:"ドアが閉まる音",
  door_warning:"ドアの警告音", melody:"発車メロディー", acceleration:"加速", deceleration:"減速"};
const typeNames = {classify:"音・放送の分類", station:"駅名の聞き取り", transcript:"放送の言葉",
  event:"停車やドアなどの出来事", compare:"音響パターンの比較"};
const stageNames = {answered:"回答済み", skipped:"スキップ", unheard:"聞き取れない", deferred:"あとで", draft:"途中"};
const lengths = {"1":3, "3":8, "5":13, all:Infinity};
const storageKey = "rail-quiz-ui-v1";
const draftKey = "rail-quiz-drafts-v1";
let study, byId, saved, order;
let course = null, queue = [], position = 0, initialRevisions = {}, reviewId = null, historyFrom = "courses";
let question, draft, busy = false, audioPart = 0, contextPart = false;
let choiceButtons = [];
const player = el("audio");

function read(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; }
  catch { return fallback; }
}
function store(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); return true; }
  catch { return false; }
}
function status(msg, error = false) {
  el("status").textContent = msg;
  el("status").classList.toggle("error", error);
}
function show(name) {
  for (const id of ["offline", "courses", "quiz", "finished", "history"]) el(id).hidden = id !== name;
  if (name !== "quiz") player.pause();
}
function active() { return reviewId ?? queue[position]; }
function saveCursor() { return store(storageKey, {course, queue, position, initialRevisions}); }
function remember() {
  if (!question) return;
  const all = read(draftKey, {});
  all[question.id] = draft;
  return store(draftKey, all);
}
function discard(id) {
  const all = read(draftKey, {});
  delete all[id];
  store(draftKey, all);
}
async function api(path, payload) {
  const options = {cache:"no-store", credentials:"same-origin"};
  if (payload) Object.assign(options, {method:"POST", headers:{"Content-Type":"application/json", "X-Rail-Quiz":"1"},
    body:JSON.stringify(payload)});
  const response = await fetch("./api/" + path, options);
  let data = {};
  try { data = await response.json(); } catch { /* static Pages responds with HTML */ }
  if (!response.ok) {
    const failure = new Error(data.error || "http_" + response.status);
    failure.code = response.status;
    failure.current = data.current;
    throw failure;
  }
  return data;
}
function navigateCourses() {
  course = null;
  queue = [];
  position = 0;
  reviewId = null;
  saveCursor();
  refreshCourses();
}
function refreshCourses() {
  const pending = available();
  el("remaining").textContent = pending.length ? "回答できる問題 " + pending.length + "件" : "いま回答できる問題はありません。";
  for (const b of el("courseButtons").querySelectorAll("button")) b.disabled = !pending.length;
  el("resume").hidden = !course || position >= queue.length;
  show("courses");
}
function available() {
  return order.filter(id => !["answered", "unheard", "skipped"].includes(saved[id]?.status));
}
function startCourse(key) {
  queue = available().slice(0, lengths[key]);
  course = key;
  position = 0;
  initialRevisions = Object.fromEntries(queue.map(id => [id, saved[id]?.revision ?? 0]));
  reviewId = null;
  saveCursor();
  cueQuestion();
}
function field(name, label, size, multiline = false) {
  const wrap = n("label", label);
  const box = n(multiline ? "textarea" : "input");
  if (!multiline) box.type = "text";
  box.maxLength = size;
  box.name = name;
  box.value = draft.answer[name] || "";
  box.autocomplete = "off";
  box.addEventListener("input", () => {
    draft.answer[name] = box.value;
    remember();
    validate();
  });
  wrap.append(box);
  return wrap;
}
function button(str, fn, style = "") {
  const b = n("button", str);
  b.type = "button";
  if (style) b.className = style;
  b.addEventListener("click", fn);
  return b;
}
function stateFor(q) {
  const own = saved[q.id];
  const prior = read(draftKey, {})[q.id];
  if (prior && prior.revision === (own?.revision || 0)) return prior;
  return {answer:{...own?.answer}, confidence:own?.confidence ?? null,
    used_context:own?.used_context ?? false, seen_sensor:own?.seen_sensor ?? false,
    revision:own?.revision || 0, listened_s:[...(own?.listened_s ?? [])]};
}
function cueQuestion() {
  if (!active() || !byId.has(active())) {
    finish();
    return;
  }
  player.pause();
  player.removeAttribute("src");
  player.load();
  audioPart = 0;
  contextPart = false;
  question = byId.get(active());
  draft = stateFor(question);
  el("progress").textContent = reviewId ? "回答を修正" : (position + 1) + " / " + queue.length + "問";
  const prompt = {classify:"この音声には何が含まれていますか？", station:"聞こえた駅名は何ですか？",
    transcript:"聞こえた言葉は何ですか？", event:(events[question.event] || "出来事") + "が分かりますか？",
    compare:"AとBは同じ種類の音ですか？"}[question.type];
  el("prompt").textContent = prompt;
  el("instruction").textContent = {classify:"聞こえたものをすべて選んでください。",
    transcript:"短い言葉だけでも回答できます。", compare:"AとBを1回ずつ聞けます。必要に応じて繰り返してください。"}[question.type] || "";
  el("sensorPanel").hidden = true;
  el("sensorPanel").replaceChildren();
  el("showSensor").hidden = !question.canShowSensor;
  el("playContext").hidden = !question.parts[0].context;
  el("confidencePanel").open = false;
  for (const b of el("confidencePanel").querySelectorAll("input")) b.checked = draft.confidence === b.value;
  el("previous").disabled = !previousId();
  renderPlayers();
  renderAnswers();
  show("quiz");
  el("prompt").focus({preventScroll:true});
}

function refreshPlayButtons() {
  const list = el("players").querySelectorAll("[data-part]");
  for (const b of list) {
    const i = Number(b.dataset.part);
    const playing = !player.paused && boolSource(i, false);
    b.textContent = (list.length === 2 ? ["Aを", "Bを"][i] : "") + (playing ? "一時停止" : "再生");
  }
}
function boolSource(part, context) {
  return player.hasAttribute("src") && audioPart === part && contextPart === context;
}
function play(part = 0, context = false, repeat = false) {
  if (!question) return;
  const clip = question.parts[part];
  const url = context ? clip.context : clip.url;
  if (!url) return;
  if (context) {
    draft.used_context = true;
    remember();
  }
  if (!boolSource(part, context)) {
    captureListening();
    player.src = url;
    audioPart = part;
    contextPart = context;
  } else if (repeat) {
    if (Number.isFinite(player.duration)) player.currentTime = 0;
  } else if (!player.paused) {
    player.pause();
    return;
  }
  player.play().catch(() => status("再生できませんでした。もう一度押してください。", true));
}
function renderPlayers() {
  const target = el("players");
  target.replaceChildren();
  for (const [index] of question.parts.entries()) {
    const b = button("", () => play(index), index === 0 ? "primary" : "");
    b.dataset.part = String(index);
    target.append(b);
  }
  target.append(button("もう一度", () => play(audioPart, contextPart, true), "repeat"));
  refreshPlayButtons();
}
function prepareClassification(area) {
  const choices = n("div");
  choices.className = "options";
  const info = n("div");
  const updateExtras = () => {
    const enabled = (draft.answer.labels ?? []).some(c => announcement.has(c));
    if (enabled && !info.childElementCount) {
      info.className = "supplement";
      info.append(field("station", "駅名（分かる場合だけ）", 60),
        field("heard", "聞こえた言葉（任意）", 180));
    }
    info.hidden = !enabled;
  };
  for (const [key, name] of classes) {
    const b = button(name, () => {
      const selected = new Set(draft.answer.labels ?? []);
      if (selected.has(key)) selected.delete(key);
      else {
        if (key === "no_identifiable_sound") selected.clear();
        else selected.delete("no_identifiable_sound");
        selected.add(key);
      }
      draft.answer.labels = Array.from(selected);
      for (const chip of choiceButtons) chip.setAttribute("aria-pressed", String(selected.has(chip.dataset.key)));
      updateExtras();
      remember();
      validate();
    });
    b.dataset.key = key;
    b.setAttribute("aria-pressed", String((draft.answer.labels ?? []).includes(key)));
    choices.append(b);
    choiceButtons.push(b);
  }
  area.append(choices, info);
  updateExtras();
}

function transcriptFields(area) {
  const old = saved[question.id];
  if (!old?.exposed) {
    area.append(field("heard", "自分で聞き取れた言葉", 420, true));
    if (question.canCompareText)
      area.append(button("AI案と比べる（空欄は聞き取り不明）", reveal, "text-button"));
  } else {
    const info = n("div");
    info.className = "supplement";
    info.append(n("p", "最初の聞き取り　" + (old.independent?.text || "聞き取れない")),
                n("p", "AIの案　" + (old.suggestion || "読み込み直してください")));
    area.append(info, field("checked", "聞いて確認できた言葉", 420, true));
  }
}
function timingControls(area) {
  if (area.querySelector("#timing")) return;
  const box = n("details");
  box.id = "timing";
  box.append(n("summary", "正確な時刻も記録（任意）"));
  const seek = n("input");
  seek.type = "range";
  seek.min = "0"; seek.step = ".05"; seek.max = String(question.parts[0].seconds);
  seek.setAttribute("aria-label", "出来事の位置");
  seek.value = String(draft.answer.offset_s ?? 0);
  seek.addEventListener("input", () => {
    playhead();
    player.currentTime = Number(seek.value);
  });
  function playhead() {
    player.pause();
    if (!boolSource(0, false)) {
      player.src = question.parts[0].url;
      audioPart = 0; contextPart = false;
    }
  }
  const line = n("p");
  line.id = "timeValue";
  line.textContent = draft.answer.offset_s == null ? "時刻は未記録" : Number(draft.answer.offset_s).toFixed(2) + "秒";
  box.append(seek, button("この位置を記録", () => {
    const sec = boolSource(0, false) ? player.currentTime : Number(seek.value);
    draft.answer.offset_s = Math.min(question.parts[0].seconds, Math.round(sec * 1000) / 1000);
    line.textContent = Number(draft.answer.offset_s).toFixed(2) + "秒";
    remember();
  }), line);
  area.append(box);
}

function decisions(area) {
  const options = n("div");
  options.className = "options";
  const labels = question.type === "event" ? [["yes", "ある"], ["no", "ない"]] : [["same", "同じ種類"], ["different", "異なる種類"]];
  for (const [key, label] of labels) {
    const b = button(label, () => {
      draft.answer.decision = key;
      if (key !== "yes") delete draft.answer.offset_s;
      for (const option of choiceButtons) option.setAttribute("aria-pressed", String(option.dataset.key === key));
      remember();
      if (key === "yes" && question.timed) timingControls(area);
      else send("answered");
      validate();
    });
    b.dataset.key = key;
    b.setAttribute("aria-pressed", String(key === draft.answer.decision));
    options.append(b);
    choiceButtons.push(b);
  }
  area.append(options);
  if (draft.answer.decision === "yes" && question.timed) timingControls(area);
}
function renderAnswers() {
  const area = el("answers");
  area.replaceChildren();
  choiceButtons = [];
  if (question.type === "classify") prepareClassification(area);
  else if (question.type === "station") area.append(field("station", "駅名を入力", 60));
  else if (question.type === "transcript") transcriptFields(area);
  else decisions(area);
  validate();
}
function validate() {
  const q = question;
  if (!q) return;
  const a = draft.answer;
  const yesTimed = q.timed && a.decision === "yes";
  const submit = el("submit");
  submit.hidden = ["event", "compare"].includes(q.type) && !yesTimed;
  submit.textContent = reviewId ? "修正を保存" : yesTimed ? "保存して次へ" : "回答して次へ";
  const hasText = (a.heard || "").trim() || (saved[q.id]?.exposed && (a.checked || "").trim());
  submit.disabled = busy || !({classify:a.labels?.length, station:a.station?.trim(), transcript:hasText,
    event:a.decision, compare:a.decision}[q.type]);
}
function captureListening() {
  if (!question || !draft || contextPart || !player.hasAttribute("src")) return;
  const played = player.played;
  let seconds = 0;
  for (let i = 0; i < played.length; i++) seconds += played.end(i) - played.start(i);
  const old = draft.listened_s ?? [];
  const amount = Math.min(question.parts[audioPart].seconds, Math.round(seconds * 1000) / 1000);
  if (amount > (old[audioPart] ?? 0)) {
    draft.listened_s = question.parts.map((_, i) => i === audioPart ? amount : old[i] ?? 0);
    remember();
  }
}
function checkedListening(full = false) {
  captureListening();
  if (question.parts.every((p,i) => (draft.listened_s?.[i] ?? 0) >= (full ? p.seconds - .45 : .4))) return true;
  status(full ? "「ない」と答える前に、短い音を最後まで聞いてください。" :
    question.parts.length === 2 ? "先にAとBを再生してください。" : "先に音声を再生してください。", true);
  return false;
}
function request(statusValue) {
  const a = {...draft.answer};
  if (question.type === "event" && a.decision !== "yes") delete a.offset_s;
  return {id:question.id, revision:draft.revision, status:statusValue, answer:a,
    confidence:draft.confidence, used_context:draft.used_context, seen_sensor:draft.seen_sensor,
    listened_s:draft.listened_s ?? []};
}
async function reveal() {
  if (busy || !checkedListening()) return;
  busy = true;
  try {
    const response = await api("reveal", request("draft"));
    saved[question.id] = response;
    draft.answer = {...response.answer};
    draft.revision = response.revision;
    remember();
    renderAnswers();
  } catch (err) { recover(err); }
  finally { busy = false; validate(); }
}
function recover(err) {
  if (err.code === 409 && err.current) {
    saved[question.id] = err.current;
    draft.revision = err.current.revision;
    remember();
    status("別の画面で回答が更新されました。この内容を使う場合はもう一度保存してください。", true);
  } else {
    status("保存できませんでした。入力内容を残しています。もう一度お試しください。", true);
  }
}
async function send(outcome) {
  if (busy || !question) return;
  const full = question.type === "event" && draft.answer.decision === "no" ||
    question.type === "classify" && draft.answer.labels?.includes("no_identifiable_sound");
  if (outcome === "answered" && !checkedListening(full)) return;
  busy = true;
  validate();
  status("保存中");
  try {
    const id = question.id;
    const answer = await api("answer", request(outcome));
    saved[id] = answer;
    discard(id);
    status(answer.snapshot_ok ? "自動保存しました" : "回答は保存済み。JSONLの書き出しを再試行できます。");
    if (reviewId) {
      reviewId = null;
      if (historyFrom === "quiz" && active()) cueQuestion();
      else if (historyFrom === "finished") finish();
      else refreshCourses();
    } else {
      ++position;
      saveCursor();
      cueQuestion();
    }
  } catch (err) { recover(err); }
  finally { busy = false; validate(); }
}
function finish() {
  const totals = Object.create(null);
  const resolved = queue.map(id => saved[id]).filter(Boolean);
  let usable = 0;
  for (const id of queue) {
    if (saved[id]?.status !== "answered") continue;
    usable++;
    const name = typeNames[byId.get(id)?.type] ?? "その他";
    totals[name] = (totals[name] || 0) + 1;
  }
  el("summary").textContent = "回答 " + usable + "件 · 聞き取れない " +
    resolved.filter(x => x.status === "unheard").length + "件 · あとで／スキップ " +
    resolved.filter(x => ["deferred", "skipped"].includes(x.status)).length + "件";
  el("themes").replaceChildren(...Object.entries(totals).map(([name, amount]) => n("li", name + "に " + amount + "件")));
  saveCursor();
  show("finished");
  el("finished").querySelector("h2").focus({preventScroll:true});
}
function historyRows() {
  return Object.entries(saved).filter(([id, a]) => byId.has(id) && a.status !== "draft")
    .sort((a, b) => b[1].answered_at.localeCompare(a[1].answered_at));
}
function previousId() {
  return historyRows().find(([id]) => id !== question?.id)?.[0];
}
function enterHistory() {
  if (busy) return;
  historyFrom = !el("quiz").hidden ? "quiz" : !el("finished").hidden ? "finished" : "courses";
  const rows = historyRows();
  el("historyEmpty").hidden = Boolean(rows.length);
  el("historyItems").replaceChildren(...rows.map(([id, a]) => {
    const line = n("div");
    line.className = "history-row";
    const detail = n("span", typeNames[byId.get(id).type] + " · " + (stageNames[a.status] || a.status));
    const localTime = new Date(a.answered_at).toLocaleString("ja-JP", {dateStyle:"short", timeStyle:"short"});
    detail.append(n("small", localTime));
    line.append(detail, button("修正", () => { reviewId = id; cueQuestion(); }));
    return line;
  }));
  show("history");
  el("history").querySelector("h2").focus({preventScroll:true});
}
function leaveHistory() {
  if (historyFrom === "quiz" && active()) cueQuestion();
  else if (historyFrom === "finished") finish();
  else refreshCourses();
}
async function sensor() {
  const id = question.id;
  try {
    const result = await api("sensor/" + id);
    if (question.id !== id || !result.points.length) return;
    draft.seen_sensor = true;
    remember();
    const chart = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    chart.setAttribute("viewBox", "0 0 300 68");
    chart.setAttribute("class", "sensor");
    chart.setAttribute("role", "img");
    chart.setAttribute("aria-label", "短い区間の加速度の強さ。時刻は推定");
    const polyline = document.createElementNS(chart.namespaceURI, "polyline");
    const max = Math.max(.4, ...result.points.map(p => p[1]));
    polyline.setAttribute("points", result.points.map(([t, a]) => (t / question.parts[0].seconds * 300) + "," + (63 - a / max * 58)).join(" "));
    polyline.setAttribute("fill", "none");
    polyline.setAttribute("stroke", "#146b61");
    polyline.setAttribute("stroke-width", "2");
    chart.append(polyline);
    el("sensorPanel").replaceChildren(chart, n("p", "加速度の強さ（音との時刻合わせは推定）"));
    el("sensorPanel").hidden = false;
  } catch { status("センサーを表示できませんでした。", true); }
}
async function open() {
  try {
    study = await api("study");
    byId = new Map(study.questions.map(q => [q.id, q]));
    saved = study.saved;
    order = study.order;
    el("historyLink").hidden = false;
    const local = read(storageKey, null);
    if (local?.course && lengths[local.course] && Array.isArray(local.queue)) {
      course = local.course;
      queue = local.queue.filter(id => byId.has(id));
      position = Math.min(queue.length, Math.max(0, local.position || 0));
      initialRevisions = local.initialRevisions || {};
      while (position < queue.length) {
        const id = queue[position], answer = saved[id];
        if ((answer?.revision ?? 0) <= (initialRevisions[id] ?? 0) ||
            !["answered", "unheard", "skipped", "deferred"].includes(answer.status)) break;
        position++;
      }
      cueQuestion();
    } else refreshCourses();
    status("");
  } catch {
    show("offline");
    status("");
  }
}

el("courseButtons").addEventListener("click", event => { if (event.target.closest("[data-course]")) startCourse(event.target.closest("[data-course]").dataset.course); });
el("leave").onclick = () => { if (!busy) { reviewId = null; saveCursor(); refreshCourses(); } };
el("resume").onclick = cueQuestion;
el("more").onclick = async () => {
  const current = await api("study").catch(() => null);
  if (current) {
    study = current; byId = new Map(study.questions.map(q => [q.id, q])); saved = study.saved; order = study.order;
  }
  navigateCourses();
};
el("historyLink").onclick = enterHistory;
el("backFromHistory").onclick = leaveHistory;
el("previous").onclick = () => {
  const id = previousId();
  if (busy || !id) return;
  historyFrom = "quiz";
  reviewId = id;
  cueQuestion();
};
el("response").onsubmit = event => {
  event.preventDefault();
  if (!el("submit").disabled && !el("submit").hidden) send("answered");
};
el("confidencePanel").onchange = event => { draft.confidence = event.target.value; remember(); };
for (const b of document.querySelectorAll("[data-outcome]")) b.onclick = () => send(b.dataset.outcome);
el("playContext").onclick = () => play(0, true);
el("showSensor").onclick = sensor;
for (const type of ["play", "pause", "ended"]) player.addEventListener(type, refreshPlayButtons);
for (const type of ["timeupdate", "pause", "ended"]) player.addEventListener(type, captureListening);
document.addEventListener("keydown", event => {
  if (el("quiz").hidden || event.isComposing || event.ctrlKey || event.altKey || event.metaKey || event.repeat ||
      event.target.closest("input, textarea, select, audio")) return;
  if (event.key === " " && !event.target.closest("button, a, summary")) { event.preventDefault(); play(audioPart, contextPart); }
  if (/^[1-9]$/.test(event.key) && !busy) choiceButtons[Number(event.key) - 1]?.click();
  if (event.key.toLowerCase() === "r") play(audioPart, contextPart, true);
  if (event.key === "Enter" && !event.target.closest("button, a, summary") && !el("submit").hidden && !el("submit").disabled)
    el("submit").click();
});
open();
