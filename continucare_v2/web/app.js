import { evidenceHistory, evidencePage, evidenceResult } from "./evidence.js";
import { carePage } from "./care.js";

const main = document.querySelector("#main");
const nav = document.querySelector("#nav");
const roles = document.querySelector("#roles");
const announcement = document.querySelector("#announcement");

const personas = {
  patient: { label: "患者", name: "林宁" },
  nurse: { label: "护士", name: "周敏" },
  doctor: { label: "医生", name: "陈越" },
};
const statuses = {
  draft: "待你确认", submitted: "待护士处理", escalated: "已转交医生", answered: "已回复",
};
const eventTitles = {
  drafted: "提交原话 · 生成草稿",
  confirmed: "确认并提交随访",
  handed_off: "护士交接给医生",
  replied: "医护发送回复",
};
const kinds = { note: "自述", routine: "日常与活动", symptom: "身体感受", question: "想问的问题" };
const example = "昨天下午走了十分钟，昨晚睡得不太好。复诊要带什么？";
const dateFormat = new Intl.DateTimeFormat("zh-CN", {
  month: "long", day: "numeric", hour: "2-digit", minute: "2-digit",
  hour12: false, timeZone: "Asia/Shanghai",
});

let data;
const sections = { care: "/", journal: "/journal", knowledge: "/knowledge" };
const currentSection = () => Object.keys(sections).find(key => sections[key] === location.pathname) || "care";
let section = currentSection();
let activeDraft;
let selectedRecord;
let mobileRecordOpen = false;
let filter = "pending";
let pending = false;
let draftAttempt;
let journalPrefill = "";
let journalAttachment = "";
let scan = { open: false, image: null, url: null, text: "", result: null };
let evidenceAttempt;
let evidenceEpoch = 0;
let careAttempt;
const careView = { selected: null, mode: "", message: "", notice: null };
const evidence = {
  runs: null, transient: null, selected: null, input: "", context: null, category: "全部", libraryOpen: false, loading: false, error: "",
};

function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value !== false && value != null) node.setAttribute(name, value);
  }
  node.append(...children.flat().filter(child => child != null && child !== false));
  return node;
}

function button(text, classes, click, attrs = {}) {
  const node = h("button", { type: "button", class: classes, ...attrs }, text);
  node.addEventListener("click", click);
  return node;
}

function link(text, url, classes = "source-link") {
  return h("a", { href: url, class: classes, target: "_blank", rel: "noreferrer noopener" }, text);
}

async function api(path, payload) {
  const response = await fetch(path, payload === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (response.status === 401) {
    throw Object.assign(new Error("演示会话已过期。刷新页面可进入新工作区。"), { status: 401 });
  }
  if (!response.ok) {
    const problem = await response.json().catch(() => ({}));
    throw new Error(problem.error || "连接暂时不可用，请稍后重试。");
  }
  return response.json();
}

async function refresh() {
  const next = await api("/api/state");
  if (data && data.role !== next.role) {
    resetEvidence();
    resetCare();
    activeDraft = undefined;
    selectedRecord = undefined;
    mobileRecordOpen = false;
    filter = "pending";
  }
  data = next;
}

function announce(message) {
  announcement.textContent = message;
}

async function run(control, errorBox, operation) {
  if (pending) return;
  pending = true;
  const caption = control.textContent;
  const captioned = control.tagName === "BUTTON";
  const inputs = control.form?.querySelectorAll("textarea") || [];
  inputs.forEach(input => { input.readOnly = true; });
  control.disabled = true;
  if (captioned) control.textContent = "处理中…";
  errorBox.textContent = "";
  try {
    await operation();
  } catch (error) {
    errorBox.textContent = error instanceof TypeError ? "本机服务暂时不可用，请重试。" : error.message;
  } finally {
    inputs.forEach(input => { input.readOnly = false; });
    control.disabled = false;
    if (captioned) control.textContent = caption;
    pending = false;
  }
}

function focusHeading() {
  main.querySelector("h1")?.focus();
}

function setSectionUrl(next, replace = false) {
  const path = sections[next];
  if (location.pathname !== path) {
    if (replace) history.replaceState(null, "", path);
    else history.pushState(null, "", path);
  }
}

function changeSection(next, cardId) {
  if (pending || (section === next && !cardId)) return;
  section = next;
  setSectionUrl(next);
  if (cardId) {
    evidence.category = "全部";
    evidence.libraryOpen = true;
  }
  render();
  if (next === "knowledge" && data.role === "patient") void loadEvidenceHistory();
  if (cardId) document.getElementById("topic-" + cardId)?.focus();
  else focusHeading();
}

function updateEvidenceSlots() {
  if (section !== "knowledge" || data.role !== "patient") return;
  const ui = knowledgeUI();
  const actions = knowledgeActions();
  const result = evidenceResult(ui, data, evidence, actions);
  const history = evidenceHistory(ui, evidence, actions);
  main.querySelector("#evidence-result-slot")?.replaceChildren(...[result].filter(Boolean));
  main.querySelector("#evidence-history-slot")?.replaceChildren(...[history].filter(Boolean));
}

async function loadEvidenceHistory() {
  if (evidence.loading || (evidence.runs !== null && !evidence.error)) return;
  const generation = evidenceEpoch;
  evidence.loading = true;
  evidence.error = "";
  updateEvidenceSlots();
  try {
    const response = await api("/api/evidence");
    if (evidenceEpoch !== generation || data.role !== "patient") return;
    const loaded = new Set(response.runs.map(entry => entry.id));
    evidence.runs = [...(evidence.runs || []).filter(entry => !loaded.has(entry.id)), ...response.runs];
    evidence.selected ??= evidence.runs[0]?.id ?? null;
  } catch (error) {
    if (evidenceEpoch !== generation) return;
    evidence.error = error.message;
  } finally {
    if (evidenceEpoch === generation) {
      evidence.loading = false;
      updateEvidenceSlots();
    }
  }
}

function resetEvidence() {
  evidenceEpoch++;
  Object.assign(evidence, {
    runs: null, transient: null, selected: null, input: "", context: null, category: "全部", libraryOpen: false, loading: false, error: "",
  });
  evidenceAttempt = undefined;
  journalPrefill = "";
  journalAttachment = "";
  resetScan();
}

function render() {
  const isPatient = data.role === "patient";
  const navItems = [
    [isPatient ? "复诊下一步" : "待协助事项", "care"],
    [isPatient ? "随访日志" : "医护收件箱", "journal"],
    [isPatient ? "知识助手" : "随访资料", "knowledge"],
  ];
  nav.replaceChildren(...navItems.map(([label, target]) => {
    const action = button(label, "nav-item", () => changeSection(target), {
      "aria-current": section === target ? "page" : null,
    });
    action.prepend(h("span", { class: "nav-icon nav-icon-" + target, "aria-hidden": "true" }));
    return action;
  }));
  roles.replaceChildren(...Object.entries(personas).map(([role, person]) => {
    const control = button(person.label, "role-button", () => {
      if (role === data.role) return;
      const errorBox = main.querySelector("#page-error");
      void run(control, errorBox, async () => {
        await api("/api/role", { role });
        await refresh();
        if (section !== "journal") section = "care";
        setSectionUrl(section, true);
        resetEvidence();
        resetCare();
        selectedRecord = undefined;
        mobileRecordOpen = false;
        filter = "pending";
        render();
        focusHeading();
        announce("已切换至" + person.label + "演示视角");
      });
    }, { "aria-pressed": data.role === role ? "true" : "false" });
    return control;
  }));
  const errorBox = h("div", { id: "page-error", class: "error-text", role: "alert" });
  const page = section === "care" ? nextStepPage() : section === "knowledge" ? knowledgePage()
    : isPatient ? journal() : inbox();
  main.replaceChildren(errorBox, page);
}

function resetCare() {
  careAttempt = undefined;
  Object.assign(careView, { selected: null, mode: "", message: "", notice: null });
}

function nextStepPage() {
  return carePage({ h, button, hero, emergency, run, dateFormat }, data, careView, {
    select(id) {
      if (pending || careView.selected === id) return;
      resetCare();
      careView.selected = id;
      render();
      main.querySelector("#care-title")?.focus();
    },
    mode(mode) {
      if (pending) return;
      careView.mode = mode;
      if (mode !== "ask") careView.notice = null;
      render();
      main.querySelector(mode === "ask" ? "#step-message" : mode ? "#care-help-title" : "#care-title")?.focus();
    },
    resource(cardId) { changeSection("knowledge", cardId); },
    knowledge(step) {
      if (pending) return;
      if (!evidence.input) {
        const card = data.knowledge.find(item => item.id === step.resource);
        evidence.input = "我想了解：" + card.title + "？";
        evidence.context = null;
      }
      changeSection("knowledge");
      main.querySelector("#evidence-question")?.focus();
    },
    refresh(control) {
      void run(control, main.querySelector("#page-error"), async () => {
        await refresh();
        render();
        focusHeading();
        announce("已更新事项和回复。");
      });
    },
    async advance(step, action, detail, focusCheck) {
      const fingerprint = JSON.stringify([step.id, step.version, action, detail]);
      if (careAttempt?.fingerprint !== fingerprint) {
        careAttempt = { fingerprint, id: crypto.randomUUID() };
      }
      const result = await api("/api/care/" + step.id, {
        action, detail, version: String(step.version), request_id: careAttempt.id,
      });
      careView.selected = step.id;
      if (result.notice) {
        careView.notice = result.notice;
        render();
        main.querySelector(".urgent-strong a")?.focus();
        announce("这条请求未发送。请查看急救说明。");
        return;
      }
      await refresh();
      careAttempt = undefined;
      careView.notice = null;
      if (!focusCheck) {
        careView.mode = "";
        careView.message = "";
      }
      render();
      main.querySelector(focusCheck ? "#check-" + focusCheck : "#care-title")?.focus();
      announce("已保存这项准备的进度。");
    },
  });
}

function hero(kicker, title, description, accessory) {
  return h("div", { class: "page-heading" },
    h("div", {},
      h("p", { class: "kicker" }, h("span", { class: "tiny-dot", "aria-hidden": "true" }), kicker),
      h("h1", { tabindex: "-1" }, title),
      h("p", { class: "lede" }, description),
    ),
    accessory || h("span", { class: "sandbox" }, "本地演示"),
  );
}

function emergency(notice = data.urgent, highlighted = false) {
  return h("aside", { class: highlighted ? "urgent urgent-strong" : "urgent", role: highlighted ? "alert" : null },
    h("span", { class: "urgent-icon", "aria-hidden": "true" }, "!"),
    h("div", {},
      h("strong", {}, highlighted ? "急救提醒" : "急症请走急救渠道"),
      h("p", {}, highlighted ? notice.text : "留言不会实时监看。遇突发严重不适，请联系当地急救服务（中国大陆 120）。"),
    ),
    link("急救说明 ↗", notice.url, "urgent-link"),
  );
}

function badge(status) {
  return h("span", { class: "badge badge-" + status }, statuses[status]);
}

function resetScan(open = false) {
  if (scan.url) URL.revokeObjectURL(scan.url);
  scan = { open, image: null, url: null, text: "", result: null };
}

function attachText(text, input) {
  const combined = joinText(input ?? journalPrefill, text);
  if (combined.length <= 1200) journalPrefill = combined;
  else journalAttachment = joinText(journalAttachment, text);
}

function scanner(composerInput) {
  if (!scan.open) return null;
  const errorBox = h("p", { class: "error-text", role: "alert" });
  const lengthError = h("p", { class: "error-text", role: "alert" });
  const folder = h("input", { type: "file", accept: "image/jpeg,image/png,image/heic,image/heif", hidden: true });
  const camera = h("input", {
    type: "file", accept: "image/jpeg,image/png,image/heic,image/heif", capture: "environment", hidden: true,
  });
  for (const input of [folder, camera]) {
    input.addEventListener("change", () => {
      const file = input.files[0];
      if (!file || pending) return;
      const mime = file.type || (/\.heic$/i.test(file.name) ? "image/heic" : "");
      if (!["image/jpeg", "image/png", "image/heic", "image/heif"].includes(mime) || file.size > 8 * 1024 * 1024) {
        errorBox.textContent = "请选择 8 MB 以内的 JPG、PNG 或 HEIC 图片。";
        return;
      }
      resetScan(true);
      scan.image = { file, mime };
      scan.url = URL.createObjectURL(file);
      render();
      main.querySelector("#scan-recognize")?.focus();
    });
  }
  const preview = scan.url ? h("img", { src: scan.url, alt: "待识别照片", class: "scan-preview" }) : null;
  const missingPreview = h("p", { class: "helper", hidden: true }, "浏览器无法预览这张图片。可打开原图对照。");
  preview?.addEventListener("error", () => {
    preview.hidden = true;
    missingPreview.hidden = false;
  });
  const recognize = scan.image ? button(scan.result ? "重新识别" : "开始识别", "secondary", () => {
    void run(recognize, errorBox, async () => {
      const response = await fetch("/api/ocr", {
        method: "POST", headers: { "Content-Type": scan.image.mime }, body: scan.image.file,
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(result.error || "本机识别暂不可用，请重试。");
      scan.result = result;
      scan.text = result.text;
      render();
      const transcript = main.querySelector("#scan-text");
      transcript?.focus();
      if (transcript) transcript.scrollTop = 0;
      announce("识别完成，请核对文字。");
    });
  }, { id: "scan-recognize" }) : null;
  const [scanLabel, scanInput] = field("scan-text", "识别草稿", scan.text, {
    maxlength: 4000, rows: 6, placeholder: "识别的文字会出现在这里。",
  });
  scanInput.addEventListener("input", () => {
    scan.text = scanInput.value;
    lengthError.textContent = "";
  });
  return h("section", { class: "scan-panel", "aria-labelledby": "scan-title" },
    h("div", { class: "panel-heading" },
      h("div", {}, h("p", { class: "label" }, "本机识别"), h("h3", { id: "scan-title", tabindex: "-1" }, "照片转文字")),
      button("关闭", "citation-action", () => {
        if (pending) return;
        resetScan();
        render();
        main.querySelector("#open-scan")?.focus();
      })),
    h("p", { class: "helper" }, "选一张合成病历或出院说明。照片在本机识别，核对后可带入随访。"),
    h("div", { class: "scan-actions" }, folder, camera,
      button("拍照", "subtle", () => { if (!pending) camera.click(); }),
      button("选图片", "subtle", () => { if (!pending) folder.click(); }),
      recognize),
    errorBox,
    scan.image && h("div", { class: "scan-compare" },
      h("div", { class: "scan-photo" }, h("span", { class: "field-label" }, "原图"), preview, missingPreview),
      scan.result ? h("div", {}, scanLabel, scanInput,
        h("p", { class: "helper" }, "识别 " + scan.result.lines + " 行。请逐一核对日期、数字和单位。"),
        scan.result.uncertain > 0 && h("p", { class: "error-text" }, "有 " + scan.result.uncertain + " 行的识别置信度较低。"),
        scan.result.truncated && h("p", { class: "error-text" }, "文字较长，当前只显示前 4000 字。"),
        lengthError, button("核对后带入随访", "primary", () => {
          if (pending) return;
          const text = scan.text.trim();
          if (!text) {
            lengthError.textContent = "请保留要带入的文字。";
            return;
          }
          const prefix = "照片转写：\n";
          const available = composerInput.maxLength - joinText(composerInput.value, prefix).length;
          if (text.length > available) {
            lengthError.textContent = available > 0
              ? "还可带入 " + available + " 字。请删减识别草稿，或缩短随访里已有的内容。"
              : "随访输入已满。请缩短上方内容，给转写文字留出空间。";
            scanInput.focus();
            return;
          }
          journalPrefill = joinText(composerInput.value, prefix + text);
          resetScan();
          render();
          main.querySelector("#message")?.focus();
          announce("已保留核对后的文字，等待随访确认。");
        }))
        : h("p", { class: "helper scan-wait" }, "开始识别后可在此核对文字。")),
  );
}

function composer() {
  const input = h("textarea", {
    id: "message", name: "message", maxlength: 1200, rows: 4, required: true,
    placeholder: "今天感觉如何？可以说说发生了什么，或者留下想问的问题。",
  });
  input.value = journalPrefill;
  input.addEventListener("input", () => { journalPrefill = input.value; });
  const control = h("button", { type: "submit", class: "primary" }, "整理成草稿 →");
  const errorBox = h("p", { class: "error-text", role: "alert" });
  const form = h("form", { class: "composer", "aria-labelledby": "write-title" },
    h("div", { class: "panel-heading" },
      h("div", {}, h("p", { class: "label" }, "随访助手"), h("h2", { id: "write-title" }, "写一条随访")),
      h("div", { class: "composer-tools" },
        data.ocr_ready && button("照片转文字", "secondary", () => {
          if (pending) return;
          scan.open = true;
          render();
          main.querySelector("#scan-title")?.focus();
        }, { id: "open-scan", "aria-expanded": scan.open ? "true" : "false" }),
        button("填入示例", "subtle", () => {
          if (pending) return;
          input.value = example;
          journalPrefill = example;
          input.focus();
        })),
    ),
    h("label", { for: "message", class: "visually-hidden" }, "用自己的话写一条随访"),
    input, errorBox,
    journalAttachment && h("div", { class: "pending-question" },
      h("p", { class: "helper" }, "输入框空间不足。缩短现有内容后可追加文字。"),
      h("p", {}, journalAttachment),
      button("追加文字", "subtle", () => {
        if (pending) return;
        const joined = joinText(input.value, journalAttachment);
        if (joined.length > input.maxLength) {
          errorBox.textContent = "还需要一些空间才能追加文字。";
          return;
        }
        journalPrefill = joined;
        journalAttachment = "";
        render();
        main.querySelector("#message")?.focus();
      })),
    h("div", { class: "form-actions" }, h("span", { class: "helper" }, "请使用合成信息。确认后提交给医护。"), control),
  );
  form.addEventListener("submit", event => {
    event.preventDefault();
    void run(control, errorBox, async () => {
      const message = input.value;
      if (draftAttempt?.message !== message) draftAttempt = { message, id: crypto.randomUUID() };
      const result = await api("/api/drafts", { message, request_id: draftAttempt.id });
      await refresh();
      draftAttempt = undefined;
      journalPrefill = "";
      activeDraft = result.id;
      render();
      main.querySelector("#active-draft")?.focus();
      announce("草稿已整理，等待你确认");
    });
  });
  return h("div", { class: "panel composer-shell" }, form, scanner(input));
}

function field(id, label, value, attrs = {}) {
  const input = h("textarea", { id, name: id, rows: 3, maxlength: 1600, ...attrs });
  input.value = value;
  return [h("label", { for: id, class: "field-label" }, label), input];
}

function cardItem(card, expanded = false) {
  return h("article", {
    class: expanded ? "knowledge-card expanded" : "knowledge-card",
    id: expanded ? "topic-" + card.id : null,
    tabindex: expanded ? "-1" : null,
  },
    h("p", { class: "label" }, "患者教育"),
    h("h3", {}, card.title),
    h("p", {}, card.archived === "retired" ? "这条资料已下线。可核对当时的出处和版本。" : card.summary),
    h("div", { class: "knowledge-meta" },
      h("span", {}, card.publisher + " · v" + card.version),
      card.section && h("span", {}, card.section),
      link(card.source_title + " ↗", card.url),
      card.credit && h("p", {}, card.credit),
      card.reuse_policy && link("查看资料使用说明", card.reuse_policy),
    ),
  );
}

function draft(record) {
  const observations = record.proposal.parts.filter(part => part.kind !== "question").map(part => part.text).join("\n");
  const questions = record.proposal.parts.filter(part => part.kind === "question").map(part => part.text).join("\n");
  const [observationsLabel, observationsInput] = field("observations", "我想记录的变化", observations);
  const [questionsLabel, questionsInput] = field("questions", "我想问医护的问题", questions);
  const control = h("button", { type: "submit", class: "primary" }, "确认并提交");
  const errorBox = h("p", { class: "error-text", role: "alert" });
  const form = h("form", {},
    observationsLabel, observationsInput, questionsLabel, questionsInput,
    errorBox,
    h("div", { class: "form-actions" }, h("span", { class: "helper" }, "可以先编辑，再确认。"), control),
  );
  form.addEventListener("submit", event => {
    event.preventDefault();
    void run(control, errorBox, async () => {
      await api("/api/records/" + record.id + "/confirm", {
        observations: observationsInput.value, questions: questionsInput.value,
      });
      await refresh();
      activeDraft = undefined;
      render();
      const row = document.getElementById("record-" + record.id);
      row?.focus();
      announce("随访已提交，等待护士处理");
    });
  });
  return h("section", { class: "panel draft-panel", id: "active-draft", tabindex: "-1" },
    h("div", { class: "panel-heading" },
      h("h2", {}, "核对这条随访"),
      badge("draft"),
    ),
    record.proposal.notice && emergency(record.proposal.notice, true),
    form,
    h("details", { class: "record-details" }, h("summary", {}, "查看原话与整理依据"),
      h("blockquote", {}, record.original), proposalList(record.proposal)),
    ...record.proposal.cards.map(card => cardItem(card)),
    !record.proposal.cards.length && questions && !record.proposal.notice &&
      h("p", { class: "helper" }, "暂未找到相关资料，这个问题仍可提交给医护。"),
  );
}

function proposalList(proposal) {
  return h("ul", { class: "excerpt-list", "aria-label": "助手采用的原句" },
    ...proposal.parts.map(part => h("li", {}, h("span", {}, kinds[part.kind]), " " + part.text)));
}

function trail(record) {
  return h("ol", { class: "trail" }, ...record.events.map(event =>
    h("li", {},
      h("span", { class: "trail-mark", "aria-hidden": "true" }),
      h("div", {}, h("strong", {}, eventTitles[event.action]),
        h("span", {}, event.name + " · " + personas[event.role].label)),
      h("time", { datetime: event.time }, dateFormat.format(new Date(event.time))),
    )
  ));
}

function replyBlock(reply) {
  return h("div", { class: "human-reply" },
    h("span", { class: "avatar", "aria-hidden": "true" }, reply.name[0]),
    h("div", {},
      h("strong", {}, reply.name + " · " + personas[reply.role].label),
      h("p", {}, reply.body)),
  );
}

function timelineEntry(record) {
  const contents = record.confirmed || { observations: record.original, questions: "" };
  return h("li", { class: "timeline-row" },
    h("span", { class: "timeline-dot", "aria-hidden": "true" }),
    h("article", { class: "panel entry", tabindex: "-1", id: "record-" + record.id },
      h("div", { class: "entry-meta" },
        h("time", { datetime: record.created_at }, dateFormat.format(new Date(record.created_at))),
        badge(record.status)),
      contents.observations && h("p", { class: "record-text" }, contents.observations),
      contents.questions && h("p", { class: "record-text" }, h("strong", {}, "问题  "), contents.questions),
      record.status !== "draft" && record.notice && emergency(record.notice, true),
      record.reply && replyBlock(record.reply),
      record.status === "draft"
        ? button("继续核对 →", "subtle", () => {
            if (pending) return;
            activeDraft = record.id;
            render();
            main.querySelector("#active-draft")?.focus();
          })
        : h("details", { class: "record-details" },
            h("summary", {}, "原话、资料与处理记录"), h("blockquote", {}, record.original),
            proposalList(record.proposal),
            ...record.proposal.cards.map(card => cardItem(card)),
            trail(record)),
    )
  );
}

function caseSidebar() {
  return h("aside", { class: "sidebar", "aria-label": "病程与资料" },
    h("section", { class: "episode" },
      h("p", { class: "label" }, "当前随访"),
      h("h2", {}, "林宁的出院随访"),
      h("p", {}, "记录回家后的变化，整理复诊前想问的事。"),
      h("div", { class: "episode-team" },
        h("span", { class: "avatar", "aria-hidden": "true" }, "周"),
        h("span", { class: "avatar", "aria-hidden": "true" }, "陈"),
        h("span", {}, "周敏 护士 · 陈越 医生"),
      ),
    ),
    h("section", { class: "panel sidebar-knowledge" },
      h("div", { class: "panel-heading" }, h("h2", {}, "常用医学资料")),
      h("ul", {}, ...data.knowledge.map(card => h("li", {},
        button(card.title + " →", "topic", () => changeSection("knowledge", card.id))
      ))),
      button("打开知识助手 →", "citation-action", () => changeSection("knowledge")),
    ),
  );
}

function journal() {
  activeDraft ??= data.records.find(record => record.status === "draft")?.id;
  const active = data.records.find(record => record.status === "draft" && record.id === activeDraft);
  return h("div", {},
    hero("患者视角 / 林宁", "院外随访日志", "把回家后的变化和想问的问题，留在同一条照护时间线上。"),
    emergency(),
    h("div", { class: "workbench" },
      h("div", { class: "stream" },
        composer(), active && draft(active),
        h("section", { class: "history", "aria-labelledby": "history-title" },
          h("div", { class: "section-heading" },
            h("h2", { id: "history-title" }, "随访时间线"),
            h("span", { class: "helper" }, data.records.length + " 条记录")),
          h("ol", { class: "timeline" }, ...data.records.map(timelineEntry))),
      ),
      caseSidebar(),
    ),
  );
}

function clinicalActions(record) {
  const role = data.role;
  const isNurse = role === "nurse";
  const canReply = isNurse ? record.status === "submitted" : record.status === "escalated";
  if (!canReply) return null;
  const panel = h("div", { class: "clinical-actions" });
  const unsent = { reply: "", handoff: "" };
  let action = "reply";

  function renderAction(moveFocus = false) {
    const privateNote = action === "handoff";
    const [label, input] = field(
      "care-message",
      privateNote ? "交接理由（仅医护可见）" : "发给患者的回复",
      unsent[action],
      { maxlength: 1200, required: true,
        placeholder: privateNote ? "写下请医生核对的问题。" : "写下发给患者的内容。" },
    );
    input.addEventListener("input", () => { unsent[action] = input.value; });
    const errorBox = h("p", { class: "error-text", role: "alert" });
    const submit = h("button", { type: "submit", class: "primary" },
      privateNote ? "确认交接给医生" : "发送给患者");
    const form = h("form", { "aria-label": label.textContent },
      label, input, errorBox,
      h("div", { class: "form-actions" },
        h("span", { class: "helper" }, privateNote ? "患者只会看到已转交状态。" : "发送后出现在患者时间线。"),
        submit),
    );
    form.addEventListener("submit", event => {
      event.preventDefault();
      void run(submit, errorBox, async () => {
        await api("/api/records/" + record.id + "/" + action,
          privateNote ? { note: input.value } : { body: input.value, role });
        await refresh();
        filter = "all";
        selectedRecord = record.id;
        render();
        main.querySelector("#detail-title")?.focus();
        announce(privateNote ? "已转交医生" : "已发送给患者");
      });
    });
    const modes = isNurse && h("div", { class: "filters", role: "group", "aria-label": "选择处理方式" },
      ...[["reply", "回复患者"], ["handoff", "转交医生"]].map(([mode, title]) =>
        button(title, "filter", () => {
          if (pending || mode === action) return;
          action = mode;
          renderAction(true);
        }, { "aria-pressed": mode === action ? "true" : "false" })));
    panel.replaceChildren(...[modes, form].filter(Boolean));
    if (moveFocus) panel.querySelector('.filter[aria-pressed="true"]').focus();
  }

  renderAction();
  return panel;
}

function clinicalRecord(record) {
  if (!record) return h("section", { class: "panel empty-detail" },
    h("h2", {}, "暂无记录可查看"),
    h("p", {}, data.role === "doctor" ? "护士转交的随访会出现在这里。" : "患者确认提交后，记录会出现在待处理列表。"),
  );
  return h("section", { class: "panel clinical-record", "aria-labelledby": "detail-title" },
    h("div", { class: "panel-heading" },
      h("div", {}, h("p", { class: "label" }, "林宁 · 出院随访"),
        h("h2", { id: "detail-title", tabindex: "-1" }, "核对随访记录")),
      badge(record.status),
    ),
    record.notice && emergency(record.notice, true),
    h("div", { class: "record-comparison" },
      h("div", {}, h("h3", {}, "患者原话"), h("blockquote", {}, record.original)),
      h("div", {}, h("h3", {}, "患者确认版"),
        h("p", { class: "record-text" }, record.confirmed.observations || "未填写变化"),
        record.confirmed.questions && h("p", { class: "record-text" }, h("strong", {}, "问题  "), record.confirmed.questions)),
    ),
    record.handoff && h("div", { class: "handoff" }, h("strong", {}, "护士交接备注 · 仅医护可见"), h("p", {}, record.handoff)),
    record.reply && replyBlock(record.reply),
    clinicalActions(record),
    h("details", { class: "record-details" }, h("summary", {}, "整理依据与引用资料"),
      proposalList(record.proposal),
      ...record.proposal.cards.map(card => cardItem(card))),
    h("h3", { class: "trail-title" }, "处理记录"),
    trail(record),
  );
}

function inbox() {
  const doctor = data.role === "doctor";
  const actionable = record => record.status === (doctor ? "escalated" : "submitted");
  const count = data.records.filter(actionable).length;
  const records = filter === "pending" ? data.records.filter(actionable) : data.records;
  const selected = records.find(record => record.id === selectedRecord) || records[0];
  const refreshControl = button("刷新收件箱", "secondary", () => {
    void run(refreshControl, main.querySelector("#page-error"), async () => {
      await refresh();
      render();
      focusHeading();
      announce("收件箱已刷新");
    });
  });
  return h("div", {},
    hero(personas[data.role].label + "视角 / " + personas[data.role].name, "医护收件箱",
      doctor ? "查看护士转交的随访，核对患者原话并发送回复。" : "核对患者原话与确认版，再回复患者或转交医生。",
      refreshControl),
    h("div", { class: "inbox", "data-detail": mobileRecordOpen ? "open" : "closed" },
      mobileRecordOpen && button("← 回到随访队列", "secondary inbox-back", () => {
        if (pending) return;
        mobileRecordOpen = false;
        render();
        main.querySelector('.queue-item[aria-current="true"]')?.focus();
      }),
      h("section", { class: "panel queue", "aria-labelledby": "queue-title" },
        h("div", { class: "panel-heading" }, h("h2", { id: "queue-title" }, "随访队列")),
        h("div", { class: "filters", role: "group", "aria-label": "筛选随访" },
          ...[["pending", "待处理 " + count], ["all", "全部 " + data.records.length]].map(([key, title]) =>
            button(title, "filter", () => {
              if (pending) return;
              filter = key;
              render();
              main.querySelector('.filter[aria-pressed="true"]')?.focus();
            }, { "aria-pressed": filter === key ? "true" : "false" }))),
        !records.length && h("p", { class: "empty-queue" }, "当前队列没有随访。"),
        ...records.map(record => button("", "queue-item", () => {
          if (pending) return;
          selectedRecord = record.id;
          mobileRecordOpen = true;
          render();
          main.querySelector("#detail-title")?.focus();
        }, { "aria-current": record.id === selected?.id ? "true" : null,
          "aria-label": "林宁，" + dateFormat.format(new Date(record.created_at)) + "，" + statuses[record.status],
        })).map((control, index) => {
          const record = records[index];
          control.append(
            h("span", { class: "entry-meta" }, h("strong", {}, "林宁"), badge(record.status)),
            h("span", { class: "queue-preview" }, record.confirmed.observations || record.confirmed.questions),
            h("time", { datetime: record.created_at }, dateFormat.format(new Date(record.created_at))),
          );
          return control;
        }),
      ),
      clinicalRecord(selected),
    ),
  );
}

function knowledgeUI() {
  return { h, hero, emergency, button, link, cardItem, dateFormat, run, isPending: () => pending };
}

function joinText(message, question) {
  return message.trimEnd() ? message.trimEnd() + "\n" + question : question;
}

function knowledgeActions() {
  return {
    select(id) {
      if (pending) return;
      evidence.selected = id;
      evidence.context = null;
      render();
      main.querySelector("#turn-title")?.focus();
    },
    category(category) {
      if (pending) return;
      evidence.category = category;
      render();
      main.querySelector('.library-filters [aria-pressed="true"]')?.focus();
    },
    reload() { void loadEvidenceHistory(); },
    follow(entry, card) {
      if (pending) return;
      evidence.context = { parent: entry.id, card: card.id, title: card.title };
      render();
      main.querySelector("#evidence-question")?.focus();
    },
    clearContext() {
      if (pending) return;
      evidence.context = null;
      render();
      main.querySelector("#evidence-question")?.focus();
    },
    openCard(card) {
      changeSection("knowledge", card.id);
    },
    toggleLibrary({ focusTitle = false } = {}) {
      if (pending) return;
      evidence.libraryOpen = focusTitle || !evidence.libraryOpen;
      render();
      main.querySelector(focusTitle ? "#library-title" : "#library-toggle")?.focus();
    },
    askAbout(card) {
      if (pending) return;
      evidence.context = null;
      const next = joinText(evidence.input, "想了解《" + card.title + "》。");
      if (next.length > 800) {
        announce("请先缩短当前问题，再添加一条资料");
        main.querySelector("#evidence-question")?.focus();
        return;
      }
      evidence.input = next;
      render();
      main.querySelector("#evidence-question")?.focus();
    },
    attach(question, entry) {
      if (pending) return;
      const previous = evidence.runs?.find(item => item.id === entry.parent_id);
      const context = previous?.result.answers.flatMap(answer => answer.citations)
        ?.find(card => card.id === entry.context_card)
        || data.knowledge.find(card => card.id === entry.context_card);
      const wording = context ? "关于《" + context.title + "》：" + question : question;
      attachText(wording);
      changeSection("journal");
      main.querySelector("#message")?.focus();
      announce(journalAttachment ? "问题已留在输入框下方" : "问题已放入随访输入框，等待你确认");
    },
    async ask(question) {
      const parent = evidence.context?.parent || "";
      const contextCard = evidence.context?.card || "";
      const fingerprint = JSON.stringify([question, parent, contextCard]);
      if (evidenceAttempt?.fingerprint !== fingerprint) {
        evidenceAttempt = { fingerprint, id: crypto.randomUUID() };
      }
      const entry = await api("/api/evidence", {
        question, request_id: evidenceAttempt.id, parent, context_card: contextCard,
      });
      if (entry.saved) evidence.runs = [entry, ...(evidence.runs || []).filter(item => item.id !== entry.id)];
      evidence.transient = entry.saved ? null : entry;
      evidence.selected = entry.id;
      evidence.input = "";
      evidence.context = null;
      evidenceAttempt = undefined;
      render();
      main.querySelector("#turn-title")?.focus();
      announce("资料问答已完成");
    },
  };
}

function knowledgePage() {
  return evidencePage(knowledgeUI(), data, evidence, knowledgeActions());
}

async function load() {
  try {
    try {
      await refresh();
    } catch (error) {
      if (error.status !== 401) throw error;
      await api("/api/session", {});
      await refresh();
    }
    render();
    if (section === "knowledge" && data.role === "patient") void loadEvidenceHistory();
  } catch {
    main.replaceChildren(h("section", { class: "panel empty-detail" },
      h("h1", {}, "暂时无法打开工作区"),
      h("p", {}, "确认本机 ContinuCare 服务正在运行后重试。"),
      button("重新加载", "primary", () => location.reload()),
    ));
  }
}

window.addEventListener("popstate", () => {
  if (!data) return;
  if (pending) {
    setSectionUrl(section, true);
    return;
  }
  const next = currentSection();
  if (section !== next) changeSection(next);
});

void load();
