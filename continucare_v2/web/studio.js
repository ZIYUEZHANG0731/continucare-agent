const main = document.querySelector("#workspace");
const account = document.querySelector("#account");
const dates = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric", month: "long", day: "numeric", timeZone: "Asia/Shanghai",
});
const statusNames = {
  private: "私人草稿", waiting: "等待协调员", answered: "等待患者收悉", closed: "已收悉", withdrawn: "已撤回",
};

let session;
let visit;
let selected;
let editor;
let framing;
let attempt;
let challenge;
let error;
let working = false;
let renderedRoute = location.pathname + location.search;
let invite;
let mode = "";

function node(tag, attrs = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== null && value !== undefined && value !== false) element.setAttribute(key, value);
  }
  element.append(...children.flat(Infinity).filter(value => value !== false && value != null));
  return element;
}

function button(label, style, activate, attrs = {}) {
  const control = node("button", { type: "button", class: style, ...attrs }, label);
  control.addEventListener("click", () => { if (!working) activate(control); });
  return control;
}

function field(id, label, current = "", opts = {}) {
  const { tag = "input", ...props } = opts;
  const input = node(tag, { id, name: id, required: true, ...props });
  input.value = current;
  return node("label", { class: "field", for: id }, node("span", {}, label), input);
}

async function request(path, payload) {
  const res = await fetch(path, payload === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
  const result = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(result.error || "连接暂时中断。请重试。"), { code: res.status });
  return result;
}

function focus(selector) {
  main.querySelector(selector)?.focus();
}

async function run(control, work) {
  if (working) return;
  working = true;
  const caption = control.textContent;
  control.disabled = true;
  control.textContent = "处理中…";
  if (error) error.textContent = "";
  try {
    await work();
  } catch (problem) {
    if (problem.code === 401 && session) {
      clearCase();
      session = undefined;
      render("#code");
    } else if (problem.code === 404 && visit) {
      clearCase();
      session = await request("/api/studio").catch(() => session);
      history.replaceState(null, "", "/comparison");
      render("#page-title");
    }
    error.textContent = problem.message;
    error.focus();
  } finally {
    control.disabled = false;
    control.textContent = caption;
    working = false;
  }
}

function form(content, caption, onSubmit, opts = {}) {
  const submit = node("button", { type: "submit", class: "primary" }, caption);
  const element = node("form", { class: "form", ...opts }, content, node("div", { class: "actions" }, submit));
  element.addEventListener("submit", event => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(element));
    void run(submit, () => onSubmit(values));
  });
  return element;
}

function clearPhoto() {
  if (editor?.preview) URL.revokeObjectURL(editor.preview);
}

function clearCase() {
  clearPhoto();
  visit = selected = editor = framing = attempt = challenge = invite = undefined;
  mode = "";
}

function caseHref(id) {
  return id ? "/comparison?case=" + id : "/comparison";
}

async function openCase(id, { navigate = false, preferred = null, keepDraft = false, quiet = false } = {}) {
  const next = await request("/api/studio/" + id);
  if (!keepDraft || next.id !== visit?.id) clearCase();
  visit = next;
  selected = (preferred || selected) && visit.drafts.some(d => d.id === (preferred || selected))
    ? preferred || selected : (visit.drafts.find(d => d.state === "waiting") || visit.drafts[0])?.id;
  if (navigate) history.pushState(null, "", caseHref(id));
  render(quiet ? null : "#page-title");
}

async function start() {
  try {
    session = await request("/api/studio");
    const target = new URL(location.href).searchParams.get("case");
    const available = session.visits.find(item => item.id === target);
    const next = session.actor.role === "patient" ? available || session.visits[0]
      : roleStaff() ? available : null;
    if (next) {
      await openCase(next.id, { quiet: true });
    } else {
      clearCase();
      render();
    }
  } catch (problem) {
    clearCase();
    session = undefined;
    render();
    if (problem.code !== 401) error.textContent = problem.message;
  }
}

function submitOnce(key) {
  if (attempt?.key !== key) attempt = { key, id: crypto.randomUUID() };
  return attempt.id;
}

function selectDraft(id) {
  clearPhoto();
  editor = framing = challenge = undefined;
  if (id !== selected) attempt = undefined;
  selected = id;
  mode = "";
  render("#comparison-title");
}

function loadSampleDraft() {
  editor = { title: "", date: "", transcript: "", preview: null, OCR: null };
  mode = "receive";
  render("#material-title");
}

function hero(kicker, label, description, side) {
  return node("header", { class: "hero" },
    node("div", {}, node("p", { class: "eyeline" }, kicker),
      node("h1", { id: "page-title", tabindex: "-1" }, label), node("p", { class: "lede" }, description)), side);
}

function signIn() {
  return node("div", { class: "entrance" },
    node("div", { class: "entrance-art", "aria-hidden": "true" },
      node("div", { class: "sample-paper sample-a" }, node("i"), node("i"), node("i")),
      node("div", { class: "sample-paper sample-b" }, node("i"), node("i"), node("i"))),
    node("section", { class: "signin" }, hero("出院后 · 续上安排", "照护对照", "把两份通知放在一起，确认接下来按哪份安排。"),
      form(field("code", "工作区访问码", "", {
        type: "password", autocomplete: "current-password", maxlength: 100,
      }), "打开工作区", async fields => {
        await request("/api/login", fields);
        await start();
        focus("#page-title");
      }),
      node("p", { class: "fine" }, "访问码由负责你随访的团队提供。")));
}

function staffHome() {
  const refresh = button("更新工作区", "subtle", control => run(control, async () => {
    session = await request("/api/studio");
    render("#page-title");
  }));
  return node("section", { class: "staff-home" }, hero("协调工作区", "需要与你核对的安排",
    "打开一份对照即可看到双方引用的原文和患者要确认的问题。", refresh),
  node("div", { class: "staff-grid" },
    node("section", { class: "surface roster" }, node("h2", {}, "照护工作区"),
      session.visits.length ? session.visits.map(item => {
        const action = button(item.label, "roster-row", control => run(control, () => openCase(item.id, { navigate: true })));
        if (item.waiting || item.stopped) action.append(node("span", { class: "pill " + (item.waiting ? "attention" : "") },
          item.waiting ? item.waiting + " 项待核对" : "安排已停止"));
        return action;
      }) : node("p", { class: "empty" }, "签发第一份安排后，患者就能在它的基础上发来对照。")),
    node("section", { class: "surface intake" }, node("h2", {}, "签发一份当前安排"),
      form([
        field("label", "患者称呼或院内代号", "", { maxlength: 80 }),
        field("appointment", "复诊日期", "", { type: "date" }),
        field("instruction", "已核对的安排原文", "", { tag: "textarea", rows: 4, maxlength: 1000,
          placeholder: "按行录入，例如「复诊日期：2026年12月08日」「报到时间：09:00」" }),
        field("provenance", "签发依据", "", { maxlength: 240 }),
        field("contact", "人工联系渠道和接听时段", "", { maxlength: 240 }),
      ], "签发并生成访问码", async values => {
        const payload = { ...values, kind: "check-appointment" };
        const result = await request("/api/visits", {
          ...payload, request_id: submitOnce(JSON.stringify(payload)),
        });
        session = await request("/api/studio");
        await openCase(result.id, { navigate: true });
        invite = result.access_code || "计划已签发。可在本页重新签发登录码。";
        render("#page-title");
      }))),
  );
}

function emptyHome() {
  return node("section", {}, hero("照护对照", "当前没有可核对的安排", "请在随访工作区查看当前计划。"),
    node("a", { href: "/preparation", class: "text-link" }, "返回随访工作区"));
}

function roleStaff() {
  return session.actor.role === "coordinator";
}

function brief() {
  const update = button("更新", "subtle", control => run(control, () => openCase(visit.id, { keepDraft: true })));
  const back = roleStaff() && button("返回工作区", "text-link", control => run(control, async () => {
    clearCase();
    session = await request("/api/studio");
    history.pushState(null, "", "/comparison");
    render("#page-title");
  }));
  return node("section", { class: "case-top" }, back,
    hero(roleStaff() ? "安排核对 · " + visit.label : "我的照护 · " + visit.label, "照护对照",
      roleStaff() ? "核对原文，给患者留下有依据的说明。" : "收到新通知时，把相关原文放在这里核对。",
      node("div", { class: "head-contact" }, node("span", {}, visit.coordinator),
        button("当前安排", "subtle", () => { mode = "plan"; render("#comparison-title"); }), update)),
    invite && node("details", { class: "access-receipt" },
      node("summary", {}, "查看此患者的访问码"), node("p", {}, "请按已核实的方式交付给患者。"),
      node("code", {}, invite)));
}

function humanPanel() {
  return node("aside", { class: "contact", "aria-label": "人工联系" },
    node("h2", {}, "联系随访团队"),
    node("p", {}, visit.contact),
    node("details", {}, node("summary", {}, "紧急情况"),
      node("p", {}, session.urgent.text),
      node("a", { href: session.urgent.url, target: "_blank", rel: "noopener noreferrer" }, "急救说明")));
}

function historyPanel() {
  const priority = { waiting: 0, answered: 1, private: 2, closed: 3, withdrawn: 4 };
  const items = [...visit.drafts].sort((a, b) => priority[a.state] - priority[b.state]);
  return node("aside", { class: "ledger", "aria-label": "对照记录" },
    node("div", { class: "ledger-head" }, node("h2", {}, "对照记录"),
      !roleStaff() && visit.plan && visit.drafts.length > 0 && button("加入新材料", "subtle compact", loadSampleDraft)),
    items.length ? node("ol", {}, items.map(item => {
      const title = item.title || item.events.find(event => event.action === "share").record.title;
      const choice = button("", "history-row", () => selectDraft(item.id), {
        "aria-current": selected === item.id && mode !== "receive" ? "true" : null,
      });
      choice.append(node("span", { class: "history-title" }, title),
        node("span", { class: "fine" }, statusNames[item.state] + " · " + dates.format(new Date(item.created_at))));
      return node("li", {}, choice);
    })) : node("p", { class: "fine" }, "新材料发起的核对会保存在这里。"),
    roleStaff() && manageAccess(),
    humanPanel());
}

function manageAccess() {
  return node("details", { class: "admin" }, node("summary", {}, "管理登录与计划"),
    button("重新签发登录码", "subtle", control => {
      if (!window.confirm("为这位患者换发登录码会令旧码和会话失效。继续？")) return;
      void run(control, async () => {
        const result = await request("/api/visits/" + visit.id + "/reissue", {});
        invite = result.access_code;
        render("#page-title");
      });
    }),
    node("a", { href: "/preparation?visit=" + visit.id, class: "text-link" }, "查看计划管理"));
}

function paper(label, title, caption, rows, variant = "") {
  return node("section", { class: "paper " + variant },
    node("header", {}, node("p", { class: "eyeline" }, label), node("h3", {}, title), caption && node("p", { class: "fine" }, caption)),
    node("div", { class: "paper-lines" }, rows));
}

function initialPanel() {
  const valid = visit.plan;
  const currentTitle = valid ? "已签发的原文" : "当前安排已停止";
  const current = valid ? valid.lines.map(line => node("p", {}, line))
    : node("p", {}, "通过人工联系核对最新安排。");
  const right = roleStaff()
    ? node("p", { class: "empty" }, "患者主动分享的对照会出现在左侧。")
    : node("div", { class: "blank" }, node("span", { class: "add-sign", "aria-hidden": "true" }, "+"),
      node("p", {}, "预约短信、出院说明或随访通知"),
      valid && button("加入新材料", "primary", loadSampleDraft));
  return node("div", { class: "main-sheet" },
    node("div", { class: "compare-header" }, node("h2", { id: "comparison-title", tabindex: "-1" }, "当前安排"),
      valid && node("span", { class: "pill" }, "第 " + valid.revision + " 版")),
    node("div", { class: "split" },
      paper("当前材料", currentTitle, valid?.source, current, "official"),
      paper("新材料", roleStaff() ? "等患者分享" : "放入一份新通知", null, right, "incoming empty-paper")));
}

function fileInput() {
  const picker = node("input", {
    type: "file", accept: "image/jpeg,image/png,image/heic,image/heif", "aria-label": "选择要识别的照片",
  });
  const scan = button("本机转写", "subtle", control => run(control, async () => {
    const file = picker.files[0];
    if (!file) throw new Error("请先选一张图片。");
    const mime = file.type || (/\.hei[cf]$/i.test(file.name) ? "image/heic" : "");
    if (!["image/jpeg", "image/png", "image/heic", "image/heif"].includes(mime) || file.size > 8388608) {
      throw new Error("请选择 8 MB 以内的 JPG、PNG 或 HEIC 图片。");
    }
    const response = await fetch("/api/visits/" + visit.id + "/photo/" + visit.plan.revision, {
      method: "POST", headers: { "Content-Type": mime }, body: file,
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(body.error || "识别失败。"), { code: response.status });
    clearPhoto();
    editor.preview = URL.createObjectURL(file);
    editor.OCR = body;
    editor.transcript = body.text;
    render("#transcript");
  }));
  return node("details", { class: "ocr", open: !!editor.preview },
    node("summary", {}, "从照片转写"),
    node("div", { class: "actions" }, picker, scan),
    editor.preview && node("img", { src: editor.preview, alt: "本次核对的原图" }),
    editor.OCR && node("p", { class: "fine" }, editor.OCR.uncertain
      ? "照片有 " + editor.OCR.uncertain + " 行需要重点核对。请检查日期和数字。" : "请对照原图修改识别文字。"));
}

function receivePanel() {
  const submit = form([
    field("title", "材料标题", editor.title, { maxlength: 100, placeholder: "例如门诊预约短信" }),
    field("date", "材料日期", editor.date, { type: "date" }),
    session.ocr_ready && fileInput(),
    field("transcript", "相关原文", editor.transcript, {
      tag: "textarea", rows: 6, maxlength: 5000, spellcheck: false,
      placeholder: "粘贴有疑问的部分，例如「到诊地点：北区二楼」",
    }),
    node("p", { class: "fine" }, "这是私人草稿。稍后你可以只分享选中的两行。"),
  ], "放到一起对照", async values => {
    const payload = { ...values, revision: String(visit.plan.revision) };
    const result = await request("/api/studio/" + visit.id + "/prepare", {
      ...payload, request_id: submitOnce(JSON.stringify(payload)),
    });
    await openCase(visit.id, { preferred: result.id });
    focus("#comparison-title");
  });
  submit.addEventListener("input", event => {
    const input = event.target;
    if (["title", "date", "transcript"].includes(input.name)) editor[input.name] = input.value;
  });
  return node("div", { class: "main-sheet" },
    node("div", { class: "compare-header" }, node("h2", { id: "material-title", tabindex: "-1" }, "放入新通知"),
      button("返回对照", "subtle", () => selectDraft(selected))),
    node("div", { class: "split" },
      paper("当前材料", "已签发的原文", visit.plan.source, visit.plan.lines.map(line => node("p", {}, line)), "official"),
      paper("新材料", "只录入相关部分", null, submit, "incoming")));
}

function proposeFrame(item, difference) {
  framing = {
    id: item.id, before: difference?.plan.index ?? null, after: difference?.incoming.index ?? null,
    focus: difference?.id ?? null, forming: false, question: "",
  };
}

function privatePanel(item) {
  const differences = item.comparison.differences;
  if (framing?.id !== item.id) proposeFrame(item, differences.find(d => d.id === item.comparison.focus));
  const rows = (side, lines) => lines.map((line, index) =>
    button(line, "source-row", () => {
      framing[side] = index;
      framing.focus = null;
      render("#" + side + "-" + index);
    }, { id: side + "-" + index, "aria-pressed": String(framing[side] === index), disabled: !item.current }));
  const focused = differences.find(d => d.id === framing.focus);
  return node("div", { class: "main-sheet" },
    node("div", { class: "compare-header" }, node("h2", { id: "comparison-title", tabindex: "-1" }, "核对两份原文"),
      node("span", { class: "pill private" }, "私人草稿")),
    !item.current ? node("p", { class: "notice" }, "这条对照引用的是历史版本。加入新材料可基于当前安排重新核对。")
      : node("div", { class: "finding" },
        node("p", {}, differences.length ? "找到了 " + differences.length + " 处可核对的差异" : "可手动选择要问的原文"),
        differences.length > 0 && node("div", { class: "focus-list", role: "group", "aria-label": "可核对的差异" },
          differences.map(d => button(d.label, "focus-chip", () => {
            const question = framing.question;
            proposeFrame(item, d);
            framing.question = question;
            render("#focus-" + d.id);
          }, { id: "focus-" + d.id, "aria-pressed": String(d.id === framing.focus) })))),
    node("div", { class: "split" },
      paper("当前材料 · 第 " + item.plan_revision + " 版", "已签发的原文", item.baseline.source,
        rows("before", item.baseline.lines), "official"),
      paper("新材料 · " + item.document_date, item.title, "你录入的原文", rows("after", item.lines), "incoming")),
    item.current && visit.coordinator_active && !framing.forming && node("div", { class: "actions work-actions" },
      button("整理一个核对问题", "primary", () => {
        if (framing.before === null || framing.after === null) {
          error.textContent = "请从两份原文各选一行。";
          error.focus();
          return;
        }
        framing.forming = true;
        framing.question ||= focused ? "两份材料的" + focused.label + "不同，请帮我确认实际安排。"
          : "请帮我核对这两行原文。";
        render("#question");
      })),
    item.current && visit.coordinator_active && framing.forming && shareForm(item),
    !visit.coordinator_active && node("p", { class: "notice" }, "请使用左侧的人工联系渠道核对。"),
  );
}

function shareForm(item) {
  const formNode = form([
    node("h3", {}, "你将分享这两行"),
    node("div", { class: "share-preview" },
      node("p", {}, item.baseline.lines[framing.before]),
      node("p", {}, item.lines[framing.after])),
    field("question", "给协调员的问题", framing.question, { tag: "textarea", rows: 3, maxlength: 600 }),
    node("p", { class: "fine" }, "发送给 " + visit.coordinator + "。其余原文留在你的工作区。"),
  ], "确认并发出", values => applyAction(item, "share", {
    ...values, before: String(framing.before), after: String(framing.after), recipient: visit.recipient,
  }), { class: "form share" });
  formNode.addEventListener("input", event => {
    if (event.target.name === "question") framing.question = event.target.value;
  });
  return formNode;
}

async function applyAction(item, operation, values = {}) {
  const path = "/api/studio/" + visit.id + "/" + item.id + "/" + operation;
  const payload = { ...values, version: String(item.version) };
  const result = await request(path, {
    ...payload, request_id: submitOnce(path + JSON.stringify(payload)),
  });
  if (result.notice) {
    challenge = result.notice;
    render("#acute");
    return;
  }
  await openCase(visit.id, { preferred: item.id });
  focus("#comparison-title");
}

function presentReceipt(item, response, anchor) {
  const revised = response.action === "update";
  const completed = item.state === "closed";
  return node("section", { class: "receipt", "aria-label": "核对回执" },
    node("div", { class: "receipt-head" },
      node("div", {}, node("p", { class: "eyeline" }, "核对回执"),
        node("h3", {}, revised ? "已签发新版安排" : "继续沿用当前安排")),
      node("span", { class: "pill" }, completed ? "患者已收悉" : "等患者收悉")),
    node("p", { class: "receipt-body" }, response.record.response),
    node("dl", {},
      node("dt", {}, "确认人"), node("dd", {}, response.actor),
      node("dt", {}, "核对依据"), node("dd", {}, response.record.basis),
      node("dt", {}, "计划版本"), node("dd", {}, "第 " + response.record.effective_revision + " 版"),
      node("dt", {}, "确认日期"), node("dd", {}, dates.format(new Date(response.at)))),
    visit.plan?.revision !== response.record.effective_revision && node("p", { class: "fine" }, "这是历史回执。请另行查看当前安排。"),
    node("div", { class: "actions" },
      button("下载回执", "subtle", () => downloadReceipt(anchor, response)),
      revised && button("查看新版安排", "subtle", () => { mode = "plan"; render("#comparison-title"); }),
      !roleStaff() && !completed && button("我已收到", "primary", control => run(control, () => applyAction(item, "seen")))));
}

function downloadReceipt(anchor, response) {
  const lines = [
    "ContinuCare · 核对回执", anchor.title, "分享问题：" + anchor.question,
    "原安排：" + anchor.before, "新材料：" + anchor.after,
    "确认结果：" + response.record.response, "核对依据：" + response.record.basis,
    "确认人：" + response.actor, "确认时间：" + response.at, "计划版本：" + response.record.effective_revision,
  ];
  const file = new Blob([lines.join("\n")], { type: "text/plain;charset=utf-8" });
  const uri = URL.createObjectURL(file);
  const link = node("a", { href: uri, download: "ContinuCare-核对回执.txt" });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(uri), 1000);
}

function answerForm(item) {
  const edit = mode === "revise";
  const choice = (label, value) => button(label, "focus-chip", () => {
    mode = value;
    render("#basis");
  }, { "aria-pressed": String(edit === (value === "revise")) });
  return node("section", { class: "answer" },
    node("h3", {}, "留下核对结果"),
    node("div", { class: "focus-list", role: "group", "aria-label": "计划处置" },
      choice("沿用已签发计划", ""), choice("更新当前计划", "revise")),
    form([
      field("basis", "核对依据", "", { maxlength: 200, placeholder: "例如门诊预约系统、核对时间或人员" }),
      field("response", "给患者的说明", "", { tag: "textarea", rows: 3, maxlength: 800 }),
      edit && field("appointment", "新版复诊日期", visit.plan.date, { type: "date" }),
      edit && field("instruction", "新版安排原文", "", { tag: "textarea", rows: 4, maxlength: 1000 }),
    ], edit ? "确认并签发新版" : "确认仍沿用，并回执", values => applyAction(item, edit ? "update" : "keep", values)));
}

function sharedPanel(item) {
  const shared = item.events.find(event => event.action === "share");
  if (!shared) return initialPanel();
  const anchor = shared.record;
  const response = item.events.find(event => ["keep", "update"].includes(event.action));
  return node("div", { class: "main-sheet" },
    node("div", { class: "compare-header" }, node("h2", { id: "comparison-title", tabindex: "-1" }, "同一件事的两份原文"),
      node("span", { class: "pill " + (item.state === "waiting" ? "attention" : "") }, statusNames[item.state])),
    node("div", { class: "split" },
      paper("签发时的材料 · 第 " + anchor.plan_revision + " 版", "当时的安排", anchor.plan_source, node("p", {}, anchor.before), "official"),
      paper("新材料 · " + anchor.document_date, anchor.title, null, node("p", {}, anchor.after), "incoming")),
    node("div", { class: "shared-question" }, node("p", { class: "eyeline" }, "患者发来"),
      node("p", {}, anchor.question)),
    response && presentReceipt(item, response, anchor),
    item.state === "waiting" && (!item.current ? node("p", { class: "notice" }, "计划版本已变更。请通过当前计划重新核对。")
      : (roleStaff() ? answerForm(item) : node("p", { class: "fine" }, "等待 " + visit.coordinator + " 核对。"))),
    !roleStaff() && item.state === "waiting" && node("div", { class: "actions work-actions" },
      button("撤回这次求助", "subtle", control => run(control, () => applyAction(item, "withdraw")))),
  );
}

function caseView() {
  const item = mode === "plan" ? null : visit.drafts.find(draft => draft.id === selected);
  let panel = initialPanel();
  if (mode === "receive" && visit.plan && !roleStaff()) panel = receivePanel();
  else if (item?.state === "private" || item?.state === "withdrawn" && !item.events.some(e => e.action === "share")) {
    panel = item.state === "private" ? privatePanel(item) : panel;
  } else if (item) panel = sharedPanel(item);
  const urgent = challenge && node("div", { class: "notice acute", id: "acute", role: "alert", tabindex: "-1" },
    node("p", {}, challenge.text),
    node("a", { href: challenge.url, target: "_blank", rel: "noopener noreferrer" }, "查看急救说明"));
  return node("section", { class: "case" }, brief(), urgent, node("div", { class: "workspace-grid" }, historyPanel(), panel));
}

function render(selector) {
  renderedRoute = location.pathname + location.search;
  error = node("p", { class: "notice error", role: "alert", tabindex: "-1" });
  account.replaceChildren(...(session ? [
    node("span", {}, session.actor.label),
    button("退出", "subtle compact", control => run(control, async () => {
      await request("/api/logout", {});
      clearCase();
      session = undefined;
      history.replaceState(null, "", "/comparison");
      render("#code");
    })),
  ] : [node("span", { class: "fine" }, "照护工作区")]));
  const view = !session ? signIn() : visit ? caseView() : roleStaff() ? staffHome() : emptyHome();
  main.replaceChildren(error, view);
  if (selector) focus(selector);
}

window.addEventListener("popstate", () => {
  if (!working && location.pathname + location.search !== renderedRoute) void start();
});
window.addEventListener("pageshow", event => { if (event.persisted && !working) void start(); });
void start();
