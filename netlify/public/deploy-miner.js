(() => {
  const $ = (s) => document.querySelector(s);
  const fmt = (n) => Number(n).toLocaleString("en-US");
  let chal = null, kit = null, timer = null, deadline = 0, busy = false;

  async function showPrice() {
    try {
      const r = await fetch("https://mempool.space/api/v1/prices");
      const usd = Number((await r.json()).USD);
      if (usd > 0) $("#d-sats").textContent = "≈ " + fmt(Math.round(25 / usd * 1e8)) + " sats at $" + fmt(Math.round(usd)) + "/BTC";
    } catch {}
  }
  showPrice();

  function qr(text) {
    const box = $("#d-qr"); box.innerHTML = "";
    try {
      const q = window.qrcode(0, "M"); q.addData(text, "Byte"); q.make();
      box.innerHTML = q.createSvgTag({ cellSize: 4, margin: 0, scalable: true });
      const svg = box.querySelector("svg");
      if (svg) { svg.removeAttribute("width"); svg.removeAttribute("height"); svg.setAttribute("shape-rendering", "crispEdges"); }
    } catch (e) { box.textContent = "QR unavailable"; }
  }
  const stop = () => { if (timer) { clearInterval(timer); timer = null; } };

  $("#d-pay").addEventListener("click", async () => {
    stop();
    $("#d-status").textContent = "Requesting /api/v1/deploy-kit …";
    try {
      const r = await fetch("/api/v1/deploy-kit", { cache: "no-store" });
      const j = await r.json();
      if (r.status !== 402 || !j.macaroon) { $("#d-status").textContent = "Unexpected response HTTP " + r.status + ": " + (j.error || ""); return; }
      chal = j;
      $("#d-status").textContent = "/api/v1/deploy-kit → HTTP 402 · " + fmt(j.price_sats) + " sats ($" + j.price_usd + ")";
      $("#d-sats").textContent = fmt(j.price_sats) + " sats at $" + fmt(Math.round(j.btc_usd)) + "/BTC";
      $("#d-challenge").innerHTML =
        '<div class="kv-line"><span class="k">HTTP</span><span class="v">402 Payment Required</span></div>' +
        '<div class="kv-line"><span class="k">Price</span><span class="v">$' + j.price_usd + " · " + fmt(j.price_sats) + ' sats</span></div>' +
        '<div class="kv-line"><span class="k">Backend</span><span class="v">' + j.lightning_backend + '</span></div>' +
        '<div class="kv-line"><span class="k">Payment hash</span><span class="v">' + j.payment_hash + '</span></div>';
      const uri = "lightning:" + String(j.invoice).toUpperCase();
      $("#d-invoice-str").textContent = j.invoice;
      $("#d-wos").href = uri;
      $("#d-copy-status").textContent = "";
      qr(uri);
      $("#d-invoice-box").hidden = false;
      const ps = $("#d-pay-status"); ps.className = "pay-status small"; ps.textContent = "Waiting for payment… checking automatically every 3 seconds.";
      deadline = Date.now() + 15 * 60 * 1000;
      timer = setInterval(() => {
        if (Date.now() > deadline) { stop(); ps.textContent = "Automatic checking stopped after 15 minutes. Press “Check payment” to check again."; return; }
        check(false);
      }, 3000);
    } catch (e) { $("#d-status").textContent = "Error: " + e; }
  });

  async function check(manual) {
    if (!chal || busy) return;
    busy = true;
    try {
      const s = await (await fetch("/api/v1/status?macaroon=" + encodeURIComponent(chal.macaroon), { cache: "no-store" })).json();
      if (s.settled && s.authorization) { stop(); await unlock(s.authorization); }
      else if (s.settled) { stop(); $("#d-pay-status").textContent = "Payment settled, but the wallet did not return a preimage. Contact support with payment hash " + chal.payment_hash + "."; }
      else if (manual) $("#d-pay-status").textContent = "Not paid yet — waiting for payment…";
    } catch (e) { if (manual) $("#d-pay-status").textContent = "Check failed: " + e; }
    busy = false;
  }
  $("#d-check").addEventListener("click", () => check(true));
  $("#d-copy").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText($("#d-invoice-str").textContent); $("#d-copy-status").textContent = "Copied."; }
    catch { $("#d-copy-status").textContent = "Copy failed — select the invoice text manually."; }
  });

  async function unlock(authorization) {
    const r = await fetch("/api/v1/deploy-kit", { headers: { Authorization: authorization }, cache: "no-store" });
    const j = await r.json();
    if (r.status !== 200) { $("#d-pay-status").textContent = "Unlock failed: HTTP " + r.status + " " + (j.error || ""); return; }
    kit = j.proof || j;
    const ps = $("#d-pay-status"); ps.className = "pay-status small ok"; ps.textContent = "Payment confirmed — kit unlocked (HTTP 200).";
    renderKit(kit, j.receipt);
  }

  function save(name, text, type) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: type || "text/plain" }));
    a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }
  function renderKit(k, receipt) {
    $("#d-kit-title").textContent = k.title || "Deployment Kit";
    $("#d-receipt").textContent = receipt ? "Receipt: " + fmt(receipt.amount_sats) + " sats · issued " + receipt.issued_at : "";
    const steps = $("#d-steps"); steps.innerHTML = "";
    (k.quick_install_steps || []).forEach(st => {
      const h = document.createElement("div"); h.className = "small"; h.innerHTML = "<b></b>";
      h.querySelector("b").textContent = st.step + ". " + st.title;
      const pre = document.createElement("pre"); pre.className = "code"; pre.textContent = (st.commands || []).join("\n");
      steps.appendChild(h); steps.appendChild(pre);
    });
    $("#d-hasher").textContent = k.code256_hasher_cpp || "";
    $("#d-miner").textContent = k.code256_miner_py || "";
    $("#d-kit").hidden = false;
    $("#d-kit").scrollIntoView({ behavior: "smooth" });
  }
  document.querySelectorAll("[data-dl]").forEach(b => b.addEventListener("click", () => {
    if (!kit) return;
    const n = b.dataset.dl;
    save(n, n.endsWith(".cpp") ? kit.code256_hasher_cpp : kit.code256_miner_py);
  }));
  $("#d-json").addEventListener("click", () => kit && save("code256-deploy-miner-kit.json", JSON.stringify(kit, null, 2), "application/json"));
})();
