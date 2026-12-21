#!/usr/bin/env python3
"""Behavioral edge-case tests for web/index.html and web/app.js."""
import html.parser, json, os, shutil, subprocess, unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML, APP_JS = os.path.join(REPO, "web", "index.html"), os.path.join(REPO, "web", "app.js")

class HtmlParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.links, self.scripts, self.inline, self._in_script = set(), [], [], [], False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a: self.ids.add(a["id"])
        if tag == "style": self.inline.append("<style>")
        if tag == "link" and a.get("rel") == "stylesheet": self.links.append(a.get("href"))
        if tag == "script":
            self._in_script = True
            if "src" in a: self.scripts.append(a["src"])
        self.inline.extend(f"{tag}[{k}]" for k in a if k == "style" or k.startswith("on"))
    def handle_data(self, data):
        if self._in_script and data.strip(): self.inline.append("inline <script>")
    def handle_endtag(self, tag):
        if tag == "script": self._in_script = False

NODE_HARNESS = r"""
const assert = require("assert"), appMod = require(process.argv[1]), ids = JSON.parse(process.argv[2]);
const mkEl = (id) => { const a = {}, l = {}; return {
  id, hidden: false, disabled: false, value: "", textContent: "", open: false, drawn: false,
  setAttribute: (k, v) => { a[k] = String(v); }, getAttribute: (k) => (k in a ? a[k] : null),
  removeAttribute: (k) => { delete a[k]; }, addEventListener: (e, f) => { (l[e] ||= []).push(f); },
  emit: (e, p = {}) => { p.preventDefault ||= () => {}; (l[e] || []).forEach((f) => f(p)); },
  focus() {}, showModal() { this.open = true; }, close() { this.open = false; },
  getContext() { return { clearRect() {}, drawImage: () => { this.drawn = true; } }; }
}; };
const mkStore = () => { const m = new Map(); return {
  getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k)
}; };
const mkEnv = (hash, fetchFn) => {
  const els = Object.fromEntries(ids.map((id) => [id, mkEl(id)])), replaced = [], ss = mkStore();
  const doc = { hidden: false, activeElement: null, documentElement: mkEl("html"),
    getElementById: (id) => els[id] || null, addEventListener() {},
    createElement: () => ({ click() {} }), body: { appendChild() {}, removeChild() {} } };
  const app = appMod.createConsoleApp({
    window: { setTimeout: (f) => f() }, document: doc, fetch: fetchFn, sessionStorage: ss, localStorage: mkStore(),
    location: { hash, pathname: "/", search: "" }, history: { replaceState: (_s, _t, u) => replaced.push(u) },
    setInterval: () => 1, clearInterval() {}, AbortController,
    createImageBitmap: async () => ({ width: 800, height: 600, close() {} }),
    URL: { createObjectURL: () => "blob:t", revokeObjectURL() {} }
  });
  return { app, els, ss, replaced };
};
const jRes = (b, s = 200) => ({ ok: s >= 200 && s < 300, status: s, headers: { get: () => "application/json" }, json: async () => b });
const ready = { schema: 1, vm: { running: true, pid: 42, uptime: "01:00", rss_mb: 2048, cpu_percent: 3.5, cpu_sample: "live" },
  disk: { overlay_bytes: 1048576, base_bytes: 1073741824 }, service: { active: true, enabled: true },
  bluebubbles: { installed: true, reachable: true, version: "1.9", os_version: "14.7", private_api: true, helper_connected: true, signed_in: true },
  vnc: { enabled: false }, exit_code: 0 };
const flush = () => new Promise((r) => setImmediate(r));
(async () => {
  const noTok = [], e0 = mkEnv("", async (u) => { noTok.push(u); return jRes(ready); });
  e0.app.init();
  assert.strictEqual(e0.els["auth-section"].hidden, false);
  assert.strictEqual(noTok.length, 0);
  const calls = [], defSt = [], e1 = mkEnv("#tok-99", (url, opts) => {
    calls.push({ url, method: opts.method, auth: opts.headers.Authorization, body: opts.body });
    if (url === "/api/status") return new Promise((r) => defSt.push(r));
    if (url === "/api/config" && opts.method === "GET") return Promise.resolve(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 5 }));
    if (url === "/api/config" && opts.method === "POST") return Promise.resolve(jRes({ message: "Saved." }));
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: ["boot ok", "bb ready"] }));
    if (url === "/api/restart") return new Promise((r) => setImmediate(() => r(jRes({ message: "Restarted." }))));
    if (url === "/api/shot") return Promise.resolve({ ok: true, status: 200, headers: { get: () => "image/png" }, blob: async () => ({ size: 12 }) });
    return Promise.resolve(jRes({ error: "not found" }, 404));
  });
  e1.app.init();
  assert.deepStrictEqual(e1.replaced, ["/"]);
  assert.strictEqual(e1.ss.getItem("imessage_box_token"), "tok-99");
  assert.ok(calls.every((c) => c.auth === "Bearer tok-99") && !calls.some((c) => c.url === "/api/shot"));
  const man = e1.app.refreshStatus({ manual: true });
  defSt[1](jRes({ ...ready, vm: { ...ready.vm, pid: 999 } })); await man;
  defSt[0](jRes({ ...ready, vm: { ...ready.vm, pid: 111 } })); await flush();
  assert.strictEqual(e1.els["val-vm-pid"].textContent, "999");
  e1.els["cfg-ram"].value = "8192"; e1.els["cfg-ram"].emit("input");
  await e1.app.refreshConfig({ manual: true });
  assert.strictEqual(e1.els["cfg-ram"].value, "8192");
  e1.els["cfg-ram"].value = "999"; e1.els["cfg-ram"].emit("input"); e1.app.requestSaveConfig();
  assert.strictEqual(e1.els["confirm-dialog"].open, false);
  assert.strictEqual(e1.els["cfg-ram"].getAttribute("aria-invalid"), "true");
  e1.els["cfg-ram"].value = "6144"; e1.els["cfg-ram"].emit("input"); e1.app.requestSaveConfig();
  assert.strictEqual(e1.els["confirm-dialog"].open, true);
  e1.els["btn-confirm-ok"].emit("click"); e1.els["btn-confirm-ok"].emit("click"); await flush();
  const posts = calls.filter((c) => c.url === "/api/config" && c.method === "POST");
  assert.strictEqual(posts.length, 1);
  assert.deepStrictEqual(JSON.parse(posts[0].body), { RAM_MB: 6144, CPUS: 2, NICE: 5 });
  await e1.app.captureScreenshot();
  assert.strictEqual(e1.els["shot-canvas"].drawn, true);
  assert.strictEqual(calls.filter((c) => c.url === "/api/shot").length, 1);
  e1.app.requestRestartVm(); e1.els["btn-confirm-ok"].emit("click"); e1.app.requestRestartVm();
  assert.strictEqual(e1.els["confirm-dialog"].open, false); await flush();
  assert.strictEqual(calls.filter((c) => c.url === "/api/restart").length, 1);
  assert.strictEqual(appMod.diagnoseStatus({ ...ready, bluebubbles: { ...ready.bluebubbles, installed: false }, exit_code: 1 }).headline, "BlueBubbles is not installed");
  assert.strictEqual(appMod.diagnoseStatus({ ...ready, vm: { ...ready.vm, running: false }, exit_code: 1 }).headline, "VM is stopped");
  assert.strictEqual(appMod.diagnoseStatus({ ...ready, bluebubbles: { ...ready.bluebubbles, signed_in: false }, exit_code: 2 }).headline, "iMessage is not signed in");
  assert.strictEqual(appMod.diagnoseStatus({ ...ready, bluebubbles: { ...ready.bluebubbles, helper_connected: false } }).secondary.length, 1);
  const e2 = mkEnv("#bad", async () => jRes({ error: "unauthorized" }, 401));
  e2.app.init(); await flush();
  assert.strictEqual(e2.ss.getItem("imessage_box_token"), null);
  assert.strictEqual(e2.els["auth-section"].hidden, false);
  e1.app.stopPolling();

  // Regression 1: typing while POST /api/config is in flight does not lose the newer edit.
  let resSave;
  const e3 = mkEnv("#tok-3", (url, opts) => {
    if (url === "/api/status") return Promise.resolve(jRes(ready));
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: [] }));
    if (url === "/api/config" && opts.method === "GET") return Promise.resolve(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 10 }));
    if (url === "/api/config" && opts.method === "POST") return new Promise((r) => { resSave = r; });
    return Promise.resolve(jRes({}, 404));
  });
  e3.app.init(); await flush();
  e3.els["cfg-ram"].value = "6144"; e3.els["cfg-ram"].emit("input");
  e3.app.requestSaveConfig(); e3.els["btn-confirm-ok"].emit("click");
  e3.els["cfg-cpus"].value = "6"; e3.els["cfg-cpus"].emit("input");
  resSave(jRes({ message: "Saved." })); await flush();
  assert.strictEqual(e3.els["cfg-cpus"].value, "6");
  assert.strictEqual(e3.app.state.configDirty, true);
  assert.strictEqual(e3.els["btn-config-save"].disabled, false);
  e3.app.stopPolling();

  // Regression 2: stale slow GET /api/config resolving after POST /api/config does not overwrite saved config.
  let resSlowReload, cfgGets = 0;
  const e4 = mkEnv("#tok-4", (url, opts) => {
    if (url === "/api/status") return Promise.resolve(jRes(ready));
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: [] }));
    if (url === "/api/config" && opts.method === "GET") {
      cfgGets += 1;
      if (cfgGets === 1) return Promise.resolve(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 10 }));
      return new Promise((r) => { resSlowReload = r; });
    }
    if (url === "/api/config" && opts.method === "POST") return Promise.resolve(jRes({ message: "Saved." }));
    return Promise.resolve(jRes({}, 404));
  });
  e4.app.init(); await flush();
  const slowReloadP = e4.app.refreshConfig({ manual: true });
  e4.els["cfg-ram"].value = "6144"; e4.els["cfg-ram"].emit("input");
  e4.app.requestSaveConfig(); e4.els["btn-confirm-ok"].emit("click"); await flush();
  resSlowReload(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 10 }));
  await slowReloadP; await flush();
  assert.strictEqual(e4.els["cfg-ram"].value, "6144");
  assert.strictEqual(e4.app.state.savedConfig.RAM_MB, 6144);
  e4.app.stopPolling();

  // Regression 3: reload when server matches edited input clears dirty state and gives accurate feedback.
  let r3Gets = 0;
  const e5 = mkEnv("#tok-5", (url, opts) => {
    if (url === "/api/status") return Promise.resolve(jRes(ready));
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: [] }));
    if (url === "/api/config" && opts.method === "GET") {
      r3Gets += 1;
      return Promise.resolve(jRes(r3Gets === 1 ? { RAM_MB: 4096, CPUS: 2, NICE: 10 } : { RAM_MB: 8192, CPUS: 2, NICE: 10 }));
    }
    return Promise.resolve(jRes({}, 404));
  });
  e5.app.init(); await flush();
  e5.els["cfg-ram"].value = "8192"; e5.els["cfg-ram"].emit("input");
  await e5.app.refreshConfig({ manual: true });
  assert.strictEqual(e5.app.state.configDirty, false);
  assert.strictEqual(e5.els["btn-config-reset"].disabled, true);
  assert.ok(e5.els["config-feedback"].textContent.includes("match"));
  e5.app.stopPolling();

  // Regression 4: lock closes open confirm dialog, resets controls/DOM, and isolates re-unlocked session from stale ops & 401s.
  let resOldRestart, resOldShot, resOld401, e6StatusCalls = 0;
  const e6 = mkEnv("#tok-6a", (url, opts) => {
    if (url === "/api/status") {
      e6StatusCalls += 1;
      if (e6StatusCalls === 1) return Promise.resolve(jRes(ready));
      if (e6StatusCalls === 2) return new Promise((r) => { resOld401 = r; });
      return Promise.resolve(jRes(ready));
    }
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: ["boot ok"] }));
    if (url === "/api/config" && opts.method === "GET") return Promise.resolve(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 10 }));
    if (url === "/api/restart") return new Promise((r) => { resOldRestart = r; });
    if (url === "/api/shot") return new Promise((r) => { resOldShot = r; });
    return Promise.resolve(jRes({}, 404));
  });
  e6.app.init(); await flush();
  e6.els["logs-filter"].value = "boot";
  e6.app.refreshStatus({ manual: true });
  e6.app.requestRestartVm(); e6.els["btn-confirm-ok"].emit("click");
  const oldShotP = e6.app.captureScreenshot();
  e6.els["cfg-ram"].value = "6144"; e6.els["cfg-ram"].emit("input");
  e6.app.requestSaveConfig();
  assert.strictEqual(e6.els["confirm-dialog"].open, true);
  e6.app.showAuthGate("");
  assert.strictEqual(e6.els["confirm-dialog"].open, false);
  assert.strictEqual(e6.els["logs-filter"].value, "");
  assert.strictEqual(e6.els["val-vm-pid"].textContent, "-");
  assert.strictEqual(e6.app.state.restarting, false);
  assert.strictEqual(e6.app.state.capturingShot, false);
  e6.els["token-input"].value = "tok-6b";
  e6.els["auth-form"].emit("submit"); await flush();
  assert.strictEqual(e6.els["btn-restart"].disabled, false);
  assert.strictEqual(e6.els["btn-shot-capture"].disabled, false);
  resOldRestart(jRes({ message: "Old restart leaked" }));
  resOldShot({ ok: true, status: 200, headers: { get: () => "image/png" }, blob: async () => ({ size: 12 }) });
  resOld401(jRes({ error: "unauthorized" }, 401));
  await oldShotP; await flush();
  assert.strictEqual(e6.els["auth-section"].hidden, true);
  assert.strictEqual(e6.els["action-feedback"].textContent, "");
  assert.strictEqual(e6.els["shot-canvas"].drawn, false);
  e6.app.stopPolling();

  // Regression 5: clearing screenshot while capture is in flight prevents stale capture from rendering.
  let resCanceledShot;
  const e7 = mkEnv("#tok-7", (url, opts) => {
    if (url === "/api/status") return Promise.resolve(jRes(ready));
    if (url === "/api/logs") return Promise.resolve(jRes({ lines: [] }));
    if (url === "/api/config") return Promise.resolve(jRes({ RAM_MB: 4096, CPUS: 2, NICE: 10 }));
    if (url === "/api/shot") return new Promise((r) => { resCanceledShot = r; });
    return Promise.resolve(jRes({}, 404));
  });
  e7.app.init(); await flush();
  const cShotP = e7.app.captureScreenshot();
  e7.els["btn-shot-clear"].emit("click");
  resCanceledShot({ ok: true, status: 200, headers: { get: () => "image/png" }, blob: async () => ({ size: 12 }) });
  await cShotP; await flush();
  assert.strictEqual(e7.els["shot-canvas"].drawn, false);
  assert.strictEqual(e7.els["shot-frame"].hidden, true);
  e7.app.stopPolling();
})().catch((e) => { console.error(e); process.exit(1); });
"""
class TestWebUI(unittest.TestCase):
    def test_html_csp_and_static_paths(self):
        p = HtmlParser()
        with open(INDEX_HTML, "r", encoding="utf-8") as f: p.feed(f.read())
        self.assertEqual(p.inline, [])
        self.assertEqual(p.links, ["/style.css"])
        self.assertEqual(p.scripts, ["/app.js"])
    @unittest.skipUnless(shutil.which("node"), "node is required for JS checks")
    def test_js_syntax_and_behaviors(self):
        subprocess.run(["node", "--check", APP_JS], check=True)
        p = HtmlParser()
        with open(INDEX_HTML, "r", encoding="utf-8") as f: p.feed(f.read())
        res = subprocess.run(["node", "-e", NODE_HARNESS, APP_JS, json.dumps(sorted(p.ids))], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

if __name__ == "__main__":
    unittest.main()
