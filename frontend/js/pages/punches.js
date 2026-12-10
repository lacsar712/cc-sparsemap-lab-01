(function () {
  const api = "/api/punches";
  const title = "打洞回收";
  let boundaryLedger = null;

  function refInput() { return document.getElementById("boundary-ref"); }

  async function refreshBoundary() {
    const ref = (refInput() || {}).value || "VOL-A";
    const box = document.getElementById("boundary-box");
    try {
      const ledger = await SM.loadBoundary(ref.trim());
      boundaryLedger = ledger;
      SM.renderBoundary(box, ledger);
      const form = document.getElementById("action-form");
      SM.rememberSubmitText(form);
      // 越界键未清（含宿主影子段/额度锁）：打洞写口灰死
      SM.applyWriteGate(form, !!ledger.blocked, (ledger.reasons || []).slice(0, 2).join("；"));
    } catch (e) {
      if (box) box.textContent = "越界总账读取失败：" + (e.message || e);
    }
  }

  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "punch_code", "ext_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      reclaim_lock: boundaryLedger ? {
        reclaimable_sectors: boundaryLedger.reclaimable_sectors,
        locked_sectors: boundaryLedger.locked_sectors
      } : null,
      bundle_head: (bundle.lines || []).slice(0, 2)
    }, null, 2);
    await refreshBoundary();
  }
  function bind() {
    SM.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SM.flash(e, true));
    const bb = document.getElementById("btn-boundary");
    if (bb) bb.onclick = () => refreshBoundary().catch((e) => SM.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      if (e.target.dataset.boundaryLocked === "1") {
        SM.flash("宿主区段越界或回收额度被锁，打洞写口灰死，禁止落到空心映射", true);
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
      } catch (ex) { SM.flash(ex, true); await refreshBoundary(); }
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
        const out = await SM.post("/api/map/punch", {
          ext_start: document.getElementById("ext-start").value,
          ext_len: document.getElementById("ext-len").value,
          hole_start: document.getElementById("hole-start").value,
          hole_len: document.getElementById("hole-len").value
        });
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
