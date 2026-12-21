(() => {
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const fmt = (n) => Number(n).toLocaleString("en-US");
  const short = (h, a = 10, b = 8) => !h ? "" : (h.length > a + b + 1 ? h.slice(0, a) + "…" + h.slice(-b) : h);

  // Tabs
  $$(".tab").forEach(t => t.addEventListener("click", () => {
    if (!t.dataset.tab) return;
    $$(".tab").forEach(x => x.classList.toggle("active", x === t));
    $$(".panel").forEach(p => p.classList.toggle("active", p.id === "tab-" + t.dataset.tab));
  }));

  // Health / backend mode
  let backend = "demo-l402";
  async function loadHealth() {
    try {
      const r = await fetch("/api/health"); const j = await r.json();
      backend = j.lightning_backend;
      const demo = backend === "demo-l402";
      const pill = $("#backend-pill");
      pill.textContent = demo ? "Lightning: demo-l402 (awaiting env vars)" : backend === "nwc" ? "Lightning: Mainnet NWC Live" : "Lightning: live mainnet (" + backend + ")";
      pill.className = "pill " + (demo ? "pill-demo" : "pill-live");
      $("#t-backend").textContent = backend;
      const txt = demo
        ? "demo-l402 — invoices are simulated and no real sats move. Add NWC_URI (or PHOENIXD_URL / PHOENIXD_PASSWORD, or LND_REST_URL / LND_MACAROON_HEX) in the Netlify environment variables to switch to live mainnet Lightning settlement."
        : "live mainnet Lightning settlement via " + backend + ". Paid calls settle real sats to the connected Lightning wallet.";
      $("#mode-text").textContent = txt;
      $("#arch-backend").textContent = demo ? "demo-l402 (simulated; awaiting NWC_URI / PHOENIXD_URL / LND_REST_URL env vars)" : "live mainnet Lightning (" + backend + ")";
    } catch (e) {
      $("#backend-pill").textContent = "Lightning: API unreachable";
    }
  }
  loadHealth();
  let PRICES = { block: 2501, sat: 3000, verify: 3500 };
  async function loadPricing() {
    try {
      const j = await (await fetch("/api/pricing")).json();
      if (j.prices_sats) PRICES = j.prices_sats;
    } catch {}
    $$(".p-block").forEach(e => e.textContent = fmt(PRICES.block));
    $$(".p-sat").forEach(e => e.textContent = fmt(PRICES.sat));
    $$(".p-verify").forEach(e => e.textContent = fmt(PRICES.verify));
    if (PRICES.live != null) $$(".p-live").forEach(e => e.textContent = fmt(PRICES.live));
    calcRev();
  }
  loadPricing();

  // Console
  const resp = $("#resp"), code = $("#resp-code");
  let last = null; // {kind, url, macaroon}
  function show(status, headers, body) {
    code.textContent = "HTTP " + status;
    code.className = "pill " + (status === 200 ? "pill-ok" : status === 402 ? "pill-warn" : "");
    const www = headers.get("WWW-Authenticate");
    resp.textContent = (www ? "WWW-Authenticate: " + www + "\n\n" : "") + body;
  }
  function showChallenge(j, www) {
    $("#challenge").innerHTML =
      '<div class="kv-line"><span class="k">HTTP</span><span class="v">402 Payment Required</span></div>' +
      '<div class="kv-line"><span class="k">Endpoint</span><span class="v">' + j.endpoint + " · " + j.price_sats + ' sats</span></div>' +
      '<div class="kv-line"><span class="k">Backend</span><span class="v">' + j.lightning_backend + '</span></div>' +
      '<div class="kv-line"><span class="k">Macaroon</span><span class="v">' + j.macaroon + '</span></div>' +
      '<div class="kv-line"><span class="k">Invoice</span><span class="v">' + j.invoice + '</span></div>' +
      '<div class="kv-line"><span class="k">Payment hash</span><span class="v">' + j.payment_hash + '</span></div>' +
      '<div class="kv-line"><span class="k">Header</span><span class="v">' + (www || "") + '</span></div>';
    $("#unlock-row").hidden = false;
    const isDemo = j.lightning_backend === "demo-l402";
    $("#btn-settle").hidden = !isDemo;
    const ib = $("#invoice-box");
    ib.hidden = isDemo;
    if (!isDemo) {
      const uri = "lightning:" + String(j.invoice).toUpperCase();
      $("#invoice-str").textContent = j.invoice; $("#btn-wos").href = uri; $("#copy-status").textContent = "";
      renderQr(uri);
      const ps = $("#pay-status"); ps.className = "pay-status small"; ps.textContent = "Waiting for payment… checking automatically every 3 seconds.";
      startPolling();
    } else { stopPolling(); }
    if (!isDemo) $("#status-line").textContent += " — pay the invoice with a Lightning wallet, then retry with Authorization: L402 <macaroon>:<preimage>";
  }
  async function call(url, opts) {
    $("#status-line").textContent = "Calling " + url + " …";
    const r = await fetch(url, opts);
    const text = await r.text();
    show(r.status, r.headers, text);
    $("#status-line").textContent = url + " → HTTP " + r.status;
    return { r, text };
  }
  $$("[data-call]").forEach(b => b.addEventListener("click", () => call(b.dataset.call).catch(e => $("#status-line").textContent = String(e))));
  function paidUrl(kind) {
    if (kind === "sat") return "/api/v1/sat?sat=" + encodeURIComponent($("#in-sat").value);
    return "/api/v1/" + kind + "?height=" + encodeURIComponent($("#in-block").value);
  }
  async function paid(kind) {
    const url = paidUrl(kind);
    const { r, text } = await call(url);
    if (r.status === 402) {
      const j = JSON.parse(text);
      stopPolling();
      if (j.macaroon) { last = { kind, url, macaroon: j.macaroon }; showChallenge(j, r.headers.get("WWW-Authenticate")); }
    }
  }
  $$("[data-paid]").forEach(b => b.addEventListener("click", () => paid(b.dataset.paid).catch(e => $("#status-line").textContent = String(e))));
  async function paidLive() {
    const h = ($("#in-live").value || "tip").trim().toLowerCase();
    const url = "/api/v1/live?height=" + encodeURIComponent(h);
    stopPolling();
    const { r, text } = await call(url);
    if (r.status === 402) { const j = JSON.parse(text); if (j.macaroon) { last = { kind: "live", url, macaroon: j.macaroon }; showChallenge(j, r.headers.get("WWW-Authenticate")); } }
  }
  $("#btn-live").addEventListener("click", () => paidLive().catch(e => $("#status-line").textContent = String(e)));
  $("#btn-retry").addEventListener("click", () => last && (last.kind === "live" ? paidLive() : paid(last.kind)));

  // --- Lightning wallet payment: client-side QR + automatic settlement polling ---
  let pollTimer = null, pollDeadline = 0, pollBusy = false;
  function renderQr(text) {
    const box = $("#qr"); box.innerHTML = "";
    try {
      const qr = window.qrcode(0, "M");
      qr.addData(text, "Byte");
      qr.make();
      box.innerHTML = qr.createSvgTag({ cellSize: 4, margin: 0, scalable: true });
      const svg = box.querySelector("svg");
      if (svg) { svg.removeAttribute("width"); svg.removeAttribute("height"); svg.setAttribute("shape-rendering", "crispEdges"); }
    } catch (e) { box.textContent = "QR unavailable: " + e; }
  }
  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  function startPolling() {
    stopPolling();
    pollDeadline = Date.now() + 5 * 60 * 1000;
    pollTimer = setInterval(() => {
      if (Date.now() > pollDeadline) { stopPolling(); const ps = $("#pay-status"); if (!ps.classList.contains("ok")) ps.textContent = "Automatic checking stopped after 5 minutes. Press “Check payment” to check again."; return; }
      checkPayment(false);
    }, 3000);
  }
  async function unlockWith(authorization, note) {
    if (!last) return;
    stopPolling();
    const { r } = await call(last.url, { headers: { Authorization: authorization } });
    const ps = $("#pay-status");
    if (r.status === 200) { ps.className = "pay-status small ok"; ps.textContent = "Payment confirmed — proof unlocked (HTTP 200)."; $("#invoice-box").hidden = true; }
    else { ps.textContent = (note || "Unlock") + " → HTTP " + r.status; }
  }
  async function checkPayment(manual) {
    if (!last || pollBusy) return;
    pollBusy = true;
    try {
      const r = await fetch("/api/v1/status?macaroon=" + encodeURIComponent(last.macaroon));
      const j = await r.json().catch(() => ({}));
      const ps = $("#pay-status");
      if (j.settled && j.authorization) { await unlockWith(j.authorization, "Unlock"); return; }
      if (j.settled) { stopPolling(); ps.textContent = "Invoice settled, but no preimage was returned. Use “Or paste preimage”."; return; }
      if (!r.ok) { ps.textContent = "Status check: " + (j.error || ("HTTP " + r.status)); if (r.status === 401) stopPolling(); return; }
      if (manual) ps.textContent = "Not paid yet — waiting for payment…";
    } catch (e) { if (manual) $("#pay-status").textContent = "Status check failed: " + e; }
    finally { pollBusy = false; }
  }
  $("#btn-check").addEventListener("click", () => checkPayment(true));
  $("#btn-preimage").addEventListener("click", () => {
    const pre = $("#in-preimage").value.trim().toLowerCase();
    if (!last) return;
    if (!/^[0-9a-f]{64}$/.test(pre)) { $("#pay-status").textContent = "Preimage must be 64 hex characters."; return; }
    unlockWith("L402 " + last.macaroon + ":" + pre, "Manual preimage");
  });
  $("#btn-copy").addEventListener("click", async () => {
    const t = $("#invoice-str").textContent;
    try { await navigator.clipboard.writeText(t); $("#copy-status").textContent = "Copied ✓"; }
    catch { const r = document.createRange(); r.selectNodeContents($("#invoice-str")); getSelection().removeAllRanges(); getSelection().addRange(r); $("#copy-status").textContent = "Press Ctrl/Cmd+C to copy"; }
  });
  $("#btn-settle").addEventListener("click", async () => {
    if (!last) return;
    $("#status-line").textContent = "Demo settle…";
    const s = await fetch("/api/demo/settle", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ macaroon: last.macaroon }) });
    const sj = await s.json();
    if (!s.ok) { $("#status-line").textContent = "Demo settle failed: " + (sj.error || s.status); return; }
    const { r, text } = await call(last.url, { headers: { Authorization: sj.authorization } });
    $("#status-line").textContent = "Demo settle + unlock → HTTP " + r.status + " (simulated payment, no real sats)";
  });

  // Explorer
  let DATA = null, filtered = [], shown = 0;
  const PAGE = 100;
  function detail(r) {
    const { id, h, k, n, root, prime, ...rest } = r;
    return { id, height: h, kind: k, name: n, code256_root: root, primer_256bit_prime: prime, ...rest };
  }
  function rowDetail(r) {
    if (r.k === "block") return fmt(r.subsidy) + " subsidy · " + r.tx_count + " tx";
    if (r.k === "tx") return (r.coinbase ? "coinbase · " : "") + fmt(r.out_total) + " sats out";
    if (r.k === "sat-movement") return r.mv + " · sats " + fmt(r.s0) + "–" + fmt(r.s1);
    return "dy/dx " + (r.dydx ?? "—") + " · residual " + (r.residual ?? "—");
  }
  function renderRows(reset) {
    const tb = $("#ex-table tbody");
    if (reset) { tb.innerHTML = ""; shown = 0; }
    const slice = filtered.slice(shown, shown + PAGE);
    tb.insertAdjacentHTML("beforeend", slice.map(r => '<tr data-id="' + r.id + '"><td>' + r.id + "</td><td>" + r.h + '</td><td><span class="kind ' + r.k + '">' + r.k + "</span></td><td>" + r.n.replace("code256:btc32.1-118/", "") + "</td><td>" + short(r.root) + "</td><td>" + short(r.prime, 12, 8) + "</td><td>" + rowDetail(r) + "</td></tr>").join(""));
    shown += slice.length;
    $("#ex-count").textContent = fmt(filtered.length) + " matching · showing " + fmt(shown);
    $("#ex-more").style.display = shown < filtered.length ? "" : "none";
  }
  function applyFilter() {
    const q = $("#ex-q").value.trim().toLowerCase(), kind = $("#ex-kind").value;
    filtered = DATA.records.filter(r => (!kind || r.k === kind) && (!q || JSON.stringify(r).toLowerCase().includes(q) || String(r.h) === q));
    renderRows(true);
  }
  async function loadData() {
    DATA = await (await fetch("/data/code256_compact.json")).json();
    const s = DATA.summary;
    $("#ex-summary").innerHTML = [
      ["Blocks", s.blocks + " (0–262)"], ["Records", fmt(s.record_count)],
      ["block / tx / sat-movement / form-to-function", [s.kinds.block, s.kinds.tx, s.kinds["sat-movement"], s.kinds["form-to-function"]].join(" / ")],
      ["256-bit prime primers", fmt(s.primers_256bit_prime)],
      ["Sats mined = in UTXOs", fmt(s.conservation.mined)],
      ["Head root", short(s.head_root, 14, 10)],
    ].map(([a, b]) => "<div>" + a + "<b>" + b + "</b></div>").join("");
    applyFilter();
  }
  $("#ex-q").addEventListener("input", () => DATA && applyFilter());
  $("#ex-kind").addEventListener("change", () => DATA && applyFilter());
  $("#ex-more").addEventListener("click", () => renderRows(false));
  $$(".chip").forEach(c => c.addEventListener("click", () => { $("#ex-q").value = ""; $("#ex-kind").value = ""; const h = +c.dataset.h; filtered = DATA.records.filter(r => r.h === h); renderRows(true); }));
  $("#ex-table").addEventListener("click", (e) => {
    const tr = e.target.closest("tr"); if (!tr) return;
    const r = DATA.records.find(x => x.id === +tr.dataset.id);
    $("#ex-detail-card").hidden = false;
    $("#ex-detail").textContent = JSON.stringify(detail(r), null, 2);
  });
  loadData().catch(e => $("#ex-count").textContent = "Failed to load data: " + e);

  // Calculator: L402 revenue
  function calcRev() {
    const req = +$("#c-req").value; let sb = +$("#c-sb").value, ss = +$("#c-ss").value, sv = +$("#c-sv").value;
    const tot = sb + ss + sv || 1; sb /= tot; ss /= tot; sv /= tot;
    const px = +$("#c-px").value || 0;
    $("#c-req-o").textContent = fmt(req); $("#c-sb-o").textContent = Math.round(sb * 100) + "%"; $("#c-ss-o").textContent = Math.round(ss * 100) + "%"; $("#c-sv-o").textContent = Math.round(sv * 100) + "%";
    const parts = [["Block proofs", req * sb * PRICES.block], ["Sat trails", req * ss * PRICES.sat], ["Verify", req * sv * PRICES.verify]];
    const day = parts.reduce((a, p) => a + p[1], 0);
    const usd = (sats) => "$" + (sats / 1e8 * px).toLocaleString("en-US", { maximumFractionDigits: 2 });
    $("#c-rev").innerHTML = [["Per day", day], ["Per month (30d)", day * 30], ["Per year", day * 365]].map(([l, v]) => "<div><span>" + l + "</span><b>" + fmt(Math.round(v)) + " sats</b><span>" + (v / 1e8).toFixed(8) + " BTC · " + usd(v) + "</span></div>").join("") +
      "<div><span>Average price / request</span><b>" + (req ? (day / req).toFixed(2) : "0") + " sats</b></div>";
    const max = Math.max(...parts.map(p => p[1]), 1);
    $("#c-rev-bars").innerHTML = parts.map(([l, v]) => '<div class="bar"><span style="width:90px">' + l + '</span><div class="track"><div class="fill" style="width:' + (v / max * 100) + '%"></div></div><span>' + fmt(Math.round(v)) + " sats/day</span></div>").join("");
  }
  ["c-req", "c-sb", "c-ss", "c-sv", "c-px"].forEach(id => $("#" + id).addEventListener("input", calcRev));
  calcRev();

  // Calculator: regtest coinbase split
  function calcSplit() {
    const bps = +$("#s-bps").value, h = Math.max(0, Math.floor(+$("#s-h").value || 0)), fees = Math.max(0, Math.floor(+$("#s-fee").value || 0));
    const halvings = Math.floor(h / 210000);
    const subsidy = halvings >= 64 ? 0 : Math.floor(5000000000 / 2 ** halvings);
    const total = subsidy + fees;
    const treas = Math.floor(total * bps / 10000), miner = total - treas;
    $("#s-bps-o").textContent = fmt(bps) + " bps (" + (bps / 100) + "%)";
    $("#s-miner").style.width = (total ? miner / total * 100 : 100) + "%";
    $("#s-treas").style.width = (total ? treas / total * 100 : 0) + "%";
    $("#s-out").innerHTML = [
      ["Subsidy (height " + h + ")", fmt(subsidy) + " sats"], ["Fees", fmt(fees) + " sats"],
      ["Miner output", fmt(miner) + " sats"], ["Treasury output (regtest)", fmt(treas) + " sats"],
      ["Coinbase total", fmt(total) + " sats"], ["Conservation residual", fmt(total - miner - treas) + " sats ✓"],
    ].map(([a, b]) => "<div><span>" + a + "</span><b>" + b + "</b></div>").join("");
  }
  ["s-bps", "s-h", "s-fee"].forEach(id => $("#" + id).addEventListener("input", calcSplit));
  calcSplit();
  // --- Live Miner tab: telemetry every 15s ---
  (() => {
    let lastSnap = null, lastFetch = 0;
    const ago = (ms) => { const s = Math.max(0, Math.round(ms / 1000)); if (s < 60) return s + "s ago"; const m = Math.round(s / 60); if (m < 60) return m + " min ago"; return Math.round(m / 60) + " h ago"; };
    function renderMiner(j) {
      lastSnap = j;
      const mining = j.state === "mining";
      const badge = $("#m-badge");
      badge.textContent = mining ? "Mining Live" : "Syncing Mainnet";
      badge.className = "pill " + (mining ? "pill-ok mining" : "pill-warn");
      const pct = Math.max(0, Math.min(100, Number(j.sync_pct) || 0));
      $("#m-sync-pct").textContent = pct.toFixed(pct < 1 ? 4 : 2) + "%";
      $("#m-fill").style.width = Math.max(pct, 0.4) + "%";
      $("#m-sync-label").textContent = j.initial_block_download ? "Mainnet initial block download" : "Mainnet synced";
      $("#m-sync-sub").textContent = fmt(j.blocks) + " / " + fmt(j.headers) + " blocks · " + j.peers + " peers" + (j.initial_block_download ? " · mining starts automatically once sync reaches the tip" : "");
      $("#m-blocks").textContent = fmt(j.blocks);
      $("#m-headers").textContent = fmt(j.headers);
      $("#m-peers").textContent = String(j.peers);
      $("#m-hash").textContent = Number(j.hashrate_mhs).toFixed(1) + " MH/s · " + j.threads + " threads" + (mining ? "" : " (benchmark capacity)");
      $("#m-miner").textContent = j.miner_running ? "running" : (j.initial_block_download ? "waiting for sync" : "stopped");
      $("#m-stratum").textContent = j.stratum_running ? "listening" : (j.initial_block_download ? "waiting for sync" : "stopped");
      $("#m-tag").textContent = j.coinbase_tag;
      $("#m-split").textContent = j.split_label;
      $("#m-payout").textContent = j.payout_short;
      $("#m-node").textContent = (j.pruned ? "pruned " : "") + (j.chain === "main" ? "mainnet" : j.chain);
      tickAgo();
    }
    function tickAgo() {
      if (!lastSnap) return;
      const t = Date.parse(lastSnap.updated_at);
      $("#m-updated").textContent = "Updated " + (Number.isNaN(t) ? "—" : ago(Date.now() - t)) + " · snapshot " + (lastSnap.source === "netlify-blobs" ? "pushed live" : "from deploy");
    }
    async function loadMiner() {
      for (const url of ["/api/v1/miner-status", "/miner-status.json"]) {
        try {
          const r = await fetch(url, { cache: "no-store" });
          if (!r.ok) continue;
          const j = await r.json();
          if (typeof j.blocks === "number") { lastFetch = Date.now(); renderMiner(j); return; }
        } catch {}
      }
      if (!lastSnap) $("#m-badge").textContent = "Telemetry unavailable";
    }
    loadMiner();
    setInterval(loadMiner, 15000);
    setInterval(tickAgo, 1000);
    if (location.hash === "#miner") { const t = $('.tab[data-tab="miner"]'); if (t) t.click(); }
  })();
})();
