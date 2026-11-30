const roles = { nurse: "护士", doctor: "医生" };
const labels = {
  open: "待准备", later: "稍后继续", waiting: "等医护回复", returned: "等你确认",
  done: "患者已办妥", closed: "求助已撤回",
};
const titles = {
  ask: event => "患者请求" + roles[event.recipient] + "协助",
  answer: event => roles[event.actor] + "回复",
  finish: () => "患者确认已办妥",
  withdraw: () => "患者撤回求助",
};

function dateLabel(iso) {
  const [, month, day] = iso.split("-");
  return Number(month) + "月" + Number(day) + "日";
}

function careHistory(ui, step, staff) {
  const events = step.events.filter(event => event.action in titles);
  if (!events.length) return null;
  const { h, dateFormat } = ui;
  return h("section", { class: "care-conversation", "aria-label": "协助记录" },
    h("h3", {}, "协助记录"),
    events.map(event => h("div", { class: "care-message care-message-" + event.action },
      h("div", { class: "care-message-meta" },
        h("strong", {}, titles[event.action]({ ...event, recipient: step.recipient })),
        h("time", { datetime: event.occurred_at }, dateFormat.format(new Date(event.occurred_at)))),
      event.detail && h("p", {}, event.detail),
    )),
    staff && step.status === "returned" && h("p", { class: "helper" }, "等待患者办妥后确认。"),
  );
}

function phase(ui, step, staff) {
  return ui.h("span", { class: "care-phase phase-" + step.status }, staff && step.status === "waiting"
    ? "等你回复" : labels[step.status]);
}

function taskPicker(ui, data, steps, current, actions) {
  const { h, button } = ui;
  const patient = data.role === "patient";
  const completed = steps.filter(step => step.status === "done").length;
  const pending = steps.filter(step => step.status === "waiting").length;
  return h("aside", { class: "care-picker", "aria-label": patient ? "复诊事项" : "协助请求" },
    h("div", { class: "care-meter" },
      h("p", {}, patient ? "复诊准备进度" : "待回复请求"),
      h("strong", {}, patient ? completed + " / " + steps.length : String(pending)),
      patient && h("progress", { max: steps.length, value: completed, "aria-label": "复诊准备进度" }),
    ),
    steps.map(step => {
      const control = button(step.title, "care-step-button", () => actions.select(step.id), {
        "aria-current": step.id === current.id ? "true" : null,
      });
      control.append(phase(ui, step, !patient));
      return control;
    }),
  );
}

function careForm(ui, step, view, actions, type, error) {
  const { h, button, run } = ui;
  const question = type === "ask";
  const label = question ? "想请" + roles[step.recipient] + "确认什么？" : "发给患者的回复";
  const input = h("textarea", { id: "step-message", maxlength: 800, rows: 3, required: true });
  input.value = view.message;
  input.addEventListener("input", () => { view.message = input.value; });
  const submit = h("button", { type: "submit", class: "primary" }, question
    ? "发给" + roles[step.recipient] : "把回复交还给患者");
  const form = h("form", { class: "care-form" },
    h("label", { for: "step-message", class: "field-label" }, label),
    input,
    h("p", { class: "helper" }, question
      ? "会发送这一事项的出院原文和你写的问题。勾选进度与提醒时间留在你的工作区。"
      : "患者会在这一事项下收到回复，并决定什么时候办妥。"),
    h("div", { class: "care-actions" }, submit,
      question && button("收起", "subtle", () => actions.mode("help"))),
  );
  form.addEventListener("submit", event => {
    event.preventDefault();
    void run(submit, error, () => actions.advance(step, type, input.value.trim()));
  });
  return form;
}

function patientTask(ui, data, step, view, actions, submit, error) {
  const { h, button } = ui;
  if (step.status === "done") {
    return h("div", { class: "care-outcome" },
      h("strong", {}, "已记下，这是你确认完成的一项准备。"),
      submit("重新打开这一项", "subtle", "resume"));
  }
  if (step.status === "waiting") {
    return h("div", { class: "care-outcome" },
      h("strong", {}, "已交给" + roles[step.recipient] + "。回复会留在这里。"),
      submit("撤回求助，继续自己准备", "subtle", "withdraw"));
  }
  if (step.status === "later") {
    return h("div", { class: "care-outcome" },
      h("strong", {}, "已留到" + dateLabel(step.review_on) + "继续准备。"),
      h("p", { class: "helper" }, "到这一天，这一项会回到待准备。复诊预约照常。"),
      submit("现在继续", "primary", "resume"));
  }
  const evidence = data.knowledge.find(card => card.id === step.resource);
  return [
    h("fieldset", { class: "care-checklist" },
      h("legend", {}, "哪些已经备好了？"),
      step.checklist.map(item => {
        const control = h("input", { type: "checkbox", checked: item.checked });
        const row = h("label", { class: "care-check" }, control, h("span", {}, item.label));
        control.addEventListener("change", () => {
          const next = control.checked;
          // Only change the rendered checklist after the server records it.
          control.checked = item.checked;
          void ui.run(control, error, () => actions.advance(step, next ? "check" : "uncheck", item.id, item.id));
        });
        control.id = "check-" + item.id;
        return row;
      }),
    ),
    h("div", { class: "care-actions" },
      submit("我已办妥", "primary", "finish"),
      button("我卡住了", "secondary", () => actions.mode(view.mode ? "" : "help"), {
        "aria-expanded": view.mode ? "true" : "false",
      }),
    ),
    view.mode && h("section", { class: "care-help", "aria-label": "继续准备的方法" },
      h("h3", { id: "care-help-title", tabindex: "-1" }, "怎么接着准备？"),
      h("p", {}, step.support),
      h("div", { class: "care-actions" },
        evidence && button("看公开资料", "subtle", () => actions.resource(evidence.id)),
        evidence && button("问知识助手", "subtle", () => actions.knowledge(step)),
        button("请" + roles[step.recipient] + "确认", "secondary", () => actions.mode("ask")),
      ),
      step.status === "open" && h("div", { class: "care-later" },
        h("span", { class: "helper" }, "想晚点继续？选个日期留在首页。"),
        h("div", { class: "care-actions" }, data.care.review_options.map(day =>
          submit(dateLabel(day) + "继续", "subtle", "later", day)))),
      view.mode === "ask" && careForm(ui, step, view, actions, "ask", error),
    ),
  ];
}

function detail(ui, data, step, view, actions) {
  const { h, button, run } = ui;
  const staff = data.role !== "patient";
  const error = h("p", { class: "error-text", role: "alert" });
  const submit = (label, style, action, content = "") => {
    const control = button(label, style, () => {
      void run(control, error, () => actions.advance(step, action, content));
    });
    return control;
  };
  return h("article", { class: "panel care-detail", "aria-labelledby": "care-title" },
    h("div", { class: "care-detail-heading" },
      h("div", {}, h("p", { class: "label" }, staff ? "患者请求协助" : "这项准备"),
        h("h2", { id: "care-title", tabindex: "-1" }, step.title)),
      phase(ui, step, staff),
    ),
    h("figure", { class: "care-instruction" },
      h("blockquote", {}, step.instruction),
      h("figcaption", {}, step.source + " · " + step.plan_version),
    ),
    careHistory(ui, step, staff),
    view.notice && ui.emergency(view.notice, true),
    staff ? (step.status === "waiting" && careForm(ui, step, view, actions, "answer", error))
      : patientTask(ui, data, step, view, actions, submit, error),
    error,
  );
}

export function carePage(ui, data, view, actions) {
  const { h, button } = ui;
  const patient = data.role === "patient";
  const priorities = patient
    ? ["returned", "open", "waiting", "later", "done"]
    : ["waiting", "returned", "done", "closed"];
  const steps = [...data.care.steps].sort((left, right) =>
    priorities.indexOf(left.status) - priorities.indexOf(right.status));
  const current = steps.find(step => step.id === view.selected) || steps[0];
  const reload = button("更新进度", "subtle", () => actions.refresh(reload));
  return h("div", { class: "care-space" },
    ui.hero(patient ? "院外照护 · 林宁" : "医护工作台",
      patient ? "复诊下一步" : "复诊协助请求",
      patient ? "沿出院说明逐项准备。自己能办的，当场记下结果，卡住的可以继续查或请人确认。"
        : "每条请求都对应一项准备。回复会回到患者的那一项。", reload),
    ui.emergency(),
    current ? h("div", { class: "care-grid" },
      taskPicker(ui, data, steps, current, actions), detail(ui, data, current, view, actions))
      : h("section", { class: "panel empty-detail care-empty" },
        h("h2", {}, "暂无协助请求"),
        h("p", { class: "helper" }, "患者主动发给你的事项会出现在这里。")),
  );
}
