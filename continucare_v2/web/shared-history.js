const signedTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "short", day: "numeric",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function updateOpenHistory(event) {
  document.querySelector("#doctor-shared-history[open]")?.dispatchEvent(new Event(event));
}

window.addEventListener("blur", () => updateOpenHistory("clear-shared-history"));
window.addEventListener("focus", () => updateOpenHistory("refresh-shared-history"));
window.addEventListener("pagehide", () => updateOpenHistory("clear-shared-history"));
window.addEventListener("pageshow", event => {
  if (event.persisted) updateOpenHistory("refresh-shared-history");
});
document.addEventListener("visibilitychange", () => {
  updateOpenHistory(document.hidden ? "clear-shared-history" : "refresh-shared-history");
});

export function sharedHistory({ h, button, read, revision }) {
  const status = h("p", { role: "status", class: "helper" });
  const records = h("ol", { class: "timeline-events" });
  const refresh = button("刷新分享记录", "subtle", () => void load());
  const panel = h("details", { id: "doctor-shared-history", class: "panel pilot-later previsit-panel" },
    h("summary", {}, "患者分享的跨科记录"),
    h("div", { class: "timeline-heading" }, status, refresh), records);
  let generation = 0;

  function clear() {
    generation++;
    records.replaceChildren();
    status.textContent = "";
  }

  function citation(record) {
    const at = new Date(record.at);
    return h("li", {}, h("strong", {}, record.specialty_label + " · " + record.appointment),
      h("blockquote", { class: "record-text" }, record.text),
      h("p", { class: "helper" }, record.source + " 签署",
        record.at && !Number.isNaN(at.getTime()) && h("time", { datetime: record.at }, " · " + signedTime.format(at))));
  }

  async function load() {
    if (!panel.isConnected || !panel.open || document.hidden) return;
    clear();
    const pending = generation;
    const current = () => panel.isConnected && panel.open && !document.hidden && pending === generation;
    status.textContent = "正在核对患者的分享授权…";
    try {
      const result = await read(revision);
      if (!current()) return;
      records.replaceChildren(...result.entries.map(citation));
      status.textContent = result.entries.length ? "患者已分享以下医生签署的原文。"
        : "本次接诊没有可查看的跨科分享记录。";
    } catch (problem) {
      if (!current()) return;
      status.textContent = [401, 403, 404, 409].includes(problem.status)
        ? "本次接诊或分享授权已有变化，请重新核对。"
        : "暂时无法读取分享记录，可以刷新重试。";
    }
  }

  panel.addEventListener("clear-shared-history", clear);
  panel.addEventListener("refresh-shared-history", () => void load());
  panel.addEventListener("toggle", () => {
    if (panel.open) void load();
    else clear();
  });
  return panel;
}
