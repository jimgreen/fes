(function () {
  "use strict";
  const $ = s => document.querySelector(s);
  const keyValue = raw => Number.isSafeInteger(Number(raw)) ? Number(raw) : raw;
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
  async function api(path, options = {}) {
    const {headers, ...request} = options;
    const response = await fetch(path, {...request, headers:{"Content-Type":"application/json", ...(headers || {})}});
    const body = await response.json();
    if (!response.ok) throw new Error(body.error?.message || "请求失败");
    return body;
  }
  function message(text, error = false) {
    $("#message").textContent = text || "";
    $("#message").className = "message" + (error ? " error" : "");
  }
  const PAGE_SIZE = 200;
  let allPoints = [], pointByKey = new Map(), editingPoint = null;
  let pointPage = 0, renderedKeys = [], renderedSnapshot = [];
  let activeKind = document.querySelector("[data-iec-point-tab][aria-selected='true']")?.dataset.iecPointTab || "yc";
  function pointBody() { return document.querySelector(`[data-iec-point-panel="${activeKind}"] tbody`) || $("#points"); }
  const pointKey = (kind, pointNo) => `${kind}:${String(pointNo)}`;
  function ensurePager(body) {
    const table = body?.closest("table");
    if (!table || !table.parentElement) return null;
    let pager = table.parentElement.querySelector(".iec104-pager");
    if (!pager) {
      pager = document.createElement("div");
      pager.className = "table-pager iec104-pager";
      pager.innerHTML = '<button type="button" data-iec-page="prev">上一页</button><span data-iec-page-info></span><button type="button" data-iec-page="next">下一页</button>';
      pager.addEventListener("click", ev => {
        const btn = ev.target.closest("button[data-iec-page]");
        if (!btn || btn.disabled) return;
        pointPage = Math.max(0, pointPage + (btn.dataset.iecPage === "next" ? 1 : -1));
        renderedKeys = [];
        renderPoints(allPoints);
      });
      table.parentElement.append(pager);
    }
    return pager;
  }
  function setPointTab(kind) {
    activeKind = ["yc", "yx", "yk", "yt"].includes(kind) ? kind : "yc";
    pointPage = 0;
    renderedKeys = [];
    document.querySelectorAll("[data-iec-point-tab]").forEach(tab => {
      const active = tab.dataset.iecPointTab === activeKind;
      tab.setAttribute("aria-selected", active ? "true" : "false");
      tab.tabIndex = active ? 0 : -1;
    });
    document.querySelectorAll("[data-iec-point-panel]").forEach(panel => { panel.hidden = panel.dataset.iecPointPanel !== activeKind; });
    renderPoints(allPoints);
  }
  function renderPoints(items) {
    allPoints = items || [];
    pointByKey = new Map(allPoints.map(point => [pointKey(point.kind, point.pnt_no), point]));
    const body = pointBody();
    if (!body) return;
    const points = allPoints.filter(point => point.kind === activeKind);
    const totalPages = Math.max(1, Math.ceil(points.length / PAGE_SIZE));
    if (pointPage >= totalPages) pointPage = totalPages - 1;
    const slice = points.slice(pointPage * PAGE_SIZE, (pointPage + 1) * PAGE_SIZE);
    const pager = ensurePager(body);
    if (pager) {
      pager.hidden = points.length <= PAGE_SIZE;
      pager.querySelector("[data-iec-page='prev']").disabled = pointPage <= 0;
      pager.querySelector("[data-iec-page='next']").disabled = pointPage + 1 >= totalPages;
      pager.querySelector("[data-iec-page-info]").textContent = `第 ${pointPage + 1} / ${totalPages} 页 · 共 ${points.length} 点`;
    }
    if (!slice.length) {
      renderedKeys = [];
      renderedSnapshot = [];
      body.innerHTML = '<tr><td colspan="7">暂无点</td></tr>';
      return;
    }
    const keys = slice.map(p => pointKey(p.kind, p.pnt_no));
    const snap = slice.map(p => [p.kind, p.pnt_no, p.io_address ?? "—", p.type_id ?? "—", p.value, p.status].map(v => String(v ?? "")));
    const stable = keys.length === renderedKeys.length && body.rows && body.rows.length === keys.length
      && keys.every((k, i) => k === renderedKeys[i]);
    if (stable) {
      for (let i = 0; i < snap.length; i++) {
        const prev = renderedSnapshot[i] || [];
        for (let c = 0; c < 6; c++) {
          if (snap[i][c] !== prev[c]) body.rows[i].cells[c].textContent = snap[i][c];
        }
      }
      renderedSnapshot = snap;
      return;
    }
    const fragment = document.createDocumentFragment();
    for (let i = 0; i < slice.length; i++) {
      const point = slice[i];
      const tr = document.createElement("tr");
      tr.dataset.pointKind = point.kind;
      tr.dataset.pointNo = String(point.pnt_no);
      for (const value of snap[i]) {
        tr.insertCell().textContent = value;
      }
      const action = tr.insertCell();
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.pointEdit = keys[i];
      button.textContent = "编辑";
      action.append(button);
      fragment.append(tr);
    }
    body.replaceChildren(fragment);
    renderedKeys = keys;
    renderedSnapshot = snap;
  }
  function openPointEditor(point) {
    if (!point) return;
    editingPoint = point;
    $("#edit-kind").value = point.kind || "";
    $("#edit-point").value = point.pnt_no ?? "";
    $("#edit-ioa").value = point.io_address ?? "—";
    $("#edit-type-id").value = point.type_id ?? "—";
    $("#edit-value").value = point.value === true ? "1" : point.value === false ? "0" : point.value ?? "";
    $("#edit-status").value = point.status ?? 0;
    const dialog = $("#point-editor");
    if (dialog.showModal) dialog.showModal(); else dialog.setAttribute("open", "");
  }
  function closePointEditor() {
    const dialog = $("#point-editor");
    if (dialog.close) dialog.close(); else dialog.removeAttribute("open");
    editingPoint = null;
  }
  function render(status, points) {
    const maxConn = Number(status.max_connections ?? status.config?.max_connections ?? 0);
    const openConn = Number(status.open_connections ?? status.active_connections ?? 0);
    const rejConn = Number(status.rejected_connections ?? 0);
    const connText = `${openConn} / ${maxConn > 0 ? maxConn : "不限"}${rejConn > 0 ? ` · 拒${rejConn}` : ""}`;
    $("#status-grid").innerHTML = [["运行状态",status.running ? "运行中" : "已停止"], ["RTU",status.rtu_id || "未选择"], ["连接",connText], ["点数",status.point_count || 0], ["错误",status.last_error || "无"]]
      .map(([label,value]) => `<div class="metric"><b>${esc(value)}</b><span>${esc(label)}</span></div>`).join("");
    $("#status-json").textContent = JSON.stringify(status,null,2);
    if (points) renderPoints(points.items || []);
    $("#connections").innerHTML = (status.connections || []).map(c => `<div>[${esc(c.time)}] ${esc(c.ip)}</div>`).join("") || "暂无连接";
    $("#start").disabled = !!status.running;
    $("#stop").disabled = !status.running;
  }
  const configForm = $("#config-form");
  const form = protocolForm(configForm);
  lockProtocolConfiguration(configForm);
  function pointsVisible() {
    const panel = document.querySelector('[data-tab-panel="points"]');
    if (panel) return !panel.hidden && panel.offsetParent !== null;
    const body = pointBody();
    return Boolean(body && body.offsetParent !== null);
  }
  function load(background = false) {
    return form.refresh(() => {
      const fetchPoints = !background || pointsVisible();
      return Promise.all([
        api("/api/iec104/status"),
        fetchPoints ? api("/api/iec104/points?view=table") : Promise.resolve(null),
      ]);
    }, ([status,points]) => {
      render(status.item,points);
      const config = status.item.config || {};
      for (const [id, value] of [["bind-ip", config.bind_ip], ["port", config.port],
        ["rtu-id", config.rtu_id], ["max-connections", config.max_connections ?? 0],
        ["ip-whitelist", config.ip_whitelist ?? ""],
        ["tick-rate", config.tick_rate_ms ?? 100]]) {
        const input = $("#" + id);
        if (input && form.editableFromServer(input)) input.value = value ?? "";
      }
      message("");
    }, error => message(error.message,true), background === true);
  }
  $("#config-form").onsubmit = async event => {
    event.preventDefault();
    if (configForm.dataset.configurationReadonly) { message("配置请到“数据与定义 → 通道数据”修改"); return; }
    try {
      await form.save(() => api("/api/iec104/config", {method:"PATCH", body:JSON.stringify({
        bind_ip:$("#bind-ip").value.trim(), port:Number($("#port").value),
        rtu_id:$("#rtu-id").value ? keyValue($("#rtu-id").value) : null,
        max_connections:Number($("#max-connections").value),
        ip_whitelist:$("#ip-whitelist") ? $("#ip-whitelist").value.trim() : "",
        tick_rate_ms:Number($("#tick-rate").value),
      })}));
      await load(false);
      message("配置已保存");
    } catch (error) { message(error.message,true); }
  };
  let actionBusy = false;
  for (const action of ["start","stop"]) $("#" + action).onclick = async () => {
    if (actionBusy) return;
    if (action === "stop" && typeof window.scadaConfirm === "function"
      && !(await window.scadaConfirm("确认停止 IEC104 规约服务？", { title: "确认停止", confirmText: "确认停止", danger: true }))) {
      return;
    }
    actionBusy = true;
    const btn = $("#" + action);
    if (btn) btn.disabled = true;
    try {
      await api("/api/iec104/" + action, {method:"POST", body:"{}"});
      await load(false);
      message(action === "start" ? "服务已启动" : "服务已停止");
    } catch (error) { message(error.message,true); }
    finally { actionBusy = false; if (btn) btn.disabled = false; }
  };
  $("#refresh").onclick = () => load(false);
  $("#point-editor-form").onsubmit = async event => {
    event.preventDefault();
    if (actionBusy) return;
    const submitBtn = $("#point-editor-form button[type='submit']");
    actionBusy = true;
    if (submitBtn) submitBtn.disabled = true;
    try {
      if (!editingPoint) throw new Error("请先选择要编辑的点");
      const kind = editingPoint.kind, input = $("#edit-value").value.trim(), numeric = Number(input);
      if (!input || !Number.isFinite(numeric)) throw new Error("值必须是有限数字");
      if ((kind === "yx" || kind === "yk") && numeric !== 0 && numeric !== 1) throw new Error("遥信/遥控值只能为 0 或 1");
      const value = kind === "yx" || kind === "yk" ? numeric === 1 : numeric;
      const status = Number($("#edit-status").value);
      if (!Number.isInteger(status)) throw new Error("状态必须是整数");
      const headers = editingPoint._version == null ? {} : {"If-Match":String(editingPoint._version)};
      await api(`/api/iec104/points/${encodeURIComponent(kind)}/${encodeURIComponent(editingPoint.pnt_no)}`, {
        method:"PATCH", headers, body:JSON.stringify({value, status})
      });
      closePointEditor();
      await load(false);
      message("点值已更新");
    } catch (error) { message(error.message,true); }
    finally { actionBusy = false; if (submitBtn) submitBtn.disabled = false; }
  };
  $("#point-editor-cancel").onclick = closePointEditor;
  $("#full-update").onclick = async () => {
    if (actionBusy) return;
    actionBusy = true;
    $("#full-update").disabled = true;
    try {
      await api("/api/iec104/update/full", {method:"POST", body:JSON.stringify({values:{}})});
      await load(false);
      message("已执行全量更新");
    } catch (error) { message(error.message,true); }
    finally { actionBusy = false; $("#full-update").disabled = false; }
  };
  document.querySelectorAll("[data-iec-point-tab]").forEach(tab => tab.addEventListener("click", () => { setPointTab(tab.dataset.iecPointTab); load(true); }));
  document.addEventListener("click", event => {
    const button = event.target.closest("button[data-point-edit]");
    if (button) openPointEditor(pointByKey.get(button.dataset.pointEdit));
  });
  document.addEventListener("dblclick", event => {
    const row = event.target.closest("tbody tr[data-point-kind]");
    if (row) openPointEditor(pointByKey.get(pointKey(row.dataset.pointKind, row.dataset.pointNo)));
  });
  setPointTab(activeKind);
  load();
  setInterval(() => { if (!document.hidden && !document.querySelector("dialog[open]")) load(true); }, 5000);
})();
