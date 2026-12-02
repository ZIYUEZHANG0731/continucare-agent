const suggestions = [
  ["复诊带什么", "复诊需要带什么？"],
  ["症状怎么记", "这几天的症状怎么记？"],
  ["出院后联系谁", "回家后有问题找谁？"],
];
const answerLabels = {
  grounded: "有出处", clarify: "需要补充", unsupported: "暂无资料", care: "请与医护确认",
};

function statusCopy(answer) {
  if (answer.reason === "context_stale") return "这条引用已过期或有新版本。可以打开资料库里的当前版本，再针对它提问。";
  if (answer.reason === "choose_topic") return "你指的是哪项资料？可以把主题写出来，或在历史回答中选一条继续问。";
  if (answer.reason === "question_limit") return "还有一些内容需要另问一条。";
  if (answer.reason === "review_due") return "相关资料正在等待复核。可以把问题留给照护团队。";
  if (answer.decision === "care") return "这涉及个人情况，建议由了解情况的医护核对。";
  return "当前资料库没有覆盖这个问题。可以换个问法，或把问题带入随访。";
}

function citation(ui, run, card, currentCard, index, actions) {
  const { h, button, link } = ui;
  const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  const retired = card.archived === "retired";
  const stale = retired || card.review_by < today || currentCard?.digest !== card.digest;
  return h("article", { class: "citation" },
    h("div", { class: "citation-heading" },
      h("span", { class: "citation-index", "aria-hidden": "true" }, String(index + 1)),
      h("h4", {}, card.title),
      stale && h("span", { class: "badge badge-draft" }, "历史资料")),
    h("p", { class: "citation-summary" }, retired ? "这条资料已下线。可核对当时的出处和版本。" : card.summary),
    h("details", { class: "citation-source" },
      h("summary", {}, "出处 · " + card.publisher),
      h("p", {}, card.section),
      h("p", {}, "出处核对 " + card.checked_on + " · v" + card.version),
      card.credit && h("p", {}, card.credit), card.reuse_policy && link("查看资料使用说明", card.reuse_policy),
      link(card.source_title + " ↗", card.url)),
    stale ? currentCard && button("查看当前资料", "citation-action", () => actions.openCard(currentCard))
      : button("继续问这条资料", "citation-action", () => actions.follow(run, card), {
          "aria-label": "继续问这条资料：" + card.title,
        }),
  );
}

function relatedTopics(ui, data, answer, preferred, actions) {
  const { h, button } = ui;
  const ids = preferred ? [preferred, ...(answer.related || []).filter(id => id !== preferred)] : (answer.related || []);
  const related = ids.map(id => data.knowledge.find(card => card.id === id)).filter(Boolean);
  if (!related.length) return null;
  return h("div", { class: "related-topics", "aria-label": "相关资料" },
    h("span", { class: "helper" }, "相关问题"),
    ...related.map(card => button(card.title, "question-chip", () => actions.askAbout(card))),
  );
}

function currentRun(ui, run, data, actions) {
  const { h, button, emergency, dateFormat } = ui;
  const outcome = run.result;
  const dialogue = outcome.dialogue;
  return h("section", { class: "knowledge-turn panel", "aria-labelledby": "turn-title" },
    h("div", { class: "question-meta" },
      h("h2", { id: "turn-title", tabindex: "-1" }, "本轮问答"),
      h("time", { datetime: run.created_at }, dateFormat.format(new Date(run.created_at)))),
    h("p", { class: "question-text" }, run.question),
    !run.saved && h("p", { class: "helper" }, "本次提醒未写入问答历史。"),
    outcome.context_card && h("p", { class: "helper context-used" }, "本轮使用了你选定的一条资料。"),
    outcome.notice ? emergency(outcome.notice, true) : h("div", { class: "answer-list" },
      ...outcome.answers.map((answer, index) => {
        const presentation = dialogue?.replies.find(reply => reply.part === index);
        const sources = presentation
          ? presentation.sources.map(id => answer.citations.find(card => card.id === id)).filter(Boolean)
          : answer.citations;
        return h("section", { class: "evidence-answer" + (presentation?.format === "steps" ? " answer-steps" : "") },
        h("div", { class: "answer-heading" },
          h("span", { class: "answer-badge answer-" + answer.decision }, answerLabels[answer.decision]),
          h("h3", {}, answer.question)),
        answer.decision === "grounded"
          ? [
              ...sources.map((card, index) => citation(
                ui, run, card, data.knowledge.find(current => current.id === card.id), index, actions
              )),
              relatedTopics(ui, data, answer, presentation?.next_topic, actions),
            ]
          : h("div", { class: "answer-next" },
              h("p", {}, statusCopy(answer)),
              answer.decision !== "clarify" &&
                button("带入随访 →", "citation-action", () => actions.attach(answer.question, run))));
      })),
  );
}

function askForm(ui, data, state, actions) {
  const { h, button, run } = ui;
  const input = h("textarea", {
    id: "evidence-question", maxlength: 800, rows: 3, required: true,
    placeholder: "例如：复诊要带哪些材料？药单怎么整理？",
  });
  input.value = state.input;
  input.addEventListener("input", () => { state.input = input.value; });
  const error = h("p", { class: "error-text", role: "alert" });
  const submit = h("button", { type: "submit", class: "primary" }, "查找依据 →");
  const form = h("form", { class: "knowledge-ask panel", "aria-labelledby": "ask-title" },
    h("h2", { id: "ask-title" }, "问一个随访问题"),
    state.context && h("div", { class: "context-chip" },
      h("span", {}, "接着问「" + state.context.title + "」"),
      button("开启新话题", "citation-action", actions.clearContext)),
    h("label", { class: "visually-hidden", for: "evidence-question" }, "输入随访资料问题"),
    input, error,
    h("div", { class: "form-actions" },
      h("span", { class: "helper" }, data.dialogue_model
        ? "联网整理只接收匹配的公开资料和续问标记。"
        : "问答仅在你的患者视角可见。"),
      submit),
    h("div", { class: "question-suggestions", "aria-label": "示例问题" },
      ...suggestions.map(([label, text]) => button(label, "question-chip", () => {
        if (ui.isPending()) return;
        state.input = text;
        input.value = text;
        input.focus();
      }))),
  );
  form.addEventListener("submit", event => {
    event.preventDefault();
    void run(submit, error, () => actions.ask(input.value));
  });
  return form;
}

export function evidenceHistory(ui, state, actions) {
  const { h, button, dateFormat } = ui;
  if (state.loading) return h("p", { class: "helper evidence-history-status", role: "status" }, "正在恢复问答记录…");
  if (state.error) return h("div", { class: "evidence-history-status" },
    h("p", { class: "error-text", role: "alert" }, state.error),
    button("重新读取记录", "subtle", actions.reload));
  if (!state.runs?.length) return null;

  return h("details", { class: "panel evidence-history", open: true },
    h("summary", {}, "最近问答"),
    h("ol", {},
      ...state.runs.map(entry => {
        const item = button("", "history-item", () => actions.select(entry.id), {
          "aria-current": state.selected === entry.id ? "true" : null,
        });
        item.append(
          h("span", {}, entry.question),
          h("time", { datetime: entry.created_at }, dateFormat.format(new Date(entry.created_at))),
        );
        return h("li", {}, item);
      })),
  );
}

export function evidenceResult(ui, data, state, actions) {
  const active = [state.transient, ...(state.runs || [])].find(entry => entry?.id === state.selected);
  return active ? currentRun(ui, active, data, actions) : null;
}

function library(ui, data, state, actions) {
  const { h, button, cardItem } = ui;
  const categories = ["全部", ...new Set(data.knowledge.map(card => card.category))];
  const cards = data.knowledge.filter(card => state.category === "全部" || card.category === state.category);
  const patient = data.role === "patient";
  const expanded = !patient || state.libraryOpen;
  return h("section", { class: "source-library", "aria-labelledby": "library-title" },
    h("div", { class: "section-heading" },
      h("div", {}, h("h2", { id: "library-title", tabindex: "-1" }, "随访资料库"),
        h("p", { class: "helper" }, data.knowledge.length + " 条资料 · v" + data.knowledge_release)),
      patient && button(expanded ? "收起资料库" : "展开资料库", "secondary",
        () => actions.toggleLibrary(), { id: "library-toggle", "aria-expanded": expanded ? "true" : "false" }),
    ),
    expanded && h("div", { class: "library-filters", role: "group", "aria-label": "资料主题" },
      ...categories.map(category => button(category, "filter", () => actions.category(category), {
        "aria-pressed": state.category === category ? "true" : "false",
      }))),
    expanded && h("div", { class: "library-cards" }, ...cards.map(card => {
      const entry = cardItem(card, true);
      if (data.role === "patient") {
        entry.append(button("就这条资料提问", "citation-action", () => actions.askAbout(card), {
          "aria-label": "就这条资料提问：" + card.title,
        }));
      }
      return entry;
    })),
  );
}

export function evidencePage(ui, data, state, actions) {
  const { h, hero, button } = ui;
  const patient = data.role === "patient";
  return h("div", { class: "knowledge-page" },
    hero(
      "出院与复诊",
      patient ? "随访知识助手" : "随访资料库",
      patient ? "用自己的话提问，查看带出处的资料，也可以接着问同一条。"
        : "按主题查阅患者教育资料，查看每条内容的出处和适用范围。",
    ),
    patient && ui.emergency(),
    patient && h("div", { class: "knowledge-workbench" },
      h("div", { class: "knowledge-stream" },
        askForm(ui, data, state, actions),
        h("div", { id: "evidence-result-slot" }, evidenceResult(ui, data, state, actions))),
      h("aside", { class: "knowledge-side", "aria-label": "问答记录" },
        h("div", { class: "knowledge-mode" },
          h("p", { class: "label" }, "资料范围"),
          h("h2", {}, "围绕出院后的下一步"),
          h("p", {}, "复诊、出院说明、用药沟通和远程就诊准备。"),
          button("浏览全部来源 ↓", "knowledge-library-link", () => actions.toggleLibrary({ focusTitle: true }))),
        h("div", { id: "evidence-history-slot" }, evidenceHistory(ui, state, actions))),
    ),
    library(ui, data, state, actions),
  );
}
