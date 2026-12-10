(function () {
  const api = "/api/extents";
  const title = "区段分配";
  let boundaryLedger = null;

  function currentRef() {
    const input = document.querySelector("#action-form [name='vol_code']");
    const typed = (input && input.value || "").trim();
    return typed || (document.getElementById("boundary-ref") || {}).value || "VOL-A";
  }

  async function refreshBoundary() {
    const ref = currentRef();
    const box = document.getElementById("boundary-box");
    try {
      const ledger = await SM.loadBoundary(ref);
      boundaryLedger = ledger;
      SM.renderBoundary(box, ledger);
      const form = document.getElementById("action-form");
      SM.rememberSubmitText(form);
      // 越界键未清：写口灰死；清界：只亮可推进绿灯
      SM.applyWriteGate(form, !!ledger.blocked, (ledger.reasons || []).slice(0, 2).join("；"));
    } catch (e) {
      if (box) box.textContent = "越界总账读取失败：" + (e.message || e);
    }
  }

  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "ext_code", "vol_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      formal_count: boundaryLedger ? boundaryLedger.formal_count : null,
      bundle_head: (bundle.lines || []).slice(0, 2)
    }, null, 2);
    await refreshBoundary();
  }
  function bind() {
    SM.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SM.flash(e, true));
    const bb = document.getElementById("btn-boundary");
    if (bb) bb.onclick = () => refreshBoundary().catch((e) => SM.flash(e, true));
    const volInput = document.querySelector("#action-form [name='vol_code']");
    if (volInput) volInput.addEventListener("change", () => refreshBoundary());
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      // 前端硬拦兜底：后端是最终闸，页面先把灰死写口的意图挡下
      if (e.target.dataset.boundaryLocked === "1") {
        SM.flash("LBA-OOB 未清，区段写口灰死，先清界再挂靠正式号", true);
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
        const out = await SM.post("/api/map/probe", { text: document.getElementById("probe-text").value });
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
