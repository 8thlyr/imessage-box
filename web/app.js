(function (globalScope) {
  "use strict";

  var TOKEN_STORAGE_KEY = "imessage_box_token";
  var THEME_STORAGE_KEY = "imessage_box_theme";
  var POLL_INTERVAL_MS = 15000;

  var CONFIG_LIMITS = {
    RAM_MB: { min: 2048, max: 65536, label: "RAM (MB)" },
    CPUS: { min: 1, max: 32, label: "CPUs" },
    NICE: { min: 0, max: 19, label: "Nice priority" }
  };

  function extractHashToken(hash) {
    if (typeof hash !== "string" || !hash.startsWith("#")) {
      return "";
    }
    var raw = hash.slice(1).trim();
    return raw;
  }

  function formatBytes(bytes) {
    if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) {
      return "Unavailable";
    }
    var units = ["B", "KB", "MB", "GB", "TB"];
    var value = bytes;
    var idx = 0;
    while (value >= 1024 && idx < units.length - 1) {
      value /= 1024;
      idx += 1;
    }
    var decimals = idx >= 2 ? (value >= 100 ? 0 : 1) : 0;
    return value.toFixed(decimals) + " " + units[idx];
  }

  function formatTime(date) {
    var d = date instanceof Date ? date : new Date();
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    var ss = String(d.getSeconds()).padStart(2, "0");
    return hh + ":" + mm + ":" + ss;
  }

  function parseStrictInt(raw) {
    var s = String(raw == null ? "" : raw).trim();
    if (!/^\d+$/.test(s)) {
      return null;
    }
    var n = Number(s);
    if (!Number.isSafeInteger(n)) {
      return null;
    }
    return n;
  }

  function validateConfig(rawValues) {
    var errors = {};
    var parsed = {};
    var keys = ["RAM_MB", "CPUS", "NICE"];
    var valid = true;

    for (var i = 0; i < keys.length; i += 1) {
      var key = keys[i];
      var spec = CONFIG_LIMITS[key];
      var num = parseStrictInt(rawValues ? rawValues[key] : "");
      if (num === null) {
        errors[key] = spec.label + " must be a whole number from " + spec.min + " to " + spec.max + ".";
        valid = false;
      } else if (num < spec.min || num > spec.max) {
        errors[key] = spec.label + " must be between " + spec.min + " and " + spec.max + ".";
        valid = false;
      } else {
        parsed[key] = num;
      }
    }

    return { valid: valid, values: parsed, errors: errors };
  }

  function diagnoseStatus(status) {
    if (!status || typeof status !== "object" || typeof status.vm !== "object" || !status.vm ||
        typeof status.bluebubbles !== "object" || !status.bluebubbles) {
      return {
        state: "down",
        headline: "Status data is invalid",
        detail: "The console API returned an unexpected status response.",
        action: "Run ./status.sh --json in a terminal to inspect the output.",
        secondary: []
      };
    }

    var vm = status.vm;
    var bb = status.bluebubbles;
    var svc = status.service && typeof status.service === "object" ? status.service : {};
    var vnc = status.vnc && typeof status.vnc === "object" ? status.vnc : {};
    var exitCode = status.exit_code;
    var secondary = [];

    if (bb.private_api === true && bb.helper_connected === false) {
      secondary.push("Private API is enabled, but the helper is disconnected. Tapbacks, replies, and typing indicators require the helper.");
    }
    if (vnc.enabled === true) {
      secondary.push("VNC is currently enabled. Run ./vm.sh vnc off when remote display access is no longer needed.");
    }
    if (vm.running === true && svc.enabled === false) {
      secondary.push("The systemd service is disabled and will not start automatically after a host reboot.");
    }

    if (bb.installed === false) {
      return {
        state: "down",
        headline: "BlueBubbles is not installed",
        detail: vm.running
          ? "The VM is running, but BlueBubbles credentials were not found."
          : "The VM and BlueBubbles have not been installed yet.",
        action: "Run ./install.sh in a terminal to complete installation.",
        secondary: secondary
      };
    }

    if (vm.running === false) {
      var svcActive = svc.active === true ? "active" : "inactive";
      var svcEnabled = svc.enabled === true ? "enabled" : "disabled";
      return {
        state: "down",
        headline: "VM is stopped",
        detail: "The macOS guest is not running. The systemd service is " + svcActive + " and " + svcEnabled + ".",
        action: "Select Restart VM above, or run ./vm.sh start in a terminal.",
        secondary: secondary
      };
    }

    if (bb.reachable === false) {
      return {
        state: "down",
        headline: "BlueBubbles is not responding",
        detail: "The VM is running, but the BlueBubbles API did not answer ping.",
        action: "Wait a minute if the VM just booted, check Recent guest events below, or capture a guest screenshot.",
        secondary: secondary
      };
    }

    if (exitCode === 2 || bb.signed_in === false) {
      return {
        state: "attention",
        headline: "iMessage is not signed in",
        detail: "The VM and BlueBubbles are running, but no active iMessage account was detected.",
        action: "Run ./signin.sh in a terminal to sign into Apple ID and Messages on the guest.",
        secondary: secondary
      };
    }

    if (exitCode === 1 || bb.signed_in === null) {
      return {
        state: "down",
        headline: "BlueBubbles status is incomplete",
        detail: "BlueBubbles answered ping, but server info is unavailable or invalid.",
        action: "Check Recent guest events below, capture a screenshot, or restart the VM.",
        secondary: secondary
      };
    }

    return {
      state: "ready",
      headline: "Ready",
      detail: "The VM is running, BlueBubbles is reachable, and iMessage is signed in.",
      action: "",
      secondary: secondary
    };
  }

  function safeStorageGet(storage, key) {
    try {
      return storage ? storage.getItem(key) : null;
    } catch (_err) {
      return null;
    }
  }

  function safeStorageSet(storage, key, value) {
    try {
      if (storage) {
        storage.setItem(key, value);
      }
    } catch (_err) {
      // Ignore restricted storage errors.
    }
  }

  function safeStorageRemove(storage, key) {
    try {
      if (storage) {
        storage.removeItem(key);
      }
    } catch (_err) {
      // Ignore restricted storage errors.
    }
  }

  function createConsoleApp(env) {
    var win = env.window;
    var doc = env.document;
    var fetchFn = env.fetch;
    var sessionStore = env.sessionStorage;
    var localStore = env.localStorage;
    var locationObj = env.location;
    var historyObj = env.history;
    var setIntervalFn = env.setInterval;
    var clearIntervalFn = env.clearInterval;
    var AbortControllerCtor = env.AbortController || null;
    var createImageBitmapFn = env.createImageBitmap || null;
    var URLObj = env.URL || null;
    var nowFn = env.now || function () { return new Date(); };

    function byId(id) {
      return doc.getElementById(id);
    }

    var els = {
      lastUpdated: byId("last-updated"),
      btnRefresh: byId("btn-refresh"),
      btnPollToggle: byId("btn-poll-toggle"),
      btnRestart: byId("btn-restart"),
      btnTheme: byId("btn-theme"),
      btnLock: byId("btn-lock"),

      actionFeedback: byId("action-feedback"),
      errorBanner: byId("error-banner"),

      authSection: byId("auth-section"),
      authForm: byId("auth-form"),
      tokenInput: byId("token-input"),
      authError: byId("auth-error"),

      workspace: byId("console-workspace"),

      statusSummary: byId("status-summary"),
      statusHeadline: byId("status-headline"),
      statusDetail: byId("status-detail"),
      statusAction: byId("status-action"),
      secondaryDiagnostics: byId("secondary-diagnostics"),

      valVmState: byId("val-vm-state"),
      valVmPid: byId("val-vm-pid"),
      valVmUptime: byId("val-vm-uptime"),
      valVmRss: byId("val-vm-rss"),
      valVmCpu: byId("val-vm-cpu"),
      valDisk: byId("val-disk"),
      valService: byId("val-service"),
      valVnc: byId("val-vnc"),

      valBbInstalled: byId("val-bb-installed"),
      valBbReachable: byId("val-bb-reachable"),
      valBbSignedIn: byId("val-bb-signed-in"),
      valBbVersion: byId("val-bb-version"),
      valBbOs: byId("val-bb-os"),
      valBbPrivateApi: byId("val-bb-private-api"),
      valBbHelper: byId("val-bb-helper"),

      configForm: byId("config-form"),
      configDirtyNote: byId("config-dirty-note"),
      cfgRam: byId("cfg-ram"),
      cfgCpus: byId("cfg-cpus"),
      cfgNice: byId("cfg-nice"),
      cfgRamError: byId("cfg-ram-error"),
      cfgCpusError: byId("cfg-cpus-error"),
      cfgNiceError: byId("cfg-nice-error"),
      btnConfigSave: byId("btn-config-save"),
      btnConfigReset: byId("btn-config-reset"),
      btnConfigReload: byId("btn-config-reload"),
      configFeedback: byId("config-feedback"),

      btnShotCapture: byId("btn-shot-capture"),
      btnShotDownload: byId("btn-shot-download"),
      btnShotClear: byId("btn-shot-clear"),
      shotMeta: byId("shot-meta"),
      shotError: byId("shot-error"),
      shotFrame: byId("shot-frame"),
      shotCanvas: byId("shot-canvas"),
      shotImg: byId("shot-img"),

      logsMeta: byId("logs-meta"),
      logsFilter: byId("logs-filter"),
      btnLogsRefresh: byId("btn-logs-refresh"),
      btnLogsClearFilter: byId("btn-logs-clear-filter"),
      logsError: byId("logs-error"),
      logsOutput: byId("logs-output"),

      confirmDialog: byId("confirm-dialog"),
      confirmTitle: byId("confirm-title"),
      confirmBody: byId("confirm-body"),
      confirmDetails: byId("confirm-details"),
      btnConfirmCancel: byId("btn-confirm-cancel"),
      btnConfirmOk: byId("btn-confirm-ok")
    };

    var state = {
      token: "",
      sessionGen: 0,
      autoRefresh: true,
      pollTimer: null,
      theme: "auto",

      statusSeq: 0,
      statusInFlight: false,
      statusController: null,
      lastStatus: null,
      lastStatusAt: null,

      logsSeq: 0,
      logsInFlight: false,
      logsController: null,
      logLines: [],
      logsLoaded: false,

      configSeq: 0,
      configInFlight: false,
      configController: null,
      savedConfig: null,
      configDirty: false,

      savingConfig: false,
      saveController: null,
      restarting: false,
      restartController: null,
      capturingShot: false,
      shotSeq: 0,
      shotController: null,

      lastShotBlob: null,
      shotObjectUrl: null,

      pendingConfirm: null,
      returnFocusEl: null
    };

    function setText(el, text) {
      if (el) {
        el.textContent = text;
      }
    }

    function setHidden(el, hidden) {
      if (el) {
        el.hidden = Boolean(hidden);
      }
    }

    function showErrorBanner(message) {
      if (!message) {
        setText(els.errorBanner, "");
        setHidden(els.errorBanner, true);
        return;
      }
      setText(els.errorBanner, message);
      setHidden(els.errorBanner, false);
    }

    function showActionFeedback(message) {
      if (!message) {
        setText(els.actionFeedback, "");
        setHidden(els.actionFeedback, true);
        return;
      }
      setText(els.actionFeedback, message);
      setHidden(els.actionFeedback, false);
    }

    function showConfigFeedback(message) {
      if (!message) {
        setText(els.configFeedback, "");
        setHidden(els.configFeedback, true);
        return;
      }
      setText(els.configFeedback, message);
      setHidden(els.configFeedback, false);
    }

    function abortController(controller) {
      if (controller && typeof controller.abort === "function") {
        try {
          controller.abort();
        } catch (_err) {
          // Ignore abort errors.
        }
      }
    }

    function isAbortError(err) {
      return Boolean(err && err.name === "AbortError");
    }

    function stopPolling() {
      if (state.pollTimer !== null) {
        clearIntervalFn(state.pollTimer);
        state.pollTimer = null;
      }
    }

    function startPolling() {
      stopPolling();
      if (!state.token || !state.autoRefresh) {
        return;
      }
      state.pollTimer = setIntervalFn(function () {
        if (!state.token || !state.autoRefresh || doc.hidden || state.statusInFlight || state.restarting) {
          return;
        }
        refreshStatus({ manual: false });
      }, POLL_INTERVAL_MS);
    }

    function updatePollToggleUI() {
      if (!els.btnPollToggle) {
        return;
      }
      els.btnPollToggle.setAttribute("aria-pressed", state.autoRefresh ? "true" : "false");
      setText(els.btnPollToggle, state.autoRefresh ? "Auto-refresh: on" : "Auto-refresh: off");
    }

    function applyTheme(mode) {
      var normalized = mode === "dark" || mode === "light" ? mode : "auto";
      state.theme = normalized;
      if (doc.documentElement) {
        if (normalized === "auto") {
          doc.documentElement.removeAttribute("data-theme");
        } else {
          doc.documentElement.setAttribute("data-theme", normalized);
        }
      }
      setText(els.btnTheme, "Theme: " + normalized);
      safeStorageSet(localStore, THEME_STORAGE_KEY, normalized);
    }

    function cycleTheme() {
      var next = state.theme === "auto" ? "dark" : (state.theme === "dark" ? "light" : "auto");
      applyTheme(next);
    }

    function resetStatusDisplay() {
      if (els.statusSummary) {
        els.statusSummary.setAttribute("data-state", "loading");
      }
      setText(els.statusHeadline, "Loading status...");
      setText(els.statusDetail, "Fetching VM and BlueBubbles state.");
      setText(els.statusAction, "");
      setHidden(els.statusAction, true);
      setText(els.secondaryDiagnostics, "");
      setHidden(els.secondaryDiagnostics, true);

      setText(els.valVmState, "Loading");
      setText(els.valVmPid, "-");
      setText(els.valVmUptime, "-");
      setText(els.valVmRss, "-");
      setText(els.valVmCpu, "-");
      setText(els.valDisk, "-");
      setText(els.valService, "-");
      setText(els.valVnc, "-");

      setText(els.valBbInstalled, "Loading");
      setText(els.valBbReachable, "-");
      setText(els.valBbSignedIn, "-");
      setText(els.valBbVersion, "-");
      setText(els.valBbOs, "-");
      setText(els.valBbPrivateApi, "-");
      setText(els.valBbHelper, "-");
    }

    function clearScreenshot() {
      state.shotSeq += 1;
      abortController(state.shotController);
      state.shotController = null;
      state.capturingShot = false;
      if (els.btnShotCapture) {
        els.btnShotCapture.disabled = false;
        setText(els.btnShotCapture, "Capture screenshot");
      }
      if (state.shotObjectUrl && URLObj && typeof URLObj.revokeObjectURL === "function") {
        URLObj.revokeObjectURL(state.shotObjectUrl);
      }
      state.shotObjectUrl = null;
      state.lastShotBlob = null;
      if (els.shotCanvas && typeof els.shotCanvas.getContext === "function") {
        var ctx = els.shotCanvas.getContext("2d");
        if (ctx) {
          ctx.clearRect(0, 0, els.shotCanvas.width || 0, els.shotCanvas.height || 0);
        }
      }
      if (els.shotImg) {
        els.shotImg.removeAttribute("src");
      }
      setHidden(els.shotCanvas, true);
      setHidden(els.shotImg, true);
      setHidden(els.shotFrame, true);
      setHidden(els.btnShotDownload, true);
      setHidden(els.btnShotClear, true);
      setHidden(els.shotError, true);
      setText(els.shotError, "");
      setText(els.shotMeta, "No capture yet");
    }

    function showAuthGate(errorMessage) {
      state.sessionGen += 1;
      stopPolling();
      state.returnFocusEl = null;
      closeConfirmDialog();

      abortController(state.statusController);
      abortController(state.logsController);
      abortController(state.configController);
      abortController(state.saveController);
      abortController(state.restartController);
      abortController(state.shotController);
      state.statusController = null;
      state.logsController = null;
      state.configController = null;
      state.saveController = null;
      state.restartController = null;
      state.shotController = null;

      state.statusSeq += 1;
      state.logsSeq += 1;
      state.configSeq += 1;
      state.statusInFlight = false;
      state.logsInFlight = false;
      state.configInFlight = false;
      state.savingConfig = false;
      state.restarting = false;
      state.capturingShot = false;

      state.lastStatus = null;
      state.lastStatusAt = null;
      state.logLines = [];
      state.logsLoaded = false;
      state.savedConfig = null;
      state.configDirty = false;
      state.token = "";
      safeStorageRemove(sessionStore, TOKEN_STORAGE_KEY);

      if (els.btnRefresh) {
        els.btnRefresh.disabled = false;
      }
      if (els.btnLogsRefresh) {
        els.btnLogsRefresh.disabled = false;
      }
      if (els.btnConfigReload) {
        els.btnConfigReload.disabled = false;
      }
      if (els.btnConfigSave) {
        setText(els.btnConfigSave, "Save configuration");
      }
      if (els.btnRestart) {
        els.btnRestart.disabled = false;
        setText(els.btnRestart, "Restart VM");
      }

      resetStatusDisplay();
      writeConfigInputs(null);
      clearConfigFieldErrors();
      syncConfigDirtyState();
      if (els.logsFilter) {
        els.logsFilter.value = "";
      }
      setHidden(els.btnLogsClearFilter, true);
      setText(els.logsError, "");
      setHidden(els.logsError, true);
      setText(els.logsOutput, "Loading events...");
      setText(els.logsMeta, "Not loaded");
      clearScreenshot();
      showErrorBanner("");
      showActionFeedback("");
      showConfigFeedback("");

      setHidden(els.workspace, true);
      setHidden(els.authSection, false);
      setHidden(els.btnRefresh, true);
      setHidden(els.btnPollToggle, true);
      setHidden(els.btnRestart, true);
      setHidden(els.btnLock, true);
      setText(els.lastUpdated, "Signed out");

      if (errorMessage) {
        setText(els.authError, errorMessage);
        setHidden(els.authError, false);
        if (els.tokenInput) {
          els.tokenInput.setAttribute("aria-invalid", "true");
        }
      } else {
        setText(els.authError, "");
        setHidden(els.authError, true);
        if (els.tokenInput) {
          els.tokenInput.removeAttribute("aria-invalid");
        }
      }

      if (els.tokenInput && typeof els.tokenInput.focus === "function") {
        els.tokenInput.focus();
      }
    }

    function showWorkspace() {
      setHidden(els.authSection, true);
      setHidden(els.workspace, false);
      setHidden(els.btnRefresh, false);
      setHidden(els.btnPollToggle, false);
      setHidden(els.btnRestart, false);
      setHidden(els.btnLock, false);
      updatePollToggleUI();
    }

    async function readJsonSafe(response) {
      try {
        return await response.json();
      } catch (_err) {
        return null;
      }
    }

    async function apiRequest(path, options) {
      var opts = options || {};
      var method = opts.method || "GET";
      var expectBinary = Boolean(opts.binary);
      var headers = {
        "Authorization": "Bearer " + state.token
      };

      if (expectBinary) {
        headers["Accept"] = "image/png, application/json";
      } else {
        headers["Accept"] = "application/json";
      }

      var body;
      if (opts.json !== undefined) {
        headers["Content-Type"] = "application/json";
        body = JSON.stringify(opts.json);
      }

      var fetchOpts = {
        method: method,
        headers: headers,
        cache: "no-store"
      };
      if (body !== undefined) {
        fetchOpts.body = body;
      }
      if (opts.signal) {
        fetchOpts.signal = opts.signal;
      }

      var reqGen = state.sessionGen;
      var response = await fetchFn(path, fetchOpts);

      if (reqGen !== state.sessionGen) {
        var staleErr = new Error("Session changed");
        staleErr.name = "AbortError";
        throw staleErr;
      }

      if (response.status === 401 || response.status === 403) {
        showAuthGate("Session token was rejected. Paste the current token from ./web.sh.");
        var authErr = new Error("Authentication required");
        authErr.authFailed = true;
        throw authErr;
      }

      if (!response.ok) {
        var errBody = await readJsonSafe(response);
        var errMsg = errBody && typeof errBody.error === "string" && errBody.error.trim()
          ? errBody.error.trim()
          : ("Request failed (HTTP " + response.status + ").");
        var httpErr = new Error(errMsg);
        httpErr.status = response.status;
        throw httpErr;
      }

      if (expectBinary) {
        var ct = response.headers && typeof response.headers.get === "function"
          ? String(response.headers.get("content-type") || "").toLowerCase()
          : "";
        if (ct.indexOf("application/json") !== -1) {
          var jsonPayload = await readJsonSafe(response);
          var apiMsg = jsonPayload && typeof jsonPayload.error === "string"
            ? jsonPayload.error
            : "Unexpected JSON response instead of PNG image.";
          throw new Error(apiMsg);
        }
        return await response.blob();
      }

      var data = await readJsonSafe(response);
      if (data === null) {
        throw new Error("Server returned invalid JSON.");
      }
      return data;
    }

    function renderStatus(status) {
      var diag = diagnoseStatus(status);

      if (els.statusSummary) {
        els.statusSummary.setAttribute("data-state", diag.state);
      }
      setText(els.statusHeadline, diag.headline);
      setText(els.statusDetail, diag.detail);
      if (diag.action) {
        setText(els.statusAction, diag.action);
        setHidden(els.statusAction, false);
      } else {
        setText(els.statusAction, "");
        setHidden(els.statusAction, true);
      }

      if (diag.secondary.length > 0) {
        setText(els.secondaryDiagnostics, diag.secondary.join(" "));
        setHidden(els.secondaryDiagnostics, false);
      } else {
        setText(els.secondaryDiagnostics, "");
        setHidden(els.secondaryDiagnostics, true);
      }

      var vm = status && status.vm ? status.vm : {};
      var disk = status && status.disk ? status.disk : {};
      var svc = status && status.service ? status.service : {};
      var bb = status && status.bluebubbles ? status.bluebubbles : {};
      var vnc = status && status.vnc ? status.vnc : {};

      setText(els.valVmState, vm.running === true ? "Running" : (vm.running === false ? "Stopped" : "Unknown"));
      setText(els.valVmPid, typeof vm.pid === "number" ? String(vm.pid) : "-");
      setText(els.valVmUptime, vm.uptime ? String(vm.uptime) : "-");
      setText(els.valVmRss, typeof vm.rss_mb === "number" ? (vm.rss_mb + " MB") : "-");

      if (typeof vm.cpu_percent === "number" && Number.isFinite(vm.cpu_percent)) {
        var sampleSuffix = vm.cpu_sample ? " (" + vm.cpu_sample + ")" : "";
        setText(els.valVmCpu, vm.cpu_percent.toFixed(1) + "%" + sampleSuffix);
      } else {
        setText(els.valVmCpu, "-");
      }

      if (typeof disk.overlay_bytes === "number" && typeof disk.base_bytes === "number") {
        setText(els.valDisk, "Overlay " + formatBytes(disk.overlay_bytes) + ", base " + formatBytes(disk.base_bytes));
      } else if (typeof disk.overlay_bytes === "number") {
        setText(els.valDisk, formatBytes(disk.overlay_bytes));
      } else if (typeof disk.base_bytes === "number") {
        setText(els.valDisk, "Base " + formatBytes(disk.base_bytes));
      } else {
        setText(els.valDisk, "-");
      }

      if (typeof svc.active === "boolean" || typeof svc.enabled === "boolean") {
        var activeStr = svc.active === true ? "Active" : "Inactive";
        var enabledStr = svc.enabled === true ? "enabled" : "disabled";
        setText(els.valService, activeStr + ", " + enabledStr);
      } else {
        setText(els.valService, "-");
      }

      if (vnc.enabled === true) {
        setText(els.valVnc, "Enabled");
      } else if (vnc.enabled === false) {
        setText(els.valVnc, "Off");
      } else {
        setText(els.valVnc, "Unknown");
      }

      setText(els.valBbInstalled, bb.installed === true ? "Yes" : (bb.installed === false ? "No" : "Unknown"));
      setText(els.valBbReachable, bb.reachable === true ? "Yes" : (bb.reachable === false ? "No" : "Unknown"));

      if (bb.signed_in === true) {
        setText(els.valBbSignedIn, "Signed in");
      } else if (bb.signed_in === false) {
        setText(els.valBbSignedIn, "Not signed in");
      } else {
        setText(els.valBbSignedIn, "Unknown");
      }

      setText(els.valBbVersion, bb.version ? String(bb.version) : "-");
      setText(els.valBbOs, bb.os_version ? ("macOS " + bb.os_version) : "-");

      if (bb.private_api === true) {
        setText(els.valBbPrivateApi, "On");
      } else if (bb.private_api === false) {
        setText(els.valBbPrivateApi, "Off");
      } else {
        setText(els.valBbPrivateApi, "Unknown");
      }

      if (bb.helper_connected === true) {
        setText(els.valBbHelper, "Connected");
      } else if (bb.helper_connected === false) {
        setText(els.valBbHelper, "Disconnected");
      } else {
        setText(els.valBbHelper, "-");
      }
    }

    async function refreshStatus(options) {
      var opts = options || {};
      if (!state.token) {
        return null;
      }
      if (!opts.manual && state.statusInFlight) {
        return null;
      }
      if (opts.manual && state.statusController) {
        abortController(state.statusController);
      }

      var gen = state.sessionGen;
      var seq = ++state.statusSeq;
      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.statusController = controller;
      state.statusInFlight = true;
      if (els.btnRefresh) {
        els.btnRefresh.disabled = true;
      }

      try {
        var data = await apiRequest("/api/status", {
          method: "GET",
          signal: controller ? controller.signal : undefined
        });

        if (gen !== state.sessionGen || seq !== state.statusSeq || !state.token) {
          return null;
        }

        state.lastStatus = data;
        state.lastStatusAt = nowFn();
        showErrorBanner("");
        renderStatus(data);
        setText(els.lastUpdated, "Updated " + formatTime(state.lastStatusAt));
        return data;
      } catch (err) {
        if (isAbortError(err) || err.authFailed || gen !== state.sessionGen || seq !== state.statusSeq) {
          return null;
        }
        showErrorBanner("Could not refresh status: " + err.message);
        if (state.lastStatusAt) {
          setText(els.lastUpdated, "Last updated " + formatTime(state.lastStatusAt) + " (stale)");
        } else {
          setText(els.lastUpdated, "Status unavailable");
          if (els.statusSummary) {
            els.statusSummary.setAttribute("data-state", "down");
          }
          setText(els.statusHeadline, "Console API unreachable");
          setText(els.statusDetail, err.message);
          setHidden(els.statusAction, true);
        }
        return null;
      } finally {
        if (gen === state.sessionGen && seq === state.statusSeq) {
          state.statusInFlight = false;
          state.statusController = null;
          if (els.btnRefresh) {
            els.btnRefresh.disabled = false;
          }
        }
      }
    }

    function renderLogs() {
      var filterVal = els.logsFilter ? String(els.logsFilter.value || "") : "";
      var needle = filterVal.trim().toLowerCase();
      setHidden(els.btnLogsClearFilter, !needle);

      if (!state.logsLoaded) {
        setText(els.logsOutput, "Loading events...");
        return;
      }

      var total = state.logLines.length;
      if (total === 0) {
        setText(els.logsOutput, "No recent guest events reported.");
        setText(els.logsMeta, "0 lines");
        return;
      }

      var visible = needle
        ? state.logLines.filter(function (line) { return String(line).toLowerCase().indexOf(needle) !== -1; })
        : state.logLines;

      if (visible.length === 0) {
        setText(els.logsOutput, "No events match the current filter.");
      } else {
        setText(els.logsOutput, visible.join("\n"));
      }

      if (needle) {
        setText(els.logsMeta, visible.length + " of " + total + " lines");
      } else {
        setText(els.logsMeta, total + (total === 1 ? " line" : " lines"));
      }
    }

    async function refreshLogs(options) {
      var opts = options || {};
      if (!state.token) {
        return null;
      }
      if (!opts.manual && state.logsInFlight) {
        return null;
      }
      if (opts.manual && state.logsController) {
        abortController(state.logsController);
      }

      var gen = state.sessionGen;
      var seq = ++state.logsSeq;
      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.logsController = controller;
      state.logsInFlight = true;
      if (els.btnLogsRefresh) {
        els.btnLogsRefresh.disabled = true;
      }

      try {
        var data = await apiRequest("/api/logs", {
          method: "GET",
          signal: controller ? controller.signal : undefined
        });
        if (gen !== state.sessionGen || seq !== state.logsSeq || !state.token) {
          return null;
        }
        if (!Array.isArray(data.lines)) {
          throw new Error("Logs response is missing a lines list.");
        }
        state.logLines = data.lines.map(function (line) { return String(line); });
        state.logsLoaded = true;
        setText(els.logsError, "");
        setHidden(els.logsError, true);
        renderLogs();
        return state.logLines;
      } catch (err) {
        if (isAbortError(err) || err.authFailed || gen !== state.sessionGen || seq !== state.logsSeq) {
          return null;
        }
        setText(els.logsError, "Could not load guest events: " + err.message);
        setHidden(els.logsError, false);
        if (!state.logsLoaded) {
          setText(els.logsOutput, "Guest events unavailable.");
          setText(els.logsMeta, "Unavailable");
        } else if (els.logsMeta && String(els.logsMeta.textContent || "").indexOf("(stale)") === -1) {
          setText(els.logsMeta, String(els.logsMeta.textContent || "") + " (stale)");
        }
        return null;
      } finally {
        if (gen === state.sessionGen && seq === state.logsSeq) {
          state.logsInFlight = false;
          state.logsController = null;
          if (els.btnLogsRefresh) {
            els.btnLogsRefresh.disabled = false;
          }
        }
      }
    }

    function readConfigInputs() {
      return {
        RAM_MB: els.cfgRam ? els.cfgRam.value : "",
        CPUS: els.cfgCpus ? els.cfgCpus.value : "",
        NICE: els.cfgNice ? els.cfgNice.value : ""
      };
    }

    function writeConfigInputs(cfg) {
      if (els.cfgRam) {
        els.cfgRam.value = cfg && cfg.RAM_MB != null ? String(cfg.RAM_MB) : "";
      }
      if (els.cfgCpus) {
        els.cfgCpus.value = cfg && cfg.CPUS != null ? String(cfg.CPUS) : "";
      }
      if (els.cfgNice) {
        els.cfgNice.value = cfg && cfg.NICE != null ? String(cfg.NICE) : "";
      }
    }

    function clearConfigFieldErrors() {
      var pairs = [
        [els.cfgRam, els.cfgRamError],
        [els.cfgCpus, els.cfgCpusError],
        [els.cfgNice, els.cfgNiceError]
      ];
      for (var i = 0; i < pairs.length; i += 1) {
        if (pairs[i][0]) {
          pairs[i][0].removeAttribute("aria-invalid");
        }
        if (pairs[i][1]) {
          setText(pairs[i][1], "");
          setHidden(pairs[i][1], true);
        }
      }
    }

    function showConfigFieldErrors(errors) {
      var map = {
        RAM_MB: [els.cfgRam, els.cfgRamError],
        CPUS: [els.cfgCpus, els.cfgCpusError],
        NICE: [els.cfgNice, els.cfgNiceError]
      };
      var firstInvalid = null;
      var keys = ["RAM_MB", "CPUS", "NICE"];

      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        var pair = map[key];
        var msg = errors[key];
        if (msg) {
          if (pair[0]) {
            pair[0].setAttribute("aria-invalid", "true");
            if (!firstInvalid) {
              firstInvalid = pair[0];
            }
          }
          if (pair[1]) {
            setText(pair[1], msg);
            setHidden(pair[1], false);
          }
        } else {
          if (pair[0]) {
            pair[0].removeAttribute("aria-invalid");
          }
          if (pair[1]) {
            setText(pair[1], "");
            setHidden(pair[1], true);
          }
        }
      }

      if (firstInvalid && typeof firstInvalid.focus === "function") {
        firstInvalid.focus();
      }
    }

    function syncConfigDirtyState() {
      var cur = readConfigInputs();
      var dirty = false;
      if (state.savedConfig) {
        dirty = (
          String(cur.RAM_MB).trim() !== String(state.savedConfig.RAM_MB) ||
          String(cur.CPUS).trim() !== String(state.savedConfig.CPUS) ||
          String(cur.NICE).trim() !== String(state.savedConfig.NICE)
        );
      } else {
        dirty = Boolean(String(cur.RAM_MB).trim() || String(cur.CPUS).trim() || String(cur.NICE).trim());
      }
      state.configDirty = dirty;
      setHidden(els.configDirtyNote, !dirty);
      if (els.btnConfigSave) {
        els.btnConfigSave.disabled = state.savingConfig || !dirty;
      }
      if (els.btnConfigReset) {
        els.btnConfigReset.disabled = state.savingConfig || !dirty || !state.savedConfig;
      }
    }

    async function refreshConfig(options) {
      var opts = options || {};
      if (!state.token || state.savingConfig) {
        return null;
      }
      if (state.configInFlight && !opts.manual) {
        return null;
      }
      if (opts.manual && state.configController) {
        abortController(state.configController);
      }

      var gen = state.sessionGen;
      var seq = ++state.configSeq;
      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.configController = controller;
      state.configInFlight = true;
      if (els.btnConfigReload) {
        els.btnConfigReload.disabled = true;
      }

      try {
        var data = await apiRequest("/api/config", {
          method: "GET",
          signal: controller ? controller.signal : undefined
        });
        if (gen !== state.sessionGen || seq !== state.configSeq || state.savingConfig || !state.token) {
          return null;
        }
        var checked = validateConfig(data);
        if (!checked.valid) {
          throw new Error("Server returned unexpected configuration values.");
        }
        var wasDirty = state.configDirty;
        state.savedConfig = checked.values;

        if (!wasDirty) {
          writeConfigInputs(checked.values);
          clearConfigFieldErrors();
          if (opts.manual) {
            showConfigFeedback("Reloaded configuration from server.");
          }
          syncConfigDirtyState();
        } else {
          syncConfigDirtyState();
          if (!state.configDirty) {
            writeConfigInputs(checked.values);
            clearConfigFieldErrors();
            if (opts.manual) {
              showConfigFeedback("Reloaded server values; they match your current edits.");
            }
          } else if (opts.manual) {
            showConfigFeedback("Reloaded server values. Your unsaved edits were kept; select Reset to discard them.");
          }
        }
        return checked.values;
      } catch (err) {
        if (isAbortError(err) || err.authFailed || gen !== state.sessionGen || seq !== state.configSeq) {
          return null;
        }
        showConfigFeedback("Could not load configuration: " + err.message);
        return null;
      } finally {
        if (gen === state.sessionGen && seq === state.configSeq) {
          state.configInFlight = false;
          state.configController = null;
          if (els.btnConfigReload) {
            els.btnConfigReload.disabled = state.savingConfig;
          }
        }
      }
    }

    function closeConfirmDialog() {
      state.pendingConfirm = null;
      if (els.confirmDialog) {
        if (typeof els.confirmDialog.close === "function" && els.confirmDialog.open) {
          els.confirmDialog.close();
        } else {
          els.confirmDialog.removeAttribute("open");
        }
      }
      if (state.returnFocusEl && typeof state.returnFocusEl.focus === "function") {
        state.returnFocusEl.focus();
      }
      state.returnFocusEl = null;
    }

    function openConfirmDialog(spec) {
      if (!els.confirmDialog) {
        return;
      }
      state.returnFocusEl = doc.activeElement || null;
      state.pendingConfirm = spec.onConfirm;

      setText(els.confirmTitle, spec.title);
      setText(els.confirmBody, spec.body);
      if (spec.details) {
        setText(els.confirmDetails, spec.details);
        setHidden(els.confirmDetails, false);
      } else {
        setText(els.confirmDetails, "");
        setHidden(els.confirmDetails, true);
      }
      setText(els.btnConfirmOk, spec.confirmLabel || "Confirm");
      if (els.btnConfirmOk) {
        els.btnConfirmOk.disabled = false;
      }

      if (typeof els.confirmDialog.showModal === "function") {
        if (!els.confirmDialog.open) {
          els.confirmDialog.showModal();
        }
      } else {
        els.confirmDialog.setAttribute("open", "");
      }

      if (els.btnConfirmCancel && typeof els.btnConfirmCancel.focus === "function") {
        els.btnConfirmCancel.focus();
      }
    }

    async function executeSaveConfig(values) {
      if (state.savingConfig || !state.token) {
        return;
      }
      var gen = state.sessionGen;
      state.configSeq += 1;
      abortController(state.configController);
      state.configController = null;
      state.configInFlight = false;

      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.saveController = controller;
      state.savingConfig = true;
      if (els.btnConfigSave) {
        els.btnConfigSave.disabled = true;
        setText(els.btnConfigSave, "Saving...");
      }
      if (els.btnConfigReset) {
        els.btnConfigReset.disabled = true;
      }
      if (els.btnConfigReload) {
        els.btnConfigReload.disabled = true;
      }
      showConfigFeedback("");

      try {
        var data = await apiRequest("/api/config", {
          method: "POST",
          json: {
            RAM_MB: values.RAM_MB,
            CPUS: values.CPUS,
            NICE: values.NICE
          },
          signal: controller ? controller.signal : undefined
        });
        if (gen !== state.sessionGen || !state.token) {
          return;
        }
        state.savedConfig = {
          RAM_MB: values.RAM_MB,
          CPUS: values.CPUS,
          NICE: values.NICE
        };
        var cur = readConfigInputs();
        var matchesSubmitted = (
          String(cur.RAM_MB).trim() === String(values.RAM_MB) &&
          String(cur.CPUS).trim() === String(values.CPUS) &&
          String(cur.NICE).trim() === String(values.NICE)
        );
        if (matchesSubmitted) {
          writeConfigInputs(state.savedConfig);
          clearConfigFieldErrors();
        }
        var msg = data && typeof data.message === "string" && data.message.trim()
          ? data.message.trim()
          : "Configuration saved. Run ./vm.sh apply-config in a terminal to activate.";
        if (!matchesSubmitted) {
          msg += " Your newer edits are still unsaved.";
        }
        showConfigFeedback(msg);
      } catch (err) {
        if (!isAbortError(err) && !err.authFailed && gen === state.sessionGen) {
          showConfigFeedback("Save failed: " + err.message);
        }
      } finally {
        if (gen === state.sessionGen) {
          state.savingConfig = false;
          state.saveController = null;
          if (els.btnConfigSave) {
            setText(els.btnConfigSave, "Save configuration");
          }
          if (els.btnConfigReload) {
            els.btnConfigReload.disabled = state.configInFlight;
          }
          syncConfigDirtyState();
        }
      }
    }

    function requestSaveConfig() {
      if (state.savingConfig || !state.token) {
        return;
      }
      if (state.savedConfig && !state.configDirty) {
        return;
      }
      var result = validateConfig(readConfigInputs());
      if (!result.valid) {
        showConfigFieldErrors(result.errors);
        return;
      }
      clearConfigFieldErrors();

      var lines = [];
      var keys = ["RAM_MB", "CPUS", "NICE"];
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        var prev = state.savedConfig ? state.savedConfig[key] : "-";
        var next = result.values[key];
        lines.push(key + ": " + prev + " -> " + next);
      }

      openConfirmDialog({
        title: "Save configuration",
        body: "Write these values to box.conf. Changes do not take effect until you run ./vm.sh apply-config in a terminal.",
        details: lines.join("\n"),
        confirmLabel: "Save configuration",
        onConfirm: function () {
          executeSaveConfig(result.values);
        }
      });
    }

    async function executeRestartVm() {
      if (state.restarting || !state.token) {
        return;
      }
      var gen = state.sessionGen;
      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.restartController = controller;
      state.restarting = true;
      if (els.btnRestart) {
        els.btnRestart.disabled = true;
        setText(els.btnRestart, "Restarting...");
      }
      showErrorBanner("");
      showActionFeedback("Restarting VM...");

      try {
        var data = await apiRequest("/api/restart", {
          method: "POST",
          json: {},
          signal: controller ? controller.signal : undefined
        });
        if (gen !== state.sessionGen || !state.token) {
          return;
        }
        var msg = data && typeof data.message === "string" && data.message.trim()
          ? data.message.trim()
          : "VM restart requested.";
        showActionFeedback(msg);
        await refreshStatus({ manual: true });
      } catch (err) {
        if (!isAbortError(err) && !err.authFailed && gen === state.sessionGen) {
          showActionFeedback("");
          showErrorBanner("VM restart failed: " + err.message);
        }
      } finally {
        if (gen === state.sessionGen) {
          state.restarting = false;
          state.restartController = null;
          if (els.btnRestart) {
            els.btnRestart.disabled = false;
            setText(els.btnRestart, "Restart VM");
          }
        }
      }
    }

    function requestRestartVm() {
      if (state.restarting || !state.token) {
        return;
      }
      openConfirmDialog({
        title: "Restart VM",
        body: "Restart the macOS VM now. BlueBubbles and iMessage will briefly disconnect while the guest reboots.",
        details: "",
        confirmLabel: "Restart VM",
        onConfirm: function () {
          executeRestartVm();
        }
      });
    }

    async function captureScreenshot() {
      if (state.capturingShot || !state.token) {
        return;
      }
      var gen = state.sessionGen;
      var seq = ++state.shotSeq;
      var controller = AbortControllerCtor ? new AbortControllerCtor() : null;
      state.shotController = controller;
      state.capturingShot = true;
      if (els.btnShotCapture) {
        els.btnShotCapture.disabled = true;
        setText(els.btnShotCapture, "Capturing...");
      }
      setText(els.shotError, "");
      setHidden(els.shotError, true);

      try {
        var blob = await apiRequest("/api/shot", {
          method: "POST",
          json: {},
          binary: true,
          signal: controller ? controller.signal : undefined
        });
        if (gen !== state.sessionGen || seq !== state.shotSeq || !state.token) {
          return;
        }
        if (!blob || blob.size === 0) {
          throw new Error("Server returned an empty image.");
        }

        var capturedAt = formatTime(nowFn());
        var renderedCanvas = false;

        if (typeof createImageBitmapFn === "function" && els.shotCanvas && typeof els.shotCanvas.getContext === "function") {
          var bitmap = await createImageBitmapFn(blob);
          try {
            if (gen !== state.sessionGen || seq !== state.shotSeq || !state.token) {
              return;
            }
            els.shotCanvas.width = bitmap.width;
            els.shotCanvas.height = bitmap.height;
            var ctx = els.shotCanvas.getContext("2d");
            if (ctx) {
              ctx.drawImage(bitmap, 0, 0);
              els.shotCanvas.setAttribute(
                "aria-label",
                "Guest VM screenshot captured at " + capturedAt + ", " + bitmap.width + " by " + bitmap.height + " pixels"
              );
              setHidden(els.shotCanvas, false);
              setHidden(els.shotImg, true);
              setText(els.shotMeta, "Captured at " + capturedAt + " (" + bitmap.width + "x" + bitmap.height + ")");
              renderedCanvas = true;
            }
          } finally {
            if (bitmap && typeof bitmap.close === "function") {
              bitmap.close();
            }
          }
        }

        if (!renderedCanvas) {
          if (!URLObj || typeof URLObj.createObjectURL !== "function") {
            throw new Error("Browser cannot render PNG image.");
          }
          if (state.shotObjectUrl && typeof URLObj.revokeObjectURL === "function") {
            URLObj.revokeObjectURL(state.shotObjectUrl);
          }
          state.shotObjectUrl = URLObj.createObjectURL(blob);
          if (els.shotImg) {
            els.shotImg.src = state.shotObjectUrl;
            els.shotImg.alt = "Guest VM screenshot captured at " + capturedAt;
            setHidden(els.shotImg, false);
          }
          setHidden(els.shotCanvas, true);
          setText(els.shotMeta, "Captured at " + capturedAt);
        }

        state.lastShotBlob = blob;
        setHidden(els.shotFrame, false);
        setHidden(els.btnShotDownload, false);
        setHidden(els.btnShotClear, false);
      } catch (err) {
        if (!isAbortError(err) && !err.authFailed && gen === state.sessionGen && seq === state.shotSeq) {
          setText(els.shotError, "Screenshot failed: " + err.message);
          setHidden(els.shotError, false);
        }
      } finally {
        if (gen === state.sessionGen && seq === state.shotSeq) {
          state.capturingShot = false;
          state.shotController = null;
          if (els.btnShotCapture) {
            els.btnShotCapture.disabled = false;
            setText(els.btnShotCapture, "Capture screenshot");
          }
        }
      }
    }

    function downloadScreenshot() {
      if (!state.lastShotBlob || !URLObj || typeof URLObj.createObjectURL !== "function") {
        return;
      }
      var dlUrl = URLObj.createObjectURL(state.lastShotBlob);
      var link = doc.createElement("a");
      link.href = dlUrl;
      link.download = "imessage-box-screenshot.png";
      doc.body.appendChild(link);
      link.click();
      doc.body.removeChild(link);
      if (typeof URLObj.revokeObjectURL === "function") {
        if (typeof win.setTimeout === "function") {
          win.setTimeout(function () { URLObj.revokeObjectURL(dlUrl); }, 1000);
        } else {
          URLObj.revokeObjectURL(dlUrl);
        }
      }
    }

    function activateToken(rawToken) {
      var token = String(rawToken || "").trim();
      if (!token) {
        showAuthGate("Enter the session token printed by ./web.sh.");
        return false;
      }
      state.sessionGen += 1;
      state.token = token;
      safeStorageSet(sessionStore, TOKEN_STORAGE_KEY, token);
      showWorkspace();
      refreshStatus({ manual: true });
      refreshConfig({ manual: false });
      refreshLogs({ manual: false });
      startPolling();
      return true;
    }

    function bindEvents() {
      if (els.authForm) {
        els.authForm.addEventListener("submit", function (event) {
          event.preventDefault();
          var entered = els.tokenInput ? els.tokenInput.value.trim() : "";
          if (!entered) {
            setText(els.authError, "Enter the session token printed by ./web.sh.");
            setHidden(els.authError, false);
            if (els.tokenInput) {
              els.tokenInput.setAttribute("aria-invalid", "true");
              els.tokenInput.focus();
            }
            return;
          }
          if (els.tokenInput) {
            els.tokenInput.value = "";
            els.tokenInput.removeAttribute("aria-invalid");
          }
          setText(els.authError, "");
          setHidden(els.authError, true);
          activateToken(entered);
        });
      }

      if (els.btnRefresh) {
        els.btnRefresh.addEventListener("click", function () {
          refreshStatus({ manual: true });
        });
      }

      if (els.btnPollToggle) {
        els.btnPollToggle.addEventListener("click", function () {
          state.autoRefresh = !state.autoRefresh;
          updatePollToggleUI();
          if (state.autoRefresh) {
            startPolling();
          } else {
            stopPolling();
          }
        });
      }

      if (els.btnRestart) {
        els.btnRestart.addEventListener("click", function () {
          requestRestartVm();
        });
      }

      if (els.btnTheme) {
        els.btnTheme.addEventListener("click", function () {
          cycleTheme();
        });
      }

      if (els.btnLock) {
        els.btnLock.addEventListener("click", function () {
          showAuthGate("");
        });
      }

      var cfgInputs = [els.cfgRam, els.cfgCpus, els.cfgNice];
      for (var i = 0; i < cfgInputs.length; i += 1) {
        if (cfgInputs[i]) {
          cfgInputs[i].addEventListener("input", function () {
            syncConfigDirtyState();
          });
        }
      }

      if (els.configForm) {
        els.configForm.addEventListener("submit", function (event) {
          event.preventDefault();
          requestSaveConfig();
        });
      }

      if (els.btnConfigReset) {
        els.btnConfigReset.addEventListener("click", function () {
          if (state.savedConfig) {
            writeConfigInputs(state.savedConfig);
            clearConfigFieldErrors();
            showConfigFeedback("");
            syncConfigDirtyState();
          }
        });
      }

      if (els.btnConfigReload) {
        els.btnConfigReload.addEventListener("click", function () {
          refreshConfig({ manual: true });
        });
      }

      if (els.btnShotCapture) {
        els.btnShotCapture.addEventListener("click", function () {
          captureScreenshot();
        });
      }

      if (els.btnShotDownload) {
        els.btnShotDownload.addEventListener("click", function () {
          downloadScreenshot();
        });
      }

      if (els.btnShotClear) {
        els.btnShotClear.addEventListener("click", function () {
          clearScreenshot();
        });
      }

      if (els.btnLogsRefresh) {
        els.btnLogsRefresh.addEventListener("click", function () {
          refreshLogs({ manual: true });
        });
      }

      if (els.logsFilter) {
        els.logsFilter.addEventListener("input", function () {
          renderLogs();
        });
      }

      if (els.btnLogsClearFilter) {
        els.btnLogsClearFilter.addEventListener("click", function () {
          if (els.logsFilter) {
            els.logsFilter.value = "";
            els.logsFilter.focus();
          }
          renderLogs();
        });
      }

      if (els.btnConfirmCancel) {
        els.btnConfirmCancel.addEventListener("click", function () {
          closeConfirmDialog();
        });
      }

      if (els.btnConfirmOk) {
        els.btnConfirmOk.addEventListener("click", function () {
          var cb = state.pendingConfirm;
          closeConfirmDialog();
          if (typeof cb === "function") {
            cb();
          }
        });
      }

      if (els.confirmDialog) {
        els.confirmDialog.addEventListener("cancel", function (event) {
          event.preventDefault();
          closeConfirmDialog();
        });
        els.confirmDialog.addEventListener("keydown", function (event) {
          if (event.key === "Escape") {
            event.preventDefault();
            closeConfirmDialog();
          }
        });
      }

      if (typeof doc.addEventListener === "function") {
        doc.addEventListener("visibilitychange", function () {
          if (!doc.hidden && state.token && state.autoRefresh && !state.statusInFlight && !state.restarting) {
            refreshStatus({ manual: false });
          }
        });
      }
    }

    function init() {
      var savedTheme = safeStorageGet(localStore, THEME_STORAGE_KEY) || "auto";
      applyTheme(savedTheme);
      bindEvents();

      var hashToken = extractHashToken(locationObj ? locationObj.hash : "");
      if (hashToken) {
        if (historyObj && typeof historyObj.replaceState === "function") {
          var cleanUrl = (locationObj.pathname || "/") + (locationObj.search || "");
          historyObj.replaceState(null, "", cleanUrl);
        }
        activateToken(hashToken);
        return;
      }

      var storedToken = safeStorageGet(sessionStore, TOKEN_STORAGE_KEY) || "";
      if (storedToken.trim()) {
        activateToken(storedToken.trim());
        return;
      }

      showAuthGate("");
    }

    return {
      init: init,
      state: state,
      refreshStatus: refreshStatus,
      refreshLogs: refreshLogs,
      refreshConfig: refreshConfig,
      requestSaveConfig: requestSaveConfig,
      requestRestartVm: requestRestartVm,
      captureScreenshot: captureScreenshot,
      showAuthGate: showAuthGate,
      stopPolling: stopPolling
    };
  }

  var api = {
    extractHashToken: extractHashToken,
    formatBytes: formatBytes,
    validateConfig: validateConfig,
    diagnoseStatus: diagnoseStatus,
    createConsoleApp: createConsoleApp
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
    return;
  }

  function boot() {
    var app = createConsoleApp({
      window: globalScope,
      document: globalScope.document,
      fetch: globalScope.fetch.bind(globalScope),
      sessionStorage: globalScope.sessionStorage,
      localStorage: globalScope.localStorage,
      location: globalScope.location,
      history: globalScope.history,
      setInterval: globalScope.setInterval.bind(globalScope),
      clearInterval: globalScope.clearInterval.bind(globalScope),
      AbortController: globalScope.AbortController,
      createImageBitmap: globalScope.createImageBitmap ? globalScope.createImageBitmap.bind(globalScope) : null,
      URL: globalScope.URL
    });
    app.init();
  }

  if (globalScope.document) {
    if (globalScope.document.readyState === "loading") {
      globalScope.document.addEventListener("DOMContentLoaded", boot);
    } else {
      boot();
    }
  }
})(typeof window !== "undefined" ? window : globalThis);
