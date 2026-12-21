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
    setInterval: () => 1, clearInterval() {}, createImageBitmap: async () => ({ width: 800, height: 600, close() {} }),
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
