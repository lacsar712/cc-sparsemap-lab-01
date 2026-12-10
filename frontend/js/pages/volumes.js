(function () {
  const api = "/api/volumes";
  const title = "卷册登记";
  let globalOverview = null;

  async function refreshBoundary() {
    const gbox = document.getElementById("global-boundary-box");
    const box = document.getElementById("boundary-box");
    try {
      globalOverview = await SM.loadBoundary("");
      SM.renderGlobalBoundary(gbox, globalOverview);
      const ref = (document.getElementById("boundary-ref") || {}).value || "VOL-A";
      const ledger = await SM.loadBoundary(ref.trim());
      SM.renderBoundary(box, ledger);
      // 卷册登记写口：任一卷越界未清即灰死，避免在越界意图未清时继续登记新正式卷
      const form = document.getElementById("action-form");
      SM.rememberSubmitText(form);
      SM.applyWriteGate(form, globalOverview.global_light === "红",
        "阻断卷：" + (globalOverview.blocked_volumes || []).join(", "));
    } catch (e) {
      if (gbox) gbox.textContent = "越界总账读取失败：" + (e.message || e);
    }
  }

  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "vol_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      boundary: globalOverview ? {
        global_light: globalOverview.global_light,
        blocked_volumes: globalOverview.blocked_volumes,
        cutover: globalOverview.cutover
      } : null,
      bundle_head: (bundle.lines || []).slice(0, 2)
    }, null, 2);
    await refreshBoundary();
  }
  function bind() {
    SM.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SM.flash(e, true));
    const gb = document.getElementById("btn-global-boundary");
    if (gb) gb.onclick = () => refreshBoundary().catch((e) => SM.flash(e, true));
    const bb = document.getElementById("btn-boundary");
    if (bb) bb.onclick = () => refreshBoundary().catch((e) => SM.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      if (e.target.dataset.boundaryLocked === "1") {
        SM.flash("存在未清越界键，卷册登记写口灰死，先清界再登记", true);
        return;
      }
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await SM.post(api, body);
        SM.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
      } catch (ex) { SM.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await SM.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        SM.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { SM.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const out = await SM.post("/api/map/volume", { sector: 512, capacity: document.getElementById("cap-try").value });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { SM.flash(ex, true); }
    };
  }
  function start() {
    bind();
    setTimeout(async () => {
      try { await SM.boot(title); await refresh(); }
      catch (e) { SM.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
