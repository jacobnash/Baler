// The Connectors page says why a connector that rejects its start arguments isn't running
// (tests/test_single_connectors.py, issue 392): the cause, not "starting…".
const { chromium } = require("playwright");
const BASE = process.env.BASE;
const T = 60000;

(async () => {
  const b = await chromium.launch();
  try {
    const p = await b.newPage({ viewport: { width: 1280, height: 1000 } });
    await p.goto(BASE + "/ui/");
    await p.waitForSelector("#view-login:not([hidden])", { timeout: T });
    await p.fill("[name=email]", "op@example.com");
    await p.fill("[name=password]", process.env.PASS);
    await p.click("#login-submit");
    await p.waitForSelector("#view-today:not([hidden])", { timeout: T });
    await p.goto(BASE + "/ui/#points");
    await p.click("#tabs a[data-tab=connectors]");
    await p.waitForSelector("#bacnet-state", { timeout: T });
    if (process.env.SHOTS) await p.screenshot({ path: `${process.env.SHOTS}/connector-fault.png`, fullPage: true });
    console.log("STATE " + await p.textContent("#bacnet-state"));
  } finally {
    await b.close();
  }
})().catch((e) => { console.log("FAILED", e.message); process.exit(1); });
