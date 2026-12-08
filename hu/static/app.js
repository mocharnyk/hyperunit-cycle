// HyperUnit дашборд. Дані — лише через textContent (ніколи як HTML).
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  let S = null;            // останній /api/state
  let logRun = null, logOffset = 0, logTimer = null, prevRunId = null;

  // ---------- утиліти ----------
  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  const short = (a) => (a && a.length > 12 ? a.slice(0, 6) + "…" + a.slice(-4) : a || "");
  const usd = (v) => {
    v = Number(v || 0);
    const a = Math.abs(v);
    const s = a >= 1e6 ? (a / 1e6).toFixed(2) + "M" : a >= 1e4 ? (a / 1e3).toFixed(1) + "k" : a.toFixed(a >= 100 ? 0 : 2);
    return (v < 0 ? "-$" : "$") + s;
  };
  const dt = (ts) => (ts ? new Date(ts * 1000).toLocaleString("uk-UA", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—");
  const dur = (a, b) => {
    if (!a) return "—";
    const s = Math.max(0, (b || Math.floor(Date.now() / 1000)) - a);
    return s < 3600 ? `${Math.floor(s / 60)} хв` : `${Math.floor(s / 3600)} год ${Math.floor((s % 3600) / 60)} хв`;
  };
  function banner(text, kind) {
    const b = $("banner");
    b.textContent = text || "";
    b.className = "banner " + (kind || "err");
    b.hidden = !text;
    if (text && kind === "ok") setTimeout(() => { if (b.textContent === text) b.hidden = true; }, 4000);
  }

  async function api(method, url, data) {
    const r = await fetch(url, {
      method, credentials: "same-origin", cache: "no-store",
      headers: data ? { "Content-Type": "application/json" } : {},
      body: data ? JSON.stringify(data) : undefined,
    });
    if (r.status === 401) throw new Error("потрібен вхід");
    let j = null;
    try { j = await r.json(); } catch (e) { /* */ }
    if (!r.ok) {
      const d = j && j.detail;
      const err = new Error(typeof d === "string" ? d : (j && j.errors ? "є помилки в рядках" : `помилка ${r.status}`));
      err.data = j;
      throw err;
    }
    return j;
  }

  const STATUS = {
    new: ["новий", "idle"], running: ["у роботі", "run"], done: ["готово", "ok"], failed: ["помилка", "err"],
  };
  const RUN_STATUS = {
    running: ["іде", "run"], finished: ["завершено", "ok"], stopped: ["зупинено", "warn"], crashed: ["аварія", "err"],
  };
  const pill = (map, k) => { const [t, c] = map[k] || [k, "idle"]; return el("span", "pill " + c, t); };

  // ---------- вкладки ----------
  function showTab(name) {
    document.querySelectorAll(".tab").forEach((t) => { t.hidden = t.id !== "tab-" + name; });
    document.querySelectorAll(".nav a[data-tab]").forEach((a) => a.classList.toggle("active", a.dataset.tab === name));
  }
  window.addEventListener("hashchange", () => showTab((location.hash || "#run").slice(1)));
  showTab((location.hash || "#run").slice(1) || "run");

  // ---------- рендер ----------
  function renderStats() {
    const t = S.totals, ws = S.wallets;
    const done = ws.filter((w) => w.status === "done").length;
    const items = [
      ["Обсяг (Unit + торгівля)", usd((t.unit || 0) + (t.hip3 || 0) + (t.perp || 0))],
      ["Обсяг у Unit", usd(t.unit)],
      ["Комісії й витрати", usd(t.fees)],
      ["Гаманці", `${done}/${ws.length} готово`],
    ];
    $("stats").replaceChildren(...items.map(([k, v]) => { const d = el("dl", "stat"); d.append(el("dt", null, k), el("dd", null, v)); return d; }));
  }

  function renderStatus() {
    const box = $("status-pill");
    let p;
    if (S.run) p = el("span", "pill run", `іде запуск #${S.run.id}`);
    else if (!S.bitget["1"].configured || !S.vault_ok) p = el("span", "pill warn", "потрібне налаштування");
    else p = el("span", "pill ok", "готовий");
    box.replaceChildren(p);
    const issues = [];
    if (!S.vault_ok) issues.push("На сервері не задано HU_MASTER_KEY — гаманці не можна додавати.");
    if (!S.bitget["1"].configured) issues.push("Не задано ключі Bitget #1 — внеси їх у «Параметри → Bitget API».");
    ["1", "2"].forEach((k) => { if (S.bitget[k].unreadable) issues.push(`Ключі Bitget #${k} у базі не розшифровуються (змінився HU_MASTER_KEY?) — внеси їх заново.`); });
    if (!S.telegram.configured) issues.push("Telegram не налаштовано — сповіщень не буде («Параметри → Telegram»).");
    if (S.telegram.unreadable) issues.push("Налаштування Telegram у базі не розшифровуються — внеси їх заново.");
    $("setup").textContent = issues.join(" ");
    $("setup").hidden = !issues.length;
  }

  const SOURCE = { dashboard: "з дашборда", env: "з .env" };
  function renderKeys() {
    document.querySelectorAll(".keyform[data-slot]").forEach((f) => {
      const k = S.bitget[f.dataset.slot] || {};
      const st = f.querySelector("[data-k=status]");
      st.replaceChildren(k.configured
        ? el("span", "pill ok", ["задано " + (SOURCE[k.source] || ""), k.key_hint].filter(Boolean).join(" · "))
        : el("span", "pill " + (f.dataset.slot === "1" ? "warn" : "idle"), "не задано"));
      f.querySelector("[data-act=check]").disabled = !k.configured;
      f.querySelector("[data-act=delete]").disabled = k.source !== "dashboard";
    });
    const t = S.telegram, tf = $("form-tg");
    $("tg-status").replaceChildren(t.configured
      ? el("span", "pill ok", ["задано " + (SOURCE[t.source] || ""), "бот " + t.bot_id, "чат " + t.chat_id].join(" · "))
      : el("span", "pill warn", "не задано"));
    tf.querySelector("[data-act=test]").disabled = !t.configured;
    tf.querySelector("[data-act=delete]").disabled = t.source !== "dashboard";
  }

  function renderRun() {
    const keys = Object.keys(S.config.modules).filter((k) => S.config.modules[k]);
    $("stages-line").textContent = keys.map((k) => S.stage_names[k]).join(" → ") || "усі стадії вимкнені";
    $("run-modules").textContent = `${keys.length}/5 стадій увімкнено`;
    const r = S.run;
    $("run-idle").hidden = !!r;
    $("run-active").hidden = !r;
    if (r) {
      const doneN = r.ok_count + r.fail_count;
      $("run-bar").style.width = `${r.wallet_total ? Math.round((doneN / r.wallet_total) * 100) : 0}%`;
      let txt = `Запуск #${r.id}: ${doneN} з ${r.wallet_total} гаманців · успішно ${r.ok_count}, з помилками ${r.fail_count} · ${dur(r.started_at)}`;
      if (r.stop_mode === "after_wallet") txt += " · зупиниться після поточного гаманця";
      if (r.stop_mode === "now") txt += " · зупиняється…";
      $("run-text").textContent = txt;
    }
    // список запусків для логу
    const sel = $("log-run");
    const want = logRun || (S.runs[0] && S.runs[0].id);
    sel.replaceChildren(...S.runs.map((x) => { const o = el("option", null, `#${x.id} · ${dt(x.started_at)} · ${(RUN_STATUS[x.status] || [x.status])[0]}`); o.value = x.id; return o; }));
    if (want) sel.value = String(want);
    if (want && want !== logRun) startLog(want);
  }

  function renderWallets() {
    const body = $("w-body");
    $("w-count").textContent = S.wallets.length ? `· ${S.wallets.length}` : "";
    $("w-empty").hidden = S.wallets.length > 0;
    body.replaceChildren(...S.wallets.map((w) => {
      const tr = el("tr", w.enabled ? "" : "off");
      const tdOn = el("td");
      const cb = el("input"); cb.type = "checkbox"; cb.checked = w.enabled; cb.title = "Брати в запуск";
      cb.setAttribute("aria-label", `Брати ${w.address} в запуск`);
      cb.addEventListener("change", () => act(() => api("PATCH", `/api/wallets/${w.id}`, { enabled: cb.checked })));
      tdOn.append(cb);
      const tdA = el("td");
      tdA.append(el("span", "addr", short(w.address)));
      if (w.label) tdA.append(el("span", "sub", w.label));
      tdA.title = w.address;
      const tdB = el("td");
      tdB.append(el("span", null, `#${w.bitget_account}`), el("span", "sub addr", "→ " + short(w.return_address)));
      tdB.title = "Повернення на " + w.return_address;
      const tdP = el("td", "muted small", w.proxy || "без проксі");
      const tdS = el("td"); tdS.append(pill(STATUS, w.status));
      if (w.last_run_at) tdS.append(el("span", "sub", dt(w.last_run_at)));
      const tdR = el("td", "summary", w.last_summary || "");
      const tdX = el("td", "actions");
      const bH = el("button", "btn sm", "Історія"); bH.type = "button"; bH.addEventListener("click", () => openHistory(w));
      const bE = el("button", "btn sm", "Змінити"); bE.type = "button"; bE.addEventListener("click", () => editWallet(w));
      tdX.append(bH, bE);
      if (w.status !== "new") {
        const bR = el("button", "btn sm", "Скинути"); bR.type = "button"; bR.title = "Позначити як новий (піде в наступний запуск «невиконані»)";
        bR.addEventListener("click", () => act(() => api("PATCH", `/api/wallets/${w.id}`, { reset_status: true })));
        tdX.append(bR);
      }
      const bD = el("button", "btn sm danger", "✕"); bD.type = "button"; bD.title = "Видалити гаманець";
      bD.setAttribute("aria-label", `Видалити ${w.address}`);
      bD.addEventListener("click", () => {
        if (confirm(`Видалити ${w.address} з бота?\nКлюч буде стерто з сервера. Кошти на гаманці це не зачіпає.`)) act(() => api("DELETE", `/api/wallets/${w.id}`), "Гаманець видалено");
      });
      tdX.append(bD);
      tr.append(tdOn, tdA, tdB, tdP, tdS, tdR, tdX);
      return tr;
    }));
  }

  function renderRuns() {
    $("runs-body").replaceChildren(...S.runs.map((r) => {
      const tr = el("tr");
      const tdS = el("td"); tdS.append(pill(RUN_STATUS, r.status));
      const b = el("button", "btn sm", "Деталі"); b.type = "button"; b.addEventListener("click", () => openRun(r));
      const tdB = el("td", "actions"); tdB.append(b);
      tr.append(el("td", null, `#${r.id}`), el("td", null, dt(r.started_at)), el("td", null, dur(r.started_at, r.finished_at)), tdS,
        el("td", "num", `${r.ok_count} ✓ · ${r.fail_count} ✗ / ${r.wallet_total}`), el("td", "muted", r.started_by || ""), tdB);
      return tr;
    }));
  }

  // ---------- параметри ----------
  const FLAGS = [
    ["randomize_wallets", "Перемішувати порядок гаманців"],
    ["resume_failed", "Дотягувати впалі першими"],
    ["limit_orders", "Лімітні ордери (дешевше за маркет)"],
    ["disable_dex_abstraction", "Вимикати DEX abstraction (для HIP-3)"],
    ["proxy_bitget", "Bitget теж через проксі гаманця"],
  ];
  const ADV = [
    ["module_gap_sec", "Пауза між кроками й гаманцями, с", "15-30"],
    ["bitget_wait_timeout_sec", "Чекати прихід з Bitget, с"],
    ["bitget_withdraw_unlock_wait_min", "Чекати розморозку виводу Bitget, хв"],
    ["deposit_wait_timeout_min", "Чекати зарахування депозиту, хв (0 = без ліміту)"],
    ["network_wait_max_min", "Чекати мережу Hyperliquid, хв"],
    ["trade_reserve_usdc", "Резерв USDC на споті"],
    ["trade_size_jitter", "Розкид розміру позицій (0–1)"],
    ["withdraw_wait_timeout_min", "Чекати вивід з HL, хв"],
    ["withdraw_poll_sec", "Перевіряти вивід кожні, с"],
  ];
  const fmtRange = (v) => (Array.isArray(v) ? `${v[0]}-${v[1]}` : String(v));
  let cfgBuilt = false;
  function buildConfigForm() {
    if (cfgBuilt) return;
    cfgBuilt = true;
    $("cfg-modules").replaceChildren(...Object.keys(S.stage_names).map((k, i) => {
      const l = el("label", "toggle"); const c = el("input"); c.type = "checkbox"; c.name = "mod_" + k;
      l.append(c, el("span", null, `${i + 1}. ${S.stage_names[k]}`)); return l;
    }));
    $("cfg-flags").replaceChildren(...FLAGS.map(([k, t]) => {
      const l = el("label", "toggle"); const c = el("input"); c.type = "checkbox"; c.name = k; l.append(c, el("span", null, t)); return l;
    }));
    $("cfg-adv").replaceChildren(...ADV.map(([k, t]) => { const l = el("label", null, t); const i = el("input"); i.name = "adv_" + k; l.append(i); return l; }));
  }
  function fillConfig(cfg) {
    buildConfigForm();
    const f = $("form-config");
    Object.keys(S.stage_names).forEach((k) => { f.elements["mod_" + k].checked = !!cfg.modules[k]; });
    FLAGS.forEach(([k]) => { f.elements[k].checked = !!cfg[k]; });
    ["bitget_amount_eth", "deposit_percent", "withdraw_amount", "bitget_return_percent", "trade_target_hip3", "trade_target_perp",
      "trade_margin_pct", "trade_leverage"].forEach((k) => { f.elements[k].value = String(cfg[k]); });
    f.elements.trade_hip3.value = cfg.trade_hip3.join(", ");
    f.elements.trade_single_coin.value = cfg.trade_single_coin.join(", ");
    f.elements.trade_perp.value = cfg.trade_perp;
    f.elements.trade_hold_minutes.value = fmtRange(cfg.trade_hold_minutes);
    f.elements.trade_gap_minutes.value = fmtRange(cfg.trade_gap_minutes);
    ADV.forEach(([k]) => { f.elements["adv_" + k].value = fmtRange(cfg.advanced[k]); });
  }
  $("form-config").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    const cfg = { modules: {}, advanced: {} };
    Object.keys(S.stage_names).forEach((k) => { cfg.modules[k] = f.elements["mod_" + k].checked; });
    FLAGS.forEach(([k]) => { cfg[k] = f.elements[k].checked; });
    ["bitget_amount_eth", "deposit_percent", "withdraw_amount", "bitget_return_percent", "trade_target_hip3", "trade_target_perp",
      "trade_margin_pct", "trade_leverage", "trade_hip3", "trade_single_coin", "trade_perp", "trade_hold_minutes", "trade_gap_minutes"]
      .forEach((k) => { cfg[k] = f.elements[k].value; });
    ADV.forEach(([k]) => { cfg.advanced[k] = f.elements["adv_" + k].value; });
    try {
      const r = await api("PUT", "/api/config", cfg);
      S.config = r.config; fillConfig(r.config);
      $("cfg-msg").textContent = "Збережено. Діє з наступного запуску.";
      renderRun();
    } catch (err) { $("cfg-msg").textContent = ""; banner(err.message); }
  });
  $("cfg-reset").addEventListener("click", async () => {
    if (!confirm("Повернути всі параметри до стандартних значень?")) return;
    try { const r = await api("POST", "/api/config/reset"); S.config = r.config; fillConfig(r.config); $("cfg-msg").textContent = "Повернуто стандартні значення."; }
    catch (err) { banner(err.message); }
  });

  // ---------- гаманці: форми ----------
  function toggleForm(id) {
    ["form-one", "form-bulk"].forEach((x) => { $(x).hidden = x !== id ? true : !$(x).hidden; });
    const f = $(id); if (!f.hidden) f.querySelector("input,textarea").focus();
  }
  $("btn-add-one").addEventListener("click", () => toggleForm("form-one"));
  $("btn-add-bulk").addEventListener("click", () => toggleForm("form-bulk"));
  document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => { b.closest("form").hidden = true; }));

  $("form-one").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    try {
      const r = await api("POST", "/api/wallets", {
        pk: f.elements.pk.value, return_address: f.elements.return_address.value, proxy: f.elements.proxy.value,
        label: f.elements.label.value, bitget_account: Number(f.elements.bitget_account.value),
      });
      f.reset(); f.hidden = true;
      banner(r.created ? `Додано ${r.address}` : `Оновлено ${r.address} (вже був у списку)`, "ok");
      refresh();
    } catch (err) { banner(err.message); }
  });
  $("form-bulk").addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    $("bulk-errors").replaceChildren();
    try {
      const r = await api("POST", "/api/wallets/bulk", {
        text: f.elements.text.value, default_return: f.elements.default_return.value,
        bitget_account: Number(f.elements.bitget_account.value), skip_errors: f.elements.skip_errors.checked,
      });
      $("bulk-errors").replaceChildren(...(r.errors || []).map((x) => el("li", null, x)));
      if (!(r.errors || []).length) { f.reset(); f.hidden = true; }
      else f.elements.text.value = "";
      banner(`Імпорт: нових ${r.added}, оновлено ${r.updated}${r.errors.length ? `, пропущено з помилками ${r.errors.length}` : ""}`, "ok");
      refresh();
    } catch (err) {
      $("bulk-errors").replaceChildren(...((err.data && err.data.errors) || []).map((x) => el("li", null, x)));
      banner(err.message + (err.data && err.data.errors ? " — нічого не додано. Виправ рядки або постав галочку «додати правильні»." : ""));
    }
  });

  function editWallet(w) {
    const label = prompt(`Мітка для ${w.address}:`, w.label || "");
    if (label === null) return;
    const ret = prompt("Адреса повернення на Bitget:", w.return_address);
    if (ret === null) return;
    const proxy = prompt("Проксі (порожньо = без проксі; щоб не змінювати — натисни «Скасувати»):", "");
    const acc = prompt("Акаунт Bitget (1 або 2):", String(w.bitget_account));
    if (acc === null) return;
    const data = { label, return_address: ret, bitget_account: Number(acc) };
    if (proxy !== null) data.proxy = proxy;
    act(() => api("PATCH", `/api/wallets/${w.id}`, data), "Збережено");
  }

  async function openHistory(w) {
    const d = $("dlg-history");
    $("dlg-title").textContent = `Історія ${short(w.address)}${w.label ? " · " + w.label : ""}`;
    const box = $("dlg-body"); box.replaceChildren(el("p", "muted", "Завантажую…"));
    d.showModal();
    try {
      const r = await api("GET", `/api/wallets/${w.id}/history`);
      if (!r.items.length) { box.replaceChildren(el("p", "muted", "Ще не запускався.")); return; }
      box.replaceChildren(...r.items.map((it) => {
        const wrap = el("div");
        wrap.append(el("strong", null, `Запуск #${it.run_id} · ${dt(it.started_at)} · ${it.ok ? "успішно" : "з помилкою"}`));
        wrap.append(el("div", "muted small", `Unit ${usd(it.unit_usd)} · HIP-3 ${usd(it.hip3_usd)} · perps ${usd(it.perp_usd)} · комісії ${usd(it.fees_usd)}`));
        const ul = el("ul", "stage-list");
        it.stages.forEach((s) => ul.append(el("li", s.ok ? "ok" : "bad", `${s.ok ? "✓" : "✗"} ${S.stage_names[s.stage] || s.stage}: ${s.summary}`)));
        wrap.append(ul);
        return wrap;
      }));
    } catch (err) { box.replaceChildren(el("p", null, err.message)); }
  }

  async function openRun(r) {
    $("run-detail").hidden = false;
    $("run-detail-title").textContent = `Запуск #${r.id} · ${dt(r.started_at)}`;
    const body = $("run-detail-body"); body.replaceChildren();
    try {
      const j = await api("GET", `/api/run/${r.id}/wallets`);
      body.replaceChildren(...j.items.map((it) => {
        const tr = el("tr");
        const bad = it.stages.find((s) => !s.ok);
        const tdA = el("td", "addr", short(it.address)); tdA.title = it.address;
        tr.append(tdA, el("td", "summary", it.ok ? "✓ успішно" : `✗ ${bad ? (S.stage_names[bad.stage] || bad.stage) + ": " + bad.summary : "перервано"}`),
          el("td", "num", usd(it.unit_usd)), el("td", "num", usd(it.hip3_usd)), el("td", "num", usd(it.perp_usd)), el("td", "num", usd(it.fees_usd)));
        return tr;
      }));
      $("run-detail").scrollIntoView({ behavior: "smooth" });
    } catch (err) { banner(err.message); }
  }

  // ---------- запуск/стоп ----------
  document.querySelectorAll("[data-start]").forEach((b) => b.addEventListener("click", () => {
    const scope = b.dataset.start;
    const n = S.wallets.filter((w) => w.enabled && (scope === "all" || (scope === "failed" ? w.status === "failed" : w.status !== "done"))).length;
    if (!n) { banner("Немає гаманців для такого запуску."); return; }
    const keys = Object.keys(S.config.modules).filter((k) => S.config.modules[k]).map((k) => S.stage_names[k]);
    if (!confirm(`Запустити РЕАЛЬНИЙ цикл для ${n} гаманців?\n\n${keys.join(" → ")}\n\nКошти рухатимуться між Bitget, Ethereum і Hyperliquid.`)) return;
    act(async () => { const r = await api("POST", "/api/run/start", { scope }); logRun = null; logOffset = 0; startLog(r.run_id); }, "Запуск стартував");
  }));
  document.querySelectorAll("[data-stop]").forEach((b) => b.addEventListener("click", () => {
    const mode = b.dataset.stop;
    if (mode === "now" && !confirm("Перервати ЗАРАЗ, посеред гаманця?\nБот закриє позиції й поверне USDC на спот. Кошти, що вже в дорозі (Bitget, Unit), дотягне наступний запуск з «Дотягувати впалі».")) return;
    act(() => api("POST", "/api/run/stop", { mode }), mode === "now" ? "Зупиняю…" : "Зупиниться після поточного гаманця");
  }));

  // ---------- ключі Bitget ----------
  document.querySelectorAll(".keyform[data-slot]").forEach((f) => {
    const slot = f.dataset.slot;
    const out = f.querySelector("[data-k=result]");
    const say = (text, ok) => { out.textContent = text; out.className = "hint " + (ok === true ? "ok" : ok === false ? "bad" : ""); };
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const data = { api_key: f.elements.api_key.value, api_secret: f.elements.api_secret.value, api_passphrase: f.elements.api_passphrase.value };
      try {
        const r = await api("PUT", `/api/bitget/${slot}`, data);
        f.reset();
        S.bitget = r.bitget; renderKeys(); renderStatus();
        say("Збережено. Перевіряю на Bitget…");
        const t = checkText(await api("POST", `/api/bitget/${slot}/check`));
        say("Збережено. " + t, t.startsWith("✓"));
      } catch (err) { say(err.message, false); }
    });
    f.querySelector("[data-act=check]").addEventListener("click", async () => {
      say("Перевіряю…");
      try { const t = checkText(await api("POST", `/api/bitget/${slot}/check`)); say(t, t.startsWith("✓")); }
      catch (err) { say(err.message, false); }
    });
    f.querySelector("[data-act=delete]").addEventListener("click", async () => {
      if (!confirm(`Видалити ключі Bitget #${slot} з дашборда?`)) return;
      try { const r = await api("DELETE", `/api/bitget/${slot}`); S.bitget = r.bitget; renderKeys(); renderStatus(); say("Видалено.", true); }
      catch (err) { say(err.message, false); }
    });
  });
  (function () {
    const f = $("form-tg"), out = f.querySelector("[data-k=result]");
    const say = (text, ok) => { out.textContent = text; out.className = "hint " + (ok === true ? "ok" : ok === false ? "bad" : ""); };
    const upd = (r) => { S.telegram = r.telegram; renderKeys(); renderStatus(); };
    f.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        upd(await api("PUT", "/api/telegram", { token: f.elements.token.value, chat_id: f.elements.chat_id.value }));
        f.reset(); $("tg-chats").replaceChildren();
        const r = await api("POST", "/api/telegram/test");
        say(r.ok ? "Збережено. ✓ Тестове повідомлення надіслано — перевір Telegram." : "Збережено, але тест не пройшов: " + r.error, r.ok);
      } catch (err) { say(err.message, false); }
    });
    f.querySelector("[data-act=chats]").addEventListener("click", async () => {
      say("Шукаю…");
      try {
        const r = await api("POST", "/api/telegram/chats", { token: f.elements.token.value });
        if (!r.ok) { say("✗ " + r.error, false); return; }
        if (!r.chats.length) { say("Чатів не знайдено — напиши своєму боту будь-що в Telegram і натисни ще раз."); return; }
        say("Обери чат:");
        $("tg-chats").replaceChildren(...r.chats.map((c) => {
          const b = el("button", "btn sm", `${c.title || "чат"} · ${c.id}`);
          b.type = "button";
          b.addEventListener("click", () => { f.elements.chat_id.value = c.id; say(`Chat id ${c.id} вставлено — тепер «Зберегти».`); });
          return b;
        }));
      } catch (err) { say(err.message, false); }
    });
    f.querySelector("[data-act=test]").addEventListener("click", async () => {
      try { const r = await api("POST", "/api/telegram/test"); say(r.ok ? "✓ Надіслано — перевір Telegram." : "✗ " + r.error, r.ok); }
      catch (err) { say(err.message, false); }
    });
    f.querySelector("[data-act=delete]").addEventListener("click", async () => {
      if (!confirm("Видалити налаштування Telegram з дашборда?")) return;
      try { upd(await api("DELETE", "/api/telegram")); say("Видалено.", true); } catch (err) { say(err.message, false); }
    });
  })();

  function checkText(r) {
    if (!r.ok) return "✗ " + r.error;
    const auth = (r.authorities || []).join(", ") || "—";
    return `✓ Ключ працює · UID ${r.uid_hint} · ETH на споті: ${r.eth_available}
Права: ${auth} · IP: ${r.ips || "не обмежено"}`;
  }

  async function act(fn, okText) {
    try { await fn(); if (okText) banner(okText, "ok"); }
    catch (err) { banner(err.message); }
    refresh();
  }

  // ---------- лог ----------
  function startLog(id) {
    logRun = Number(id); logOffset = 0;
    $("log").textContent = "";
    pollLog();
  }
  $("log-run").addEventListener("change", (e) => startLog(e.target.value));
  async function pollLog() {
    clearTimeout(logTimer);
    if (!logRun) return;
    const id = logRun;
    try {
      const r = await api("GET", `/api/run/${id}/log?offset=${logOffset}`);
      if (id !== logRun) return;
      if (r.text) {
        const pre = $("log");
        const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
        pre.textContent += r.text;
        if (pre.textContent.length > 400000) pre.textContent = pre.textContent.slice(-300000);
        if ($("log-follow").checked && atBottom !== false) pre.scrollTop = pre.scrollHeight;
      }
      logOffset = r.offset;
    } catch (e) { /* */ }
    const running = S && S.run && S.run.id === id;
    logTimer = setTimeout(pollLog, running ? 2000 : 15000);
  }

  // ---------- цикл ----------
  async function refresh() {
    try {
      S = await api("GET", "/api/state");
    } catch (e) { banner("Немає звʼязку з ботом: " + e.message); return; }
    renderStatus(); renderStats(); renderRun(); renderWallets(); renderRuns(); renderKeys();
    if (!cfgBuilt) fillConfig(S.config);
    // підхопити лог: запуск щойно стартував (був повільний таймер) або щойно завершився (дочитати хвіст)
    const nowId = S.run ? S.run.id : null;
    if (logRun && (nowId === logRun || prevRunId === logRun) && nowId !== prevRunId) pollLog();
    prevRunId = nowId;
  }
  refresh();
  setInterval(refresh, 5000);
})();
