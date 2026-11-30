const workspace = document.querySelector("#workspace");
const account = document.querySelector("#desk-account");
let session, run, active, image, edit, error;
let working = false;
let renderedRoute = location.pathname + location.search;
let requestAttempt, reviewAttempt, feedbackAttempt, review, preview, learning;

const states = { ready: "可确认", blocked: "暂停交班", review: "待核对" };

function element(tag, attrs = {}, ...children) {
  const item = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value != null && value !== false) item.setAttribute(key, value);
  }
  item.append(...children.flat(Infinity).filter(item => item != null && item !== false));
  return item;
}

function button(label, style, execute, attrs = {}) {
  const item = element("button", { type: "button", class: style, ...attrs }, label);
  item.addEventListener("click", () => { if (!working) execute(item); });
  return item;
}

function field(name, label, value = "", extra = {}) {
  const { tag = "input", ...attrs } = extra;
  const control = element(tag, { name, id: name, required: true, ...attrs });
  control.value = value;
  return element("label", { class: "field", for: attrs.id || name }, element("span", {}, label), control);
}

function form(fields, title, submit, options = {}) {
  const control = element("button", { type: "submit", class: "primary" }, title);
  const result = element("form", { class: "form", ...options }, fields, control);
  result.addEventListener("submit", event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(result));
    void work(control, () => submit(values));
  });
  return result;
}

async function call(path, values) {
  const response = await fetch(path, values === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(values),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(payload.error || "连接暂时中断。"), { code: response.status });
  return payload;
}

async function work(control, operation) {
  if (working) return;
  working = true;
  const label = control.textContent;
  control.textContent = "处理中…";
  control.disabled = true;
  error.textContent = "";
  try {
    await operation();
  } catch (problem) {
    if (problem.code === 401 && session) {
      reset();
      session = undefined;
      render("#access");
    } else if (problem.code === 409 && run) {
      try {
        const fresh = await call("/api/runs/" + run.id);
        if (fresh.revision !== run.revision) {
          run = fresh;
          render("#task-title");
        }
      } catch { /* Keep the task visible if a refresh also fails. */ }
    }
    error.textContent = problem.message;
    error.focus();
  } finally {
    control.textContent = label;
    control.disabled = false;
    working = false;
  }
}

function hero(kicker, title, description, action) {
  return element("header", { class: "hero" }, element("div", {},
    element("p", { class: "eyeline" }, kicker),
    element("h1", { id: "task-title", tabindex: "-1" }, title),
    element("p", { class: "lede" }, description)), action);
}

function clearEditor() {
  if (image) URL.revokeObjectURL(image);
  image = edit = undefined;
}

function selectCase(id) {
  clearEditor();
  if (review?.run === run.id) {
    review.remember = false;
    review.rememberedCase = undefined;
  }
  active = id;
  render("#case-title");
}

function reset() {
  clearEditor();
  run = active = review = reviewAttempt = feedbackAttempt = preview = learning = undefined;
}

async function load() {
  try {
    session = await call("/api/runs");
    const wanted = new URL(location.href).searchParams.get("run");
    if (wanted) {
      run = await call("/api/runs/" + wanted);
      active = run.next || run.cases[0]?.id;
    } else reset();
    render();
  } catch (problem) {
    reset();
    if (problem.code === 401) session = undefined;
    render();
    if (problem.code !== 401) error.textContent = problem.message;
  }
}

function signIn() {
  return element("section", { class: "desk-login" },
    hero("ContinuCare 交班工作区", "把这一班接下去", "交给 Agent 整理已开出的复诊安排，核对后带走一份有出处的交班表。"),
    element("div", { class: "surface new-run" },
      form(field("code", "访问码", "", { id: "access", type: "password", autocomplete: "current-password", maxlength: 80 }),
        "打开工作区", async data => {
          await call("/api/login", data);
          await load();
        })));
}

function runForm() {
  const modes = session.hospital
    ? [["his", "从医院系统读取"], ["manual", "导入文件或补录"]]
    : [["manual", "导入医院导出或补录"]];
  return element("div", {},
    hero("委托任务", "准备下一班的随访", "从已选患者的医院记录开始。遇到纸质资料、冲突或缺项，Agent 会停下来核对。"),
    element("div", { class: "desk-grid" },
      element("section", { class: "surface new-run" },
        element("h2", {}, "交给 Agent"),
        form([
          field("goal", "这次要完成什么", "整理本班的复诊交班", { maxlength: 140 }),
          element("fieldset", { class: "entry-modes" }, element("legend", {}, "资料入口"), modes.map(([value, caption], index) =>
            element("label", {}, element("input", { type: "radio", name: "mode", value, checked: index === 0 }), caption))),
          field("roster", "已授权的患者标识", "", { tag: "textarea", rows: 5, maxlength: 2600,
            placeholder: "每行一位，例如 HIS-A01 | 复诊 A" }),
        ], "开始交班任务", async values => {
          const fingerprint = JSON.stringify(values);
          if (requestAttempt?.fingerprint !== fingerprint) requestAttempt = { fingerprint, id: crypto.randomUUID() };
          run = await call("/api/runs", { ...values, request_id: requestAttempt.id });
          requestAttempt = undefined;
          active = run.next || run.cases[0]?.id;
          history.pushState(null, "", "/?run=" + run.id);
          render("#task-title");
        })),
      element("aside", { class: "surface recent" }, element("h2", {}, "接续上一次"),
        session.runs.length ? session.runs.map(item => button(item.goal, "roster-row", control => work(control, async () => {
          run = await call("/api/runs/" + item.id);
          active = run.next || run.cases[0]?.id;
          history.pushState(null, "", "/?run=" + item.id);
          render("#task-title");
        }))) : element("p", { class: "fine" }, "等待核对及确认进度会在这里保存。"))));
}

function caseUrl(id, tool) {
  return "/api/runs/" + run.id + "/" + id + "/" + tool;
}

async function nextTool(id, name, fields = {}) {
  run = await call(caseUrl(id, name), { ...fields, revision: String(run.revision) });
  clearEditor();
  preview = undefined;
  active = id;
  render("#case-title");
}

function evidence(item) {
  const entries = item.result.citations;
  return entries.length ? element("div", { class: "agent-evidence" },
    element("h3", {}, "安排依据"),
    entries.map(source => element("details", { open: item.result.reason === "conflict" },
      element("summary", {}, source.origin), element("pre", {}, source.quote),
      element("small", { class: "fine citation-meta" }, source.id))))
    : element("p", { class: "fine" }, "等待接收材料。");
}

async function upload(path, file, mime) {
  const response = await fetch(path, { method: "POST", headers: { "Content-Type": mime }, body: file });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error(payload.error || "读取文件失败。"), { code: response.status });
  return payload;
}

function sourcesPanel(item) {
  const picker = element("input", { type: "file", accept: ".json,application/json", "aria-label": "选医院导出" });
  const kind = element("select", { "aria-label": "医院导出类型" },
    element("option", { value: "source" }, "复诊预约"),
    element("option", { value: "clinical/record" }, "病历摘要"),
    element("option", { value: "clinical/followup" }, "随访记录"));
  const importButton = button("读入预约记录", "subtle", control => work(control, async () => {
        const file = picker.files[0];
        if (!file) throw new Error("请先选择当前病例获授权的医院导出。");
        run = await upload(caseUrl(item.id, kind.value + "/" + run.revision), file, "application/json");
        render("#case-title");
      }));
  kind.addEventListener("change", () => {
    importButton.textContent = { source: "读入预约记录", "clinical/record": "读入病历摘要",
      "clinical/followup": "读入随访记录" }[kind.value];
  });
  return element("details", { class: "agent-material" }, element("summary", {}, "接收医院系统导出"),
    element("div", { class: "actions" }, kind, picker, importButton));
}

function photoTool() {
  const picker = element("input", { type: "file", accept: "image/jpeg,image/png,image/heic,image/heif",
    "aria-label": "选择要转写的照片" });
  return element("div", { class: "actions photo-tool" }, picker,
    button("本机转写", "subtle", control => work(control, async () => {
      const file = picker.files[0];
      if (!file) throw new Error("请选一张照片。");
      const mime = file.type || (/\.hei[cf]$/i.test(file.name) ? "image/heic" : "");
      if (!mime) throw new Error("请选择 JPG、PNG 或 HEIC。");
      const result = await upload("/api/ocr", file, mime);
      if (image) URL.revokeObjectURL(image);
      image = URL.createObjectURL(file);
      edit.text = result.text;
      edit.related = edit.reviewed = edit.historical = false;
      edit.message = result.uncertain > 0
        ? "有 " + result.uncertain + " 行需要重点核对。手写数字和日期请以原图为准。"
        : "请对照原图核对字迹、数字和日期。";
      render("#source-text");
    })));
}

function attachmentEditor(item) {
  const option = (name, label) => element("label", { class: "check" },
    element("input", { name, type: "checkbox", value: "1", checked: edit[name] }), label);
  const editorForm = form([
    field("label", "材料出处", edit.label, { maxlength: 80 }),
    session.ocr && photoTool(),
    image && element("img", { src: image, alt: "本机转写用的原图", class: "agent-photo" }),
    edit.message && element("p", { class: "notice" }, edit.message),
    field("text", "可核实的原文", edit.text, { tag: "textarea", rows: 5, id: "source-text", maxlength: 4500 }),
    option("related", "已核对材料归属于这次就诊"),
    option("reviewed", "已对照原件或口述核实右侧原文"),
    option("historical", "此材料属于旧安排，仅保留为依据"),
  ], "保存材料，继续核对", values => nextTool(item.id, "attach", {
    text: values.text, label: values.label, related: values.related || "0",
    reviewed: values.reviewed || "0", historical: values.historical || "0",
  }), { class: "form agent-editor" });
  editorForm.addEventListener("input", event => {
    const target = event.target;
    if (["text", "label", "related", "reviewed", "historical"].includes(target.name)) {
      edit[target.name] = target.type === "checkbox" ? target.checked : target.value;
      if (target.name === "text" || target.name === "label") {
        for (const name of ["related", "reviewed", "historical"]) {
          edit[name] = false;
          editorForm.elements.namedItem(name).checked = false;
        }
      }
    }
  });
  return editorForm;
}

function detail(item) {
  const { candidate, question, reason } = item.result;
  const attach = button(edit ? "收起材料" : "补一份材料", "subtle", () => {
    if (edit) clearEditor();
    else edit = { label: "门诊纸面记录", text: "", ...item.attachment };
    render(edit ? "#source-text" : "#case-title");
  });
  return element("section", { class: "surface agent-detail" },
    element("header", { class: "compare-header" }, element("h2", { id: "case-title", tabindex: "-1" }, item.label),
      element("span", { class: "pill " + (question ? "attention" : "") }, item.approved ? "已列入交班" : states[item.result.state])),
    question && element("section", { class: "next-review" }, element("p", { class: "eyeline" }, "需要你核对"),
      element("h3", {}, question)),
    candidate && element("section", { class: "accepted" }, element("p", { class: "eyeline" },
      candidate.status === "reviewed" ? "已核对材料中的安排" : "医院已预约"),
      element("h3", {}, candidate.day + " · " + candidate.time),
      element("p", {}, candidate.place || "地点请从原件核对")),
    evidence(item),
    element("div", { class: "actions agent-action-bar" }, attach,
      session.hospital && button("重读医院系统", "subtle", control => work(control, () => nextTool(item.id, "retry"))),
      reason === "conflict" && button("已核实，采用医院安排", "subtle", control =>
        work(control, () => nextTool(item.id, "use_his"))),
      candidate && !item.approved && button("确认列入交班", "primary", control =>
        work(control, () => nextTool(item.id, "approve")))),
    !item.live_authority && sourcesPanel(item),
    edit && attachmentEditor(item));
}

async function download() {
  const response = await fetch("/api/runs/" + run.id + "/export", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ revision: String(run.revision) }),
  });
  if (!response.ok) throw Object.assign(new Error((await response.json()).error || "暂时无法生成交班表。"),
    { code: response.status });
  const uri = URL.createObjectURL(await response.blob());
  const anchor = element("a", { href: uri, download: "ContinuCare-交班表.csv" });
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(uri), 1000);
}

function previewPanel() {
  if (preview?.run !== run.id || preview.revision !== run.revision) return;
  const header = element("tr", {}, preview.columns.map(title => element("th", { scope: "col" }, title)));
  const rows = preview.rows.map(row => element("tr", {}, row.map((value, index) =>
    element(index === 0 ? "th" : "td", index === 0 ? { scope: "row" } : {}, value || "—"))));
  return element("section", { class: "surface desk-preview", "aria-labelledby": "preview-title" },
    element("div", { class: "compare-header" },
      element("h2", { id: "preview-title", tabindex: "-1" }, "交班表预览"),
      button("关闭预览", "subtle compact", () => {
        preview = undefined;
        render("#open-preview");
      })),
    element("p", { class: "fine" }, "下载时会再次核对已确认的院内记录。"),
    element("div", { class: "preview-table", tabindex: "0", role: "region", "aria-label": "交班表字段" },
      element("table", {},
        element("thead", {}, header), element("tbody", {}, rows))));
}

function reviewCitation(source) {
  const details = [source.freshness, source.dated && (source.source_type === "record" ? "文档索引于 " : "记录于 ") + source.dated,
    source.retrieved_at && "读取于 " + source.retrieved_at, source.section].filter(Boolean).join(" · ");
  return element("li", {},
    element("strong", {}, source.label),
    details && element("span", { class: "fine citation-meta" }, details),
    element("p", { class: "citation-text" }, source.text),
    source.url && element("a", { href: source.url, target: "_blank", rel: "noopener noreferrer" }, source.source_title),
    source.reference && element("details", {}, element("summary", {}, "出处详情"),
      element("small", { class: "fine citation-meta" }, source.reference)));
}

async function feedbackCall(path, payload) {
  const fingerprint = JSON.stringify([path, payload]);
  if (feedbackAttempt?.fingerprint !== fingerprint) feedbackAttempt = { fingerprint, id: crypto.randomUUID() };
  const result = await call(path, { ...payload, request_id: feedbackAttempt.id });
  feedbackAttempt = undefined;
  return result;
}

function feedbackPanel(item, source) {
  const correct = async token => {
    const runId = run.id;
    const revised = await feedbackCall(caseUrl(item.case, "feedback"), {
      revision: String(item.revision), turn: item.request_id, kind: source.kind, token,
    });
    if (run?.id !== runId || review?.run !== runId) return;
    run = revised;
    review.notice = token ? "已确认引用更正。再次查询会优先显示这条出处。"
      : "已撤销引用更正。再次查询会恢复原有排序。";
    render("#review-question");
  };
  const options = source.options.map(option => element("label", { class: "feedback-option" },
    element("input", { type: "radio", name: "token", value: option.token, required: true }),
    element("span", {}, option.text, element("small", { class: "fine" }, option.reference))));
  return element("details", { class: "feedback-panel" },
    element("summary", {}, "核对并更正引用 · " + source.label),
    element("p", { class: "fine" }, "只应用于当前病例和主题。请选择已对照原文的引用。"),
    options.length > 0 && form(element("fieldset", {}, element("legend", {}, "选择核实过的出处"), options),
      "确认这条引用", values => correct(values.token), { class: "form feedback-form" }),
    source.saved && !source.active && element("p", { class: "fine" }, "先前更正等待重新核对。"),
    source.saved && button("撤销这项更正", "subtle", control => work(control, () => correct(""))));
}

function expireAliasResult(item, version) {
  if (version == null || item.alias_version == null || version === item.alias_version || !item.current) return item;
  return { ...item, current: false, citations: [], feedback: [], answer: "检索版本已更新。请重新查询。" };
}

function refreshLearningPanel() {
  if (review?.run === run.id) {
    const refreshed = review.items.map(item => expireAliasResult(item, learning.version));
    if (refreshed.some((item, index) => item !== review.items[index])) {
      review.items = refreshed;
      workspace.querySelector("#review-answer")?.replaceChildren(...refreshed.slice().reverse().map(reviewEntry));
    }
  }
  workspace.querySelector("#learning-panel")?.replaceWith(learningPanel());
  workspace.querySelector("#learning-heading")?.focus();
}

function learningPanel() {
  const opened = learning?.run === run.id;
  const refresh = button(opened ? "刷新评测" : "打开改进记录", "subtle", control => work(control, async () => {
    const runId = run.id;
    const status = await call("/api/learning");
    if (run?.id !== runId) return;
    learning = { run: runId, ...status };
    refreshLearningPanel();
  }));
  const proposals = opened ? learning.proposals.map(item => {
    const { baseline, candidate, total, passed, manifest, version } = item.evaluation;
    return element("article", { class: "review-entry" },
      element("h3", {}, item.phrase),
      element("p", {}, item.topic_label, " · ", item.active ? "已发布" : "待审核"),
      item.source && element("a", { href: item.source.url, rel: "noopener noreferrer", target: "_blank" },
        item.source.publisher + " · " + item.source.section),
      element("p", { class: "fine" }, `公开词检索评测 ${baseline}/${total} → ${candidate}/${total} · ${version}`),
      button(item.active ? "回滚检索词" : "核对后发布检索词", item.active ? "subtle" : "primary",
        control => work(control, async () => {
          const runId = run.id;
          const status = await feedbackCall("/api/learning", {
            alias: item.id, operation: item.active ? "rollback" : "release",
            version: String(learning.version), manifest,
          });
          if (run?.id !== runId) return;
          learning = { run: runId, ...status };
          refreshLearningPanel();
        }), { disabled: !item.active && !passed }));
  }) : [];
  return element("section", { id: "learning-panel", class: "surface desk-review" },
    element("div", { class: "compare-header" },
      element("h2", { id: "learning-heading", tabindex: "-1" }, "检索改进"), refresh),
    opened && element("p", { class: "fine" }, "检索版本 " + learning.version + " · 公开医学词由评测与人工复核发布。"),
    opened && (proposals.length > 0 ? proposals : element("p", {}, "暂无达到评测条件的检索词。")),
    opened && learning.patterns.map(pattern => element("p", { class: "notice" },
      pattern.topic_label + "在 " + pattern.cases + " 个病例曾出现引用更正，建议复核该主题的检索排序。")),
    opened && learning.events?.length > 0 && element("details", { class: "tool-trace" },
      element("summary", {}, "版本记录"),
      element("ol", {}, learning.events.map(item => element("li", {}, "版本 " + item.version + " · " +
        (item.operation === "release" ? "发布" : "回滚") + " · " +
        (learning.proposals.find(proposal => proposal.id === item.alias)?.phrase || item.alias))))));

}

function reviewEntry(item) {
  const inScope = !item.case || item.case === active || (review.remember && review.rememberedCase === item.case);
  const current = inScope && item.current && item.revision === run.revision;
  const grouped = current && item.items?.length;
  const choices = current && (!item.case || item.case === active)
    && item.request_id === review.items.at(-1)?.request_id ? item.topic_choices : [];
  const badges = [item.case_label, "版本 " + item.revision].filter(Boolean).join(" · ");
  return element("article", { class: "review-entry" },
    element("h3", {}, item.intent),
    element("p", { class: "fine" }, badges),
    item.case && item.case !== active && button("查看该病例", "text-link", () => selectCase(item.case)),
    grouped ? item.items.map(group => element("section", { class: "review-topic", "aria-label": group.title },
      element("h4", {}, group.title),
      group.answer && element("p", {}, group.answer),
      group.citations.length > 0 && element("ul", { class: "review-citations" }, group.citations.map(reviewCitation))))
      : element("p", {}, !inScope ? "切到该病例可核对这条答复。"
        : item.revision !== run.revision ? "任务已更新。重新提问可核对当前记录。" : item.answer),
    choices?.length > 0 && element("div", { class: "actions" }, choices.map(choice =>
      button(choice.title, "subtle", control => work(control, () =>
        sendReview({ scope: item.case || "remember", question: "那查" + choice.title + "的出处。" }))))),
    current && !grouped && item.citations.length > 0 &&
      element("ul", { class: "review-citations" }, item.citations.map(reviewCitation)),
    current && item.feedback?.map(source => feedbackPanel(item, source)));
}

async function sendReview(values) {
  const runId = run.id;
  const editor = workspace.querySelector("#review-question");
  const selector = workspace.querySelector("#review-scope");
  const originalDraft = editor?.value;
  const originalScope = selector?.value;
  const payload = { ...values, revision: String(run.revision) };
  const fingerprint = JSON.stringify([runId, payload]);
  if (reviewAttempt?.fingerprint !== fingerprint) reviewAttempt = { fingerprint, id: crypto.randomUUID() };
  const result = await call("/api/runs/" + runId + "/review", { ...payload, request_id: reviewAttempt.id });
  reviewAttempt = undefined;
  if (run?.id !== runId || review?.run !== runId) return;
  const previous = review.items.filter(item => item.request_id !== result.request_id).slice(-23).map(item =>
    item.live_checked ? { ...item, current: false, citations: [], items: [], topic_choices: [],
      answer: "这是之前的院内核对。重新提问可获取最新状态。" }
      : expireAliasResult(item, result.rules_version));
  review.items = [...previous, result];
  if (!editor?.isConnected) return;
  review.remember = values.scope === "remember";
  review.rememberedCase = review.remember ? result.case : undefined;
  review.notice = undefined;
  if (editor.value !== originalDraft || selector?.value !== originalScope) {
    workspace.querySelector("#review-answer")?.replaceChildren(...review.items.slice().reverse().map(reviewEntry));
  } else render("#review-answer");
}

function reviewPanel(selected) {
  const shown = review?.run === run.id;
  const heading = element("h2", { id: "review-heading", tabindex: "-1" }, "问交班 Agent");
  if (!shown) return element("section", { class: "surface desk-review" },
    element("div", { class: "compare-header" }, heading, button("打开交班问答", "subtle", control => work(control, async () => {
      const runId = run.id;
      const items = await call("/api/runs/" + runId + "/review");
      if (run?.id !== runId) return;
      review = { run: runId, items };
      render("#review-question");
    }))));
  const previousCase = review.items.findLast(item => item.case)?.case_label;
  const selector = element("select", { id: "review-scope", name: "scope" },
    element("option", { value: selected.id, selected: !review.remember }, "当前病例 · " + selected.label),
    element("option", { value: "remember", selected: review.remember },
      previousCase ? "接着上次查 · " + previousCase : "接着上次查"));
  return element("section", { class: "surface desk-review", "aria-labelledby": "review-heading" },
    heading, element("p", { class: "fine" }, "核对院内病历、随访记录、公开医学依据或复诊安排。"),
    review.notice && element("p", { class: "notice", role: "status" }, review.notice),
    form([
      element("label", { class: "field", for: "review-scope" }, element("span", {}, "查询范围"), selector),
      field("question", "要核对什么", "", { id: "review-question", maxlength: 240, placeholder: "例如：病历和随访里，糖化血红蛋白怎么写？" }),
    ], "发送查询", sendReview),
    element("div", { id: "review-answer", tabindex: "-1", class: "review-history" },
      review.items.slice().reverse().map(reviewEntry)));
}

function desk() {
  const selected = run.cases.find(item => item.id === active) || run.cases[0];
  return element("section", {},
    button("返回交班工作区", "text-link", control => work(control, async () => {
      history.pushState(null, "", "/");
      await load();
    })),
    hero("交班任务", run.goal, "进度已保存。逐条确认后，导出的交班表会单列还需核对的项。",
      element("div", { class: "actions" },
        button("预览交班表", "subtle", control => work(control, async () => {
          const runId = run.id;
          const revision = run.revision;
          const projection = await call("/api/runs/" + runId + "/preview?revision=" + revision);
          if (run?.id !== runId || run.revision !== revision) return;
          preview = { run: runId, ...projection };
          render("#preview-title");
        }), { id: "open-preview" }),
        button("导出交班表", "primary", control => work(control, download)))),
    previewPanel(),
    element("div", { class: "summary-strip", role: "status" },
      element("div", {}, element("strong", {}, String(run.cases.length)), " 个病例"),
      element("div", {}, element("strong", {}, String(run.approved)), " 条已确认"),
      element("div", {}, element("strong", {}, String(run.readiness.awaiting_approval)), " 条待人工确认"),
      element("div", {}, element("strong", {}, String(run.readiness.source_issue)), " 条需核对来源")),
    element("div", { class: "desk-grid task-grid" },
      element("aside", { class: "surface task-list", "aria-label": "本次交班病例" },
        element("div", { class: "compare-header" }, element("h2", {}, "本次病例")),
        run.cases.map(item => {
          const switcher = button(item.label, "roster-row", () => selectCase(item.id),
            { "aria-current": selected.id === item.id ? "true" : null });
          switcher.append(element("span", { class: "fine" }, item.approved ? "已确认" : states[item.result.state]));
          return switcher;
        }),
        run.next && run.next !== selected.id && button("继续下一个待核对", "subtle", () => selectCase(run.next))),
      detail(selected)),
    reviewPanel(selected), learningPanel());
}

function render(focusTo) {
  renderedRoute = location.pathname + location.search;
  error = element("p", { class: "notice error", role: "alert", tabindex: "-1" });
  account.replaceChildren(...(session ? [
    element("span", {}, "随访交班"),
    button("退出", "subtle compact", control => work(control, async () => {
      await call("/api/logout", {});
      reset();
      session = undefined;
      history.replaceState(null, "", "/");
      render("#access");
    })),
  ] : []));
  workspace.replaceChildren(error, session ? (run ? desk() : runForm()) : signIn());
  if (focusTo) workspace.querySelector(focusTo)?.focus();
}

window.addEventListener("popstate", () => {
  if (!working && location.pathname + location.search !== renderedRoute) void load();
});
window.addEventListener("pageshow", event => { if (event.persisted && !working) void load(); });
void load();
