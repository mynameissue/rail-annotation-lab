
"use strict";
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const endpoint = process.env.QUIZ_TEST_URL ?? "http://127.0.0.1:17642";
const storage = process.env.QUIZ_TEST_ARTIFACTS;
if (new URL(endpoint).hostname !== "127.0.0.1" || !storage) throw new Error("Use a disposable loopback test server and artifact directory.");

async function state(page) {
  return await page.evaluate(async () => (await fetch("./api/study")).json());
}
async function play(page, part = 0) {
  await page.locator("[data-part='" + part + "']").click();
  await page.waitForFunction(() => {
    const a = document.querySelector("#audio");
    return a.played.length > 0 && a.played.end(0) - a.played.start(0) > .5;
  }, undefined, {timeout:7000});
}
async function answer(page, question) {
  await play(page);
  if (question.type === "classify") await page.getByRole("button", {name:"走行音", exact:true}).click();
  if (question.type === "event") await page.getByRole("button", {name:"ある", exact:true}).click();
  if (question.type === "compare") {
    await play(page, 1);
    await page.getByRole("button", {name:"同じ種類", exact:true}).click();
  }
  if (question.type === "station") await page.getByLabel("駅名を入力").fill("試験");
  if (question.type === "transcript") await page.getByLabel("自分で聞き取れた言葉").fill("再生試験");
  if (await page.locator("#submit").isVisible() && !["compare"].includes(question.type)) {
    await page.locator("#submit").click();
  }
}
async function waitStatus(page, id, status, revision = 1) {
  await page.waitForFunction(async ({id,status,revision}) => {
    const data = await (await fetch("./api/study")).json();
    return data.saved[id]?.status === status && data.saved[id]?.revision >= revision;
  }, {id,status,revision}, {timeout:8000});
}
async function open(viewport, label) {
  const context = await chromium.launchPersistentContext(path.join(storage, label), {
    executablePath:process.env.QUIZ_BROWSER_EXE, headless:true, viewport,
    hasTouch:viewport.width < 650, isMobile:viewport.width < 650,
    args:["--mute-audio", "--disable-background-networking"]
  });
  const page = context.pages()[0];
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto(endpoint, {waitUntil:"domcontentloaded"});
  await page.locator("#courses").waitFor({state:"visible"});
  return {page,context,errors};
}
async function profile(page, id, course) {
  await page.evaluate(({id,course}) => localStorage.setItem("rail-quiz-ui-v1",
    JSON.stringify({course, queue:[id], position:0, initialRevisions:{[id]:0}})), {id,course});
  await page.reload();
  await page.locator("#quiz").waitFor({state:"visible"});
}
async function responsive(page, width) {
  assert.equal(await page.locator("main > section:visible").count(), 1);
  assert.ok(await page.evaluate(w => document.documentElement.scrollWidth <= w, width));
  assert.ok((await page.locator("[data-part='0']").boundingBox()).height >= 44);
}

async function main() {
  const {page,context,errors} = await open({width:1280,height:900}, "desktop-profile");
  try {
    const start = await state(page);
    const ids = start.order.slice(0,3);
    const q = id => start.questions.find(x => x.id === id);
    assert.equal(ids.length,3);
    assert.ok(start.questions.length > 25);
    assert.ok(start.questions.every(x => !("prediction" in x) && !("method" in x)));
    await page.locator("[data-course='1']").click();
    await responsive(page, 1280);
    await answer(page, q(ids[0]));
    await waitStatus(page, ids[0], "answered");
    await page.getByText("2 / 3問").waitFor();
    assert.equal(q(ids[1]).type, "classify");
    await page.getByRole("button", {name:"乗客の会話",exact:true}).click();
    await page.reload();
    await page.getByText("2 / 3問").waitFor();
    assert.equal(await page.getByRole("button", {name:"乗客の会話",exact:true}).getAttribute("aria-pressed"), "true");
    await page.getByRole("button", {name:"聞き取れない",exact:true}).click();
    await waitStatus(page, ids[1], "unheard");
    await page.getByText("3 / 3問").waitFor();
    await page.getByRole("button", {name:"あとで",exact:true}).click();
    await waitStatus(page, ids[2], "deferred");
    await page.locator("#finished").waitFor({state:"visible"});
    await page.getByRole("button", {name:"回答履歴",exact:true}).click();
    await page.locator("#historyItems .history-row").last().getByRole("button", {name:"修正"}).click();
    await page.getByRole("button", {name:"スキップ",exact:true}).click();
    await waitStatus(page, ids[0], "skipped", 2);

    const station = start.questions.find(x => x.type === "station" && !ids.includes(x.id));
    await profile(page, station.id, "1");
    assert.equal(await page.getByLabel("駅名を入力").inputValue(), "");
    await play(page);
    await page.getByLabel("駅名を入力").fill("試験");
    await page.locator("#submit").click();
    await waitStatus(page, station.id, "answered");

    const transcript = start.questions.find(x => x.type === "transcript" && x.canCompareText && !ids.includes(x.id));
    await profile(page, transcript.id, "1");
    assert.equal(await page.getByText("AIの案", {exact:false}).count(), 0);
    await play(page);
    await page.getByLabel("自分で聞き取れた言葉").fill("独立した試験回答");
    await page.getByRole("button", {name:/AI案と比べる/}).click();
    await page.getByLabel("聞いて確認できた言葉").waitFor();
    const after = await state(page);
    assert.equal(after.saved[transcript.id].independent.text, "独立した試験回答");
    await page.getByLabel("聞いて確認できた言葉").fill("比較後の試験回答");
    await page.locator("#submit").click();
    await waitStatus(page, transcript.id, "answered", 2);
    assert.deepEqual(errors, []);
  } finally { await context.close(); }

  const mobile = await open({width:390,height:844}, "mobile-profile");
  try {
    const start = await state(mobile.page);
    const pair = start.questions.find(x => x.type === "compare" && !start.saved[x.id]);
    await profile(mobile.page, pair.id, "1");
    await responsive(mobile.page,390);
    await play(mobile.page);
    await mobile.page.getByRole("button", {name:"同じ種類", exact:true}).click();
    await mobile.page.getByText(/先にAとBを再生/).waitFor();
    await play(mobile.page,1);
    await mobile.page.getByRole("button", {name:"同じ種類", exact:true}).click();
    await waitStatus(mobile.page,pair.id,"answered");
    assert.deepEqual(mobile.errors, []);
    const body = await mobile.page.evaluate(async () => (await fetch("./api/export.jsonl")).text());
    const records = body.trim().split("\n").map(s => JSON.parse(s));
    assert.equal(records.filter(r => r.status === "answered").length >= 3, true);
    assert.equal(records.filter(r => r.status === "unanswered").every(r => r.ground_truth === null),true);
    assert.ok(records.every(r => r.sources.every(s => s.recording_sha256.length === 64)));
  } finally { await mobile.context.close(); }
  console.log("PASS desktop and phone widths, real audio, autosave, draft/resume, revision, separate outcome codes, independent transcript, A/B, private export");
}

main().catch(err => {console.error(err.message); process.exitCode = 1;});
