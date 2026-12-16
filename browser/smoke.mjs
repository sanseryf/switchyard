import { createHmac } from "node:crypto";
import puppeteer from "puppeteer-core";

const BASE = process.env.SWITCHYARD_URL || "http://127.0.0.1:8080";
const CHROME =
  process.env.CHROME_PATH || "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const SECRET = process.env.GITHUB_WEBHOOK_SECRET || "smoke-secret";
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const body = Buffer.from(JSON.stringify({ ref: "refs/heads/main", repository: { full_name: "a/b" } }));
const signature = "sha256=" + createHmac("sha256", SECRET).update(body).digest("hex");

const ingest = await fetch(`${BASE}/webhooks/github`, {
  method: "POST",
  headers: {
    "content-type": "application/json",
    "X-GitHub-Event": "push",
    "X-GitHub-Delivery": "browser-smoke-1",
    "X-Hub-Signature-256": signature
  },
  body
});
if (!ingest.ok) throw new Error("webhook ingest failed: " + ingest.status);
const rejected = await fetch(`${BASE}/webhooks/github`, {
  method: "POST",
  headers: {
    "content-type": "application/json",
    "X-GitHub-Event": "push",
    "X-GitHub-Delivery": "browser-smoke-bad",
    "X-Hub-Signature-256": "sha256=bad"
  },
  body
});
if (rejected.status !== 401) throw new Error("bad signature was not rejected: " + rejected.status);
await sleep(800);

const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: "new",
  args: ["--no-sandbox", "--disable-gpu"]
});
const page = await browser.newPage();
await page.setViewport({ width: 1440, height: 900 });
const errors = [];
page.on("pageerror", (error) => errors.push("pageerror: " + error.message));
page.on("console", (message) => {
  if (message.type() === "error") errors.push("console: " + message.text());
});
const dialogs = [];
page.on("dialog", async (dialog) => {
  dialogs.push(dialog.message());
  await dialog.dismiss();
});
await page.goto(`${BASE}/?still=1`, { waitUntil: "networkidle0" });
await page.evaluate(() => loadAll());
await page.waitForSelector("#dlq-body tr.clickable");
const before = await page.evaluate(() => ({
  rows: document.querySelectorAll("#dlq-body tr.clickable").length,
  role: document.querySelector("#drawer").getAttribute("role"),
  modal: document.querySelector("#drawer").getAttribute("aria-modal"),
  rejected: document.querySelector("#stat-rejected").textContent
}));
await page.focus("#dlq-body tr.clickable");
const focusedKey = await page.evaluate(() => document.activeElement.dataset.rowKey);
await sleep(5600);
const retained = await page.evaluate(
  () => document.activeElement.dataset.rowKey || document.activeElement.tagName
);
await page.keyboard.press("Enter");
await sleep(700);
const opened = await page.evaluate(() => ({
  drawerHidden: document.querySelector("#drawer").hidden,
  activeId: document.activeElement.id,
  mainInert: document.querySelector("main.shell").inert,
  hasReplayHistory: Array.from(document.querySelectorAll("#drawer-body h3")).some(
    (heading) => heading.textContent === "Replay history"
  )
}));
await page.keyboard.press("Escape");
await sleep(250);
const closed = await page.evaluate(() => ({
  drawerHidden: document.querySelector("#drawer").hidden,
  mainInert: document.querySelector("main.shell").inert,
  activeKey: document.activeElement.dataset.rowKey || document.activeElement.tagName
}));
await page.type("#lookup-query", "browser-smoke-1");
await page.click("#lookup-form button[type='submit']");
await sleep(400);
const lookup = await page.evaluate(() => document.querySelector("#lookup-results").textContent);

const failures = [];
const check = (name, condition) => {
  if (!condition) failures.push(name);
};
check("dead letter row appears", before.rows === 1);
check("drawer is a dialog", before.role === "dialog" && before.modal === "true");
check("rejected webhook is counted", Number(before.rejected) >= 1);
check("focus survives refresh", retained === focusedKey);
check("drawer opens and focuses the close button", opened.drawerHidden === false && opened.activeId === "drawer-close");
check("drawer makes the page inert", opened.mainInert === true);
check("drawer shows replay history", opened.hasReplayHistory === true);
check("closing restores focus and page interaction", closed.drawerHidden === true && closed.mainInert === false && closed.activeKey === focusedKey);
check("lookup finds the event", lookup.includes("browser-smoke-1"));
check("no page errors", errors.length === 0);
console.log(JSON.stringify({ before, focusedKey, retained, opened, closed, lookup: lookup.slice(0, 200), dialogs, failures, errors }, null, 2));
await browser.close();
if (failures.length) process.exitCode = 1;
