const timestamp = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "short", day: "numeric",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const labels = {
  current: "当前记录", obsolete: "对应旧版", previous: "历史记录", saved: "草稿",
  submitted: "已提交", signed: "已签署", unverified: "待核对",
};
const tools = {
  agenda: ["本次安排与待办", "暂无需要处理的随访任务。"],
  previous: ["上次确认的安排", "未查到同意带入本次复诊的确认事项。"],
  reports: ["最近的近况", "未查到可核对的近况。"],
  replies: ["医护回复", "未查到与当前版本对应的署名回复。"],
};

export function patientTimeline({ scope, h, button, read, urgentBox, handleConflict }) {
  const panel = h("details", { id: "patient-timeline", class: "panel pilot-later" },
    h("summary", {}, "就医时间线"));
  const status = h("p", { role: "status", class: "helper" });
  const answer = h("div", { class: "timeline-brief", tabindex: "-1", hidden: true });
  const list = h("ol", { class: "timeline-events" });
  const progress = h("span", { class: "helper", role: "status", tabindex: "-1" });
  const save = button("记住看到这里", "secondary", () => perform("bookmark"));
  const refresh = button("刷新记录", "subtle", () => perform("load"));
  const visit = button("整理复诊要点", "secondary", () => perform("visit"));
  const followup = button("核对近况和回复", "secondary", () => perform("followup"));
  const intro = h("p", { class: "helper" });
  const content = h("div", { hidden: true }, intro,
    h("div", { class: "care-actions" }, visit, followup), answer,
    h("div", { class: "timeline-position" }, progress, save),
    h("p", { class: "helper" }, "书签仅供自己查看，不代替确认回复。最近记录在前，时间为北京时间。"),
    list);
  panel.append(h("div", { class: "timeline-heading" }, status, refresh), content);
  let data, sequence = 0;

  function entry(event) {
    const historical = event.status === "obsolete" || event.status === "previous";
    const label = event.status === "obsolete" && ["report", "correction"].includes(event.kind)
      ? "已更正" : labels[event.status];
    return h("li", { "data-history": historical },
      event.title && h("div", {}, h("strong", {}, event.title), label && h("small", {}, label)),
      h("p", {}, event.text),
      h("footer", {}, event.source, event.at && h("time", { datetime: event.at }, timestamp.format(new Date(event.at)))));
  }

  function showBookmark() {
    const saved = data.bookmark === data.snapshot;
    const wasFocused = document.activeElement === save;
    save.hidden = saved || data.bookmark === null;
    progress.textContent = data.bookmark === null ? "书签暂不可用，仍可查看记录。"
      : saved ? "已记住当前进度" : data.bookmark ? "记录有更新" : "可记住这次查看的进度";
    if (wasFocused && save.hidden) progress.focus();
  }

  function showPlan(plan) {
    const heading = plan.mode === "model" ? "已按查询结果整理" : plan.mode === "fallback"
      ? "规划服务暂不可用，已按固定顺序核对" : "已按固定顺序核对";
    answer.replaceChildren(h("h3", {}, heading), ...plan.steps.map(step => {
      const [title, empty] = step.tool === "replies" && !data.team
        ? ["协调员回复", "未查到本次留言的协调员回复。"] : tools[step.tool];
      return h("section", {}, h("h4", {}, title), step.items.length
        ? h("ul", {}, step.items.map(item => item.notice ? h("li", {}, urgentBox(item.notice, true)) : entry(item)))
        : h("p", { class: "helper" }, empty));
    }), h("p", { class: "helper" }, "各来源分别列出，请按时间和原件核对。不会自动提交或更改安排。"));
    answer.hidden = false;
    answer.focus();
  }

  async function perform(action) {
    if (!scope.current() || !panel.open) return;
    const id = ++sequence;
    const active = () => panel.isConnected && panel.open && id === sequence && scope.current();
    const controls = [save, refresh, visit, followup];
    controls.forEach(node => { node.disabled = true; });
    status.textContent = action === "load" ? "正在读取记录…" : action === "bookmark" ? "正在保存…" : "正在核对记录…";
    const revision = String(scope.revision);
    try {
      if (action === "load") {
        const result = await read("?revision=" + revision);
        if (!active()) return;
        data = result;
        intro.textContent = data.team ? "整理复诊要点时，会核对上次同意带入的安排和本次待办。"
          : "可核对本次复诊安排和协调员回复。";
        answer.hidden = true;
        list.replaceChildren(...data.events.map(entry));
        content.hidden = false;
      } else if (action === "bookmark") {
        const result = await read("/bookmark", { revision, previous: data.bookmark, snapshot: data.snapshot });
        if (!active()) return;
        data.bookmark = result.bookmark;
      } else {
        answer.hidden = true;
        const result = await read("/ask", { revision, goal: action });
        if (!active()) return;
        if (data.snapshot !== result.snapshot) {
          content.hidden = true;
          status.textContent = "就医记录已有更新，请刷新记录。";
          return;
        }
        showPlan(result);
      }
      status.textContent = data.more ? "最近 " + data.events.length + " 条记录" : "可查看 " + data.events.length + " 条记录";
      showBookmark();
    } catch (error) {
      if (!active()) return;
      if ([401, 404].includes(error.status)) return handleConflict(error);
      if ([403, 409].includes(error.status) || action === "load") content.hidden = true;
      status.textContent = error.message || "暂时无法读取，请刷新记录。";
    } finally {
      if (active()) controls.forEach(node => { node.disabled = false; });
    }
  }

  panel.addEventListener("plan-history-close", () => { panel.open = false; });
  panel.addEventListener("toggle", () => {
    if (panel.open) void perform("load");
    else {
      sequence++;
      data = null;
      content.hidden = true;
      list.replaceChildren();
      answer.replaceChildren();
    }
  });
  return panel;
}
