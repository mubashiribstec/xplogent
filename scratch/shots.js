const { chromium } = require("playwright-core"); const fs = require("fs");
const key = fs.readFileSync("/tmp/key", "utf8").trim(), U = "http://127.0.0.1:8765"; fs.mkdirSync("shots", { recursive: true });
(async () => {
  const b = await chromium.launch({ channel: "chrome" });
  const errs = [];
  const open = async (o = {}) => { const c = await b.newContext({ viewport: { width: 1280, height: 860 }, ...o }); const p = await c.newPage();
    p.on("pageerror", (e) => errs.push(String(e))); p.setDefaultTimeout(15000); return p; };
  // The pictures can't be fetched from here, so each screen is measured and its words printed.
  const shot = async (p, n) => { await p.waitForTimeout(700); const r = await p.evaluate(() => {
      const W = innerWidth, bad = []; if (document.documentElement.scrollWidth > W + 1) bad.push("page scrolls sideways");
      const root = document.querySelector(".modal") || document.querySelector("#main") || document.body, seen = [];
      for (const el of root.querySelectorAll("button,input,select,td,th,h1,h2,h3,p,label,.badge,.callout,.btn")) {
        const b = el.getBoundingClientRect(); if (!b.width || !b.height || el.closest(".sr-only,.tabs")) continue; const t = (el.innerText || el.value || el.placeholder || el.tagName).trim().slice(0, 40);
        if (b.right > W + 1 || b.left < -1) bad.push("off screen: " + t);
        if (el.scrollWidth > el.clientWidth + 2 && ["BUTTON", "TD", "H1", "H2", "H3", "P"].includes(el.tagName) && el.clientWidth) bad.push("cut: " + t);
        if (["BUTTON", "INPUT", "SELECT"].includes(el.tagName)) { for (const [o, u] of seen) if (!el.contains(o) && b.left < u.right - 2 && b.right > u.left + 2 && b.top < u.bottom - 2 && b.bottom > u.top + 2) bad.push("overlap: " + t); seen.push([el, b]); }
      }
      return { bad, text: root.innerText.replace(/\s*\n\s*/g, " | ").slice(0, 1500), focus: document.activeElement?.tagName + ":" + (document.activeElement?.type || "") }; });
    console.log("SCREEN", n, r.bad.length ? "PROBLEMS " + JSON.stringify(r.bad) : "fits", "focus", r.focus); if (!n.startsWith("12")) console.log("   ", r.text); };
  const quiet = async (p) => { for (const t of ["Skip", "Skip setup", "Close", "Not now", "Skip tour"]) { const x = p.getByRole("button", { name: t, exact: true }).first(); if (await x.isVisible().catch(() => false)) await x.click().catch(() => {}); } };
  try {
    // An old tab: the shared key itself is stored; it must be swapped for a session.
    const p = await open(); await p.addInitScript((k) => { if (!sessionStorage.s) { sessionStorage.s = 1; localStorage.setItem("xplogent_token", k); localStorage.setItem("xplogent_onboarded", "1"); } }, key);
    await p.goto(U); await p.getByText("Everyone here shares one access key").waitFor(); await p.waitForTimeout(1200); await shot(p, "01-after-update");
    console.log("old tab now holds a session:", (await p.evaluate(() => localStorage.xplogent_token)).startsWith("xps_"));
    await quiet(p); await p.goto(U + "/#/settings/people"); await p.getByText("Make your own login").first().waitFor(); await quiet(p); await shot(p, "02-first-login");
    await p.getByLabel("Your name").fill("Omar Ali"); await p.getByLabel("User name").fill("omar");
    await p.getByLabel("Password", { exact: true }).fill("a-good-long-password"); await p.getByLabel("Password again").fill("a-good-long-password");
    await p.getByRole("button", { name: "Make my login" }).click(); await p.getByRole("button", { name: "Add a person" }).waitFor(); await quiet(p);
    await p.getByRole("button", { name: "Add a person" }).click(); await p.getByLabel("Name", { exact: true }).fill("Sara Khan"); await p.getByLabel("User name").fill("sara"); await shot(p, "03-add-person");
    await p.getByRole("button", { name: "Add", exact: true }).click(); await p.getByText("It's shown only once").waitFor(); await shot(p, "04-temporary-password");
    const temp = (await p.locator(".modal .mono").innerText()).trim(); await p.getByRole("button", { name: "Done" }).click(); await shot(p, "05-people");
    await p.goto(U + "/#/settings/backups"); await p.getByRole("button", { name: "Back up now" }).click(); await p.getByText("Last good one").waitFor(); await shot(p, "06-backups");
    const [dl] = await Promise.all([p.waitForEvent("download"), p.getByRole("button", { name: "Download", exact: true }).first().click()]); console.log("downloaded", dl.suggestedFilename());
    const [d2] = await Promise.all([p.waitForEvent("download"), p.getByRole("button", { name: "Download without keys" }).click()]); console.log("downloaded", d2.suggestedFilename());
    await p.goto(U + "/#/audit"); await shot(p, "07-audit");
    await p.getByRole("button", { name: /My login/ }).click(); await shot(p, "08-my-login");
    const s = await open(); await s.goto(U); await s.getByLabel("User name").waitFor(); await shot(s, "09-sign-in");
    await s.getByLabel("User name").fill("sara"); await s.getByLabel("Password").fill("wrong"); await s.getByRole("button", { name: "Sign in", exact: true }).click(); await s.getByRole("alert").waitFor(); await shot(s, "10-wrong");
    await s.getByLabel("Password").fill(temp); await s.getByRole("button", { name: "Sign in", exact: true }).click(); await s.getByText("Choose your own password").waitFor(); await shot(s, "11-choose-password");
    await s.getByLabel("Password you signed in with").fill(temp); await s.getByLabel("New password", { exact: true }).fill("saras-own-password"); await s.getByLabel("New password again").fill("saras-own-password");
    await s.getByRole("button", { name: "Save and continue" }).click(); await s.getByRole("navigation").first().waitFor(); await s.waitForTimeout(1500); await shot(s, "12-staff");
    await s.goto(U + "/#/settings/keys"); await s.waitForTimeout(800); console.log("staff sent to:", await s.evaluate(() => location.hash));
    for (const t of ["cdr", "campaigns", "contacts", "training", "knowledge", "guide"]) { await s.goto(U + "/#/" + t); await s.waitForTimeout(900); const bad = await s.getByText("Something went wrong").isVisible().catch(() => false); console.log("staff page", t, bad ? "BROKEN" : "ok"); }
    const m = await open({ viewport: { width: 390, height: 800 }, storageState: await p.context().storageState() }); await m.goto(U + "/#/settings/people"); await m.getByRole("button", { name: "Add a person" }).waitFor(); await shot(m, "13-phone-people");
    await m.goto(U + "/#/settings/backups"); await m.getByText("Last good one").waitFor(); await shot(m, "14-phone-backups");
  } finally { console.log("page errors:", JSON.stringify(errs)); await b.close(); }
})().catch((e) => { console.error(e); process.exit(1); });
