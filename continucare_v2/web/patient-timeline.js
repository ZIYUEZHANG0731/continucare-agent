const timestamp = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "short", day: "numeric",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const labels = {
  current: "当前记录", obsolete: "对应旧版", previous: "历史记录", saved: "草稿",
  submitted: "已提交", signed: "已签署", unverified: "待核对",
};
const tools = {
  history: ["跨科签署事项", "未查到本次已带入的跨科记录。"],
  agenda: ["本次安排与待办", "暂无需要处理的随访任务。"],
  previous: ["上次确认的安排", "未查到同意带入本次复诊的确认事项。"],
  reports: ["最近的近况", "未查到可核对的近况。"],
  replies: ["医护回复", "未查到与当前版本对应的署名回复。"],
  earlier: ["本次较早的医护回复", "未查到本次更早的署名回复。"],
};

const supplements = {
  history: "补查已带入的跨科记录", reports: "补查近期近况", agenda: "补查本次待办",
  previous: "补查同科签署事项", replies: "补查医护回复", earlier: "补查本次较早回复",
};

function toolLabels(tool, team) {
  if (tool === "earlier" && !team) return ["本次较早的协调员回复", "未查到本次更早的协调员回复。"];
  return tool === "replies" && !team ? ["协调员回复", "未查到本次留言的协调员回复。"] : tools[tool];
}

function sourceList(h, items) {
  return h("ul", {}, items.map(item => h("li", {},
    item.title && h("strong", {}, item.title),
    h("p", { class: "record-text" }, item.text),
    h("small", {}, item.source, item.at && " · " + timestamp.format(new Date(item.at))))));
}

function resolutionNote(h, step) {
  const check = step.resolution;
  if (!check) return null;
  const note = check.status === "supported"
    ? check.reason === "patient_record" ? "这是你记录的准备情况，具体要求请向医护确认。"
      : "回复里可能有具体指引，请核对原文。不能据此判断材料是否齐全。"
    : check.status === "unsupported" ? "这些记录没有回答材料准备问题。"
    : check.reason === "conflict" ? "记录中的要求不一致，还需向医护确认。"
    : check.reason === "unavailable" ? "暂时无法核对这条回复，还需向医护确认。"
    : "这次查到的内容还需向医护确认。";
  return h("p", { class: "resolution-note" }, note);
}

// A refresh can render the same answer again while the acknowledgement is in flight.
const feedbackRequests = new WeakMap();

function feedbackPanel(review, { h, button, scope, read, question, handleConflict, panel }) {
  const status = h("p", { role: "status", tabindex: "-1" });
  const actions = h("div", { class: "care-actions" },
    button("解决了", "secondary", () => submit("yes")),
    button("还没解决", "secondary", () => submit("no")));
  const box = h("section", { class: "timeline-feedback" },
    h("h4", {}, "补查的回复解决问题了吗？"), actions, status);
  const current = () => box.isConnected && scope.current() && (!panel || panel.open);

  function submit(result) {
    if (!current() || feedbackRequests.has(review)) return;
    const task = read("/feedback", {
      revision: String(scope.revision), basis: review.feedback, result, ...(question && { question }),
    }).then(receipt => {
      if (receipt.helpful !== (result === "yes")) throw new Error();
      return result === "yes" ? "已收到你的反馈，谢谢。" : "已收到你的反馈。仍有疑问时，请联系医护。";
    });
    feedbackRequests.set(review, task);
    void show(task);
  }

  async function show(task) {
    status.textContent = "正在提交反馈…";
    if (actions.contains(document.activeElement)) status.focus({ preventScroll: true });
    for (const node of actions.children) node.disabled = true;
    try {
      const message = await task;
      if (!current()) return;
      status.textContent = message;
    } catch (error) {
      if (!current()) return;
      if ([401, 404].includes(error.status)) return handleConflict(error);
      if (error.status === 409) status.textContent = "这次补查已反馈或已更新，请重新核对。";
      else if (error.status === 403) status.textContent = "这次补查已无法反馈，请重新核对。";
      else {
        feedbackRequests.delete(review);
        status.textContent = "未能确认反馈是否送达，请稍后重试。";
        for (const node of actions.children) node.disabled = false;
        return;
      }
    }
    box.querySelector("h4").textContent = "补查反馈";
    actions.remove();
  }

  if (feedbackRequests.has(review)) void show(feedbackRequests.get(review));
  return box;
}

export function preparationEvidence(review, options) {
  const { h, button, retry, urgentBox } = options;
  const clarification = review.clarify === "document" ? "你想核对哪份材料？请在问题里写明材料名称。"
    : review.clarify === "task" ? "你想确认什么？比如要不要带去，或医护有没有收到。" : "";
  const previsit = review.items.find(item => item.kind === "previsit");
  const details = review.steps.filter(step => !(step.tool === "agenda" && previsit?.text === step.items[0]?.text));
  const earlier = details.find(step => step.tool === "earlier");
  const recent = details.find(step => step.tool === "replies");
  const conflict = earlier?.resolution?.reason === "conflict" && recent?.resolution?.reason === "conflict";
  const status = {
    manual: "已按你的选择补查", fallback: "规划服务暂不可用，已按固定顺序核对",
    local: "已按固定顺序核对", model: "已按查询结果整理",
  };
  return h("div", { class: "timeline-brief preparation-review" },
    conflict && h("p", { class: "resolution-note" }, "回复里的材料要求不一致或有变更，请先向医护确认。"),
    clarification && h("div", {},
      h("p", { class: "resolution-note", id: "preparation-clarification" }, clarification),
      button("补充问题", "secondary", options.clarify,
        { "aria-controls": "guide-question", "aria-describedby": "preparation-clarification" })),
    review.checked.length > 0 && h("p", {}, "你已勾选 · " + review.checked.join("、")),
    h("p", { class: "helper" }, "勾选只记录你的准备进度。材料是否齐全，请和医护核对。"),
    sourceList(h, review.items),
    review.history_missing && h("p", {}, "当前随访无法核对跨科记录，请联系随访团队。"),
    details.map(step => {
      const [title, empty] = toolLabels(step.tool, review.team);
      const heading = step === earlier ? { id: "earlier-replies-title", tabindex: "-1" } : {};
      const covered = conflict && (step === recent || step === earlier);
      return h("section", {}, h("h4", heading, earlier && step === recent ? "最近两条" + title : title),
        !covered && resolutionNote(h, step), step.state === "unavailable"
          ? h("p", {}, "暂时无法核对跨科记录。", button("重试未完成的查询", "secondary", c => retry(c, review.retry)))
          : step.items[0]?.notice ? urgentBox(step.items[0].notice, true)
          : step.items.length ? sourceList(h, step.items) : h("p", { class: "helper" }, empty));
    }),
    review.feedback && feedbackPanel(review, options),
    h("p", { class: "helper" }, status[review.mode] + "。未自动发送留言或更改安排。"),
    review.offers.length > 0 && h("div", { class: "care-actions" }, review.offers.map(offer =>
      button(supplements[offer.tool], "secondary", c => retry(c, offer.retry)))));
}

export function patientTimeline({ scope, h, button, icon, read, urgentBox, handleConflict, crossSpecialty, sharingChanged }) {
  const summary = h("summary", {}, icon("timeline"), "就医时间线");
  const panel = h("details", { id: "patient-timeline", class: "pilot-later" }, summary);
  let prepareOnOpen = false;
  const quick = button([icon("spark"), "整理复诊要点"], "timeline-quick secondary", () => {
    if (!scope.current() || panel.open) return;
    prepareOnOpen = true;
    panel.open = true;
    summary.focus({ preventScroll: true });
  }, { "aria-label": "一键整理复诊要点", "aria-controls": "patient-timeline" });
  const status = h("p", { role: "status", class: "helper" });
  const answer = h("div", { class: "timeline-brief", tabindex: "-1", hidden: true });
  const list = h("ol", { class: "timeline-events" });
  const progress = h("span", { class: "helper", role: "status", tabindex: "-1" });
  const save = button("记住看到这里", "secondary", () => perform("bookmark"));
  const refresh = button("刷新记录", "subtle", () => perform("load"));
  const visit = button([icon("spark"), "整理复诊要点"], "secondary", () => perform("visit"));
  const followup = button("核对近况和回复", "secondary", () => perform("followup"));
  const memory = h("section", { class: "timeline-memory", hidden: true, tabindex: "-1" });
  const manage = button("跨科就诊记录", "subtle", () => perform("memory"));
  const combine = button("整理跨科复诊", "secondary", () => perform("continuity"));
  const intro = h("p", { class: "helper" });
  const content = h("div", { hidden: true }, intro,
    h("div", { class: "care-actions" }, visit, followup, crossSpecialty && [manage, combine]), memory, answer,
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

  function showMemory(current, message) {
    function card(item, shared) {
      const line = entry({ ...item, title: item.specialty_label + " · " + item.appointment,
        source: "签署医生 · " + item.source });
      line.append(button(shared ? "撤回带入" : "带入本次就诊", shared ? "subtle" : "secondary",
        () => perform("memory", { round: current.round, source_round: item.source_round,
          source_version: String(item.source_version), basis: item.basis,
          operation: shared ? "revoke" : "share", request_id: crypto.randomUUID() })));
      return line;
    }
    const { entries, candidates, specialty_label: department } = current;
    const rows = [];
    if (entries.length) rows.push(h("h4", {}, "已带入" + department),
      h("ul", {}, entries.map(item => card(item, true))));
    if (candidates.length) rows.push(h("h4", {}, "仅自己可见"),
      h("ul", {}, candidates.map(item => card(item, false))));
    memory.replaceChildren(h("h3", {}, "选择其他科室的签署事项"),
      h("p", { role: "status" }, message || (rows.length
        ? "带入后，本次" + department + "的接诊医生可以查看所选原文。你可随时撤回。"
        : "暂无可带入的签署事项。只能选择同一院内档案中同意保留的记录。")),
      ...rows, button("收起记录", "subtle", () => {
        memory.hidden = true;
        memory.replaceChildren();
        manage.focus();
      }));
    memory.hidden = false;
    memory.focus();
  }

  function showPlan(plan, goal) {
    const offers = [...plan.offers, ...(plan.discovery || [])];
    const heading = plan.mode === "manual" ? "已按你的选择补查"
      : plan.mode === "model" ? "已按查询结果整理" : plan.mode === "fallback"
      ? "规划服务暂不可用，已按固定顺序核对" : "已按固定顺序核对";
    answer.replaceChildren(h("h3", {}, heading),
      ...(plan.recovered ? [h("p", {}, "已重试并取回跨科记录。")] : []),
      ...plan.steps.map(step => {
        const [title, empty] = toolLabels(step.tool, data.team);
        if (step.state === "unavailable") return h("section", {}, h("h4", {}, title),
          h("p", {}, "暂时无法读取跨科记录，以下结果可能不完整。"),
          button("重试未完成的查询", "secondary", () => perform(goal, { retry: plan.retry })));
        return h("section", {}, h("h4", {}, title), resolutionNote(h, step), step.items.length
          ? h("ul", {}, step.items.map(item => item.notice ? h("li", {}, urgentBox(item.notice, true)) : entry(item)))
          : h("p", { class: "helper" }, empty));
      }),
      ...(plan.feedback ? [feedbackPanel(plan, { h, button, scope, read, handleConflict, panel })] : []),
      ...(offers.length ? [h("div", { class: "care-actions" }, offers.map(offer =>
        button(supplements[offer.tool], "secondary", () => perform(goal, { retry: offer.retry }))))] : []),
      h("p", { class: "helper" }, "各来源分别列出，请按时间和原件核对。不会自动提交或更改安排。"));
    answer.hidden = false;
    if (panel.contains(document.activeElement) || document.activeElement === document.body) answer.focus();
  }

  async function perform(action, fields) {
    if (!scope.current() || !panel.open) return;
    const id = ++sequence;
    const active = () => panel.isConnected && panel.open && id === sequence && scope.current();
    const controls = [...panel.querySelectorAll("button")];
    controls.forEach(node => { node.disabled = true; });
    panel.setAttribute("aria-busy", "true");
    const loading = action === "load" || action === "prepare";
    status.textContent = loading ? "正在读取记录…" : action === "bookmark" ? "正在保存…" : "正在核对记录…";
    const revision = String(scope.revision);
    if (action !== "bookmark") {
      answer.hidden = memory.hidden = true;
      answer.replaceChildren();
      memory.replaceChildren();
    }
    try {
      if (loading) {
        const result = await read("?revision=" + revision);
        if (!active()) return;
        data = result;
        intro.textContent = data.team ? "整理复诊要点时，会核对上次同意带入的安排和本次待办。"
          : "可核对本次复诊安排和协调员回复。";
        answer.hidden = true;
        list.replaceChildren(...data.events.map(entry));
        content.hidden = false;
        if (action === "prepare") {
          status.textContent = "正在整理复诊要点…";
          action = "visit";
        }
      }
      if (action === "memory") {
        if (fields) {
          sharingChanged();
          await read("/memory", { ...fields, revision });
        }
        if (!active()) return;
        const current = await read("/memory?revision=" + revision);
        if (!active()) return;
        const message = !fields ? "" : fields.operation === "share"
          ? "已带入本次就诊，接诊医生可查看所选原文。" : "已撤回，本次就诊不再显示这条原文。";
        showMemory(current, message);
      } else if (action === "bookmark") {
        const result = await read("/bookmark", { revision, previous: data.bookmark, snapshot: data.snapshot });
        if (!active()) return;
        data.bookmark = result.bookmark;
      } else if (action !== "load") {
        answer.hidden = true;
        const result = await read("/ask", { revision, goal: action, ...fields });
        if (!active()) return;
        if (data.snapshot !== result.snapshot) {
          content.hidden = true;
          status.textContent = "就医记录已有更新，请刷新记录。";
          return;
        }
        showPlan(result, action);
      }
      status.textContent = data.more ? "最近 " + data.events.length + " 条记录" : "可查看 " + data.events.length + " 条记录";
      showBookmark();
    } catch (error) {
      if (!active()) return;
      if ([401, 404].includes(error.status)) return handleConflict(error);
      if ([403, 409].includes(error.status) || loading) content.hidden = true;
      status.textContent = error.message || "暂时无法读取，请刷新记录。";
    } finally {
      if (active()) {
        panel.removeAttribute("aria-busy");
        controls.forEach(node => { node.disabled = false; });
      }
    }
  }

  panel.addEventListener("plan-history-close", () => { panel.open = false; });
  panel.addEventListener("toggle", () => {
    const prepare = prepareOnOpen;
    prepareOnOpen = false;
    if (panel.open) void perform(prepare ? "prepare" : "load");
    else {
      sequence++;
      panel.removeAttribute("aria-busy");
      data = null;
      content.hidden = true;
      list.replaceChildren();
      answer.replaceChildren();
      memory.replaceChildren();
      memory.hidden = true;
    }
  });
  return h("div", { class: "panel timeline-access" }, panel, quick);
}

export function toolLearningReview({ h, button, request }) {
  const path = "/api/terminal/tool-learning";
  const empty = {
    previous: "未查到同科安排", replies: "暂无署名回复", history_unavailable: "跨科服务暂不可用",
    history: "未查到已带入的跨科记录", reports: "未查到近期近况", reports_unresolved: "近况未回答准备问题",
    replies_gap: "最近两条回复未回答准备问题",
    action_gap: "最近两条署名回复提到材料但未说明所问操作",
  };
  const names = {
    agenda: "核对本次待办", history: "查询已带入的跨科记录", reports: "核对近期近况",
    previous: "核对同科签署事项", replies: "核对医护回复", earlier: supplements.earlier,
  };
  const states = { observing: "观察中", candidate: "等待新病例验证", verified: "已验证", active: "已启用", paused: "已暂停" };
  const status = h("p", { role: "status", tabindex: "-1" });
  const list = h("ul", { class: "care-conversation" });
  const panel = h("details", { class: "panel pilot-form-sheet", id: "terminal-tool-learning" },
    h("summary", {}, "查询失败与恢复策略"),
    h("p", { class: "helper" }, "只调整查询顺序或重试。最近三名患者须连续补查成功，且本轮成功数至少是失败数的两倍。启用后遇到反例会自动暂停。"),
    status, list);
  let generation = 0;
  function causeSummary(causes) {
    const counts = [
      ["未找到对应材料", causes.source],
      ["已找到材料，答复未对上或核验有分歧", causes.reading],
      ["证据待核实", causes.uncertain],
      ["核验服务暂不可用", causes.unavailable],
    ];
    return h("section", { class: "review-evidence", "aria-label": "补查情况" },
      h("h4", {}, "补查情况 · 累计患者数"),
      h("p", {}, "每项按患者去重，同一人可计入多项。"),
      h("dl", { class: "rebooking-facts" }, counts.map(([label, count]) =>
        h("div", { class: "question-meta" }, h("dt", {}, label), h("dd", { class: "care-phase" }, count + " 人")))));
  }
  function row(rule) {
    const { goal, failed, recovery, basis } = rule;
    const action = failed === "history_unavailable" ? "自动重试一次" : names[recovery];
    const decide = operation => refresh({ goal, failed, recovery, basis, operation });
    return h("li", { class: "care-message" },
      h("strong", {}, empty[failed] + "时，" + action),
      rule.discovered && h("div", { class: "helper" }, "从患者主动补查中发现"),
      h("p", {}, states[rule.state] + " · 本轮成功 " + rule.positive + "，失败 " + rule.negative
        + "，最近连续成功 " + rule.consecutive_positive + " 次"),
      failed === "action_gap" && h("p", {},
        "本轮连续成功覆盖材料 " + rule.subjects + " 类，操作 " + rule.operations + " 类。两项都须达到 2 类才可启用。"),
      "pending" in rule && h("div", { class: "helper" },
        "这条路径须由患者确认解决才计为成功。本轮待反馈 " + rule.pending + "。"),
      (rule.helpful > 0 || rule.unhelpful > 0) && h("p", {},
        "患者累计反馈 · 已解决 " + rule.helpful + "，未解决 " + rule.unhelpful),
      rule.last_decision === "counterexample" && h("p", {},
        recovery === "earlier" ? "上次由系统自动暂停。" : "上次因补查失败自动暂停。"),
      rule.causes && causeSummary(rule.causes),
      failed === "action_gap" && h("p", { class: "helper" },
        "只有补查后仍未说明所问操作或患者反馈“还没解决”时才会自动暂停。待核实或暂时无法核对时不计入成败。"),
      failed === "replies_gap" && h("p", { class: "helper" },
        "启用后，未找到对应材料或患者反馈“还没解决”时才会自动暂停。"),
      rule.can_approve && button("审核并启用", "secondary", () => decide("approve")),
      rule.can_pause && button("暂停策略", "secondary", () => decide("pause")));
  }
  async function refresh(fields) {
    const id = ++generation;
    const active = () => panel.isConnected && panel.open && generation === id;
    list.replaceChildren();
    status.textContent = fields ? "正在保存…" : "正在核对恢复记录…";
    try {
      if (fields) await request(path, fields);
      const result = await request(path);
      if (!active()) return;
      list.replaceChildren(...result.rules.map(row));
      status.textContent = !fields ? "按独立患者统计。审核前请核对成功和失败次数。"
        : fields.operation === "approve" ? "已启用恢复策略。" : "已暂停恢复策略。";
      if (fields) status.focus();
    } catch (error) {
      if (active()) status.replaceChildren(error.message, button("刷新策略", "subtle", () => refresh()));
    }
  }
  panel.addEventListener("toggle", () => {
    if (panel.open) void refresh();
    else { generation++; list.replaceChildren(); }
  });
  return panel;
}
