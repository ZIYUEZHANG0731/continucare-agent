import { browserScanner, rotatedPreview } from "./browser-ocr.js";
import { patientTimeline, preparationEvidence, toolLearningReview } from "./patient-timeline.js";
import { sharedHistory } from "./shared-history.js";
import { signedReplyAudio, stopSignedReplyAudio } from "./signed-reply-audio.js";
import { cancelVoiceInput, reconcileVoiceInput, voiceBlocksSubmit, voiceInput, voiceInputActiveIn } from "./voice-input.js";

const workspace = document.querySelector("#workspace");
const account = document.querySelector("#account");
const brand = document.querySelector(".pilot-nav .brand");
const readingSize = document.getElementById("reading-size");
const sizeKey = "continu-reading-large";
try {
  readingSize.setAttribute("aria-pressed", String(localStorage.getItem(sizeKey) === "1"));
} catch { /* Reading controls still work without persistent storage. */ }
readingSize.addEventListener("click", () => {
  const large = readingSize.getAttribute("aria-pressed") !== "true";
  readingSize.setAttribute("aria-pressed", String(large));
  try {
    if (large) localStorage.setItem(sizeKey, "1");
    else localStorage.removeItem(sizeKey);
  } catch { /* Only keep the current page preference. */ }
});

const statuses = {
  open: "准备中", later: "稍后继续", waiting: "待回复", returned: "等患者确认",
  done: "患者已办妥", closed: "已撤回求助",
};
const when = new Intl.DateTimeFormat("zh-CN", {
  month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "Asia/Shanghai",
});
const shanghaiInputTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const planHistorySigningTime = new Intl.DateTimeFormat("sv-SE", {
  ...shanghaiInputTime.resolvedOptions(), second: "2-digit",
});
const reportMarkerKey = "continu-report-receipt";
const questionReceiptMarkerKey = "continu-patient-question-receipt";
const reopenedReceiptPrefix = "continu-report-status/";
const reopenedReceiptLifetime = 24 * 60 * 60 * 1000;
const reportRequestId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const receiptScopePattern = /^[a-f0-9]{32}\.[a-f0-9]{32}$/;
const reportOpenMarkerKey = "continu-patient-report-opens";
const doctorReplyMarkerKey = "continu-doctor-reply-receipts";
const callbackMarkerKey = "continu-nurse-callback-receipts";
const terminalHandoffMarkerKey = "continu-terminal-handoff-receipts";
const opaqueId = /^[a-f0-9]{32}$/;
const followupRequestTimeoutMs = 12_000;
let overview;
let visit;
let planDateObserver;
const patientHistoryReceipts = new Map();
let error;
let busy = false;
let guideDraft = "";
let guideAttempt;
let guideThreadRun;
let selectedGuideSource;
let guideSourceMissing = false;
const guideSourceMarkerKey = "continu-guide-source-v1";
let actionAttempt;
let publishAttempt;
let receipt;
let bedsideReceipt;
let closeOpenBedside;
let urgent;
let draftQuestion = "";
let draftReply;
let questionSwitch;
let questionPrompt = "";
let questionAttempt;
let sharing = false;
let photo;
let photoUrl;
let browserPhotoReader;
let personalAnswer;
let paperCheck;
let symptomSupplement;
let previousSymptoms = new Map();
let focusedReport;
let hospitalDraft;
let paperPlanDraft;
let visitLoadedAt = 0;
let visitReadSequence = 0;
let activeVisitRead = 0;
let cadencePollSequence = 0;
let lastCadencePoll = 0;
let callbackReadFailed = false;
let patientCallbackDraft;
let callbackNumberEditor;
let patientReportDraftEditor;
let patientCallbackReceipt;
const openedReportReplies = new Set();
const pendingReportOpens = new Map();
let updates;
let terminal;
let staffCredential;
let terminalScopePair;
let terminalNurseFilter = "";
let terminalDoctorFilter = "";
let onlyPendingHandoffs = false;
let terminalShiftReceipt;
let verifiedTerminalHandoff;
let terminalHandoffStorageUnavailable = false;
let terminalWindow = { start: "", end: "", open: false };
const deskFormDrafts = new Map();
let guideImprovementDesk;
let previsitSkillDesk;
let previsitTransferDesk;
let reportSubmission;
const replyFollowupDrafts = new Map();
let scheduledDraft;
let separateReport = false;
let invitationAttempt;
const cadenceAttempts = new Map();
const cadenceReviewDrafts = new Map();
const reportReplyDrafts = new Map();
const reportReplySubmissions = new Map();
const staffQuestionDrafts = new Map();
const staffCaseDrafts = new Map();
const callbackNotes = new Map();
const staffDraftEditors = [staffQuestionDrafts, reportReplyDrafts, cadenceReviewDrafts, callbackNotes];
let staffReplySuggestion;
const staffAnswerSubmissions = new Map();
const callbackDrafts = new Map();
const callbackSubmissions = new Map();
const paperNoticeAttempts = new Map();
const paperNoticeAttemptKey = "continu-paper-notice-attempts-v1";
let expiredCallbackMarkers = [];
const terminalHandoffDrafts = new Map();
let staffReplyArchive;
let selectedReviewEvidence;
let openCaseEvidence;
let doctorReportNext;
let openedQuestionReply;
let liveQuestionReply;
let cadenceEditor;
let selectedOccurrence;
let amendmentDraft;
let amendmentReceipts = new Map();
let patientPauseDraft;
let reminderSettings;
let reminderLanding = false;
let reminderWorker;
let reminderSubscription;
let reminderSubscriptionFingerprint;
let checkinDraft = { trend: "unsure", body: "" };
let homeMeasurementDrafts = {};
let checkinDraftDay;
let summaryDraft;
let rebookingEditor;
let staffPolledAt;
let deskNotice;
let onlyDueCallbacks = false;
let nurseDueCase;
let onlyUnopenedInvitations = false;
let onlyAppointmentNotices = false;
let onlyCallbackSuggestions = false;
let deskSearchDraft = "";
let deskSearchQuery = "";
let deskSearchResults;
let deskLane = "all";
let deskPage = 0;
let deskPageKey;
let deskPageIds;
let deskPageAnchor;
const staffPageSize = 20;
const staffLanes = { all: "全部", priority: "优先处理", pending: "常规待办", quiet: "暂无待办" };
let outsideDeskState;
let deskPollSequence = 0;
let lastDeskPoll = 0;
const deskValidators = new WeakMap();
const paperFollowupReaders = new WeakMap();
const patientReportDraftReaders = new WeakMap();
const deskUnchanged = Symbol();
let installing;
const accountChanges = typeof BroadcastChannel === "function" ? new BroadcastChannel("continu-care-account") : null;
let accountReadSequence = 0;
let actionSequence = 0;
const canPrepareReminderDevice = "PushManager" in window && !!document.querySelector('meta[name="continu-device-reminders"]');
const canUsePasskeys = !!document.querySelector('meta[name="continu-patient-passkeys"]')
  && !!window.PublicKeyCredential?.parseRequestOptionsFromJSON && !!window.PublicKeyCredential?.prototype.toJSON;
const roleNames = { doctor: "医生", nurse: "护士", terminal: "医院终端" };
const trends = { better: "好些了", same: "差不多", worse: "变重了", unsure: "说不清" };
const cadenceRepeats = { daily: "每天", alternate: "隔天", weekdays: "周一至周五" };
const maxCheckinLength = 600;
const medicationQuoteLabel = "出院用药核对（患者原话）\n";
const teamRole = () => ["doctor", "nurse"].includes(overview?.actor.role);
let inviteCode;
let openedInvitation = false;
let invitationInterrupted = false;
let invitationRejected = false;
let invitationRead;
let invitationMode;
let invitationReceiptSuperseded = false;
let openingPlanQuestion;
let bedsideEntryMessage;
let bedsideScan;

function setPatientArrival(value) {
  const state = { ...history.state };
  if (value) state.followupArrival = value;
  else delete state.followupArrival;
  history.replaceState(state, "");
}

function pendingPatientArrival() {
  const value = history.state?.followupArrival;
  return opaqueId.test(value || "") ? value : undefined;
}

function setBedsideAftercare(actor) {
  const state = { ...history.state };
  if (actor) state.bedsideAftercare = actor;
  else delete state.bedsideAftercare;
  history.replaceState(state, "");
}

function clearInvitation() {
  inviteCode = invitationMode = invitationRead = bedsideEntryMessage = bedsideScan = undefined;
  openedInvitation = invitationInterrupted = invitationRejected = false;
}
function takeInvitationFragment() {
  const mode = /^#(invite|bedside)=/.exec(location.hash)?.[1];
  if (!mode) return false;
  clearInvitation();
  invitationMode = mode;
  inviteCode = /^#(?:invite|bedside)=([A-Za-z0-9_-]{43})$/.exec(location.hash)?.[1];
  if (mode === "bedside" && inviteCode) {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    bedsideScan = btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  }
  // Refresh cannot infer which patient an unconfirmed invitation was intended to open.
  const arrival = inviteCode ? { followupArrival: mode === "bedside" ? "bedside-reopen" : "invite-reopen" } : null;
  history.replaceState(arrival, "", location.pathname + location.search);
  openedInvitation = true;
  if (overview && mode === "invite") clearAccountWorkspace();
  return true;
}
takeInvitationFragment();
const dateDisplay = new Intl.DateTimeFormat("zh-CN", { month: "long", day: "numeric", weekday: "short",
  timeZone: "Asia/Shanghai" });

function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(attrs)) {
    if (val !== null && val !== undefined && val !== false) node.setAttribute(key, val);
  }
  node.append(...children.flat(Infinity).filter(val => val !== null && val !== undefined && val !== false));
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#icon-" + name);
  svg.setAttribute("class", "tool-icon");
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

function button(text, style, click, attrs = {}) {
  const node = h("button", { type: "button", class: style, ...attrs }, text);
  node.addEventListener("click", () => click(node));
  return node;
}

function field(name, label, value = "", settings = {}) {
  const { tag = "input", ...attrs } = settings;
  const control = h(tag, { name, id: name, required: true, ...attrs });
  control.value = value;
  return h("div", { class: "pilot-field" }, h("label", { for: attrs.id || name, class: "field-label" }, label), control);
}

function safeLink(text, href) {
  return h("a", { class: "source-link", href, target: "_blank", rel: "noopener noreferrer" }, text);
}

function errorMessage(status, body) {
  return Object.assign(new Error(body?.error || "连接暂时中断，请重试。"), {
    status, code: body?.code, appointmentStatus: body?.appointment_status,
  });
}

async function request(path, fields, headers = {}, timeoutMs) {
  const principal = overview?.actor;
  const epoch = accountReadSequence;
  const deskSearchRead = path === "/api/team/desk-search";
  const deskRead = deskSearchRead || fields === undefined && (path === "/api/terminal" || path === "/api/visits");
  const caseScoped = principal && principal.role !== "terminal" && path.startsWith("/api/visits/");
  const clinical = ["coordinator", "doctor", "nurse"].includes(principal?.role) && path.startsWith("/api/hospital/");
  const operational = principal?.role === "terminal" && (path === "/api/terminal" || path.startsWith("/api/terminal/"));
  const passkeySettings = principal && path.startsWith("/api/passkeys/") && !path.startsWith("/api/passkeys/enter/");
  const registerRead = principal && ["/api/team/plan-register?", "/api/team/callback-register?",
    "/api/team/handoff-register?"].some(prefix => path.startsWith(prefix));
  const bound = caseScoped || clinical || operational || passkeySettings || registerRead || (principal && deskSearchRead) || (principal && path === "/api/logout");
  if (bound) headers = { "X-Continu-Actor": principal.id, ...headers };
  const controller = timeoutMs ? new AbortController() : undefined;
  const timer = controller && window.setTimeout(() => controller.abort(), timeoutMs);
  const options = fields === undefined ? { headers, cache: deskRead ? "no-store" : undefined } : {
    method: "POST", headers: { ...headers, "Content-Type": "application/json" }, body: JSON.stringify(fields),
    keepalive: path === "/api/logout",
  };
  if (controller) options.signal = controller.signal;
  let response, validator, unchanged, body;
  try {
    response = await fetch(path, options);
    validator = deskRead ? response.headers.get("ETag") : null;
    unchanged = deskRead && response.status === (deskSearchRead ? 204 : 304) && validator
      && validator === (deskSearchRead ? fields?.validator : headers["If-None-Match"]);
    body = unchanged ? deskUnchanged : await response.json().catch(() => ({}));
  } catch (problem) {
    if (!controller?.signal.aborted) throw problem;
  } finally {
    if (controller) window.clearTimeout(timer);
  }
  if (controller?.signal.aborted) throw errorMessage(408);
  if (bound && (epoch !== accountReadSequence || overview?.actor.id !== principal.id)) {
    throw errorMessage(0);
  }
  if (unchanged) return deskUnchanged;
  if (!response.ok) throw errorMessage(response.status, body);
  if (validator && body && typeof body === "object") deskValidators.set(body, validator);
  if (path === "/api/logout") accountChanges?.postMessage({ account: null });
  if (["/api/login", "/api/invite", "/api/bedside-invite", "/api/passkeys/enter/finish"].includes(path) && body.account) {
    accountChanges?.postMessage({ account: body.account });
  }
  return body;
}

function withAccountWrite(operation) {
  return location.protocol === "https:" && navigator.locks
    ? navigator.locks.request("continu-care-account", operation) : operation();
}

async function run(control, operation) {
  if (busy) return;
  busy = true;
  const staffBack = workspace.querySelector("#staff-visit-back");
  if (staffBack) staffBack.disabled = true;
  const patientActions = "#patient-open-report-reply, #followup-ask-action button, #guide-ask-local";
  for (const action of workspace.querySelectorAll(patientActions)) action.disabled = true;
  const medicationDraftButtons = workspace.querySelectorAll("[data-medication-draft]:enabled");
  medicationDraftButtons.forEach(button => { button.disabled = true; });
  const sequence = ++actionSequence;
  const principal = overview?.actor.id;
  const isButton = control.tagName === "BUTTON";
  const pendingLabel = isButton && !control.childElementCount ? control.textContent : null;
  const form = control.form;
  const inputs = form ? [...form.elements].filter(input => input !== control && !input.disabled) : [];
  inputs.forEach(input => { input.disabled = true; });
  control.disabled = true;
  control.setAttribute("aria-busy", "true");
  if (pendingLabel !== null) control.textContent = "处理中…";
  if (error) error.textContent = "";
  try {
    await operation();
  } catch (problem) {
    if (sequence !== actionSequence || (principal && overview?.actor.id !== principal)) return;
    await handleConflict(problem);
    if (sequence !== actionSequence) return;
    if (error) {
      error.textContent = problem.message;
      error.focus();
    }
  } finally {
    inputs.forEach(input => { input.disabled = false; });
    medicationDraftButtons.forEach(button => { button.disabled = false; });
    control.disabled = false;
    control.removeAttribute("aria-busy");
    if (pendingLabel !== null) control.textContent = pendingLabel;
    if (sequence === actionSequence) {
      busy = false;
      const staffBack = workspace.querySelector("#staff-visit-back");
      if (staffBack) staffBack.disabled = false;
      for (const action of workspace.querySelectorAll(patientActions)) action.disabled = false;
    }
    if (form?.closest("#followup-plan-management")) lockRebookingPlan();
  }
}

async function handleConflict(problem) {
  if (problem.status === 401 && overview) {
    clearAccountWorkspace({ retainRecoveryMarkers: problem.code !== "session_changed" });
    if (problem.code === "session_changed") await start();
    else render();
    return;
  }
  if (!visit || ![404, 409].includes(problem.status) || problem.code === "appointment_choice_changed") return;
  const id = visit.id;
  const accountEpoch = accountReadSequence;
  try {
    await loadVisit(id, { preserve: true });
  } catch (current) {
    if (accountEpoch !== accountReadSequence || visit?.id !== id) return;
    if (current.status === 404) {
      closeInaccessibleVisit(id);
      await start();
    } else if (current.status === 401) {
      clearAccountWorkspace({ retainRecoveryMarkers: current.code !== "session_changed" });
      history.replaceState(null, "", "/preparation");
      await start();
    }
  }
}

function closeInaccessibleVisit(id) {
  staffCaseDrafts.delete(id);
  if (readTabReportMarker(id)) clearReportMarker();
  if (visit?.id === id) clearReopenedReportMarkers(visit.report_receipt_scope);
  saveReportOpenMarkers(reportOpenMarkers().filter(marker => marker.visit !== id));
  saveDoctorReplyMarkers(doctorReplyMarkers().filter(marker => marker.visit !== id));
  for (const submissions of [callbackSubmissions, staffAnswerSubmissions, reportReplySubmissions]) {
    for (const [key, submission] of submissions) {
      if (submission.visit === id) submissions.delete(key);
    }
  }
  saveCallbackMarkers();
  paperNoticeAttempts.delete(id);
  savePaperNoticeAttempts();
  reset({ preserveDesk: true, preserveCallbackReceipts: true, preserveAnswerReceipts: true, preserveCaseDrafts: true });
  overview.visits = overview.visits.filter(item => item.id !== id);
  history.replaceState(null, "", "/preparation");
  render();
  headingFocus();
}

function formNode(fields, caption, onSubmit) {
  const submit = h("button", { type: "submit", class: "primary" }, caption);
  const form = h("form", { class: "care-form pilot-form" }, fields,
    h("div", { class: "care-actions" }, submit));
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (voiceBlocksSubmit(form)) return;
    const values = Object.fromEntries(new FormData(form));
    void run(submit, () => onSubmit(values));
  });
  return form;
}

function clearPhoto() {
  if (photoUrl) URL.revokeObjectURL(photoUrl);
  photo = null;
  photoUrl = null;
}

function closeBrowserPhotoReader() {
  browserPhotoReader?.close();
  browserPhotoReader = undefined;
}

function discardPhoto() {
  closeBrowserPhotoReader();
  clearPhoto();
}

function clearDetailedReportDraft() {
  checkinDraft = { trend: "unsure", body: "" };
  checkinDraftDay = selectedOccurrence = undefined;
  separateReport = false;
  if (patientReportDraftEditor) {
    patientReportDraftEditor.linked = undefined;
    patientReportDraftEditor.message = "";
  }
}

function rememberCaseDrafts(current) {
  if (!current?.reply_draft_scope) return;
  const drafts = staffDraftEditors.map(editor => [...editor].filter(([, draft]) =>
    draft.text?.trim() || draft.requestId || (editor === reportReplyDrafts && draft.taskDue)));
  if (drafts.some(draft => draft.length)) {
    staffCaseDrafts.set(current.id, {
      actor: overview.actor.id, scope: current.reply_draft_scope, revision: current.revision, drafts,
    });
  }
}

function restoreCaseDrafts(next) {
  if (!next) return;
  const saved = staffCaseDrafts.get(next.id);
  staffCaseDrafts.delete(next.id);
  if (!saved || saved.actor !== overview?.actor.id || saved.scope !== next.reply_draft_scope) return;
  saved.drafts.forEach((entries, index) => {
    const editor = staffDraftEditors[index];
    if (saved.revision !== next.revision && editor !== reportReplyDrafts) return;
    for (const [key, draft] of entries) editor.set(key, draft);
  });
}

function reset({ preserveReplies = false, preserveCallbackReceipts = false, preserveAnswerReceipts = false,
  preserveDesk = false, preserveCaseDrafts = false } = {}) {
  cancelVoiceInput();
  stopSignedReplyAudio();
  guideThreadRun = selectedGuideSource = undefined;
  guideSourceMissing = false;
  visitReadSequence += 1;
  visit = undefined;
  nurseDueCase = undefined;
  callbackReadFailed = false;
  patientCallbackDraft = undefined;
  callbackNumberEditor = undefined;
  patientReportDraftEditor = undefined;
  patientCallbackReceipt = undefined;
  homeMeasurementDrafts = {};
  if (!preserveReplies) {
    openedReportReplies.clear();
    pendingReportOpens.clear();
    replyFollowupDrafts.clear();
  }
  hospitalDraft = undefined;
  if (!preserveDesk) {
    paperPlanDraft = undefined;
    deskNotice = undefined;
    outsideDeskState = undefined;
    deskSearchDraft = deskSearchQuery = "";
    deskSearchResults = undefined;
    deskLane = "all";
    deskPage = 0;
    deskPageKey = deskPageIds = deskPageAnchor = undefined;
    deskFormDrafts.clear();
    terminalScopePair = undefined;
    onlyUnopenedInvitations = onlyAppointmentNotices = onlyCallbackSuggestions = false;
  }
  urgent = null;
  sharing = false;
  receipt = null;
  bedsideReceipt = undefined;
  invitationReceiptSuperseded = false;
  openingPlanQuestion = undefined;
  closeOpenBedside?.();
  draftQuestion = "";
  draftReply = questionSwitch = questionAttempt = undefined;
  questionPrompt = "";
  if (!preserveReplies) {
    openedQuestionReply = liveQuestionReply = undefined;
    patientHistoryReceipts.clear();
  }
  staffReplySuggestion = undefined;
  guideDraft = "";
  personalAnswer = null;
  paperCheck = undefined;
  symptomSupplement = undefined;
  previousSymptoms = new Map();
  focusedReport = undefined;
  updates = doctorReportNext = undefined;
  reportSubmission = scheduledDraft = invitationAttempt = undefined;
  cadenceAttempts.clear();
  if (!preserveCaseDrafts) staffCaseDrafts.clear();
  if (!preserveCaseDrafts) summaryDraft = undefined;
  rebookingEditor = undefined;
  terminalHandoffDrafts.clear();
  terminalNurseFilter = terminalDoctorFilter = "";
  onlyPendingHandoffs = false;
  terminalShiftReceipt = undefined;
  verifiedTerminalHandoff = undefined;
  terminalHandoffStorageUnavailable = false;
  terminalWindow = { start: "", end: "", open: false };
  if (!preserveDesk) guideImprovementDesk = undefined;
  if (!preserveDesk) previsitSkillDesk = undefined;
  if (!preserveDesk) previsitTransferDesk = undefined;
  if (!preserveReplies) {
    for (const editor of staffDraftEditors) editor.clear();
    if (preserveCallbackReceipts) {
      for (const task of callbackDrafts.keys()) if (!callbackSubmissions.has(task)) callbackDrafts.delete(task);
    } else callbackDrafts.clear();
    staffReplyArchive = selectedReviewEvidence = openCaseEvidence = undefined;
  }
  if (!preserveCallbackReceipts && !preserveReplies) {
    callbackSubmissions.clear();
    saveCallbackMarkers();
  }
  if (!preserveAnswerReceipts && !preserveReplies) {
    staffAnswerSubmissions.clear();
    reportReplySubmissions.clear();
  }
  cadenceEditor = undefined;
  amendmentDraft = undefined;
  amendmentReceipts = new Map();
  patientPauseDraft = undefined;
  reminderSettings = undefined;
  clearDetailedReportDraft();
  guideAttempt = actionAttempt = publishAttempt = undefined;
  discardPhoto();
}

function title(kicker, heading, description, action) {
  return h("div", { class: "page-heading" },
    h("div", {}, h("p", { class: "kicker" }, kicker), h("h1", { tabindex: "-1" }, heading),
      description && h("p", { class: "lede" }, description)),
    action);
}

function headingFocus() {
  workspace.querySelector("h1")?.focus();
}

function visitEditorFocused() {
  const field = document.activeElement;
  return workspace.contains(field) && field.matches("textarea, input, select");
}

async function loadVisit(id, { change = false, preserve = false, background = false, retryVersion = true,
  returnFocus = "", preserveTrendFocus = false, preserveStaffReceiptDetails = false,
  opening = false, timeoutMs, contactReport, canOpen, browserReturn = false } = {}) {
  const sequence = ++visitReadSequence;
  activeVisitRead = sequence;
  const actor = overview?.actor;
  const action = actionSequence;
  const supplement = symptomSupplement;
  const current = () => sequence === visitReadSequence && actor === overview?.actor
    && (!background || (action === actionSequence && supplement === symptomSupplement
      && !busy && !reportSubmission && !visitEditorFocused()));
  let next, nextUpdates, nextReminders;
  try {
    const view = actor?.role === "patient" ? { "X-Continu-View": opening ? "patient-opening" : "patient-current-plan" } : {};
    next = id ? await request("/api/visits/" + id, undefined, view, timeoutMs) : null;
    if (!current()) return false;
    if (id && next?.id !== id) throw errorMessage(0);
    if (next && (teamRole() || (actor.role === "patient" && "escalated" in next))) {
      const patient = actor.role === "patient";
      try {
        const query = contactReport ? "?" + new URLSearchParams({
          include: contactReport.checkin, contact: contactReport.task,
        }) : "";
        nextUpdates = await request("/api/visits/" + id + "/checkins" + query, undefined, {},
          timeoutMs ?? (patient ? followupRequestTimeoutMs : undefined));
        if (!Array.isArray(nextUpdates?.entries)) throw errorMessage(0);
      } catch (problem) {
        if (!current()) return false;
        const unavailable = !problem.status || problem.status === 408 || problem.status >= 500;
        if (!patient || !unavailable || next.id === visit?.id) throw problem;
        const cadence = await request("/api/visits/" + id + "/cadence", undefined, {}, followupRequestTimeoutMs);
        if (!Array.isArray(cadence?.replies) || typeof cadence.date !== "string" || !cadence.reception) throw problem;
        nextUpdates = { entries: [], cadence, date: cadence.date, historyUnavailable: true,
          available: cadence.reception.available, can_amend: cadence.reception.active };
      }
    }
    if (!current()) return false;
    if (actor.role === "patient" && nextUpdates?.cadence?.schedule) {
      nextReminders = await request("/api/visits/" + id + "/device-reminders", undefined, {
        "X-Continu-Reminder-Device": reminderDeviceId(),
      }, timeoutMs ?? followupRequestTimeoutMs).catch(() => undefined);
    }
  } catch (problem) {
    if (!current()) return false;
    if (id && [403, 404].includes(problem.status)) staffCaseDrafts.delete(id);
    throw problem;
  } finally {
    if (activeVisitRead === sequence) activeVisitRead = 0;
  }
  if (!current()) return false;
  const reception = nextUpdates?.cadence?.reception;
  const differentDraftContext = next?.reply_draft_scope && (next.reply_draft_scope !== nextUpdates?.reply_draft_scope
    || next.revision !== nextUpdates?.revision);
  const differentReception = reception && (reception.revision !== next.revision || reception.stopped !== next.stopped);
  if (differentDraftContext || differentReception) {
    if (differentDraftContext) staffCaseDrafts.delete(id);
    if (retryVersion) return loadVisit(id, {
      change, preserve, background, retryVersion: false, returnFocus, preserveTrendFocus, preserveStaffReceiptDetails, opening,
      timeoutMs, contactReport, canOpen, browserReturn,
    });
    if (differentDraftContext) throw errorMessage(409, { error: "病例或接手权限正在更新，请重新打开。" });
    if (next.id === visit?.id && updates && applyPatientReception(reception)) updateCadenceReplies(false);
    throw errorMessage(409, { error: "随访安排正在更新，请重新读取。" });
  }
  if (canOpen && !canOpen(next, nextUpdates)) return false;
  const moveToCurrentCheckin = background && preserve && actor.role === "patient" && next?.id === visit?.id
    && document.activeElement.closest('[aria-label="出院计划签到"]')
    && cadenceCheckinChanged(updates?.cadence, nextUpdates?.cadence);
  const resumedReception = preserve && next?.id === visit?.id && updates?.available === false && nextUpdates?.available;
  const changedVisit = next?.id !== visit?.id;
  const changedPermission = !changedVisit && next?.reply_draft_scope !== visit?.reply_draft_scope;
  const keepReplies = preserve && !changedVisit && !changedPermission && next?.revision === visit?.revision && !next?.stopped;
  const focusFallback = returnFocus || (preserveTrendFocus && keepReplies && focusedTrendStillCurrent(nextUpdates?.cadence)
    ? "checkin-title" : "");
  if (!preserve || changedVisit || next?.revision !== visit?.revision || next?.stopped || changedPermission) {
    const sameCase = preserve && next && visit?.id === next.id;
    if (browserReturn && sameCase && actor.role === "patient" && visit.revision !== next.revision
        && hasDetailedReportInput() && !checkinDraft.originRevision) {
      checkinDraft.originRevision = visit.revision;
    }
    if (changedVisit) rememberCaseDrafts(visit);
    const draft = sameCase ? { checkinDraft, checkinDraftDay, selectedOccurrence, scheduledDraft, separateReport, reportSubmission } : null;
    const amended = sameCase ? { amendmentDraft, amendmentReceipts } : null;
    const rebook = sameCase && !changedPermission ? rebookingEditor : undefined;
    const question = sameCase ? { sharing, draftQuestion, draftReply, questionSwitch, questionAttempt, questionPrompt, guideDraft } : null;
    const paper = sameCase && actor.role === "patient" && !next.stopped && paperCheck
      ? { ...paperCheck, result: undefined } : undefined;
    const measuredDrafts = sameCase && actor.role === "patient" ? homeMeasurementDrafts : undefined;
    const callbackNumber = sameCase && actor.role === "patient" ? callbackNumberEditor : undefined;
    const reportDraft = sameCase && actor.role === "patient" ? patientReportDraftEditor : undefined;
    const preserveSymptoms = actor.role === "patient" && next?.id && next.id === visit?.id;
    if (preserveSymptoms) retainSymptomText();
    const symptoms = preserveSymptoms ? previousSymptoms : null;
    reset({ preserveDesk: true, preserveReplies: sameCase && !changedPermission, preserveCallbackReceipts: actor.role === "nurse",
      preserveAnswerReceipts: actor.role !== "patient" && actor.role !== "terminal", preserveCaseDrafts: teamRole() });
    if (!sameCase) restoreCaseDrafts(next);
    if (draft) ({ checkinDraft, checkinDraftDay, selectedOccurrence, scheduledDraft, separateReport, reportSubmission } = draft);
    if (amended) ({ amendmentDraft, amendmentReceipts } = amended);
    if (rebook) rebookingEditor = rebook;
    if (question) ({ sharing, draftQuestion, draftReply, questionSwitch, questionAttempt, questionPrompt, guideDraft } = question);
    if (paper) paperCheck = paper;
    if (measuredDrafts) homeMeasurementDrafts = measuredDrafts;
    if (callbackNumber) callbackNumberEditor = callbackNumber;
    if (reportDraft) patientReportDraftEditor = reportDraft;
    if (symptoms) previousSymptoms = symptoms;
  }
  visit = next || undefined;
  if (visit && actor.role === "patient") {
    if (personalAnswer?.preparation && personalAnswer.preparation.version !== visit.task.version) clearPreparationReview();
    for (const [key, receipt] of patientHistoryReceipts) {
      if (!patientHistoryReceiptCurrent(receipt)) patientHistoryReceipts.delete(key);
    }
    restoreGuideSource();
    restoreQuestionAttempt();
  }
  if (actor.role === "nurse" && visit) discardOldInvitationReceipt(visit.invitation_version);
  if (nextUpdates && actor.role === "patient" && preserve && !changedVisit) {
    nextUpdates.entries = retainAmendmentRecords(nextUpdates.entries);
  }
  updates = nextUpdates;
  if (nextUpdates && actor.role === "patient") restoreReportOpenMarkers();
  if (nextUpdates?.cadence && actor.role === "patient") refreshCallbackReply(nextUpdates.cadence.callback, false);
  callbackReadFailed = false;
  retainStaffReplyReceipts(updates?.cadence?.replies);
  if (resumedReception) updates.receivingRestored = true;
  if (reception) {
    const { coordinator, active } = reception;
    visit.coordinator = coordinator;
    visit.coordinator_active = active;
  }
  if (keepReplies && actor.role === "patient" && nextUpdates?.cadence) {
    refreshTodayAction(nextUpdates.cadence.next_action, false);
  }
  reminderSettings = nextReminders;
  const restoredDoctorReply = nextUpdates && actor.role === "doctor" ? restoreDoctorReplyMarkers() : undefined;
  if (reportSubmission?.payload && reportSubmission.saved && reportSubmission.visit === id &&
      nextUpdates?.entries.some(entry => entry.id === reportSubmission.saved)) clearReportSubmission(reportSubmission);
  const restoredReport = !reportSubmission && actor.role === "patient" && nextUpdates && findReportMarker(next);
  if (restoredReport) {
    reportSubmission = restoredReport;
    restoredReport.checking = true;
  }
  if (["changed", "unavailable"].includes(next?.appointment_status)) {
    personalAnswer = withoutHospitalAppointmentAnswers(personalAnswer);
  }
  visitLoadedAt = Date.now();
  if (change) {
    const url = visit ? "/preparation?visit=" + visit.id : "/preparation";
    if (location.pathname + location.search !== url) history.pushState(null, "", url);
  }
  const focus = focusFallback && workspace.contains(document.activeElement) ? document.activeElement : null;
  const selection = focus && typeof focus.selectionStart === "number"
    ? [focus.selectionStart, focus.selectionEnd, focus.selectionDirection] : null;
  const replies = keepReplies && workspace.querySelector("#cadence-replies");
  const expandedReplies = replies ? [...replies.querySelectorAll("details[open][id]")].map(item => item.id) : [];
  const replyFocus = replies && replies.contains(document.activeElement) ? document.activeElement.id : "";
  const staffReceipts = preserveStaffReceiptDetails && preserve && !changedVisit && !changedPermission && !next?.stopped
    && workspace.querySelector("#staff-answer-receipts");
  const expandedReceipts = staffReceipts ? [...staffReceipts.querySelectorAll("details[open][id]")].map(item => item.id) : [];
  render();
  for (const id of [...expandedReplies, ...expandedReceipts]) document.getElementById(id)?.setAttribute("open", "");
  if (!focusFallback && replyFocus) {
    const target = document.getElementById(replyFocus);
    if (target?.getClientRects().length) target.focus({ preventScroll: true });
  }
  if (restoredDoctorReply && !busy) void checkReportReply(restoredDoctorReply, { automatic: true }).catch(problem => {
    if (isCurrentReportReply(restoredDoctorReply)) void handleConflict(problem);
  });
  if (focusFallback) {
    const candidate = focus?.id ? document.getElementById(focus.id) : null;
    const target = candidate?.getClientRects().length && !candidate.disabled ? candidate
      : document.getElementById(focusFallback) || workspace.querySelector("#checkin-title, #visit-title");
    target?.focus({ preventScroll: true });
    if (selection && target === candidate) target.setSelectionRange?.(...selection);
  }
  if (reminderSettings?.public_key) void initializeReminderSubscription();
  if (restoredReport) {
    workspace.querySelector("#report-submission")?.focus();
    void resolveReportReceipt(restoredReport, "lookup", { automatic: true });
  } else if (moveToCurrentCheckin) focusReminderState();
  else if (!preserve) headingFocus();
  if (actor.role === "nurse" && !preserve && nextUpdates?.cadence) {
    const restoredCallback = [...callbackSubmissions.values()].find(submission => submission.visit === id && !submission.path);
    if (restoredCallback) {
      workspace.querySelector("#callback-receipt-" + restoredCallback.payload.task)?.focus();
    }
  }
  if (opening && visit?.appointment_status === "checking") void verifyOpeningAppointment(visit);
  return true;
}

function reminderEntry() {
  return new URL(location.href).searchParams.get("entry") === "check-in";
}

function cadenceCheckinChanged(previous, next, { awaitingReceipt = false } = {}) {
  if (!previous || !next) return false;
  if (next.date !== previous.date || next.schedule?.id !== previous.schedule?.id) return true;
  if (awaitingReceipt) return false;
  if (next.patient_pause?.id !== previous.patient_pause?.id) return true;
  const stage = next.today?.stage;
  return stage !== previous.today?.stage && (!stage || ["answered", "skipped", "paused"].includes(stage));
}

function focusReminderState() {
  const state = updates?.cadence;
  const blocked = !updates?.available && !state?.patient_pause && ["due", "reminded", "overdue"].includes(state?.today?.stage);
  const selector = visit?.stopped || updates?.planEnded ? "#visit-title"
    : blocked ? "#cadence-reception-status" : "#reminder-checkin-title";
  const target = workspace.querySelector(selector) || workspace.querySelector("h1");
  (target?.closest(".reception-notice") || target)?.scrollIntoView({ block: "start" });
  target?.focus({ preventScroll: true });
}

function useOverview(next, { checkOutsideWork = false } = {}) {
  if (history.state?.bedsideAftercare && (next.actor.role !== "patient" || next.actor.id !== history.state.bedsideAftercare)) {
    setBedsideAftercare(undefined);
  }
  const changed = next.actor.id !== overview?.actor.id;
  if (changed) {
    if (overview) clearAccountWorkspace();
    if (next.actor.role !== "terminal") clearTerminalHandoffMarkers();
    onlyDueCallbacks = false;
    onlyUnopenedInvitations = onlyAppointmentNotices = onlyCallbackSuggestions = false;
    callbackSubmissions.clear();
    staffAnswerSubmissions.clear();
    terminal = staffCredential = undefined;
  } else if (checkOutsideWork && teamRole() && staffQueueFiltered(false)) {
    deskNotice = trackOutsideWork(overview, next, false) ? "outside" : undefined;
  }
  const allowed = new Set(next.actor.role === "doctor" ? next.visits.map(item => item.id) : []);
  saveDoctorReplyMarkers(doctorReplyMarkers().filter(marker => marker.actor === next.actor.id && allowed.has(marker.visit)));
  const patientVisits = new Set(next.actor.role === "patient" ? next.visits.map(item => item.id) : []);
  saveReportOpenMarkers(reportOpenMarkers()
    .filter(marker => marker.actor === next.actor.id && patientVisits.has(marker.visit)));
  restoreCallbackMarkers(next);
  restorePaperNoticeAttempts(next);
  overview = next;
  return changed;
}

function clearAccountWorkspace({ retainRecoveryMarkers = false } = {}) {
  if (overview?.actor.id && history.state?.bedsideAftercare === overview.actor.id) setBedsideAftercare(undefined);
  expiredCallbackMarkers = retainRecoveryMarkers && overview?.actor.role === "nurse" ? currentCallbackMarkers() : [];
  if (!retainRecoveryMarkers) {
    saveGuideSourceMarker(undefined);
    paperNoticeAttempts.clear();
    savePaperNoticeAttempts();
  }
  clearReportMarker();
  clearQuestionReceiptMarker();
  if (!retainRecoveryMarkers && overview?.actor.role === "patient") clearOwnedReportMarkers();
  if (!retainRecoveryMarkers || overview?.actor.role !== "patient") saveReportOpenMarkers([]);
  if (overview?.actor.role === "terminal") clearTerminalHandoffMarkers();
  saveDoctorReplyMarkers([]);
  reset();
  reminderSubscription = reminderSubscriptionFingerprint = undefined;
  actionSequence += 1;
  busy = false;
  overview = terminal = staffCredential = undefined;
  staffPolledAt = undefined;
  account.replaceChildren();
  workspace.replaceChildren(h("p", { class: "helper", role: "status" }, "正在打开当前工作区…"));
}

async function readDesk(isTerminal, previous, expectedPatient, timeoutMs) {
  const validator = previous && deskValidators.get(previous);
  const headers = validator ? { "If-None-Match": validator }
    : expectedPatient ? { "X-Continu-Actor": expectedPatient } : {};
  if (isTerminal) headers["X-Continu-Roster"] = "shared";
  const desk = await request(isTerminal ? "/api/terminal" : "/api/visits", undefined, headers, timeoutMs).catch(problem => {
    if (problem.status) throw problem;
    throw errorMessage(0);
  });
  if (desk === deskUnchanged) return previous;
  if (isTerminal && Array.isArray(desk?.visits) && Array.isArray(desk.shared_owner_ids)) {
    for (const item of desk.visits) {
      if (item?.eligible_owner_ids === null) item.eligible_owner_ids = desk.shared_owner_ids;
    }
  }
  if (!Array.isArray(desk?.visits) || (isTerminal
    ? !Array.isArray(desk.staff) || typeof desk.cadence_health?.stalled !== "boolean"
      || desk.visits.some(item => !Array.isArray(item?.eligible_owner_ids))
    : !desk.actor?.id || !Array.isArray(desk.templates) || !Array.isArray(desk.nurses)
      || !Array.isArray(desk.patients))) throw errorMessage(0);
  return desk;
}

async function reloadOverview(timeoutMs, previous) {
  const epoch = accountReadSequence;
  const desk = await readDesk(false, previous, undefined, timeoutMs);
  if (epoch !== accountReadSequence) throw errorMessage(0);
  const changed = useOverview(desk, { checkOutsideWork: true });
  if (changed && overview.actor.role === "terminal") {
    terminal = await readDesk(true);
    restoreTerminalHandoffMarkers();
  }
}

async function start({ retryInvitation = false, preservePatient = false } = {}) {
  const sequence = ++accountReadSequence;
  const returningPatient = preservePatient && !openedInvitation && overview?.actor.role === "patient" && visit
    ? { actor: overview.actor.id, visit: visit.id } : undefined;
  const samePatientVisit = () => returningPatient && overview?.actor.role === "patient"
    && overview.actor.id === returningPatient.actor && visit?.id === returningPatient.visit;
  const fromReminder = reminderEntry();
  reminderLanding = false;
  let requestedVisit;
  try {
    if (openedInvitation && (!invitationInterrupted || retryInvitation)) {
      const mode = invitationMode;
      const bedside = mode === "bedside";
      if (bedside) render();
      try {
        const code = inviteCode;
        if (!code) throw errorMessage(401);
        if (invitationRead?.code !== code || invitationRead.mode !== mode) {
          const path = bedside ? "/api/bedside-invite" : "/api/invite";
          const fields = { code, reminder_device: reminderDeviceId(canPrepareReminderDevice),
            ...(bedside ? { scan: bedsideScan } : {}) };
          invitationRead = { code, mode, promise: withAccountWrite(() =>
            request(path, fields, {}, bedside ? followupRequestTimeoutMs : undefined)) };
        }
        const admitted = await invitationRead.promise;
        if (sequence !== accountReadSequence) return;
        if (!admitted.signed_in || !opaqueId.test(admitted.account || "")) throw errorMessage(0);
        clearInvitation();
        setPatientArrival(admitted.account);
        if (bedside) setBedsideAftercare(admitted.account);
      } catch (problem) {
        if (sequence !== accountReadSequence) return;
        invitationRead = undefined;
        invitationRejected = problem.status === 401 || (bedside && [400, 409].includes(problem.status));
        invitationInterrupted = !invitationRejected;
        if (invitationRejected) {
          inviteCode = openedInvitation = undefined;
          bedsideScan = undefined;
        }
        if (bedside) {
          bedsideEntryMessage = problem.status === 409 ? problem.message : invitationRejected
            ? "扫码入口已经使用或过期。请让护士重新显示，也可以打开医院给你的邀请链接。"
            : "暂时没能核对扫码入口。连接恢复后可重试。";
        } else {
          reset();
          overview = undefined;
        }
        render();
        headingFocus();
        return;
      }
    } else if (invitationInterrupted || invitationRejected
      || ["reopen", "invite-reopen", "bedside-reopen"].includes(history.state?.followupArrival)) {
      render();
      headingFocus();
      return;
    }
    const expectedPatient = pendingPatientArrival();
    const next = await readDesk(false, undefined, expectedPatient);
    if (sequence !== accountReadSequence) return;
    if (expectedPatient) {
      if (next.actor.id !== expectedPatient || next.actor.role !== "patient") {
        throw errorMessage(401, { code: "session_changed" });
      }
      setPatientArrival(null);
    }
    useOverview(next, { checkOutsideWork: true });
    const desk = overview.actor.role === "terminal" ? await readDesk(true) : undefined;
    if (sequence !== accountReadSequence) return;
    if (desk && terminal && onlyDueCallbacks) {
      deskNotice = trackOutsideWork(terminal, desk, true) ? "outside" : undefined;
    }
    terminal = desk;
    staffPolledAt = new Date();
    const target = fromReminder ? null : new URL(location.href).searchParams.get("visit");
    const available = overview.visits.find(item => item.id === target);
    const first = overview.actor.role === "patient" ? overview.visits[0] : null;
    reminderLanding = fromReminder && overview.actor.role === "patient";
    requestedVisit = available?.id || first?.id;
    const keepOpenPatient = samePatientVisit() && requestedVisit === visit.id;
    const active = document.activeElement;
    const returnFocus = keepOpenPatient && workspace.contains(active) && active.matches("textarea[id], input[id], select[id]")
      ? active.id : "";
    await loadVisit(requestedVisit, {
      preserve: keepOpenPatient || (fromReminder && !visit), opening: !visit && !!first, returnFocus, browserReturn: keepOpenPatient,
    });
    if (sequence !== accountReadSequence) return;
    if (desk && restoreTerminalHandoffMarkers()) {
      render();
      headingFocus();
    }
    if (target && !available && next.actor.role === "nurse") {
      history.replaceState(null, "", "/preparation");
      error.textContent = "当前账号无法打开这项随访，请从工作台继续。";
    }
    if (fromReminder) {
      history.replaceState(null, "", "/preparation");
      if (reminderLanding && !reportSubmission) focusReminderState();
      else if (reportSubmission) workspace.querySelector("#report-submission")?.focus();
      else headingFocus();
    }
  } catch (problem) {
    if (sequence !== accountReadSequence) return;
    if (problem.status === 401 && history.state?.bedsideAftercare) setBedsideAftercare(undefined);
    if (pendingPatientArrival()) {
      if (problem.status === 401) {
        clearAccountWorkspace();
        setPatientArrival("reopen");
      }
      render();
      headingFocus();
      return;
    }
    if (problem.status === 404 && requestedVisit) {
      closeInaccessibleVisit(requestedVisit);
      error.textContent = problem.message;
      return;
    }
    if (problem.status !== 401) {
      const temporarilyUnavailable = !problem.status || problem.status === 408 || problem.status >= 500;
      if (!(temporarilyUnavailable && samePatientVisit())) render();
      if (overview?.actor.role === "patient" && !visit) headingFocus();
      else error.textContent = problem.message;
      return;
    }
    if (overview?.actor.role === "nurse") clearAccountWorkspace({ retainRecoveryMarkers: problem.code !== "session_changed" });
    else {
      saveDoctorReplyMarkers([]);
      reset();
      overview = undefined;
      terminal = staffCredential = undefined;
    }
    render();
    if (fromReminder) headingFocus();
  }
}

function accessForm(patientEntry) {
  const fieldNode = field("code", "访问码", "", {
    type: "password", maxlength: 100, autocomplete: "current-password", autocapitalize: "none",
    spellcheck: "false", placeholder: "输入或粘贴访问码", "aria-describedby": "access-error",
  });
  const code = fieldNode.querySelector("input");
  const reveal = button("显示", "access-reveal", () => mask(code.type === "text"), { "aria-controls": code.id });
  function mask(hidden) {
    code.type = hidden ? "password" : "text";
    reveal.textContent = hidden ? "显示" : "隐藏";
  }
  code.addEventListener("input", () => {
    code.removeAttribute("aria-invalid");
    error.textContent = "";
  });
  fieldNode.append(h("div", { class: "access-input" }, icon("lock"), code, reveal));
  const form = formNode(fieldNode, "进入工作区", async fields => {
    mask(true);
    const path = patientEntry ? "/api/invite" : "/api/login";
    try {
      const admitted = await withAccountWrite(() => request(path, {
        ...fields, code: fields.code.trim(), reminder_device: reminderDeviceId(canPrepareReminderDevice),
      }));
      clearInvitation();
      if (patientEntry && admitted.signed_in && opaqueId.test(admitted.account || "")) setPatientArrival(admitted.account);
      await start();
    } catch (problem) {
      if ([400, 401].includes(problem.status)) code.setAttribute("aria-invalid", "true");
      throw problem;
    }
  });
  form.id = "access-form";
  form.querySelector("button[type=submit]").append(icon("next"));
  return form;
}

function signIn() {
  if (pendingPatientArrival()) {
    return patientReadRetry("医院入口已验证，暂时没能读取随访。网络恢复后可直接重试。");
  }
  if (invitationMode === "bedside") {
    return h("div", { class: "pilot-login" },
      title("出院随访", "打开我的随访"),
      h("section", { class: "panel pilot-enter" },
        h("p", { class: "care-outcome", role: "status" }, bedsideEntryMessage || "正在核对床边扫码入口…"),
        invitationInterrupted && button("重试扫码入口", "primary", control => run(control, () => start({ retryInvitation: true }))),
        (invitationInterrupted || invitationRejected) && button("返回原工作区", "secondary", () => {
          clearInvitation();
          setPatientArrival(null);
          if (overview) { render(); headingFocus(); }
          else void start();
        })));
  }
  const fromReminder = reminderEntry();
  const reopen = history.state?.followupArrival === "reopen";
  const inviteReopen = history.state?.followupArrival === "invite-reopen" && !invitationInterrupted && !invitationRejected;
  const bedsideReopen = history.state?.followupArrival === "bedside-reopen";
  const patientEntry = fromReminder || invitationInterrupted || invitationRejected || reopen || inviteReopen || bedsideReopen;
  return h("div", { class: "pilot-login" + (patientEntry ? "" : " access-door") },
  h("div", { class: "access-intro" },
    !patientEntry && document.getElementById("access-art").content.cloneNode(true),
    title("出院随访", fromReminder ? "查看签到提醒" : "查看我的复诊安排",
      patientEntry ? "验证后继续查看今天的签到和随访记录。"
        : ["通过医院邀请查看复诊安排，", h("br"), "记录近况或给护士留言。"])),
  h("section", { class: "panel pilot-enter" },
    h("h2", {}, patientEntry ? "继续随访" : "打开工作区"),
    reopen && h("p", { class: "care-outcome", role: "status" }, "当前登录已变更或过期。请用医院最近给你的邀请重新打开。"),
    inviteReopen && h("p", { class: "care-outcome", role: "status" }, "请从医院发给你的消息重新打开随访邀请。"),
    bedsideReopen && h("p", { class: "care-outcome", role: "status" },
      "这次扫码还未确认。请让护士重新显示床边二维码，或打开医院发给你的随访邀请。"),
    invitationInterrupted && h("p", { class: "care-outcome", role: "status" }, "医院邀请暂时没能打开。连接恢复后，可以直接重试。"),
    invitationInterrupted && button("重试打开医院邀请", "primary", control => run(control, () => start({ retryInvitation: true }))),
    invitationRejected && h("p", { class: "care-outcome", role: "status" }, "这份邀请已失效。请联系发邀请的科室，核对身份后补发。"),
    canUsePasskeys && button("使用通行密钥", "secondary pilot-passkey-enter", usePatientPasskey),
    canUsePasskeys && h("p", { class: "helper passkey-status", role: "status" }),
    h("p", { class: "helper" }, patientEntry
      ? "打开医院最近发给你的随访邀请。找不到时，请联系科室核对身份后补发。"
      : "患者、医护和医院终端均可使用。"),
    accessForm(patientEntry),
    !patientEntry && h("details", { class: "access-help" }, h("summary", {}, "找不到访问码？"),
      h("p", {}, "患者可以直接打开最新的医院邀请。邀请失效或遗失时，请联系随访科室核对身份后补发。"),
      h("p", {}, "医护和终端人员请向站点管理员领取。"))));
}

async function usePatientPasskey(control) {
  let cancelled = false;
  await run(control, async () => {
    const accepted = await passkeyCeremony("enter", control);
    cancelled = accepted === null;
    if (!accepted) return;
    clearInvitation();
    if (history.state?.followupArrival) setPatientArrival(null);
    await start();
  });
  if (cancelled && control.isConnected) control.focus();
}

async function passkeyCeremony(purpose, control) {
  const enrollment = purpose === "enroll";
  const sequence = accountReadSequence;
  const action = actionSequence;
  const current = () => sequence === accountReadSequence && action === actionSequence && control.isConnected;
  const endpoint = "/api/passkeys/" + purpose;
  const options = await request(endpoint + "/options", {});
  if (!current()) return false;
  let credential;
  try {
    credential = enrollment
      ? await navigator.credentials.create({ publicKey: PublicKeyCredential.parseCreationOptionsFromJSON(options) })
      : await navigator.credentials.get({ publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options) });
  } catch (problem) {
    if (!current()) return false;
    if (["AbortError", "NotAllowedError"].includes(problem.name)) {
      const notice = control.closest("section, details")?.querySelector(".passkey-status");
      if (notice) notice.textContent = enrollment ? "设置未完成，可以重试。" : "没有完成验证。可重试，或用医院邀请继续。";
      return null;
    }
    throw errorMessage(400, { error: "此设备暂时无法使用通行密钥，可用医院邀请或访问码继续。" });
  }
  if (!current() || !credential) return false;
  return withAccountWrite(async () => {
    if (!current()) return false;
    await request(endpoint + "/finish", {
      credential: JSON.stringify(credential.toJSON()),
      ...(!enrollment && { reminder_device: reminderDeviceId(canPrepareReminderDevice) }),
    });
    return current();
  });
}

function patientPasskeySettings({ bedside = false } = {}) {
  if (!canUsePasskeys) return null;
  const details = h("details", { class: "pilot-later patient-passkeys" },
    h("summary", {}, bedside ? "用手机解锁方式进入" : "下次如何进入"));
  const status = h("p", { class: "helper passkey-status", role: "status" });
  const enable = button("设置通行密钥", "secondary", async control => {
    let cancelled = false;
    await run(control, async () => {
      try {
        const added = await passkeyCeremony("enroll", control);
        cancelled = added === null;
        if (added) {
          showRegistration(true);
          status.focus();
        }
      } catch (problem) {
        if (problem.status === 401) throw problem;
        if (details.isConnected) {
          status.textContent = problem.message;
          status.focus();
        }
      }
    });
    if (cancelled && control.isConnected) control.focus();
  }, { hidden: "" });
  const clear = h("details", { class: "pilot-later", hidden: "" }, h("summary", {}, "停用通行密钥"),
    h("p", { class: "helper" }, "停用后，这个随访账户已有的通行密钥都无法登录。仍可用医院邀请进入。"),
    button("停用此账户的通行密钥", "secondary", control => run(control, async () => {
      await request("/api/passkeys/clear", {});
      clear.open = false;
      showRegistration(false, "已停用此账户的通行密钥。");
      enable.focus();
    })));
  function showRegistration(registered, message) {
    status.textContent = message || (registered ? "已设置。下次验证后可以继续查看随访。" : "");
    enable.hidden = registered || !window.PublicKeyCredential?.parseCreationOptionsFromJSON;
    clear.hidden = !registered;
  }
  status.tabIndex = -1;
  const load = button("重试读取设置", "secondary", control => run(control, update), { hidden: "" });
  async function update() {
    try {
      const { registered } = await request("/api/passkeys/status");
      if (!details.isConnected) return;
      showRegistration(registered, bedside && registered ? "此随访账号已有通行密钥。可用已设置的通行密钥进入。" : undefined);
      load.hidden = true;
    } catch (problem) {
      if (!details.isConnected) return;
      status.textContent = problem.message;
      load.hidden = false;
    }
  }
  details.append(h("p", { class: "helper" }, bedside
    ? "使用自己的手机时，可在扫码后 10 分钟内设置。"
    : "只在自己的设备上设置。通行密钥可用设备的解锁方式验证，医院邀请也可以继续用。"),
    status, load, enable, clear);
  details.addEventListener("toggle", () => { if (details.open) void update(); });
  return details;
}

function dismissBedsideAftercare(byPatient = false) {
  const panel = workspace.querySelector("#bedside-aftercare");
  if (!panel) return;
  const focused = panel.contains(document.activeElement);
  setBedsideAftercare(undefined);
  const settings = workspace.querySelector("#patient-passkey-settings");
  if (settings) settings.replaceChildren(patientPasskeySettings());
  panel.remove();
  if (byPatient) headingFocus();
  else if (focused) workspace.querySelector("#visit-title")?.focus({ preventScroll: true });
}

function bedsideAftercarePanel(settings) {
  return h("section", { id: "bedside-aftercare", class: "panel care-detail", "aria-labelledby": "bedside-aftercare-title" },
    h("h2", { id: "bedside-aftercare-title" }, "下次怎么进入"),
    h("p", {}, "床边二维码只能打开一次。请问随访护士怎样保留一份医院邀请，回家后还可以用它进入。"),
    window.PublicKeyCredential?.parseCreationOptionsFromJSON && settings,
    h("div", { class: "care-actions" }, button("知道了", "subtle", () => dismissBedsideAftercare(true))));
}

function statusTag(status, label = statuses[status]) {
  return h("span", { class: "care-phase phase-" + status }, label);
}

function patientReadRetry(message) {
  return h("div", { class: "pilot-login" },
    title("出院随访", "打开我的随访"),
    h("section", { class: "panel pilot-enter" },
      h("p", { class: "care-outcome", role: "status" }, message),
      button("重新读取随访", "primary", control => run(control, start))));
}

function overviewPage() {
  if (overview.actor.role === "patient") return patientReadRetry(overview.visits.length
    ? "暂时没能读取这次随访。连接恢复后，可以在这里重试。"
    : "当前没有可打开的随访。请联系发邀请的科室核对。");
  if (teamRole()) return teamOverview();
  const refresh = button("更新计划列表", "subtle", control => run(control, async () => {
    await reloadOverview();
    render();
    headingFocus();
  }));
  const cards = overview.visits.map(item => {
    const open = button(item.label, "care-step-button pilot-visit-button", control =>
      run(control, () => loadVisit(item.id, { change: true })));
    const status = item.withdrawn ? statusTag("closed", "计划已撤下")
      : item.last_request === "ask" ? statusTag("waiting") : null;
    open.append(h("small", {}, item.appointment));
    if (status) open.append(status);
    return open;
  });
  const waiting = overview.visits.filter(item => item.last_request === "ask" && !item.withdrawn).length;
  return h("div", {}, title("随访工作台", "待处理随访",
    waiting ? waiting + " 位患者在等回复" : "当前没有患者在等回复。", refresh),
  h("div", { class: "pilot-overview" },
    h("section", { class: "pilot-visit-list" }, h("h2", {}, "已签发"),
      cards.length ? cards : h("div", { class: "panel care-empty empty-detail" },
        h("p", {}, "签发一份准备计划后，它会出现在这里。"))),
    h("section", { class: "panel pilot-form-sheet" }, h("h2", {}, "为患者安排复诊"),
      overview.hospital ? [
        hospitalForm(),
        h("details", { class: "pilot-later" }, h("summary", {}, "使用已核实的纸质安排"), planForm()),
      ] : planForm())));
}

function deskHeading(kicker, heading, update, isTerminal = false) {
  update.prepend(icon("refresh"));
  return h("div", { class: "desk-heading" },
    title(kicker, heading, null, h("div", { class: "desk-sync" }, staffAge(), update)),
    deskSearchForm(isTerminal));
}

function deskLink(id, label, symbol) {
  return h("a", { class: "desk-link", href: "#" + id }, icon(symbol), label);
}

function staffAge() {
  return h("p", { class: "helper freshness", id: "staff-freshness", role: "status" },
    staffPolledAt ? "更新于 " + when.format(staffPolledAt) : "");
}

function deskUpdateText() {
  if (deskNotice === "outside") return "筛选外有新待办。";
  if (deskNotice === "changed") return "列表有更新，可点击“立即更新”。";
  if (deskNotice === "unread") return "暂时无法读取最新随访队列，可点击“立即更新”。";
  return "";
}

function deskUpdateStrip() {
  return h("div", { class: "desk-update" },
    h("p", { id: "desk-update-message", role: "status" }, deskUpdateText()),
    button("查看筛选外待办", "secondary", control => run(control, showFullDesk),
      { id: "desk-outside-action", hidden: deskNotice === "outside" ? null : "" }));
}

function updateDeskNotice(next) {
  if (deskNotice === next) return;
  deskNotice = next;
  const message = workspace.querySelector("#desk-update-message");
  if (message) message.textContent = deskUpdateText();
  const action = workspace.querySelector("#desk-outside-action");
  if (action) {
    const hadFocus = document.activeElement === action;
    action.hidden = deskNotice !== "outside";
    if (hadFocus && action.hidden) {
      const filter = onlyUnopenedInvitations ? "#nurse-invitation-filter"
        : onlyAppointmentNotices ? "#nurse-appointment-notice-filter"
          : onlyCallbackSuggestions ? "#nurse-suggestion-filter" : onlyPendingHandoffs ? "#terminal-handoff-filter"
            : onlyDueCallbacks ? "#due-callback-filter"
              : terminalNurseFilter ? "#terminal-nurse-filter" : terminalDoctorFilter ? "#terminal-doctor-filter"
                : "#desk-lane-" + deskLane;
      workspace.querySelector(filter)?.focus({ preventScroll: true });
    }
  }
}

function dueCallbacks(visits) {
  return visits.filter(item => item.contact_due && item.callback_at && !item.callback_planned)
    .sort((a, b) => a.callback_at.localeCompare(b.callback_at) || a.id.localeCompare(b.id));
}

async function openNurseDueCallback(item) {
  const canOpen = (_, data) => data?.cadence?.tasks.some(task => task.id === item.contact_task && task.kind === "contact"
    && !task.closed_at && !task.callback_planned && task.next_callback === item.callback_at);
  if (!await loadVisit(item.id, { change: true, canOpen, timeoutMs: followupRequestTimeoutMs })) return false;
  nurseDueCase = { visit: item.id, task: item.contact_task, actor: overview.actor.id, completed: false };
  document.getElementById("cadence-work-" + item.contact_task)?.focus();
  return true;
}

async function openNextNurseDueCallback(context) {
  if (nurseDueCase !== context) return;
  await reloadOverview();
  if (nurseDueCase !== context || overview.actor.id !== context.actor) return;
  const candidates = dueCallbacks(overview.visits.filter(item => !item.recovery_history
    && !callbackSubmissions.has(item.contact_task))).slice(0, 3);
  for (const item of candidates) {
    try {
      if (await openNurseDueCallback(item)) return;
    } catch (problem) {
      if (![403, 404].includes(problem.status)) throw problem;
    }
  }
  if (candidates.length) await reloadOverview();
  if (nurseDueCase === context && await loadVisit(null, { change: true })) {
    workspace.querySelector("#desk-queue-title")?.focus();
  }
}

async function showFullDesk() {
  await refreshDesk(() => {
    onlyDueCallbacks = false;
    onlyUnopenedInvitations = false;
    onlyPendingHandoffs = false;
    onlyAppointmentNotices = onlyCallbackSuggestions = false;
    deskSearchDraft = deskSearchQuery = "";
    deskLane = "all";
    terminalNurseFilter = terminalDoctorFilter = "";
    terminalShiftReceipt = undefined;
    deskPage = 0;
    deskNotice = undefined;
  });
  workspace.querySelector("#desk-queue-title")?.focus();
}

function callbackFilter(count, allLabel, onSwitch) {
  return button(onlyDueCallbacks ? allLabel : "到时回拨 · " + count, "secondary callback-filter", control => {
    if (busy) return;
    if (onlyDueCallbacks && deskNotice === "outside") {
      void run(control, showFullDesk);
      return;
    }
    onSwitch?.();
    onlyDueCallbacks = !onlyDueCallbacks;
    deskLane = "all";
    outsideDeskState = deskNotice = undefined;
    render();
    workspace.querySelector("#due-callback-filter")?.focus();
  }, { id: "due-callback-filter" });
}

function invitationFilter(count) {
  return button("邀请待确认打开 · " + count, "secondary callback-filter", () => {
    if (busy) return;
    onlyUnopenedInvitations = !onlyUnopenedInvitations;
    deskLane = "all";
    onlyDueCallbacks = onlyAppointmentNotices = onlyCallbackSuggestions = false;
    outsideDeskState = deskNotice = undefined;
    render();
    workspace.querySelector("#nurse-invitation-filter")?.focus();
  }, { id: "nurse-invitation-filter", "aria-pressed": String(onlyUnopenedInvitations) });
}

function appointmentNoticeFilter(count) {
  return button("复诊待补告知 · " + count, "secondary callback-filter", control => {
    if (busy) return;
    const choose = () => {
      onlyAppointmentNotices = !onlyAppointmentNotices || !!deskSearchQuery;
      deskLane = "all";
      deskSearchDraft = deskSearchQuery = "";
      deskSearchResults = undefined;
      onlyDueCallbacks = onlyUnopenedInvitations = onlyCallbackSuggestions = false;
      outsideDeskState = deskNotice = undefined;
    };
    const focus = () => workspace.querySelector("#nurse-appointment-notice-filter")?.focus();
    if (activeDeskSearch()) {
      void run(control, async () => { await refreshDesk(choose, undefined, true); focus(); });
    } else {
      choose();
      render();
      focus();
    }
  }, { id: "nurse-appointment-notice-filter", "aria-pressed": String(onlyAppointmentNotices) });
}

function callbackSuggestionFilter(count) {
  return button("待核对改时 · " + count, "secondary callback-filter", () => {
    if (busy) return;
    onlyCallbackSuggestions = !onlyCallbackSuggestions || !!deskSearchQuery;
    deskLane = "all";
    deskSearchDraft = deskSearchQuery = "";
    onlyDueCallbacks = onlyUnopenedInvitations = onlyAppointmentNotices = false;
    outsideDeskState = deskNotice = undefined;
    render();
    workspace.querySelector("#nurse-suggestion-filter")?.focus();
  }, { id: "nurse-suggestion-filter", "aria-pressed": String(onlyCallbackSuggestions) });
}

function appointmentNoticeText(notice) {
  const recorded = when.format(new Date(notice.at)) + " · " + notice.author;
  return (notice.action === "unreached" ? "最近一次未联系上 · " : "待办登记于 ") + recorded;
}

function callbackTag(item, initial) {
  if (!item.contact_due) return null;
  if (!item.callback_at) return statusTag("waiting", item.callback_not_reached ? "未接通 · 待安排回拨"
    : item.callback_needs_booking ? "已接通 · 待安排回拨" : initial);
  return statusTag(item.callback_planned ? "open" : "waiting",
    (item.callback_planned ? "下次回拨 · " : "已到回拨时间 · ") + when.format(new Date(item.callback_at)));
}

function callbackHandoffTag(handoff) {
  if (!handoff) return null;
  if (handoff.state === "pending") return statusTag("waiting", "接班后尚无回访记录");
  if (handoff.state === "closed_without_work") return statusTag("closed", "回访已结束 · 无接班处理记录");
  const action = handoff.first_action === "booking" ? "接班人已安排回拨" : "接班人已登记回访";
  return statusTag("done", action + " · " + when.format(new Date(handoff.started_at)));
}

function activeDeskSearch() {
  return deskSearchQuery && deskSearchResults?.query === deskSearchQuery ? deskSearchResults : undefined;
}

async function readDeskSearch(query, page = 1, previous) {
  const preserved = page > 1 && previous?.page === page
    && (previous.preserved || previous.visits.map(row => row.id));
  const validator = previous && deskValidators.get(previous);
  const response = await request("/api/team/desk-search", {
    q: query, page: String(page),
    ...(preserved?.length ? { preserved: preserved.join(",") } : {}),
    ...(validator ? { validator } : {}),
  }, {}, followupRequestTimeoutMs);
  if (response === deskUnchanged) return previous;
  if (!Array.isArray(response?.visits) || !Number.isSafeInteger(response.page)
    || !Number.isSafeInteger(response.pages) || !Number.isSafeInteger(response.total) || typeof response.order !== "string"
    || (overview?.actor.role === "terminal" && !Array.isArray(response.staff))) throw errorMessage(0);
  if (preserved?.length && (response.order_changed || response.order !== (previous.basis || previous.order))) {
    response.order_changed = true;
    response.basis = previous.basis || previous.order;
    response.preserved = preserved;
  }
  return response;
}

function deskSearchPage(rows, key) {
  const active = activeDeskSearch();
  if (!active) return staffQueuePage(rows, key);
  const { result } = active;
  const { page, pages, total, order_changed: changed } = result;
  const step = (label, next, disabled) => button(label, "secondary", control =>
    run(control, async () => {
      let fresh = await readDeskSearch(active.raw, next);
      if (active !== activeDeskSearch()) return;
      if (fresh.order !== result.order) {
        fresh = await readDeskSearch(active.raw, page, result);
        if (active !== activeDeskSearch()) return;
        fresh = { ...fresh, order_changed: true };
      }
      deskSearchResults = { ...active, result: fresh };
      render();
      workspace.querySelector("#desk-queue-title")?.focus();
    }), { disabled });
  return {
    visible: rows,
    navigation: (pages > 1 || changed) && h("nav", { class: "staff-queue-nav", "aria-label": "随访分页" },
      page <= pages && h("span", {}, "第 " + page + "/" + pages + " 页，共 " + total + " 例"),
      step("上一页", Math.min(page - 1, pages), page <= 1 || changed),
      step("下一页", page + 1, page >= pages || changed),
      changed && h("p", { class: "helper", role: "status" }, "有更新，当前翻页顺序已保留。点“立即更新”查看新顺序。")),
  };
}

function deskSearchForm(terminalOnly = false) {
  const fieldId = "desk-search-query";
  const form = formNode(field("search", terminalOnly ? "随访编号" : "患者姓名或随访编号", deskSearchDraft, {
    id: fieldId, type: "search", maxlength: 80, autocomplete: "off", placeholder: terminalOnly ? "随访编号" : "姓名或随访编号",
  }), "查找", async values => {
    const query = values.search.normalize("NFKC").trim().toUpperCase();
    if (!query) {
      form.elements.search.focus();
      return;
    }
    const result = await readDeskSearch(values.search);
    deskSearchResults = { query, result, raw: values.search };
    deskSearchQuery = query;
    if (terminalOnly) terminalWindow.openedFrom = undefined;
    staffPolledAt = new Date();
    deskNotice = undefined;
    render();
    workspace.querySelector("#desk-queue-title")?.focus();
  });
  form.classList.add("desk-search");
  form.elements.search.before(icon("search"));
  form.setAttribute("role", "search");
  form.setAttribute("aria-label", "查找随访");
  form.elements.search.addEventListener("input", () => { deskSearchDraft = form.elements.search.value; });
  if (deskSearchQuery) {
    const actions = form.querySelector(".care-actions");
    const windowCase = terminalOnly && terminalWindow.openedFrom;
    if (windowCase && deskSearchQuery === caseRef(windowCase)) {
      actions.append(button("返回交班事项", "secondary", control =>
        run(control, () => resumeTerminalWindow(terminalWindow))));
    }
    actions.append(button("清除查找", "subtle", control => run(control, async () => {
      await refreshDesk(() => {
        deskSearchDraft = deskSearchQuery = "";
        deskSearchResults = undefined;
        if (terminalOnly) terminalWindow.openedFrom = undefined;
      }, undefined, true);
      document.getElementById(fieldId)?.focus({ preventScroll: true });
    })));
  }
  return form;
}

function deskSearchReference() {
  return deskSearchQuery.replace(/^随访编号/, "").replace(/[\s-]/g, "");
}

function matchingDeskVisits(visits, terminalOnly = false) {
  const reference = deskSearchReference();
  const canMatchReference = /^[A-F0-9]{1,32}$/.test(reference);
  return visits.filter(item =>
    (canMatchReference && item.id.toUpperCase().startsWith(reference))
    || (!terminalOnly && item.label.normalize("NFKC").toUpperCase().includes(deskSearchQuery)));
}

function deskQueueTitle(rows) {
  return "查找结果 · " + (activeDeskSearch()?.result.total ?? rows.length) + " 例";
}

function emptyStaffSearch() {
  return h("div", { class: "panel care-detail" }, "当前授权范围内没有匹配的随访。");
}

function discardTransferredSearchResults(desk, focus) {
  const allowed = new Set(desk.visits.map(item => item.id));
  const visits = overview.visits.filter(item => allowed.has(item.id));
  if (visits.length === overview.visits.length) return;
  for (const id of staffCaseDrafts.keys()) if (!allowed.has(id)) staffCaseDrafts.delete(id);
  useOverview({ ...overview, visits });
  const results = workspace.querySelector("#desk-team-search-results");
  if (!results) return;
  const rows = [...results.querySelectorAll("[data-search-visit]")];
  const removed = rows.filter(node => !allowed.has(node.dataset.searchVisit));
  if (!removed.length) return;
  for (const node of removed) node.remove();
  const remaining = rows.filter(node => node.isConnected);
  const title = results.querySelector("#desk-queue-title");
  title.textContent = deskQueueTitle(matchingDeskVisits(visits));
  if (!remaining.length) results.append(matchingDeskVisits(visits).length
    ? h("p", { class: "helper" }, "本页没有可访问的随访。") : emptyStaffSearch());
  if (removed.some(node => node.contains(focus))) title.focus({ preventScroll: true });
}

async function openDoctorWork(item, kind) {
  if (!await loadVisit(item.id, { change: true })) return;
  const expected = item.doctor_work[kind];
  const samePlan = visit.revision === item.revision && !visit.recovery;
  let target;
  let notice;
  if (samePlan && kind === "trend" && updates.cadence?.tasks.some(task => task.id === expected && !task.closed_at)) {
    target = document.getElementById("cadence-work-" + expected);
  } else if (samePlan && kind === "report") {
    const entry = updates.entries.find(report => report.id === expected.id);
    if (entry && (entry.doctor_pending || entry.amendment_id !== expected.amendment)) {
      target = document.getElementById("checkin-" + expected.id);
      if (entry.amendment_id !== expected.amendment) notice = "患者已更正这条近况。请核对刚打开的最新内容。";
    }
  } else if (samePlan && kind === "question" && visit.inbox?.question === expected && canAnswerQuestion()) {
    target = document.getElementById("question-history");
  } else if (samePlan && kind === "rebooking" && currentDoctorRebooking()?.id === expected) {
    target = document.getElementById("rebooking-title");
  }
  if (target && notice) target.prepend(h("p", { class: "helper", role: "status" }, notice));
  if (target) {
    target.focus();
    return;
  }
  const status = h("p", { class: "care-outcome", role: "status", tabindex: "-1" },
    "刚选的待办已更新。请核对这份随访的当前状态，或返回列表继续处理。");
  workspace.querySelector(".page-heading")?.after(status);
  status.focus();
}

function nursePendingReports(entries = updates?.entries) {
  const unread = entries?.filter(entry => !entry.reviewed_at && !entry.routine) || [];
  return {
    worsening: unread.find(entry => entry.trend === "worse"),
    next: unread.find(entry => entry.amendment_id) || unread[0],
  };
}

async function openNursePendingReport(item) {
  if (!await loadVisit(item.id, { change: true }) || visit.recovery) return;
  const { worsening, next } = nursePendingReports();
  const report = worsening || next;
  const target = report && document.getElementById("checkin-" + report.id);
  if (target) {
    target.focus();
    return;
  }
  const notice = h("p", { class: "care-outcome", role: "status", tabindex: "-1" }, "当前没有待核对近况。");
  workspace.querySelector(".page-heading")?.after(notice);
  notice.focus();
}

function staffQueueTabs(rows) {
  const counts = { all: rows.length, priority: 0, pending: 0, quiet: 0 };
  for (const item of rows) counts[item.queue_lane || "quiet"] += 1;
  return h("div", { class: "staff-queue-tabs", role: "group", "aria-label": "按待办优先级查看" },
    Object.entries(staffLanes).map(([lane, label]) => button([label, h("span", { class: "queue-count" }, counts[lane])], "secondary", () => {
      if (busy || deskLane === lane) return;
      deskLane = lane;
      outsideDeskState = deskNotice = undefined;
      render();
      document.getElementById("desk-lane-" + lane)?.focus({ preventScroll: true });
    }, { id: "desk-lane-" + lane, "aria-label": label + " · " + counts[lane] + " 例",
      "aria-pressed": String(deskLane === lane) })));
}

function focusDeskCase(id) {
  const row = workspace.querySelector('.pilot-visit-button[data-case="' + id + '"]');
  const target = row || document.getElementById("desk-queue-title");
  target?.focus({ preventScroll: true });
  target?.scrollIntoView({ block: "nearest" });
}

function staffQueuePage(rows, key) {
  if (key !== deskPageKey) {
    deskPage = 0;
    deskPageKey = key;
    deskPageIds = undefined;
  }
  const currentIds = rows.map(row => row.id);
  if (!deskPage || !deskPageIds) deskPageIds = currentIds;
  if (deskPageAnchor) {
    const position = deskPageIds.indexOf(deskPageAnchor);
    if (position !== -1) deskPage = Math.floor(position / staffPageSize);
    deskPageAnchor = undefined;
  }
  const last = Math.max(0, Math.ceil(deskPageIds.length / staffPageSize) - 1);
  deskPage = Math.min(deskPage, last);
  const first = deskPage * staffPageSize;
  const changed = deskPageIds.length !== currentIds.length || deskPageIds.some((id, index) => id !== currentIds[index]);
  const byId = new Map(rows.map(row => [row.id, row]));
  const visible = deskPageIds.slice(first, first + staffPageSize).flatMap(id => byId.has(id) ? [byId.get(id)] : []);
  const step = (label, offset, disabled) => button(label, "secondary", () => {
    if (busy) return;
    deskPage += offset;
    render();
    document.getElementById("desk-queue-title")?.focus();
  }, { disabled });
  return {
    visible,
    navigation: last > 0 && h("nav", { class: "staff-queue-nav", "aria-label": "随访分页" },
      h("span", {}, "第 " + (deskPage + 1) + "/" + (last + 1) + " 页，共 " + rows.length + " 例"),
      step("上一页", -1, deskPage === 0), step("下一页", 1, deskPage === last),
      changed && h("p", { class: "helper", role: "status" }, "有更新，当前翻页顺序已保留。点“立即更新”查看新顺序。")),
  };
}

function emptyStaffLane() {
  return { priority: "当前没有需要优先处理的随访。", pending: "当前没有常规待办。", quiet: "当前没有暂无待办的随访。" }[deskLane];
}

function teamOverview() {
  const isNurse = overview.actor.role === "nurse";
  const pending = new Map([...callbackSubmissions.values()].map(submission => [submission.visit, submission]));
  const current = overview.visits.filter(item => !item.recovery_history);
  const due = isNurse ? dueCallbacks(current.filter(item => !callbackSubmissions.has(item.contact_task))) : [];
  const unopened = isNurse ? current.filter(item => item.invitation_unopened_since)
    .sort((a, b) => a.invitation_unopened_since.localeCompare(b.invitation_unopened_since) || a.id.localeCompare(b.id)) : [];
  const appointmentNotices = isNurse ? current.filter(item => item.appointment_notice || paperNoticeAttempts.has(item.id))
    .sort((a, b) => (a.appointment_notice?.at || "").localeCompare(b.appointment_notice?.at || "") || a.id.localeCompare(b.id)) : [];
  const paper = isNurse && onlyAppointmentNotices && !deskSearchQuery;
  const suggestionRows = isNurse ? current.filter(item => item.callback_suggestion && item.callback_suggested_at)
    .sort((a, b) => a.callback_suggested_at.localeCompare(b.callback_suggested_at) || a.id.localeCompare(b.id)) : [];
  const suggestions = isNurse && onlyCallbackSuggestions && !deskSearchQuery;
  const invites = isNurse && onlyUnopenedInvitations && !deskSearchQuery;
  const filtered = isNurse && onlyDueCallbacks && !deskSearchQuery;
  const visits = overview.visits;
  const queue = [...visits.filter(item => pending.has(item.id)), ...visits.filter(item => !pending.has(item.id))];
  const defaultList = !deskSearchQuery && !filtered && !invites && !paper && !suggestions;
  const rows = deskSearchQuery ? activeDeskSearch()?.result.visits ?? matchingDeskVisits(queue)
    : invites ? unopened : filtered ? due : paper ? appointmentNotices : suggestions ? suggestionRows
      : deskLane === "all" ? queue : queue.filter(item => item.queue_lane === deskLane);
  const view = deskSearchQuery ? "search/" + deskSearchQuery : (invites ? "invites" : filtered ? "callbacks" : paper ? "notices"
    : suggestions ? "suggestions" : deskLane);
  const { visible, navigation } = deskSearchPage(rows, overview.actor.role + "/" + view);
  const ownQuestion = item => !item.recovery_history && item.last_request === "ask" && !!item.escalated !== isNurse;
  const owned = current.filter(ownQuestion).length;
  const reload = button("立即更新", "subtle", control => run(control, refreshDesk));
  return h("div", { class: "staff-desk" }, deskHeading("随访工作台", isNurse ? "今日随访" : "复诊与转交", reload),
  h("div", { class: "staff-register" },
    !isNurse && !deskSearchQuery && deskLink("plan-create", "新建复诊安排", "add"), planRegisterPanel()),
  isNurse && h("div", { class: "nurse-queue-filters", role: "group", "aria-label": "患者队列筛选" },
    !deskSearchQuery && [
      callbackFilter(due.length, "查看全部患者", () => { onlyUnopenedInvitations = onlyAppointmentNotices = onlyCallbackSuggestions = false; }),
      (suggestionRows.length || suggestions) && callbackSuggestionFilter(suggestionRows.length),
      (unopened.length || !filtered) && invitationFilter(unopened.length),
    ], (appointmentNotices.length || !filtered) && appointmentNoticeFilter(appointmentNotices.length)),
  defaultList && h("div", { class: "team-metrics" },
    metric(isNurse ? "待护士回复" : "待医生回复", owned, "chat"),
    metric(isNurse ? "待回访" : "连续变化待复核",
      current.reduce((total, item) => total + (isNurse
        ? callbackSubmissions.has(item.contact_task) ? 0 : item.contact_due - (item.callback_planned || 0)
        : item.trend_due), 0), "clock"),
    isNurse
      ? [metric("待人工核对近况", current.reduce((total, item) => total + item.unread_checkins, 0), "heart"),
        current.some(item => item.routine_checkins > 0)
          && metric("最近 7 天例行签到", current.reduce((total, item) => total + item.routine_checkins, 0), "chart"),
        metric("待生成邀请", visits.filter(item => !item.stopped && !item.invitation_at).length, "staff")]
      : [metric("待处理近况转交", current.reduce((total, item) => total + item.referred_checkins, 0), "handoff"),
        metric("预问诊待接诊", current.filter(item => item.ortho_pending).length, "check")]),
  defaultList && staffQueueTabs(queue),
  deskUpdateStrip(),
  h("div", { class: isNurse || deskSearchQuery ? "team-single" : "pilot-overview" },
    h("section", { class: "pilot-visit-list", "aria-label": "患者队列",
      id: deskSearchQuery ? "desk-team-search-results" : null },
      h("h2", { id: "desk-queue-title", tabindex: "-1" }, deskSearchQuery ? deskQueueTitle(rows)
        : filtered ? "到时回拨 · " + due.length : invites ? "尚未收到打开请求的邀请"
          : paper ? "复诊待补告知 · " + appointmentNotices.length
            : suggestions ? "患者建议接听时间 · " + suggestionRows.length : "患者队列"),
      visible.length ? visible.map(item => {
        const pendingReceipt = isNurse && pending.get(item.id);
        const work = isNurse ? [] : Object.keys(item.doctor_work || {});
        const direct = work.length > 1;
        const nurseReportLink = isNurse && !filtered && !invites && !paper && !suggestions
          && !item.recovery_history && item.unread_checkins > 0
          && (pendingReceipt || (item.contact_task && (!item.callback_planned || item.callback_suggestion)));
        const searchKey = deskSearchQuery ? item.id : null;
        const open = button(item.label, "care-step-button pilot-visit-button", control =>
          run(control, async () => {
            if (filtered) {
              if (!await openNurseDueCallback(item)) {
                await refreshDesk();
                workspace.querySelector("#desk-queue-title")?.focus();
              }
              return;
            }
            if (!await loadVisit(item.id, { change: true }) || item.recovery_history || visit.recovery) return;
            if (invites) {
              document.getElementById("team-invitation-status")?.focus();
              return;
            }
            if (paper) {
              const panel = document.getElementById("paper-followup-guide");
              if (panel && (paperNoticeAttempts.has(item.id)
                || (visit.appointment_notice && visit.appointment_notice.cycle === item.appointment_notice?.cycle))) {
                await paperFollowupReaders.get(panel)?.();
              } else {
                const notice = h("p", { class: "care-outcome", role: "status", tabindex: "-1" },
                  "刚选的待补告知已更新，请返回列表核对。");
                workspace.querySelector(".page-heading")?.after(notice);
                notice.focus();
              }
              return;
            }
            if (suggestions) {
              const task = updates?.cadence?.tasks.find(task => task.id === item.contact_task && !task.closed_at);
              const target = task?.patient_suggestion && document.getElementById("cadence-work-" + task.id)?.querySelector(".callback-suggestion");
              if (target) {
                if (task.patient_suggestion.id !== item.callback_suggestion) target.prepend(
                  h("p", { class: "helper", role: "status" }, "患者已更新建议。请核对新的接听时间。"));
                target.focus();
              } else {
                const notice = h("p", { class: "care-outcome", role: "status", tabindex: "-1" },
                  "这条改时建议已变化。请核对当前回拨安排，或返回列表。");
                workspace.querySelector(".page-heading")?.after(notice);
                notice.focus();
              }
              return;
            }
            const receipt = pendingReceipt && document.getElementById("callback-receipt-" + pendingReceipt.payload.task);
            if (receipt) {
              receipt.focus();
              return;
            }
            const task = updates?.cadence?.tasks.find(task => !task.closed_at && task.kind === (isNurse ? "contact" : "trend"));
            if (task && (!isNurse || !task.callback_planned || task.patient_suggestion)) {
              document.getElementById("cadence-work-" + task.id)?.focus();
              return;
            }
            const nurseReports = isNurse && nursePendingReports();
            const report = isNurse ? nurseReports.worsening : updates?.entries.find(entry => entry.doctor_pending);
            const nextReport = nurseReports && nurseReports.next;
            const booking = visit.rebooking?.request;
            const target = report ? "checkin-" + report.id
              : booking && booking.id === item.rebooking_task && booking.phase === overview.actor.role && !visit.rebooking.stopped ? "rebooking-title"
                : canAnswerQuestion() ? "question-history" : nextReport ? "checkin-" + nextReport.id : task && "cadence-work-" + task.id;
            if (target) document.getElementById(target)?.focus();
            else if (item.ortho_pending) {
              const intake = document.getElementById("orthopedic-previsit");
              if (intake) {
                intake.open = true;
                intake.querySelector("summary").focus();
              }
            }
          }), { "data-search-visit": direct || nurseReportLink ? null : searchKey, "data-case": item.id,
            id: invites ? "nurse-invite-" + item.id : paper ? "nurse-paper-" + item.id
              : suggestions ? "nurse-suggestion-" + item.id : null });
        open.prepend(h("strong", { class: "queue-name" }, open.firstChild));
        open.append(h("span", { class: "case-avatar", "aria-hidden": "true" }, icon("person")));
        open.append(h("small", {}, (item.stopped ? "原复诊 " : "复诊 ") + item.appointment));
        if (deskSearchQuery) open.append(h("small", {}, "随访编号 " + caseRef(item.id)));
        if (invites) open.append(h("small", {}, "邀请生成于 " + when.format(new Date(item.invitation_unopened_since))));
        if (paper && item.appointment_notice) open.append(h("small", {}, appointmentNoticeText(item.appointment_notice)));
        if (suggestions) open.append(h("small", {}, "患者建议 " + when.format(new Date(item.callback_suggested_at)) + " 接听"));
        open.append(h("span", { class: "team-tags" },
            item.stopped && statusTag("closed", item.recovery_reissue_pending ? "待重新签发"
              : item.recovery_history ? "备份记录待核对" : item.withdrawn ? "已撤下" : "已结束"),
            !item.recovery_history && isNurse && !callbackSubmissions.has(item.contact_task) && callbackTag(item, "需要电话回访"),
            isNurse && item.callback_handoff?.state === "pending" && callbackHandoffTag(item.callback_handoff),
            !item.recovery_history && isNurse && item.callback_suggestion && statusTag("waiting", "患者建议改时"),
            pendingReceipt && statusTag("waiting", "回访提交待核对"),
            isNurse && paperNoticeAttempts.has(item.id) && statusTag("waiting", "补告知登记待核对"),
            !paper && isNurse && item.appointment_notice && statusTag("waiting", "复诊待补告知"),
            item.rebooking_phase === overview.actor.role && !item.withdrawn && statusTag("open", "改约待核对"),
            !direct && ownQuestion(item) && statusTag("waiting", isNurse ? "待护士回复" : "待医生回复"),
            !item.recovery_history && (isNurse ? [item.worsening_checkins > 0 && statusTag("waiting", item.worsening_checkins + " 条自报加重"),
              item.amended_checkins > 0 && statusTag("waiting", item.amended_checkins + " 条更正待核对"),
              item.unread_checkins > 0 && statusTag("open", item.unread_checkins + " 条待核对"),
              item.routine_checkins > 0 && statusTag("open", item.routine_checkins + " 条近期例行签到"),
              !item.stopped && !item.invitation_at && statusTag("open", "待生成邀请"),
              item.invitation_unopened_since && statusTag("waiting", "邀请待确认打开")]
              : !direct && [item.trend_due > 0 && statusTag("waiting", "连续变化待医生复核"),
                item.referred_checkins > 0 && statusTag("waiting", item.referred_checkins + " 条近况待医生回复")]),
            item.ortho_pending && statusTag("open", (item.previsit_specialty || "") + "待接诊")));
        if (nurseReportLink) return h("div", { class: "pilot-visit-row", "data-search-visit": searchKey }, open,
          h("div", { class: "care-actions team-work-links", role: "group", "aria-label": item.label + "待办" },
            button("查看待核对近况", "secondary", control => run(control, () => openNursePendingReport(item)))));
        if (direct) return h("div", { class: "pilot-visit-row", "data-search-visit": searchKey }, open,
          h("div", { class: "care-actions team-work-links", role: "group", "aria-label": item.label + "待办" },
            Object.entries({ trend: "连续复核", report: "近况回复", question: "转交留言", rebooking: "改约核对" })
              .filter(([kind]) => work.includes(kind)).map(([kind, label]) => {
                return button(label, "secondary", control => run(control, () => openDoctorWork(item, kind)));
            })));
        return open;
      }) : rows.length ? h("p", { class: "helper" }, "本页待办已更新。") : deskSearchQuery ? emptyStaffSearch()
        : h("div", { class: "panel care-detail" }, filtered ? "当前没有已到时的回拨。"
          : invites ? "当前没有待核对打开请求的邀请。"
            : paper ? "当前没有待补告知的复诊安排。"
              : suggestions ? "当前没有待核对的改时建议。"
                : deskLane !== "all" ? emptyStaffLane() : "当前没有分配给你的随访计划。"), navigation),
    !isNurse && !deskSearchQuery && h("section", { class: "panel pilot-form-sheet new-plan" },
      h("div", { class: "desk-section" }, h("h2", { id: "plan-create", tabindex: "-1" }, "核对一份复诊安排"),
        deskLink("desk-queue-title", "回到患者队列", "up")),
      overview.hospital ? [hospitalForm(),
        h("details", { class: "pilot-later", id: "new-paper-plan-options" },
          h("summary", {}, "使用已核实的纸质安排"), planForm())] : planForm())));
}

function metric(label, value, symbol) {
  return h("div", { class: "team-metric" }, icon(symbol), h("span", {}, label), h("strong", {}, String(value)));
}

function selector(name, label, options, { id = name, initial = "", placeholder = "请选择", required = true } = {}) {
  const control = h("select", { id, name, required },
    placeholder && h("option", { value: "" }, placeholder),
    options.map(([value, text]) => h("option", { value }, text)));
  control.value = initial;
  return h("div", { class: "pilot-field" }, h("label", { for: id, class: "field-label" }, label), control);
}

function nurseField(id, initial = "") {
  return overview.actor.role === "doctor" && selector("nurse", "负责随访的护士",
    overview.nurses.map(item => [item.id, item.label]), { id, initial,
      placeholder: overview.nurses.length ? "选择护士" : "请医院终端先创建护士账号" });
}

function slotDetails(slot, headingDate = true, attrs = {}) {
  const label = slot.day ? dateDisplay.format(new Date(slot.day + "T12:00:00+08:00")) : "待核对";
  return h("dl", { class: "visit-slot", ...attrs },
    h("div", {}, h("dt", {}, "复诊日期"), h("dd", { "data-appointment": "day" },
      slot.day ? h("time", { datetime: slot.day }, headingDate ? label : slot.day) : label)),
    h("div", {}, h("dt", {}, "报到时间"), h("dd", { "data-appointment": "time" }, slot.time || "待核对")),
    h("div", { class: "visit-place" }, h("dt", {}, "到诊地点"), h("dd", { "data-appointment": "place" },
      slot.place || "待核对")));
}

async function issueInvitation(result) {
  await reloadOverview();
  await loadVisit(result.id, { change: true });
  receipt = overview.actor.role === "doctor" ? null :
    (result.access_code || "该计划已签发。若未保存邀请，可在本页重新签发。");
  hospitalDraft = undefined;
  render();
  workspace.querySelector("#invite-receipt")?.focus();
}

function hospitalForm(editing = false, accessRemoved = false) {
  const basis = editing ? { visit: visit.id, revision: String(visit.revision), withdrawn: visit.withdrawn,
    recovery: visit.recovery?.basis } : null;
  const path = basis && "/api/visits/" + basis.visit + "/";
  const context = overview.actor.id + "/" + (basis ? [basis.visit, basis.revision, basis.withdrawn, basis.recovery].join(":") : "new");
  const owner = overview.actor.id;
  const readButton = editing ? "rebooking-load-hospital" : "hospital-read-appointment";
  const current = hospitalDraft?.context === context ? hospitalDraft : null;
  const selected = current?.subject || "";
  const choices = overview.patients || [];
  const visibleSelection = editing || choices.some(item => item.subject === selected);
  const picker = h("select", { id: "hospital-patient", name: "subject" },
    h("option", { value: "" }, "选择已授权患者"),
    choices.map(item => h("option", { value: item.subject }, item.label)));
  picker.value = selected;
  picker.addEventListener("change", () => {
    hospitalDraft = picker.value ? { context, subject: picker.value } : undefined;
    render();
    workspace.querySelector("#hospital-patient")?.focus();
  });
  function showReview(target, keepField = false) {
    const active = document.activeElement;
    const fieldId = keepField && ["hospital-nurse", "hospital-kind", "hospital-instruction", "hospital-contact"]
      .includes(active?.id) ? active.id : "";
    const selection = fieldId && typeof active.selectionStart === "number"
      ? [active.selectionStart, active.selectionEnd, active.selectionDirection] : null;
    render();
    const retained = fieldId && workspace.querySelector("#" + fieldId);
    const element = retained || workspace.querySelector(target);
    const management = element?.closest("#followup-plan-management");
    if (basis && management) management.open = true;
    if (retained) {
      retained.focus({ preventScroll: true });
      if (selection) retained.setSelectionRange(...selection);
    } else {
      element?.focus();
    }
  }
  function invalidate(draft, subject) {
    if (!draft || hospitalDraft !== draft) return;
    hospitalDraft = { context, subject, fields: draft.fields };
    showReview("#" + readButton);
  }
  async function readAppointment(reference = "") {
    const subject = picker.value;
    if (!editing && !subject) {
      picker.focus();
      throw new Error("请先从名册选择患者。");
    }
    const draft = hospitalDraft;
    const scoped = () => hospitalDraft === draft && overview?.actor.id === owner &&
      (basis ? visit?.id === basis.visit && String(visit.revision) === basis.revision : !visit);
    const payload = { ...(basis ? { revision: basis.revision } : { subject }),
      choose: "1", ...(reference && { reference }) };
    let result;
    try {
      result = await request(basis ? path + "preview-his" : "/api/hospital/preview", payload);
    } catch (problem) {
      if (scoped() && problem.status === 409) invalidate(draft, subject);
      throw problem;
    }
    if (!scoped()) return;
    hospitalDraft = { context, subject, ...result, fields: draft?.fields || (editing && rebookingEditor?.hospitalFields) };
    showReview(result.slot ? "#hospital-review-title" : "#hospital-choice-title", true);
  }
  const load = button("读取院内预约", "secondary", control => run(control, () => readAppointment(current?.reference)),
    { id: readButton });
  const select = h("select", { id: "hospital-kind", name: "kind", required: true },
    overview.templates.map(template => h("option", { value: template.id }, template.title)));
  const fields = current?.fields || {};
  select.value = fields.kind ?? (editing ? visit.kind : "check-appointment");
  const preview = current?.slot && visibleSelection && formNode([
    !editing && nurseField("hospital-nurse", fields.nurse),
    current.reference_changed && h("label", { class: "hospital-reference-confirm" },
      h("input", { type: "checkbox", name: "confirmed_reference", required: true, value: current.reference }),
      "我已在院内核对，这条预约属于本次随访"),
    h("div", { class: "pilot-field" }, h("label", { for: "hospital-kind" }, "准备事项"), select),
    field("instruction", "给患者的准备说明", fields.instruction ?? "",
      { id: "hospital-instruction", tag: "textarea", maxlength: 1000, rows: 3,
        placeholder: editing ? "核对这次新安排后，写下患者要做的事。" : "例如：请带上出院小结。" }),
    field("contact", "随访电话与接听时段", fields.contact ?? (editing ? visit.contact : ""),
      { id: "hospital-contact", maxlength: 240 }),
    editing && rebookingAttachField(currentDoctorRebooking()),
  ], basis ? (basis.withdrawn ? "确认并恢复患者安排" : "确认并更新患者安排")
    : overview.actor.role === "doctor" ? "签署并交给护士" : "确认并生成患者邀请", async values => {
    const { attach_rebooking, ...valuesToSign } = values;
    const payload = { ...valuesToSign, fingerprint: current.fingerprint, reference: current.reference };
    const requestSelected = async (endpoint, fieldsToSign) => {
      try {
        return await request(endpoint, fieldsToSign);
      } catch (problem) {
        if (problem.code === "appointment_choice_changed") invalidate(current, current.subject);
        throw problem;
      }
    };
    if (basis) {
      const update = { ...payload, revision: basis.revision, was_withdrawn: basis.withdrawn ? "1" : "0",
        ...(basis.recovery && { recovery_basis: basis.recovery }) };
      if (attach_rebooking) return signPlanWithRebooking(
        path + "refresh-his", update, attach_rebooking, () => invalidate(current, current.subject));
      await requestSelected(path + "refresh-his", update);
      hospitalDraft = undefined;
      await loadVisit(basis.visit);
    } else {
      const fingerprint = JSON.stringify([payload, current.subject]);
      if (publishAttempt?.fingerprint !== fingerprint) publishAttempt = { fingerprint, id: crypto.randomUUID() };
      const uncertain = () => errorMessage(0, { error: "暂时无法确认签发结果。请保留填写内容，重试本次签发。" });
      const result = await requestSelected("/api/hospital/publish", {
        ...payload, subject: current.subject, request_id: publishAttempt.id,
      }).catch(problem => { throw problem.status ? problem : uncertain(); });
      if (!opaqueId.test(result?.id)) throw uncertain();
      await issueInvitation(result);
    }
  });
  if (preview) {
    const saveFields = () => {
      const values = new FormData(preview);
      values.delete("confirmed_reference");
      values.delete("attach_rebooking");
      current.fields = Object.fromEntries(values);
    };
    preview.addEventListener("input", saveFields);
    preview.addEventListener("change", saveFields);
  }
  const selectedAppointment = current?.choices?.find(item => item.reference === current.reference);
  const alternativeAppointments = (current?.choices || []).filter(item => item.reference !== current.reference);
  const previousSlotChanged = preview && current.previous_slot && ["day", "time", "place"]
    .some(key => current.previous_slot[key] !== current.slot[key]);
  const previousAppointment = () => current.previous_slot && h("details", { class: "pilot-later" },
    h("summary", {}, "查看原已签安排"),
    h("p", { class: "helper" }, current.previous_reference), slotDetails(current.previous_slot, false));
  const chooseAppointment = visibleSelection && alternativeAppointments.length > 0 && formNode([
    h("fieldset", { class: "hospital-choices" },
      h("legend", {}, "本次随访对应哪条预约"),
      alternativeAppointments.map(item => h("label", { class: "hospital-choice" },
        h("input", { type: "radio", name: "reference", value: item.reference, required: true }),
        h("span", {},
          h("strong", {}, item.slot.day + " " + item.slot.time + " · " + item.slot.place),
          item.labels.length > 0 && h("span", {}, item.labels.join(" · ")),
          h("span", { class: "helper" }, item.reference))))),
  ], "核对这条预约", fields => readAppointment(fields.reference));
  return h("section", { class: "pilot-his-form" },
    !editing && h("div", { class: "pilot-field" }, h("label", { for: "hospital-patient" }, "随访名册"), picker),
    !editing && !choices.length && h("p", { class: "helper" }, "当前名册为空。可联系院内管理员分配随访患者。"),
    (accessRemoved || (!editing && selected && !visibleSelection)) &&
      h("p", { class: "helper", role: "status" }, "该患者已不在你的随访名册内，请重新选择。"),
    (editing || choices.length > 0) && load,
    chooseAppointment && !preview && h("section", { class: "hospital-preview" },
      h("h3", { id: "hospital-choice-title", tabindex: "-1" }, "选择本次随访的院内预约"),
      basis && h("p", { class: "helper" }, "原预约当前无法核实。请在院内核对替代安排。"),
      basis && previousAppointment(), chooseAppointment),
    preview && h("section", { class: "hospital-preview" },
      h("h3", { id: "hospital-review-title", tabindex: "-1" }, "核对即将发给患者的安排"),
      current.reference_changed && h("div", { class: "hospital-reference-review" },
        h("p", { class: "helper" }, "院内预约编号有变化。请在院内系统核对候选预约与本次随访的关系。"),
        previousAppointment(),
        h("p", { class: "helper" }, "候选预约 " + current.reference)),
      !current.reference_changed && selectedAppointment && h("p", { class: "hospital-reference-id helper" },
        "院内预约 " + current.reference),
      selectedAppointment?.labels.length > 0 && h("p", { class: "helper" }, selectedAppointment.labels.join(" · ")),
      previousSlotChanged && !current.reference_changed && previousAppointment(),
      chooseAppointment && h("details", { class: "pilot-later" },
        h("summary", {}, "改选院内预约"), chooseAppointment),
      slotDetails(current.slot, false), preview));
}

function planForm(editing = false) {
  const recovery = editing && visit.recovery?.basis;
  const creatingForDoctor = !editing && overview.actor.role === "doctor";
  const draft = editing && teamRole() ? rebookingMemory().paperFields : creatingForDoctor ? paperPlanDraft : null;
  const assignedNurse = overview.nurses.some(item => item.id === draft?.nurse) ? draft.nurse : "";
  const select = h("select", { id: "kind", name: "kind", required: true },
    overview.templates.map(template => h("option", { value: template.id }, template.title)));
  if (editing) select.value = draft?.kind || visit.kind || visit.task?.id || select.value;
  else if (draft?.kind) select.value = draft.kind;
  const form = formNode([
    !editing && field("label", "患者称呼或院内代号", draft?.label || "", { maxlength: 80 }),
    !editing && nurseField("manual-nurse", assignedNurse),
    h("div", { class: "pilot-field" }, h("label", { for: "kind", class: "field-label" }, "准备事项"), select),
    field("appointment", "复诊日期", draft?.appointment ?? (editing ? visit.appointment : ""), { type: "date" }),
    field("instruction", "要给患者的准备说明", draft?.instruction ?? (editing ? visit.instruction : ""), {
      tag: "textarea", maxlength: 1000, rows: 4, placeholder: "填写已经核对的准备事项，使用患者容易理解的语言。",
    }),
    field("provenance", "出处或核对依据", draft?.provenance ?? (editing ? visit.provenance : ""), {
      maxlength: 240, placeholder: "例如复诊预约单、出院说明及其日期",
    }),
    field("contact", "人工联系渠道和接听时段", draft?.contact ?? (editing ? visit.contact : ""), {
      maxlength: 240, placeholder: "例如门诊随访电话、工作日接听时段",
    }),
    editing && rebookingAttachField(currentDoctorRebooking()),
  ], editing ? (visit.withdrawn ? "发布新计划并恢复" : "签发新版")
    : overview.actor.role === "doctor" ? "签署纸质安排并交给护士" : "签发并生成访问码", async values => {
    if (editing) {
      const { attach_rebooking, ...valuesToSign } = values;
      const update = {
        ...valuesToSign, revision: String(visit.revision), was_withdrawn: visit.withdrawn ? "1" : "0",
        ...(recovery && { recovery_basis: recovery }),
      };
      if (attach_rebooking) return signPlanWithRebooking(endpoint("revise"), update, attach_rebooking);
      await request(endpoint("revise"), update);
      if (rebookingEditor) rebookingEditor.paperFields = undefined;
      await loadVisit(visit.id);
    } else {
      const fingerprint = JSON.stringify(values);
      if (publishAttempt?.fingerprint !== fingerprint) {
        publishAttempt = { fingerprint, id: crypto.randomUUID() };
      }
      const result = await request("/api/visits", { ...values, request_id: publishAttempt.id });
      await issueInvitation(result);
      if (creatingForDoctor) paperPlanDraft = undefined;
    }
  });
  if (creatingForDoctor) {
    form.id = "new-paper-plan";
    const saveFields = () => { paperPlanDraft = Object.fromEntries(new FormData(form)); };
    form.addEventListener("input", saveFields);
    form.addEventListener("change", saveFields);
    form.addEventListener("compositionstart", () => { form.dataset.composing = ""; });
    form.addEventListener("compositionend", () => { delete form.dataset.composing; });
  }
  if (editing && teamRole()) form.addEventListener("input", () => {
    const fields = new FormData(form);
    fields.delete("attach_rebooking");
    rebookingMemory().paperFields = Object.fromEntries(fields);
  });
  return form;
}

function endpoint(action) {
  return "/api/visits/" + visit.id + "/" + action;
}

function accessReceipt() {
  if (!/^[A-Za-z0-9_-]{43}$/.test(receipt)) {
    return h("p", { class: "panel pilot-receipt", id: "invite-receipt", tabindex: "-1" }, receipt);
  }
  const url = location.origin + "/preparation#invite=" + receipt;
  const canShowBedside = overview.bedside_qr && bedsideReceipt?.visit === visit.id && bedsideReceipt.revision === visit.revision;
  const copy = h("input", { value: canShowBedside ? "" : url, readonly: true, hidden: canShowBedside, "aria-label": "患者邀请链接" });
  const raw = h("code", { class: "pilot-code" }, canShowBedside ? "" : receipt);
  const details = h("details", { class: "pilot-later" }, h("summary", {}, "查看患者访问码"), raw);
  const status = h("span", { role: "status", class: "helper" });
  const fallback = button("复制患者邀请链接", canShowBedside ? "secondary" : "primary", async () => {
    try {
      await navigator.clipboard.writeText(url);
      status.textContent = "已复制邀请链接。";
    } catch {
      if (fallback.disabled || !copy.isConnected) return;
      copy.value = url;
      copy.hidden = false;
      copy.focus();
      copy.select();
      status.textContent = "请复制选中的链接。";
    }
  });
  const bedside = canShowBedside ? bedsidePanel(bedsideReceipt, open => {
    if (open) {
      details.open = false;
      raw.textContent = copy.value = status.textContent = "";
      copy.hidden = true;
    }
    details.hidden = fallback.disabled = open;
  }) : undefined;
  if (canShowBedside) details.addEventListener("toggle", () => {
    raw.textContent = details.open && !details.hidden ? receipt : "";
  });
  return h("section", { class: "panel pilot-receipt", id: "invite-receipt", tabindex: "-1" },
    h("strong", {}, "患者邀请已生成"),
    h("p", {}, ["unavailable", "changed"].includes(visit.appointment_status)
      ? "请当面或通过核实过身份的渠道把链接给患者。患者可报近况；复诊时间、地点需要另行核对。"
      : "通过核实过身份的联系渠道把链接给患者。患者打开后可直接查看安排。"),
    h("div", { class: "care-actions" }, bedside?.trigger, fallback, status), bedside?.panel, bedside?.status, copy, details);
}

function bedsidePanel(scope, protectFallback) {
  const panel = h("section", { id: "bedside-qr", class: "bedside-qr", hidden: true, "aria-labelledby": "bedside-qr-title" });
  const status = h("p", { role: "status", class: "helper bedside-status" });
  let timer, url;
  function hide({ focus = false, message = "" } = {}) {
    clearInterval(timer);
    panel.hidden = true;
    panel.replaceChildren();
    if (url) URL.revokeObjectURL(url);
    url = undefined;
    trigger.disabled = false;
    trigger.setAttribute("aria-expanded", "false");
    if (closeOpenBedside === hide) closeOpenBedside = undefined;
    protectFallback(false);
    status.textContent = message;
    if (focus && trigger.isConnected) trigger.focus({ preventScroll: true });
  }
  const trigger = button("显示床边扫码入口", "primary", async () => {
    if (busy || activeVisitRead || document.hidden) return;
    closeOpenBedside?.();
    closeOpenBedside = hide;
    protectFallback(true);
    trigger.disabled = true;
    status.textContent = "正在生成扫码入口…";
    const started = performance.now();
    const ready = () => closeOpenBedside === hide && bedsideReceipt === scope && trigger.isConnected && !document.hidden;
    try {
      const packet = await request("/api/visits/" + scope.visit + "/bedside-code", {
        revision: String(scope.revision), invitation: scope.invitation,
      }, {}, followupRequestTimeoutMs);
      if (!ready()) return;
      const seconds = packet.valid_for;
      if (!Number.isInteger(seconds) || seconds < 1 || seconds > 90 || typeof packet.png !== "string"
          || packet.png.length > 20_000 || !packet.png.startsWith("iVBORw0KGgo")) throw errorMessage(0);
      const expires = started + seconds * 1000;
      url = URL.createObjectURL(new Blob([Uint8Array.from(atob(packet.png), letter => letter.charCodeAt(0))],
        { type: "image/png" }));
      const countdown = h("span", { "aria-hidden": "true" });
      const title = h("h3", { id: "bedside-qr-title", tabindex: "-1" }, "请患者用自己的手机相机扫码");
      panel.append(title, h("p", { class: "helper" }, "当面核对身份后展示。入口仅可使用一次，最长保留 90 秒。"),
        h("img", { src: url, width: 192, height: 192, alt: "打开此患者随访的一次性二维码" }),
        h("div", { class: "care-actions" },
          button("收起二维码", "secondary", () => hide({ focus: true })), countdown));
      const update = () => {
        const remaining = Math.ceil((expires - performance.now()) / 1000);
        if (remaining <= 0) hide({ focus: panel.contains(document.activeElement), message: "扫码入口已关闭。可再次显示。" });
        else countdown.textContent = remaining + " 秒";
      };
      panel.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      status.textContent = "";
      title.focus();
      timer = setInterval(update, 500);
      update();
    } catch (problem) {
      if (!ready()) return;
      hide({ focus: true, message: problem.status ? problem.message : "暂时无法显示。可重试，或使用原邀请链接。" });
    }
  }, { "aria-controls": panel.id, "aria-expanded": "false" });
  return { panel, trigger, status };
}

function contactHeading(isPatient) {
  if (!isPatient) return "给患者的随访电话";
  if (!visit.coordinator_active) return "联系随访科室";
  return ("escalated" in visit ? "联系随访护士 · " : "联系随访协调员 · ") + visit.coordinator;
}

function contactFallback() {
  const waiting = !visit.coordinator_active && !visit.stopped && !updates?.planNeedsRefresh;
  const noNumber = !visit.telephone || updates?.planVersionChanged;
  return [
    waiting && "随访人员暂不能在线接收，接班后可继续留言。",
    noNumber && "可查看出院小结上的电话，或通过医院官方总机联系随访科室。",
  ].filter(Boolean).join("");
}

function staleContactNumber({ focused = false } = {}) {
  const contact = workspace.querySelector("#followup-contact");
  if (!contact) return;
  contact.querySelector("#followup-contact-text").textContent = "科室联系方式待核对。";
  const reload = contact.querySelector("#followup-contact-reload");
  if (reload) reload.hidden = false;
  for (const control of workspace.querySelectorAll("[data-followup-phone]")) control.hidden = true;
  const panel = contact.querySelector("#family-contact-panel");
  focused = focused || panel?.contains(document.activeElement);
  if (panel) {
    panel.replaceChildren();
    panel.hidden = true;
  }
  contact.querySelector("#family-contact-toggle")?.setAttribute("aria-expanded", "false");
  if (focused) (reload || contact).focus({ preventScroll: true });
}

function familyContact() {
  const original = visit;
  const revision = original.revision;
  const path = "/api/visits/" + original.id + "/contact-phone?revision=" + revision;
  const panel = h("section", { class: "family-contact-panel", id: "family-contact-panel", hidden: true,
    "aria-labelledby": "family-contact-title" });
  let sequence = 0;
  const current = operation => panel.isConnected && !panel.hidden && original === visit
    && !updates?.planVersionChanged && !updates?.planEnded && !visit.withdrawn && sequence === operation;
  const title = h("h3", { id: "family-contact-title", tabindex: "-1" }, "给家人看的随访电话");
  const status = h("p", { class: "helper", role: "status", tabindex: "-1" });
  const display = h("p", { id: "family-contact-display" });
  const number = h("input", { id: "family-contact-number", type: "tel", inputmode: "none", readonly: true, hidden: true,
    "aria-label": "可转给家人的随访电话号码" });
  const close = button("收起电话号码", "subtle", () => {
    sequence++;
    panel.hidden = true;
    panel.replaceChildren();
    number.value = "";
    display.textContent = "";
    trigger.setAttribute("aria-expanded", "false");
    trigger.focus({ preventScroll: true });
  });
  const show = async (operation, expected = "") => {
    const result = await request(path);
    if (!current(operation)) throw errorMessage(0);
    if (result.revision !== revision || !result.telephone || (expected && result.telephone !== expected)) {
      throw errorMessage(409, { error: "联系方式有更新，请先打开最新随访。" });
    }
    return result.telephone;
  };
  const report = async (problem, operation, description) => {
    if (!current(operation)) return;
    if ([401, 403, 404].includes(problem.status)) {
      staleContactNumber({ focused: document.activeElement === document.body });
      await handleConflict(problem);
    } else if (problem.status === 409) {
      staleContactNumber({ focused: document.activeElement === document.body });
    } else {
      status.textContent = description;
    }
  };
  const copy = button("复制电话号码", "primary", async control => {
    const operation = ++sequence;
    control.disabled = true;
    status.textContent = "正在核对号码。";
    status.focus({ preventScroll: true });
    const verifying = show(operation, number.value);
    let written;
    if (navigator.clipboard?.write && typeof ClipboardItem === "function") {
      const text = verifying.then(value => new Blob([value], { type: "text/plain" }));
      text.catch(() => {});
      try {
        written = navigator.clipboard.write([new ClipboardItem({ "text/plain": text })]).then(() => true, () => false);
      } catch {
        written = Promise.resolve(false);
      }
    }
    try {
      await verifying;
      if (!current(operation)) return;
      if (written && await written) {
        if (current(operation)) status.textContent = "已复制电话号码。";
      } else if (current(operation)) {
        display.hidden = true;
        number.hidden = false;
        number.focus();
        number.select();
        status.textContent = "已选中电话号码，可以在这里手动复制。";
      }
    } catch (problem) {
      await report(problem, operation, "暂时无法核对号码。这次没有复制，可以重试。");
    } finally {
      if (current(operation)) control.disabled = false;
    }
  });
  const retry = button("重新核对电话号码", "secondary", () => { void open(); });
  async function open() {
    const operation = ++sequence;
    panel.replaceChildren(title, status, h("div", { class: "care-actions" }, close));
    panel.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    status.textContent = "正在核对本次随访的电话。";
    title.focus();
    number.value = "";
    try {
      const verified = await show(operation);
      if (!current(operation)) return;
      number.value = verified;
      number.hidden = true;
      display.textContent = verified;
      display.hidden = false;
      status.textContent = "来自本次随访安排。";
      copy.disabled = false;
      const focused = document.activeElement === title;
      panel.replaceChildren(title, status, display, number, h("div", { class: "care-actions" }, copy, close));
      if (focused) title.focus({ preventScroll: true });
    } catch (problem) {
      await report(problem, operation, "暂时无法读取电话号码，可以重新核对。");
      if (current(operation)) panel.replaceChildren(title, status, h("div", { class: "care-actions" }, retry, close));
    }
  }
  const trigger = button("给家人看联系方式", "subtle", () => {
    if (panel.hidden) void open();
    else close.click();
  }, { id: "family-contact-toggle", "aria-expanded": "false", "aria-controls": panel.id, "data-followup-phone": "",
    hidden: !!updates?.planVersionChanged || !!updates?.planEnded || !!visit.withdrawn });
  return [trigger, panel];
}


function patientCallbackContactSettings() {
  const scope = patientPlanContext({ trackAction: false });
  const route = "/api/visits/" + scope.id + "/callback-contact";
  if (callbackNumberEditor?.visit !== scope.id || callbackNumberEditor?.actor !== scope.actor) {
    callbackNumberEditor = { visit: scope.id, actor: scope.actor, revision: scope.revision, number: "", consent: false };
  }
  const state = callbackNumberEditor;
  if (state.revision !== scope.revision) {
    Object.assign(state, { revision: scope.revision, info: undefined, attempt: undefined, consent: false });
  }
  const status = h("p", { class: "helper", role: "status", tabindex: "-1" });
  const body = h("div", {});
  const section = h("details", { class: "pilot-later callback-contact-settings", open: state.open },
    h("summary", {}, "我的回访号码"),
    h("p", { class: "helper" }, "自愿填写。负责本次随访的护士可在处理回访时使用。保存后最多保留 30 天，可随时撤回。"),
    status, body);
  let reading = false;
  const current = () => section.isConnected && callbackNumberEditor === state && overview?.actor.id === scope.actor && visit?.id === scope.id;
  const active = () => current() && section.open;
  const pendingText = () => state.attempt?.action === "revoke" ? "撤回结果待确认。连接恢复后可核对本次登记。"
    : "保存结果待确认。连接恢复后可核对本次登记。";

  function paint() {
    const info = state.info;
    if (!active() || !info) return;
    const displayed = info.ending && h("p", {},
      h("span", { class: "callback-number-confirmation" }, state.attempt ? "上次确认尾号 " : "已保存尾号 "),
      h("strong", {}, info.ending), " · 有效至 ", when.format(new Date(info.expires_at)));
    const editable = info.can_save && scope.current();
    const form = editable && formNode([
      field("number", info.ending ? "更换回访号码" : "可接听回访的号码", state.number, {
        id: "patient-callback-number", type: "tel", inputmode: "tel", maxlength: 30, autocomplete: "off",
        readonly: !!state.attempt,
      }),
      h("label", { class: "checklist-item callback-contact-consent" },
        h("input", { type: "checkbox", name: "consent", value: "1", required: true,
          checked: state.consent, disabled: !!state.attempt }),
        "我同意本次随访护士使用这个号码回拨"),
    ], "保存回访号码", values => update("save", values));
    if (form) {
      form.querySelector("button[type=submit]").disabled = reading || !!state.attempt;
      form.addEventListener("input", () => {
        state.number = form.elements.number.value;
        state.consent = form.elements.consent.checked;
      });
    }
    body.replaceChildren(...[displayed, form, state.attempt
      ? button("核对本次登记", "secondary", control => run(control, () => update(state.attempt?.action, {})))
      : info.ending && button("撤回回访号码", "subtle", control => run(control, () => update("revoke", {})), { disabled: reading }),
    ].filter(Boolean));
  }

  async function read() {
    if (reading || !active()) return;
    if (state.attempt) {
      status.textContent = pendingText();
      paint();
      return;
    }
    reading = true;
    status.textContent = "正在核对回访号码…";
    if (state.info) paint();
    try {
      const result = await request(route, undefined, {}, followupRequestTimeoutMs);
      if (!current()) return;
      if (!Number.isInteger(result?.generation) || typeof result.can_save !== "boolean") throw errorMessage(0);
      state.info = result;
      reading = false;
      status.textContent = !result.can_save && !result.ending ? "当前随访暂不能保存回访号码。" : "";
      paint();
    } catch (problem) {
      if (!current()) return;
      if ([401, 404].includes(problem.status)) {
        await handleConflict(problem);
        return;
      }
      status.textContent = "暂时无法读取回访号码。";
      body.replaceChildren(button("重新核对回访号码", "secondary", () => void read()));
    } finally {
      reading = false;
    }
  }

  async function update(action, values) {
    if (!active() || reading || !state.info || !action) return;
    if (action === "save" && !state.attempt && !scope.current()) {
      status.textContent = "安排已更新。请更新计划后再保存回访号码。";
      status.focus({ preventScroll: true });
      return;
    }
    if (!state.attempt) {
      if (action === "save") {
        state.number = values.number;
        state.consent = values.consent === "1";
      }
      state.attempt = { revision: String(scope.revision), generation: String(state.info.generation), action,
        ...values, request_id: crypto.randomUUID() };
    }
    const attempt = state.attempt;
    const previous = body.querySelector(".callback-number-confirmation");
    if (previous) previous.textContent = "上次确认尾号 ";
    status.textContent = action === "save" ? "正在保存回访号码…" : "正在撤回回访号码…";
    try {
      const result = await request(route, attempt, {}, followupRequestTimeoutMs);
      if (!current()) return;
      if (result?.generation !== Number(attempt.generation) + 1 || typeof result.can_save !== "boolean") throw errorMessage(0);
      if (action === "save" && !/^[0-9]{4}$/.test(result.ending || "")) throw errorMessage(0);
      state.info = result;
      state.attempt = undefined;
      state.number = "";
      state.consent = false;
      paint();
      status.textContent = action === "save" ? "回访号码已保存。" : "回访号码已撤回。";
    } catch (problem) {
      if (!current()) return;
      if (problem.status === 409) {
        state.attempt = undefined;
        state.consent = false;
        await read();
        if (!current()) return;
        status.textContent = problem.message;
      } else if (!problem.status || problem.status === 408 || problem.status >= 500) {
        paint();
        status.textContent = pendingText();
      } else {
        state.attempt = undefined;
        paint();
        throw problem;
      }
    }
    if (active()) status.focus({ preventScroll: true });
  }

  section.addEventListener("toggle", () => {
    if (!current()) return;
    state.open = section.open;
    if (section.open) void read();
  });
  return section;
}

function contactBlock(isPatient) {
  const changed = isPatient && !!updates?.planVersionChanged;
  const fallback = isPatient && contactFallback();
  return h("div", { class: "care-outcome pilot-contact", id: "followup-contact", tabindex: "-1" },
    h("strong", { id: "followup-contact-heading" }, contactHeading(isPatient)),
    h("p", { id: "followup-contact-text" }, changed ? "科室联系方式待核对。" : visit.contact),
    isPatient && [
      h("p", { id: "followup-contact-fallback", class: "helper", hidden: !fallback }, fallback),
      h("p", { id: "followup-contact-read-status", role: "status", hidden: true }),
      button("查看最新随访电话", "secondary", async control => {
        let focusRetry = false;
        const contact = control.closest("#followup-contact");
        await run(control, async () => {
          const notice = contact.querySelector("#followup-contact-read-status");
          notice.hidden = true;
          try {
            if (!await loadVisit(visit.id, { preserve: true, returnFocus: contact.id })) return;
            const refreshed = workspace.querySelector("#followup-contact");
            if (refreshed?.contains(document.activeElement)) {
              refreshed.querySelector("[data-followup-phone]:not([hidden])")?.focus();
            }
          } catch (problem) {
            if ([401, 403, 404].includes(problem.status)) throw problem;
            if (!notice.isConnected) return;
            focusRetry = contact.contains(document.activeElement) || document.activeElement === document.body;
            notice.textContent = "暂时无法读取随访电话。可以重试。";
            notice.hidden = false;
          }
        });
        if (focusRetry && control.isConnected) control.focus({ preventScroll: true });
      }, { id: "followup-contact-reload", hidden: !changed }),
    ],
    isPatient && visit.telephone && h("a", { href: "tel:" + visit.telephone, class: "secondary call-care",
      "data-followup-phone": "", hidden: changed }, "现在拨打"),
    isPatient && visit.telephone && familyContact(),
    isPatient && "escalated" in visit && patientCallbackContactSettings());
}

function askStaffButton() {
  return h("span", { id: "followup-ask-action" }, visit.coordinator_active
    ? button("escalated" in visit ? "给随访护士留言" : "请协调员确认", "secondary", () => {
      if (sharing && !draftReply && !questionAttempt) closeQuestion();
      else openQuestion();
    }, { "aria-expanded": String(sharing && !draftReply), disabled: busy })
    : h("a", { href: "#followup-contact", class: "source-link" },
      visit.telephone ? "查看随访电话" : "查看随访联系方式"));
}

function renderQuestion(target, fallback) {
  const expanded = [...workspace.querySelectorAll("#cadence-replies details[open][id]")].map(node => node.id);
  render();
  for (const id of expanded) document.getElementById(id)?.setAttribute("open", "");
  (workspace.querySelector(target) || (fallback && workspace.querySelector(fallback)))?.focus();
}

function openQuestion(reply, detail, placeholder = "") {
  if (busy) return;
  if (questionAttempt) return workspace.querySelector("#question-submit-receipt")?.focus();
  if (visit.task?.status === "waiting") return workspace.querySelector("#patient-waiting-message")?.focus();
  sharing = true;
  if (draftQuestion.trim() && (reply?.id !== draftReply?.id || (detail !== undefined && detail !== draftQuestion))) {
    questionSwitch = { reply, detail, placeholder };
    renderQuestion("#question-switch");
    return;
  }
  if (reply?.id !== draftReply?.id) draftQuestion = "";
  draftReply = reply;
  if (detail !== undefined) draftQuestion = detail;
  questionPrompt = placeholder;
  questionSwitch = undefined;
  renderQuestion("#message");
}

function closeQuestion() {
  if (busy || questionAttempt) return;
  sharing = false;
  questionSwitch = undefined;
  renderQuestion("#followup-ask-action button");
  if (draftReply) {
    focusCadenceReply(draftReply.id);
    document.getElementById("cadence-reply-" + draftReply.id + "-ask")?.focus();
  }
}

function questionSource(reply, anchor) {
  const characters = Array.from(reply.message);
  const long = characters.length > 90;
  return h("div", { class: "question-source", "aria-label": "这条留言关联的医生回复" },
    h("p", { class: "helper" }, "关于 " + reply.author + " 的回复 · ",
      h("time", { datetime: reply.at }, when.format(new Date(reply.at)))),
    long ? [
      h("p", {}, characters.slice(0, 72).join("") + "…"),
      h("details", { class: "pilot-later" }, h("summary", {}, "查看完整原回复"), h("p", {}, reply.message)),
    ] : h("p", {}, reply.message),
    anchor && reviewEvidenceItem(reply, anchor));
}

function askStaffForm() {
  if (!sharing) return null;
  const form = formNode([
    draftReply && questionSource(draftReply),
    questionSwitch && h("div", { id: "question-switch", class: "care-outcome", tabindex: "-1" },
      h("p", {}, "已有未发送的留言。切换会清空这份草稿。"),
      h("div", { class: "care-actions" },
        button("继续原草稿", "secondary", () => {
          if (busy) return;
          questionSwitch = undefined;
          renderQuestion("#message");
        }),
        button("切换并清空原草稿", "subtle", () => {
          if (busy || !questionSwitch) return;
          const { reply, detail, placeholder } = questionSwitch;
          draftQuestion = "";
          openQuestion(reply, detail, placeholder);
        }))),
    field("message", "escalated" in visit ? "想请护士确认什么？" : "想请协调员确认什么？",
      draftQuestion, { tag: "textarea", maxlength: 800, rows: 3, readonly: !!questionAttempt,
        placeholder: questionPrompt || null }),
    button("收起草稿", "subtle", closeQuestion, { disabled: !!questionAttempt }),
    h("p", { class: "helper" }, "急需帮助时，请拨打电话。"),
    h("p", { id: "followup-message-reception", tabindex: "-1", class: "helper", "data-reception-help": "",
      hidden: visit.coordinator_active },
      "这条留言还不能发送。内容会保留在本页，也可以联系科室。"),
  ], "确认发送", values => {
    return submitQuestion(values.message);
  });
  form.elements.namedItem("message").addEventListener("input", event => { draftQuestion = event.target.value; });
  const send = receptionRequired(form.querySelector('button[type="submit"]'));
  send.id = "question-send";
  if (questionAttempt || questionSwitch) send.disabled = true;
  return form;
}

function eventHistory() {
  const events = visit.task.events.filter(event => ["ask", "answer", "withdraw", "finish"].includes(event.action));
  if (!events.length) return null;
  const activeQuestion = visit.task.status === "waiting" ? events.findLastIndex(event => event.action === "ask") : -1;
  const latestAnswer = events.findLastIndex(event => event.action === "answer");
  const titles = { ask: "患者发出问题", answer: "协调员回复", withdraw: "患者撤回求助", finish: "患者确认已办妥" };
  return h("section", { class: "care-conversation", "aria-label": "协助记录" },
    h("h3", {}, "协助记录"),
    events.map((event, index) => h("div", { class: "care-message care-message-" + event.action,
      ...(index === latestAnswer && { id: "question-latest-reply", tabindex: "-1",
        "data-question-reply": questionReplyKey(event) }) },
      h("div", { class: "care-message-meta" },
        h("strong", {}, event.action === "answer" && roleNames[event.actor]
          ? (event.answer_author ? event.answer_author + " · " : "") + roleNames[event.actor] + "回复" : titles[event.action]),
        h("time", { datetime: event.occurred_at }, when.format(new Date(event.occurred_at)))),
      event.detail && h("p", {
        class: event.action === "answer" && overview.actor.role === "patient" ? "signed-message-copy" : null,
      }, event.detail),
      event.detail && event.action === "answer" && overview.actor.role === "patient" && patientReplyAudio(event.detail),
      index === latestAnswer && overview.actor.role === "patient" && updates &&
        h("div", { class: "care-actions reply-actions" }, patientReplyLinks()),
      event.reply_source && questionSource(event.reply_source, teamRole() && (index === activeQuestion
        ? "active-question-" + event.reply_source.id : "question-event-" + visit.revision + "-" + index)),
      event.transfer && h("p", { class: "helper" },
        event.transfer.author + " 于 " + when.format(new Date(event.transfer.at)) + " 转交"))));
}

function rememberQuestionReceipt(attempt) {
  try {
    sessionStorage.setItem(questionReceiptMarkerKey, [attempt.actor, attempt.visit, attempt.requestId].join(":"));
  } catch { /* This page can still check the pending request. */ }
}

function clearQuestionReceiptMarker() {
  try {
    sessionStorage.removeItem(questionReceiptMarkerKey);
  } catch { /* Some browsers restrict tab storage. */ }
}

function restoreQuestionAttempt() {
  if (questionAttempt) return;
  try {
    const [actor, caseId, requestId, extra] = (sessionStorage.getItem(questionReceiptMarkerKey) || "").split(":");
    if (extra === undefined && actor === overview.actor.id && caseId === visit.id && reportRequestId.test(requestId || "")) {
      questionAttempt = { actor, visit: caseId, requestId };
    }
  } catch { /* A restored receipt is optional when tab storage is disabled. */ }
}

function clearQuestionAttempt() {
  questionAttempt = undefined;
  clearQuestionReceiptMarker();
}

function showQuestionReceipt() {
  renderQuestion("#question-submit-receipt");
}

function questionReceipt() {
  const attempt = questionAttempt;
  if (!attempt) return null;
  const checked = attempt.verifiedAt;
  return h("section", { id: "question-submit-receipt", class: "care-outcome", tabindex: "-1",
    "aria-label": "留言发送结果" },
    h("strong", {}, checked ? "这条留言已发送" : attempt.saved ? "留言已保存" : "留言发送结果待确认"),
    checked && h("p", { class: "helper" }, "送达于 ", h("time", { datetime: checked }, when.format(new Date(checked)))),
    attempt.reply && h("p", { class: "helper" }, "关于 " + attempt.reply.author + " 的回复 · ",
      h("time", { datetime: attempt.reply.at }, when.format(new Date(attempt.reply.at)))),
    attempt.checkMessage && h("p", { role: "status" }, attempt.checkMessage),
    !attempt.checkMessage && !checked && h("p", {}, attempt.saved ? "暂时无法读取最新留言。可以重新读取。"
      : attempt.payload ? "可先核对这次留言是否送达。原文和关联回复仍留在本页。"
        : "重载后，本页只保留核对编号。可以核对是否送达，或继续当前随访。"),
    !attempt.saved && attempt.payload && (visit.stopped || visit.task?.status === "waiting") &&
      h("details", { class: "pilot-later" }, h("summary", {}, "查看本页待确认的留言"), h("p", {}, attempt.payload.detail)),
    h("div", { class: "care-actions" },
      attempt.saved ? button(checked ? "查看当前留言进度" : "重新读取留言", "secondary", control =>
        run(control, () => refreshAfterQuestion(attempt)))
        : [button("核对这次留言", "secondary", control => run(control, () => checkQuestionReceipt(attempt))),
          attempt.payload && button("重试原留言", "subtle", control => run(control, () => sendQuestion(attempt))),
          !attempt.payload && button("继续当前随访", "subtle", () => {
            if (busy || questionAttempt !== attempt) return;
            clearQuestionAttempt();
            renderQuestion(visit.task?.status === "waiting" ? "#patient-waiting-message" : "#followup-ask-action button", "#visit-title");
          })]));
}

async function checkQuestionReceipt(attempt) {
  const params = new URLSearchParams({ request_id: attempt.requestId });
  const current = () => questionAttempt === attempt && overview?.actor.id === attempt.actor && visit?.id === attempt.visit;
  try {
    const receipt = await request("/api/visits/" + attempt.visit + "/question-receipt?" + params, undefined, {}, followupRequestTimeoutMs);
    if (!current()) return;
    if (receipt?.saved === true && Number.isFinite(Date.parse(receipt.at))) {
      markQuestionSaved(attempt);
      attempt.verifiedAt = receipt.at;
    } else if (receipt?.saved === false) {
      attempt.checkMessage = "暂未查到这次留言。可以稍后再核对。";
    } else {
      attempt.checkMessage = "暂时无法核对这次留言。可以再试。";
    }
  } catch (problem) {
    if (!current()) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
    attempt.checkMessage = "暂时无法核对这次留言。可以再试。";
  }
  if (current()) showQuestionReceipt();
}

async function submitQuestion(detail) {
  if (questionAttempt || questionSwitch) return;
  draftQuestion = detail;
  const payload = { action: "ask", detail, revision: String(visit.revision), version: String(visit.task.version),
    request_id: crypto.randomUUID(), ...(draftReply && { reply_id: draftReply.id }) };
  questionAttempt = { actor: overview.actor.id, visit: visit.id, requestId: payload.request_id,
    path: endpoint("action"), payload, reply: draftReply };
  rememberQuestionReceipt(questionAttempt);
  await sendQuestion(questionAttempt);
}

function markQuestionSaved(attempt) {
  attempt.saved = true;
  attempt.checkMessage = "";
  draftQuestion = "";
  questionPrompt = "";
  draftReply = questionSwitch = undefined;
  sharing = false;
  urgent = null;
}

async function sendQuestion(attempt) {
  let result;
  try {
    result = await request(attempt.path, attempt.payload, {}, followupRequestTimeoutMs);
  } catch (problem) {
    if (questionAttempt !== attempt) return;
    if (problem.code === "followup_unavailable" && updates) {
      clearQuestionAttempt();
      showFollowupUnavailable("#followup-message-reception");
      return;
    }
    if (problem.status === 401) throw problem;
    if (problem.status >= 400 && problem.status < 500 && ![408, 429].includes(problem.status)) {
      clearQuestionAttempt();
      renderQuestion("#message");
      throw problem;
    }
    showQuestionReceipt();
    return;
  }
  if (questionAttempt !== attempt) return;
  if (result?.notice) {
    clearQuestionAttempt();
    urgent = result.notice;
    renderQuestion("#urgent-result");
    return;
  }
  if (result?.saved !== true) {
    showQuestionReceipt();
    return;
  }
  markQuestionSaved(attempt);
  await refreshAfterQuestion(attempt);
}

async function refreshAfterQuestion(attempt) {
  try {
    if (!await loadVisit(attempt.visit, { preserve: true }) || questionAttempt !== attempt) return;
    clearQuestionAttempt();
    renderQuestion(visit.task?.status === "waiting" && !visit.stopped ? "#patient-waiting-message" : "#visit-title");
  } catch (problem) {
    if ([401, 404].includes(problem.status)) throw problem;
    if (questionAttempt === attempt) showQuestionReceipt();
  }
}

async function advance(action, detail = "", focus) {
  const version = String(visit.task.version);
  const revision = String(visit.revision);
  const serialized = JSON.stringify([visit.id, revision, version, action, detail]);
  if (actionAttempt?.fingerprint !== serialized) actionAttempt = { fingerprint: serialized, id: crypto.randomUUID() };
  let result;
  try {
    result = await request(endpoint("action"), {
      action, detail, revision, version, request_id: actionAttempt.id,
    });
  } catch (problem) {
    if (problem.code !== "followup_unavailable" || !updates) throw problem;
    showFollowupUnavailable("#followup-message-reception");
    return;
  }
  if (result.notice) {
    urgent = result.notice;
    render();
    workspace.querySelector("#urgent-result")?.focus();
    return;
  }
  urgent = null;
  await loadVisit(visit.id, { preserve: true });
  actionAttempt = undefined;
  workspace.querySelector(focus || "#visit-title")?.focus();
}

function actionButton(label, style, action, detail = "") {
  return button(label, style, control => run(control, () => advance(action, detail)));
}

function patientWaitingMessage() {
  return visit.escalated
    ? (visit.doctor_available ? "护士已转给负责医生。" : "留言正在等待院内交接。")
    : !visit.coordinator_active ? "留言已保存，随访人员目前无法接收。"
      : "已发送给" + visit.coordinator + "。回复会回到这里。";
}

function responseWindowLabel(window) {
  return window && window.days !== "unset"
    ? (window.days === "daily" ? "每天 " : "周一至周五 ") + window.opens + "–" + window.closes + "（北京时间）"
    : "";
}

function patientResponseWindow() {
  const label = responseWindowLabel(visit.response_window);
  return h("p", { class: "helper", "data-patient-response-hours": "", hidden: !!updates?.planNeedsRefresh },
    h("span", {}, label ? "科室约定的处理时段为 " + label + "。" : "科室尚未约定处理时段。"),
    " ", h("a", { href: "#followup-contact", class: "source-link" },
      label ? "逾时联系随访科室" : "查看随访联系方式"));
}

function refreshPatientResponseHours(hours, revision) {
  const stale = !!updates.planNeedsRefresh;
  if (!stale && (!hours || revision !== visit.revision || hours.version <= (visit.response_window?.version ?? -1))) return;
  if (!stale) visit.response_window = hours;
  const fresh = patientResponseWindow();
  for (const notice of workspace.querySelectorAll("[data-patient-response-hours]")) {
    if (stale && notice.contains(document.activeElement)) workspace.querySelector("#followup-contact")?.focus({ preventScroll: true });
    notice.hidden = stale;
    notice.querySelector("span").textContent = fresh.querySelector("span").textContent;
    notice.querySelector("a").textContent = fresh.querySelector("a").textContent;
  }
}

function patientTask() {
  const task = visit.task;
  if (task.status === "done") return h("div", { class: "care-outcome" },
    h("strong", {}, "已保存你确认的准备结果。"),
    actionButton("重新打开准备", "subtle", "resume"),
    "escalated" in visit && [askStaffButton(), askStaffForm()]);
  if (task.status === "waiting") return h("div", { class: "care-outcome" },
    h("strong", { id: "patient-waiting-message", tabindex: "-1" }, patientWaitingMessage()),
    visit.inbox ? patientResponseWindow() : h("p", { class: "helper" }, "需要更快确认时，请用本页的人工联系渠道。"),
    actionButton("撤回求助", "subtle", "withdraw"));
  if (["checking", "changed", "unavailable"].includes(visit.appointment_status)) {
    return [h("div", { class: "care-actions" }, askStaffButton()), askStaffForm()];
  }
  if (task.status === "later") return h("div", { class: "care-outcome" },
    h("strong", {}, "在 " + task.review_on + " 继续准备。"),
    h("p", { class: "helper" }, "打开页面时会重新显示待准备。预约时间照常。"),
    actionButton("现在继续", "primary", "resume"),
    "escalated" in visit && [askStaffButton(), askStaffForm()]);
  return [
    h("fieldset", { class: "care-checklist" }, h("legend", {}, "我的准备进度"),
      task.checklist.map(item => {
        const id = "check-" + item.id;
        const input = h("input", { type: "checkbox", id, checked: item.checked });
        input.addEventListener("change", () => {
          const checked = input.checked;
          input.checked = item.checked;
          void run(input, () => advance(checked ? "check" : "uncheck", item.id, "#" + id));
        });
        return h("label", { class: "care-check" }, input, h("span", {}, item.label));
      })),
    h("div", { class: "care-actions" },
      actionButton("我已办妥", "primary", "finish"),
      askStaffButton()),
    task.status === "open" && !!visit.review_options.length && h("details", { class: "pilot-later" },
      h("summary", {}, "晚一点继续"),
      h("div", { class: "care-actions" }, visit.review_options.map(day =>
        actionButton(day + " 继续", "subtle", "later", day)))),
    askStaffForm(),
  ];
}

function openRebooking() {
  const detail = workspace.querySelector("#rebooking-details");
  if (detail && !detail.open) detail.open = true;
  if (detail) rebookingMemory().open = true;
  (workspace.querySelector("#rebooking-title") || detail?.querySelector("summary"))?.focus();
}

function rebookingMemory() {
  const scope = [overview.actor.id, visit.id, visit.reply_draft_scope].join("/");
  if (rebookingEditor?.scope !== scope) rebookingEditor = { scope, availability: "", reason: "", note: "" };
  return rebookingEditor;
}

function rebookingText(entry, stopped, patient) {
  if (entry.phase === "signed") {
    if (!stopped && entry.signed_revision === visit.revision && visit.appointment_status === "current") {
      return "医院已确认新的复诊安排。";
    }
    if (!stopped && entry.signed_revision === visit.revision && visit.appointment_status === "staff") {
      return "医护已签发新的纸质安排。";
    }
    return "改约安排已签发。请以本次复诊卡核实的时间和地点为准。";
  }
  if (entry.phase === "closed") return "本次申请已结束，未改约。";
  if (entry.phase === "withdrawn") return "已撤回这份申请。";
  if (stopped) return patient ? "原随访已撤下。可撤回申请或联系随访科室。" : "原随访已撤下，这份申请还未结束。";
  if (!entry.managed) return patient ? "申请已保存，等待随访团队接手。" : "申请尚未结清，目前待确认接手人。";
  return entry.phase === "doctor" ? "已转给负责医生核对。尚未确认新时间。"
    : "申请已收到，等待随访护士核对。尚未确认新时间。";
}

function rebookingReceiptText(entry) {
  if (!entry?.recorded_at || !entry.author) return null;
  return h("p", { class: "helper" }, entry.author + " · " + when.format(new Date(entry.recorded_at)));
}

function refreshRebookingAuthority() {
  const status = workspace.querySelector("#rebooking-receipt");
  if (status && visit.rebooking?.request?.phase === "signed") {
    status.textContent = rebookingText(visit.rebooking.request, visit.rebooking.stopped, true);
  }
}

function rebookingPanel() {
  const state = visit.rebooking;
  const patient = overview.actor.role === "patient";
  const editor = rebookingMemory();
  const entry = state?.request;
  if (!state || (!patient && !entry)) return h("div", { id: "rebooking-panel", hidden: true });
  const waiting = entry && ["nurse", "doctor"].includes(entry.phase);
  const patientCaption = { signed: "查看改约结果", closed: "本次未改约 · 查看说明", withdrawn: "改约申请已撤回" };
  const titleText = patient ? (entry ? patientCaption[entry.phase] || "复诊改约申请" : "申请更改复诊时间") : "复诊改约申请";
  const readOnly = !!editor.pending || !!editor.signature;
  const text = entry && rebookingText(entry, state.stopped, patient);
  const manages = waiting && !!entry.basis && !readOnly;
  const action = (kind, note = "") => {
    const payload = { request: entry.id, action: kind, attempt: crypto.randomUUID(), basis: entry.basis, note };
    return sendRebooking(editor, { path: endpoint("rebooking/manage"), payload, expected: entry.id });
  };
  const offer = patient && !waiting && !state.stopped;
  const mobileRequest = offer && formNode([
    h("p", { class: "helper" }, "告诉随访团队你方便到院的时间。新时间以医院确认为准。"),
    field("availability", "方便到院的时间（可选）", editor.availability, {
      id: "rebooking-availability", required: false, readonly: readOnly, maxlength: 180, placeholder: "例如周四上午、周五下午",
    }),
    field("reason", "想说明的情况（可选）", editor.reason, {
      id: "rebooking-reason", tag: "textarea", required: false, readonly: readOnly, maxlength: 280, rows: 2,
    }),
    !state.can_submit && !readOnly && h("p", { class: "helper" }, "当前没有可接收的随访护士。可先查看科室联系方式。"),
  ], "发送改约申请", async fields => {
    const availability = fields.availability.trim();
    const reason = fields.reason.trim();
    if (!availability && !reason) {
      editor.message = "请至少写下方便到院的时间或需要说明的情况。";
      refreshRebookingPanel({ focus: "rebooking-message" });
      return;
    }
    const request_id = crypto.randomUUID();
    await sendRebooking(editor, { path: endpoint("rebooking"), expected: request_id.replaceAll("-", ""),
      payload: { availability, reason, revision: String(state.revision), request_id } });
  });
  if (mobileRequest) {
    mobileRequest.querySelector("button[type=submit]").disabled = !state.can_submit || readOnly;
    mobileRequest.addEventListener("input", event => {
      if (event.target.name === "availability") editor.availability = event.target.value;
      if (event.target.name === "reason") editor.reason = event.target.value;
    });
  }
  const canClose = manages && overview.actor.role === "doctor" && (entry.phase === "doctor" || state.stopped);
  const note = canClose && formNode([
    field("note", "给患者的说明", editor.note, { id: "rebooking-close-note", tag: "textarea", maxlength: 280, rows: 2,
      placeholder: "例如可通过哪个窗口继续核对。" }),
  ], "确认结束申请", fields => action("close", fields.note));
  if (note) note.addEventListener("input", event => { editor.note = event.target.value; });
  const body = h("div", { class: "rebooking-body" },
    text && h("p", { class: "rebooking-status", id: "rebooking-receipt", tabindex: "-1" }, text),
    text && h("p", { class: "helper" }, "申请时间 " + when.format(new Date(entry.requested_at))),
    rebookingReceiptText(entry),
    !patient && entry?.original_day && h("p", { class: "helper" }, "提出申请时的复诊日期 " + entry.original_day),
    entry && (entry.availability || entry.reason) && h("dl", { class: "rebooking-facts" },
      entry.availability && h("div", {}, h("dt", {}, "方便到院的时间"), h("dd", {}, entry.availability)),
      entry.reason && h("div", {}, h("dt", {}, "患者说明"), h("dd", {}, entry.reason))),
    entry?.note && h("p", { class: "record-text" }, entry.note),
    !patient && entry?.assigned_to && h("p", { class: "helper" }, "当前跟进人 " + entry.assigned_to),
    overview.actor.role === "nurse" && entry?.phase === "nurse" && entry.managed && !entry.basis &&
      h("p", { class: "helper" }, "目前没有可接手的医生。请从医院终端核对分配。"),
    editor.message && h("p", { class: "care-outcome", role: "status", id: "rebooking-message", tabindex: "-1" }, editor.message),
    editor.pending && button(editor.pending.receipt ? "重新读取申请状态" : "核对本次提交", "secondary", control =>
      run(control, () => sendRebooking(editor, editor.pending))),
    editor.signature && button(editor.signature.receipt ? "重新读取签发后的安排" : "核对本次改约签署", "secondary", control =>
      run(control, () => sendRebookingSignature(editor, editor.signature))),
    manages && patient && button("撤回这次申请", "subtle", control => {
      if (window.confirm("要撤回这次改约申请吗？")) void run(control, () => action("withdraw"));
    }),
    manages && !patient && entry.phase === "nurse" &&
      button("转给负责医生核对", "primary", control => run(control, () => action("forward"))),
    canClose && [
      entry.phase === "doctor" && button(
        visit.hospital_bound ? "核对院内新安排" : "核对已确认的纸质安排", "primary", openRebookingPlan),
      h("details", { class: "pilot-later" }, h("summary", {}, "这次无法改约"), note),
    ],
    mobileRequest,
    patient && h("a", { href: "#followup-contact", class: "source-link" }, "查看随访科室联系方式"));
  return h("div", { id: "rebooking-panel", class: "rebooking-surface" },
    patient ? h("details", { id: "rebooking-details", open: editor.open || waiting || readOnly },
      h("summary", {}, icon("clock"), titleText),
      h("h2", { id: "rebooking-title", class: "visually-hidden", tabindex: "-1" }, titleText), body)
      : h("section", { "aria-labelledby": "rebooking-title" }, h("h3", { id: "rebooking-title", tabindex: "-1" }, titleText), body));
}

function refreshRebookingPanel({ focus = "", preserveFocus = false } = {}) {
  const panel = workspace.querySelector("#rebooking-panel");
  if (!panel || !visit) return;
  const active = document.activeElement;
  if (preserveFocus && panel.contains(active) && active.matches("input,textarea")) {
    active.addEventListener("blur", () => queueMicrotask(() => refreshRebookingPanel({ preserveFocus: true })), { once: true });
    return;
  }
  if (panel.querySelector("#rebooking-details[open]")) rebookingMemory().open = true;
  panel.replaceWith(rebookingPanel());
  const activeRequest = currentDoctorRebooking();
  for (const attachment of workspace.querySelectorAll("[data-rebooking-attach]")) {
    if (attachment.dataset.rebookingAttach !== attachmentKey(activeRequest)) {
      attachment.replaceWith(rebookingAttachField(activeRequest));
    }
  }
  lockRebookingPlan();
  if (focus) workspace.querySelector("#" + focus)?.focus();
}

function openRebookingPlan() {
  const management = workspace.querySelector("#followup-plan-management");
  if (!management) return;
  management.open = true;
  (management.querySelector("#rebooking-attach") || management.querySelector("#rebooking-load-hospital")
    || management.querySelector("summary"))?.focus();
}

function attachmentKey(entry) {
  return entry ? entry.id + ":" + entry.basis : "";
}

function rebookingAttachField(entry) {
  return h("div", { "data-rebooking-attach": attachmentKey(entry), hidden: !entry },
    entry && h("label", { class: "hospital-reference-confirm" },
      h("input", { id: "rebooking-attach", type: "checkbox", name: "attach_rebooking", value: attachmentKey(entry) }),
      "用这份安排完成患者的改约申请"));
}

function currentDoctorRebooking() {
  const entry = visit?.rebooking?.request;
  return overview.actor.role === "doctor" && entry?.phase === "doctor" && entry.basis ? entry : null;
}

function lockRebookingPlan() {
  const locked = !!rebookingEditor?.signature;
  const management = workspace.querySelector("#followup-plan-management");
  for (const control of management?.querySelectorAll("input, textarea, select, button") || []) {
    if (locked && !control.disabled) {
      control.dataset.rebookingLocked = "";
      control.disabled = true;
    } else if (!locked && control.hasAttribute("data-rebooking-locked")) {
      delete control.dataset.rebookingLocked;
      control.disabled = false;
    }
  }
}

async function sendRebooking(editor, pending) {
  if (!pending || rebookingEditor !== editor) return;
  editor.pending = pending;
  editor.message = "正在核对这次提交。";
  refreshRebookingPanel({ focus: "rebooking-message" });
  const stillHere = () => workspace.querySelector("#rebooking-panel")?.contains(document.activeElement);
  try {
    if (!pending.receipt) {
      const receipt = await request(pending.path, pending.payload);
      if (receipt.request !== pending.expected || !receipt.at) throw errorMessage(0);
      pending.receipt = receipt;
    }
    const current = await request(endpoint("cadence"));
    if (rebookingEditor !== editor) return;
    if (!current.rebooking) throw errorMessage(0);
    visit.rebooking = current.rebooking;
    editor.pending = undefined;
    editor.message = "";
    editor.open = true;
    if (!pending.payload.action) editor.availability = editor.reason = "";
    if (pending.payload.action === "close") editor.note = "";
    refreshRebookingPanel({ focus: stillHere() ? "rebooking-receipt" : "" });
  } catch (problem) {
    if (rebookingEditor !== editor) return;
    if (problem.status === 401 || problem.status === 404) {
      await handleConflict(problem);
      return;
    }
    const definitive = !pending.receipt && problem.status >= 400 && problem.status < 500;
    if (definitive) {
      editor.pending = undefined;
      const current = await request(endpoint("cadence")).catch(() => null);
      if (rebookingEditor !== editor) return;
      if (current?.rebooking?.revision === visit.revision) visit.rebooking = current.rebooking;
    }
    editor.message = pending.receipt ? "本次提交已保存，最新状态暂未读到。"
      : definitive ? problem.message : "暂时无法确认是否送达。已保留填写内容，可核对本次提交。";
    refreshRebookingPanel({ focus: stillHere() ? "rebooking-message" : "" });
  }
}

async function signPlanWithRebooking(path, fields, attachment, onChoiceChanged) {
  const [entry, basis] = attachment.split(":");
  const editor = rebookingMemory();
  const { kind, instruction, contact, appointment, provenance } = fields;
  if (path.endsWith("/revise")) editor.paperFields = { kind, instruction, contact, appointment, provenance };
  else editor.hospitalFields = { kind, instruction, contact };
  const intent = { path, onChoiceChanged, payload: { ...fields, rebooking: entry, rebooking_basis: basis,
    rebooking_attempt: crypto.randomUUID().replaceAll("-", "") } };
  await sendRebookingSignature(editor, intent);
}

async function sendRebookingSignature(editor, intent) {
  if (!intent || rebookingEditor !== editor) return;
  const caseId = visit.id;
  editor.signature = intent;
  editor.message = "正在核对本次改约的签署。";
  refreshRebookingPanel();
  lockRebookingPlan();
  try {
    if (!intent.receipt) {
      const response = await request(intent.path, intent.payload);
      if (response.rebooking?.request !== intent.payload.rebooking || !Number.isInteger(response.rebooking.revision)) {
        throw errorMessage(0);
      }
      intent.receipt = response.rebooking;
    }
    if (rebookingEditor !== editor) return;
    hospitalDraft = undefined;
    editor.hospitalFields = editor.paperFields = undefined;
    if (!await loadVisit(caseId, { preserve: true })) throw errorMessage(0);
    if (rebookingEditor !== editor) return;
    editor.signature = undefined;
    editor.message = "";
    refreshRebookingPanel({ focus: "rebooking-receipt" });
  } catch (problem) {
    if (rebookingEditor !== editor) return;
    if (problem.status === 401 || problem.status === 404) {
      await handleConflict(problem);
      return;
    }
    if (intent.receipt) {
      editor.message = "本次改约已签发，最新安排暂未读到。";
    } else if (problem.status >= 400 && problem.status < 500) {
      editor.signature = undefined;
      editor.message = problem.message;
      if (problem.code === "appointment_choice_changed") intent.onChoiceChanged?.();
      if (problem.status === 409) {
        const current = await request(endpoint("cadence")).catch(() => null);
        const currentRequest = current?.rebooking?.request;
        if (rebookingEditor === editor && current?.rebooking && (current.rebooking.revision !== visit.revision
            || currentRequest?.basis !== intent.payload.rebooking_basis)) {
          await loadVisit(caseId, { preserve: true }).catch(() => false);
        }
      }
    } else {
      editor.message = "暂时无法确认签署结果。可以使用原请求核对本次改约签署。";
    }
    refreshRebookingPanel({ focus: "rebooking-message" });
  } finally {
    lockRebookingPlan();
  }
}


function responseWindowSettings() {
  const saved = visit.response_window;
  const payload = { revision: String(visit.revision), version: String(saved?.version || 0),
    assignment: visit.reply_draft_scope };
  const id = "followup-response-window";
  const status = h("p", { class: "helper", role: "status", tabindex: "-1" },
    responseWindowLabel(saved) || "尚未约定处理时段。");
  const form = formNode([
    selector("days", "哪些天处理随访", [["unset", "未约定"], ["weekdays", "周一至周五"], ["daily", "每天"]], {
      id: "response-window-days", initial: saved?.days || "unset", placeholder: "",
    }),
    field("opens", "开始时间（北京时间）", saved?.opens || "09:00",
      { id: "response-window-opens", type: "time" }),
    field("closes", "结束时间（北京时间）", saved?.closes || "17:00",
      { id: "response-window-closes", type: "time" }),
  ], "保存处理时段", async values => {
    const enabled = values.days !== "unset";
    await request(endpoint("response-window"), { ...payload, days: values.days,
      opens: enabled ? values.opens : "", closes: enabled ? values.closes : "" }, {}, followupRequestTimeoutMs);
    await loadVisit(visit.id, { preserve: true });
    const panel = document.getElementById(id);
    if (panel) {
      panel.open = true;
      panel.querySelector("[role=status]")?.focus();
    }
  });
  const synchronize = () => {
    const hidden = form.elements.days.value === "unset";
    for (const control of [form.elements.opens, form.elements.closes]) {
      control.closest(".pilot-field").hidden = hidden;
      control.required = !hidden;
    }
  };
  synchronize();
  form.elements.days.addEventListener("change", synchronize);
  return h("details", { class: "pilot-later", id },
    h("summary", {}, "设置随访处理时段"), status, form);
}

function coordinatorActions() {
  const role = overview.actor.role;
  return [
    teamRole() && teamStatus(),
    teamRole() && rebookingPanel(),
    staffAnswerReceipts(),
    visit.task && !visit.recovery && staffQuestionWork(),
    role === "doctor" && !visit.stopped && !visit.recovery && responseWindowSettings(),
    role !== "nurse" && (!visit.recovery || visit.recovery.decision === "resume") &&
      h("details", { class: "pilot-later", id: "followup-plan-management", open: !!rebookingEditor?.signature },
      h("summary", {}, "管理计划与访问"),
      h("p", { class: "helper" }, "新版发布后，患者会看到最新原文，并重新确认准备。历史版本仍按原记录保存。"),
      visit.hospital_bound ? hospitalForm(true) : planForm(true),
      h("div", { class: "care-actions pilot-admin" },
        !visit.stopped && button("撤下当前计划", "subtle", control => {
          if (!window.confirm("撤下后，患者会看到停止提示并可通过原联系渠道联系你。确认撤下？")) return;
          void run(control, async () => {
            await request(endpoint("cancel"), { revision: String(visit.revision) });
            await loadVisit(visit.id);
          });
        }),
        role === "coordinator" && button("重新签发访问码", "subtle", control => {
          if (!window.confirm("重新签发后，旧访问码及已登录的患者会话将失效。确认继续？")) return;
          void run(control, async () => {
            const renewed = await request(endpoint("reissue"), {});
            receipt = renewed.access_code;
            render();
          });
        }))),
  ];
}

function staffQuestionKey() {
  const sequence = visit.inbox ? visit.inbox.question : visit.task?.version;
  return sequence ? visit.revision + ":" + sequence : "";
}

function canAnswerQuestion() {
  const role = overview.actor.role;
  return !updates?.questionNeedsRefresh && visit.task?.status === "waiting"
    && (role === "coordinator" || (visit.escalated ? role === "doctor" : role === "nurse"));
}

function answerSubmissionKey(question = staffQuestionKey()) {
  return visit.id + "/" + question;
}

function answerReceiptId(submission) {
  return "staff-answer-receipt-" + submission.payload.request_id;
}

function canRetryStaffAnswer(submission) {
  return canAnswerQuestion() && staffQuestionKey() === submission.question
    && String(visit.revision) === submission.payload.revision && String(visit.task.version) === submission.payload.version
    && (visit.reply_draft_scope || "") === submission.payload.assignment;
}

function staffAnswerReceipts() {
  const records = [...staffAnswerSubmissions.values()].filter(isCurrentStaffAnswer);
  return h("div", { id: "staff-answer-receipts" }, records.map(submission => {
    const id = answerReceiptId(submission);
    const canRetry = canRetryStaffAnswer(submission);
    const canFold = submission.unrecorded && !canRetry;
    const heading = submission.sending ? "正在提交回复…" : submission.saved ? "这次回复已保存"
      : submission.rejected ? "本次回复未受理" : canFold ? "本次提交暂未查到保存记录" : "回复发送结果待核对";
    const description = submission.sending ? "正在等待原请求的回执。"
      : submission.reading ? "正在读取问单的最新状态。"
      : submission.saved ? "回复已保存到原问单，可以重新读取当前问单。"
        : submission.note || "原稿和请求仍留在本页，可以核对本次提交。";
    const card = h("section", { class: "care-outcome callback-receipt", id, tabindex: "-1", "aria-label": "医护答复回执" },
      h("strong", {}, heading),
      h("p", { class: "helper" }, "第 " + submission.payload.revision + " 版计划的问单"),
      submission.questionText && h("p", {}, submission.questionText),
      submission.at && h("p", { class: "helper" }, "保存时间 ",
        h("time", { datetime: submission.at }, when.format(new Date(submission.at)))),
      h("p", { class: "helper", role: "status" }, description,
        canFold && " 这条原请求当前不可重试，可收起并保留原文。"),
      h("details", { id: id + "-draft", class: "pilot-later" },
        h("summary", { id: id + "-draft-focus" }, "查看本次提交的原文"), h("blockquote", {}, submission.payload.detail)),
      !submission.sending && h("div", { class: "care-actions" },
        !submission.saved && button("核对本次回复", "secondary", control => run(control, () => checkStaffAnswer(submission)),
          { id: id + "-check" }),
        !submission.saved && !submission.rejected && canRetry &&
          button("重试原回复", "subtle", control => run(control, () => sendStaffAnswer(submission)), { id: id + "-retry" }),
        (submission.saved || submission.rejected) &&
          button("重新读取问单", "secondary", control => run(control, () => refreshAfterStaffAnswer(submission)),
            { id: id + "-read", disabled: submission.reading }),
        canFold && !submission.rejected && button("收起本次记录", "subtle", () => {
          submission.folded = true;
          workspace.querySelector("#" + id + "-fold")?.removeAttribute("open");
          refreshStaffAnswerReceipts(submission);
        }, { id: id + "-collapse" })));
    return submission.folded ? h("details", { class: "pilot-later", id: id + "-fold" },
      h("summary", { id: id + "-fold-focus" }, "已收起的答复回执 ", submission.questionText), card) : card;
  }));
}

function refreshStaffAnswerReceipts(submission) {
  const root = workspace.querySelector("#staff-answer-receipts");
  if (!root) return;
  const active = document.activeElement;
  const focused = root.contains(active);
  const fallback = focused && active.closest("section")?.id;
  const next = staffAnswerReceipts();
  for (const detail of root.querySelectorAll("details[open][id]")) {
    next.querySelector("#" + detail.id)?.setAttribute("open", "");
  }
  // Keep the focused control mounted when a new question leaves these receipts unchanged.
  if (!submission && root.isEqualNode(next)) return;
  root.replaceWith(next);
  if (submission) document.getElementById(answerReceiptId(submission) + (submission.folded ? "-fold-focus" : ""))?.focus();
  else if (focused) (document.getElementById(active.id) || (fallback && document.getElementById(fallback)))
    ?.focus({ preventScroll: true });
}

function isCurrentStaffAnswer(submission) {
  return overview?.actor.id === submission.actor && visit?.id === submission.visit
    && staffAnswerSubmissions.get(submission.key) === submission;
}

function acceptStaffAnswer(submission, at) {
  submission.saved = true;
  submission.at = at;
  submission.folded = submission.unrecorded = false;
  staffQuestionDrafts.delete(submission.question);
}

async function submitStaffAnswer(detail, basis) {
  const key = answerSubmissionKey(basis.key);
  if (staffAnswerSubmissions.has(key)) return;
  const content = visit.task.events.findLast(event => event.action === "ask")?.detail;
  const questionText = content && "关于「" + Array.from(content).slice(0, 46).join("")
    + (Array.from(content).length > 46 ? "…」" : "」");
  const payload = { action: "answer", detail, version: String(basis.version), revision: String(basis.revision),
    assignment: basis.assignment, request_id: crypto.randomUUID() };
  const previousDraft = staffQuestionDrafts.get(basis.key);
  if (previousDraft?.sourceBasis) payload.draft_basis = previousDraft.sourceBasis;
  const submission = { key, question: basis.key, questionText, visit: visit.id, actor: overview.actor.id,
    path: endpoint("action"), payload, manualBefore: previousDraft?.manualBefore };
  staffAnswerSubmissions.set(key, submission);
  workspace.querySelector("#staff-question-work")?.replaceWith(staffQuestionWork());
  await sendStaffAnswer(submission);
}

async function sendStaffAnswer(submission) {
  if (!isCurrentStaffAnswer(submission) || !canRetryStaffAnswer(submission)) return;
  submission.sending = true;
  submission.unrecorded = false;
  refreshStaffAnswerReceipts(submission);
  let result;
  try {
    result = await request(submission.path, submission.payload);
  } catch (problem) {
    if (!isCurrentStaffAnswer(submission)) return;
    submission.sending = false;
    if ([401, 403, 404].includes(problem.status)) {
      submission.note = "暂时无法核对这个问单的回复。请核对访问权限。";
      refreshStaffAnswerReceipts(submission);
      throw problem;
    }
    if (problem.status >= 400 && problem.status < 500 && ![408, 429].includes(problem.status)) {
      submission.rejected = true;
      submission.note = problem.message;
      submission.assignmentChanged = problem.code === "question_assignment_changed";
      if (!submission.assignmentChanged) restoreStaffAnswerDraft(submission);
    }
    refreshStaffAnswerReceipts(submission);
    return;
  }
  if (!isCurrentStaffAnswer(submission)) return;
  submission.sending = false;
  if (result?.saved === true) acceptStaffAnswer(submission);
  else submission.note = "未收到明确的保存回执，可以核对原请求。";
  refreshStaffAnswerReceipts(submission);
  refreshStaffQuestion();
  if (submission.saved) await refreshAfterStaffAnswer(submission);
}

async function checkStaffAnswer(submission) {
  if (!isCurrentStaffAnswer(submission)) return;
  let result;
  try {
    result = await request(endpoint("question-answer-receipt"), {
      request_id: submission.payload.request_id, assignment: submission.payload.assignment,
    });
  } catch (problem) {
    if (!isCurrentStaffAnswer(submission)) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
  }
  if (!isCurrentStaffAnswer(submission)) return;
  if (result?.saved === true && result.revision === Number(submission.payload.revision)
      && result.sequence === Number(submission.payload.version) + 1) acceptStaffAnswer(submission, result.at);
  else if (result?.saved === false && result.assignment_changed === true) {
    submission.rejected = submission.assignmentChanged = true;
    submission.note = "接手授权有变化。原请求未保存，请重新读取问单。";
  } else {
    submission.unrecorded = result?.saved === false;
    submission.note = submission.unrecorded ? "暂未查到本次提交的记录。" : "暂时无法核对本次提交。";
  }
  refreshStaffAnswerReceipts(submission);
  refreshStaffQuestion();
}

async function refreshAfterStaffAnswer(submission) {
  if (!isCurrentStaffAnswer(submission)) return;
  submission.reading = true;
  refreshStaffAnswerReceipts(submission);
  try {
    if (!await loadVisit(submission.visit, { preserve: true }) || !isCurrentStaffAnswer(submission)) return;
    staffAnswerSubmissions.delete(submission.key);
    const sameQuestion = staffQuestionKey() === submission.question;
    const assignmentChanged = submission.assignmentChanged || (visit.reply_draft_scope || "") !== submission.payload.assignment;
    if (!submission.saved && !assignmentChanged) restoreStaffAnswerDraft(submission);
    if (!submission.saved && assignmentChanged && sameQuestion && canAnswerQuestion()) {
      // Text added from a previous suggestion still needs its original evidence.
      const draft = submission.manualBefore ?? submission.payload.detail;
      if (draft) staffQuestionDrafts.set(submission.question, { text: draft });
    }
    workspace.querySelector("#staff-question-work")?.replaceWith(staffQuestionWork());
    refreshStaffAnswerReceipts();
    const target = sameQuestion && workspace.querySelector(assignmentChanged && canAnswerQuestion()
      ? "#staff-question-work textarea" : "#staff-question-destination:not([hidden])");
    (target || workspace.querySelector("#visit-title"))?.focus();
  } catch (problem) {
    if ([401, 403, 404].includes(problem.status)) throw problem;
  } finally {
    submission.reading = false;
    if (isCurrentStaffAnswer(submission)) refreshStaffAnswerReceipts(submission);
  }
}

function restoreStaffAnswerDraft(submission) {
  staffQuestionDrafts.set(submission.question, { text: submission.payload.detail,
    sourceBasis: submission.payload.draft_basis, manualBefore: submission.manualBefore });
}

function staffQuestionProgress(ready) {
  let message = "";
  const submission = staffAnswerSubmissions.get(answerSubmissionKey());
  if (updates?.questionNeedsRefresh) message = "随访安排有更新，请更新计划后办理。";
  else if (!ready && canAnswerQuestion()) {
    message = submission ? "请在本次答复回执中继续办理。" : "留言有更新，请更新计划并核对后再回复。";
  }
  else if (!ready && visit.task.status === "waiting") {
    message = visit.escalated ? staffQuestionDestination(visit.doctor_available ? visit.doctor : "")
      : "由 " + visit.coordinator + " 接续处理。";
  } else if (visit.task.status === "returned") message = "这条留言已有回复。由患者确认准备结果。";
  else if (visit.task.status === "closed" && !visit.task.events.length) message = "这个计划暂无协助请求。";
  const draft = staffQuestionDrafts.get(staffQuestionKey());
  if (!ready && draft?.text && !submission) message += "你的草稿仍在本页，尚未发送。";
  return message;
}

function maySuggestReply() {
  return !!visit && canAnswerQuestion() && !staffAnswerSubmissions.has(answerSubmissionKey());
}

function isCurrentReplySuggestion(item) {
  return maySuggestReply() && staffReplySuggestion === item && visit.id === item.visit && overview.actor.id === item.actor
    && staffQuestionKey() === item.key && visit.revision === item.revision && visit.task.version === item.version
    && (visit.reply_draft_scope || "") === item.assignment;
}

async function requestStaffReplySuggestion() {
  if (busy || !maySuggestReply()
      || (staffReplySuggestion?.loading && isCurrentReplySuggestion(staffReplySuggestion))) return;
  const item = { visit: visit.id, key: staffQuestionKey(), actor: overview.actor.id, revision: visit.revision,
    version: visit.task.version, assignment: visit.reply_draft_scope || "", loading: true };
  staffReplySuggestion = item;
  refreshStaffReplySuggestion();
  try {
    item.result = await request(endpoint("question-draft"), {
      revision: String(item.revision), version: String(item.version), assignment: item.assignment,
    });
    if (item.result.revision !== item.revision || item.result.version !== item.version) throw errorMessage(0);
  } catch (problem) {
    if (!isCurrentReplySuggestion(item)) return;
    if (problem.status === 401 && !busy) {
      await handleConflict(problem);
      return;
    }
    item.result = { notice: [403, 404, 409].includes(problem.status)
      ? "问单或权限已有变化，请重新读取。" : "暂时无法起草，可以继续手写。" };
  }
  if (!isCurrentReplySuggestion(item)) return;
  item.loading = false;
  const requestedWithFocus = document.activeElement?.id === "staff-suggestion-request";
  refreshStaffReplySuggestion();
  if (requestedWithFocus && item.result?.text) document.getElementById("staff-suggestion-adopt")?.focus();
}

function addStaffReplySuggestion(item) {
  if (busy || !isCurrentReplySuggestion(item) || !item.result?.text) return;
  const input = workspace.querySelector("#staff-question-work form textarea");
  if (!input || input.readOnly) return;
  const previous = staffQuestionDrafts.get(item.key);
  const manualBefore = previous?.manualBefore ?? input.value;
  if (previous?.sourceBasis && previous.sourceBasis !== item.result.basis) {
    item.insertError = "请先清空需要重新核对的旧拟稿。";
    refreshStaffReplySuggestion();
    return;
  }
  const text = [input.value, item.result.text].filter(value => value.trim()).join("\n\n");
  if (text.length > input.maxLength) {
    item.insertError = "草稿超过 800 字，请先精简已有内容。";
    refreshStaffReplySuggestion();
    return;
  }
  input.value = text;
  staffQuestionDrafts.set(item.key, { text, sourceBasis: item.result.basis, manualBefore });
  staffReplySuggestion = undefined;
  refreshStaffReplySuggestion();
  input.focus();
}

function staffReplySuggestionView() {
  const item = staffReplySuggestion;
  const ready = maySuggestReply();
  const current = item && isCurrentReplySuggestion(item) ? item : null;
  const result = current?.result;
  const draft = ready && staffQuestionDrafts.get(staffQuestionKey());
  return h("div", { id: "staff-reply-suggestion" }, ready && [
    button(current?.loading ? "正在起草…" : result?.text ? "重新起草" : "起草回复", "subtle", requestStaffReplySuggestion,
      { id: "staff-suggestion-request", "aria-disabled": String(!!current?.loading) }),
    h("span", { class: "visually-hidden", role: "status" },
      current?.loading ? "正在起草回复。" : result?.text ? "回复建议已就绪。" : ""),
    draft?.sourceBasis && button(draft.manualBefore ? "还原手写草稿" : "移除拟稿", "subtle", () => {
      if (busy || !maySuggestReply()) return;
      const input = workspace.querySelector("#staff-question-work form textarea");
      if (!input || !window.confirm("将恢复到插入拟稿前的文字。继续吗？")) return;
      const text = staffQuestionDrafts.get(staffQuestionKey())?.manualBefore ?? "";
      staffQuestionDrafts.set(staffQuestionKey(), { text });
      input.value = text;
      refreshStaffReplySuggestion();
      input.focus();
    }, { id: "staff-suggestion-clear" }),
    result?.text && h("section", { class: "care-outcome", "aria-label": "回复建议" },
      h("blockquote", { id: "staff-suggestion-text" }, result.text),
      result.source && (result.source.url ? safeLink(result.source.label, result.source.url)
        : h("p", { class: "helper" }, result.source.label)),
      button("加入回复草稿", "secondary", () => addStaffReplySuggestion(item),
        { id: "staff-suggestion-adopt", "aria-describedby": "staff-suggestion-text" })),
    (current?.insertError || result?.notice) && h("p", { class: "helper", role: "status" }, current.insertError || result.notice),
  ]);
}

function refreshStaffReplySuggestion() {
  if (staffReplySuggestion && !isCurrentReplySuggestion(staffReplySuggestion)) staffReplySuggestion = undefined;
  const pane = workspace.querySelector("#staff-reply-suggestion");
  if (!pane) return;
  const active = document.activeElement;
  const focused = pane.contains(active);
  pane.replaceWith(staffReplySuggestionView());
  if (focused) {
    const target = document.getElementById(active.id);
    (target && !target.disabled ? target : workspace.querySelector("#staff-question-destination:not([hidden])"))?.focus();
  }
}

function staffQuestionWork() {
  const key = staffQuestionKey();
  const version = visit.task.version;
  const basis = { key, version, revision: visit.revision, assignment: visit.reply_draft_scope || "" };
  const submission = staffAnswerSubmissions.get(answerSubmissionKey(key));
  const ready = canAnswerQuestion() && !submission;
  const draft = staffQuestionDrafts.get(key);
  const stillCurrent = () => canAnswerQuestion() && !staffAnswerSubmissions.has(answerSubmissionKey(key)) && staffQuestionKey() === key
    && visit.revision === basis.revision && visit.task.version === version && (visit.reply_draft_scope || "") === basis.assignment;
  const heldText = submission ? "" : draft?.text;
  const editor = (ready || heldText) && formNode(field("reply", "发给患者的回复", heldText || "", {
    tag: "textarea", maxlength: 800, rows: 3, readonly: !ready,
  }), "发送给患者", values => {
    if (stillCurrent()) return submitStaffAnswer(values.reply, basis);
  });
  if (editor) {
    editor.dataset.questionVersion = String(version);
    editor.querySelector('button[type="submit"]').disabled = !ready;
    addVoiceToForm(editor, "reply", "question", () => stillCurrent()
      ? { "X-Voice-Version": String(version), "X-Voice-Question-Assignment": basis.assignment } : null);
    editor.elements.reply.addEventListener("input", event => {
      staffQuestionDrafts.set(key, { ...staffQuestionDrafts.get(key), text: event.target.value });
    });
  }
  const earlier = [...staffQuestionDrafts].filter(([other, value]) =>
    other !== key && value.text && !staffAnswerSubmissions.has(answerSubmissionKey(other)));
  const progress = staffQuestionProgress(ready);
  return h("div", { id: "staff-question-work", "data-question": key },
    h("p", { class: "helper", id: "staff-question-destination", role: "status", tabindex: "-1", hidden: !progress }, progress),
    staffReplySuggestionView(),
    editor,
    editor && overview.actor.role === "nurse" && h("div", { class: "care-actions team-inline" },
      button("转交负责医生", "secondary", control => run(control, async () => {
        if (!stillCurrent()) return;
        await request(endpoint("escalate"), {
          revision: String(basis.revision), version: String(version), assignment: basis.assignment,
        });
        await loadVisit(visit.id, { preserve: true });
        workspace.querySelector("#staff-question-destination")?.focus();
      }), { id: "staff-question-forward", disabled: !ready })),
    earlier.length > 0 && h("details", { class: "pilot-later" },
      h("summary", {}, "其他问单留在本页的草稿"), earlier.map(([, value]) => h("blockquote", {}, value.text))));
}

function refreshStaffQuestion() {
  const group = workspace.querySelector("#staff-question-work");
  if (!group) return;
  const active = document.activeElement;
  const editor = group.querySelector("form");
  const submission = staffAnswerSubmissions.get(answerSubmissionKey());
  if (group.dataset.question !== staffQuestionKey() || (!editor && canAnswerQuestion() && !submission)
      || (editor && submission)) {
    const replacement = staffQuestionWork();
    group.replaceWith(replacement);
    if (group.contains(active)) (replacement.querySelector("#staff-question-destination:not([hidden])")
      || replacement.querySelector("textarea"))?.focus({ preventScroll: true });
    return;
  }
  const ready = canAnswerQuestion() && !submission && editor?.dataset.questionVersion === String(visit.task.version);
  const status = group.querySelector("#staff-question-destination");
  const message = staffQuestionProgress(ready);
  if (status.textContent !== message) status.textContent = message;
  status.hidden = !message;
  if (!editor) return;
  const actions = [editor.querySelector('button[type="submit"]'), group.querySelector("#staff-question-forward")].filter(Boolean);
  editor.elements.reply.readOnly = !ready;
  for (const control of actions) control.disabled = !ready;
  refreshStaffReplySuggestion();
  if (!ready && actions.includes(active)) status.focus({ preventScroll: true });
}

function staffQuestionDestination(doctor) {
  return doctor ? "当前由 " + doctor + " 接续处理。" : "留言正在等待院内交接。";
}

function questionReplyKey(answer) {
  return answer && [visit.id, visit.revision, answer.version].join(":");
}

function pendingQuestionReply() {
  const answer = visit.task?.events.findLast(event => event.action === "answer");
  if (!answer || answer.version === visit.inbox?.opened_answer) return;
  const latest = questionReplyKey(answer);
  return latest !== openedQuestionReply ? latest : undefined;
}

function patientHistoryReceiptKey(kind, version) {
  return [kind, visit.id, visit.report_receipt_scope, visit.revision, version].join(":");
}

function patientHistoryReceiptCurrent(receipt) {
  return overview?.actor.role === "patient" && overview.actor.id === receipt.actor
    && visit?.id === receipt.visit && visit.report_receipt_scope === receipt.scope;
}

function historyReceiptLabel(receipt) {
  return "第 " + receipt.revision + " 版" + (receipt.kind === "appointment" ? "复诊日期" : "留言回复") + "的查看记录";
}

function historyReceiptFailures(kind) {
  return [...patientHistoryReceipts.values()]
    .filter(receipt => receipt.kind === kind && receipt.state === "failed" && patientHistoryReceiptCurrent(receipt))
    .map(receipt => {
      const label = historyReceiptLabel(receipt);
      return h("div", { class: "care-outcome" },
        h("p", {}, (receipt.retryable ? "暂未保存" : "未能保存") + label + "。"
          + (receipt.retryable ? "连接恢复后可重试。" : "请按当前随访安排核对，或联系随访科室。")),
        receipt.retryable && button("重试保存这次查看", "subtle", () => void savePatientHistoryReceipt(receipt),
          { "aria-label": "重试保存" + label }));
    });
}

function historyReceiptFeedback(kind) {
  return h("div", { id: "patient-history-" + kind + "-feedback", role: "status", tabindex: "-1" },
    ...historyReceiptFailures(kind));
}

function refreshHistoryReceiptFailures(kind) {
  const notice = workspace.querySelector("#patient-history-" + kind + "-feedback");
  if (!notice) return;
  const focused = notice.contains(document.activeElement);
  notice.replaceChildren(...historyReceiptFailures(kind));
  if (focused) (notice.querySelector("button") || notice).focus({ preventScroll: true });
}

async function savePatientHistoryReceipt(receipt) {
  const active = () => patientHistoryReceipts.get(receipt.key) === receipt && patientHistoryReceiptCurrent(receipt);
  if (!active() || receipt.state === "saving" || receipt.state === "saved") return;
  const { kind, visit: visitId, revision, version, scope, proof } = receipt;
  const appointment = kind === "appointment";
  const fields = { revision: String(revision), ...(appointment ? {} : { version: String(version) }) };
  if (proof) fields.proof = proof;
  receipt.state = "saving";
  refreshHistoryReceiptFailures(kind);
  try {
    const result = await request("/api/visits/" + visitId + (appointment ? "/plan-history" : "/question-answer-open"),
      fields, scope ? { "X-Continu-Receipt-Scope": scope } : {}, followupRequestTimeoutMs);
    if (!appointment && result?.opened !== true) throw errorMessage(0);
    // A reply without a history proof can still be acknowledged in the current conversation.
    receipt.state = proof ? "saved" : "failed";
    receipt.retryable = false;
  } catch (problem) {
    receipt.state = "failed";
    receipt.retryable = !problem.status || problem.status === 408 || problem.status === 429 || problem.status >= 500;
  } finally {
    if (active()) refreshHistoryReceiptFailures(kind);
  }
}

function queuePatientHistoryReceipt(kind, proof, version) {
  const key = patientHistoryReceiptKey(kind, version);
  const existing = patientHistoryReceipts.get(key);
  if (existing && (existing.proof === proof || existing.state === "saved")) return;
  const receipt = { key, kind, proof, version, actor: overview.actor.id, visit: visit.id,
    revision: visit.revision, scope: visit.report_receipt_scope };
  patientHistoryReceipts.set(key, receipt);
  void savePatientHistoryReceipt(receipt);
}

function retryPatientHistoryReceipts() {
  for (const receipt of patientHistoryReceipts.values()) {
    if (receipt.state !== "failed" || !receipt.retryable || receipt.retried || !patientHistoryReceiptCurrent(receipt)) continue;
    receipt.retried = true;
    void savePatientHistoryReceipt(receipt);
  }
}

function openCurrentQuestionReply(key) {
  const reply = workspace.querySelector("#question-latest-reply");
  if (reply?.dataset.questionReply !== key) return;
  reply.focus();
  if (document.activeElement !== reply) return;
  openedQuestionReply = key;
  refreshPatientReplyNotice();
  if (visit.inbox) {
    const version = visit.task.events.findLast(event => event.action === "answer").version;
    queuePatientHistoryReceipt("question", visit.inbox.answer_open_proof, version);
  }
}

function patientReplyNotice() {
  const pending = pendingQuestionReply();
  const previous = !pending && questionReplyKey(visit.task?.events.findLast(event => event.action === "answer"));
  return h("div", { id: "patient-question-reply-notice",
    class: pending && pending === liveQuestionReply ? "question-reply-notice" : null },
    pending && h("div", { class: "care-outcome" }, h("strong", {}, "你的留言有回复"),
      button("查看留言回复", "secondary", () => openCurrentQuestionReply(pending))),
    previous && button("重看留言回复", "subtle", () => openCurrentQuestionReply(previous)));
}

function refreshPatientReplyNotice() {
  const current = workspace.querySelector("#patient-question-reply-notice");
  if (!current) return;
  const focused = current.contains(document.activeElement);
  const notice = patientReplyNotice();
  current.replaceWith(notice);
  if (focused) (notice.querySelector("button") || workspace.querySelector("#question-history"))
    ?.focus({ preventScroll: true });
  const live = workspace.querySelector("#patient-question-reply-live");
  if (live) live.textContent = pendingQuestionReply() ? "你的留言有回复。" : "";
}

function patientQuestionHistory() {
  const scope = patientPlanContext({ trackAction: false });
  const fresh = () => scope.current() && !updates?.questionNeedsRefresh;
  const headers = visit.report_receipt_scope ? { "X-Continu-Receipt-Scope": visit.report_receipt_scope } : {};
  const summary = h("summary", {}, "查看既往留言回复");
  const notice = h("p", { class: "helper", role: "status" });
  const entries = h("ol", { class: "patient-plan-history-list", "aria-label": "既往留言回复" });
  const pages = h("div", { class: "care-actions" });
  const current = button("核对本次复诊安排", "subtle", () => {
    close();
    workspace.querySelector("#current-appointment-title, #visit-title")?.focus();
  });
  const panel = h("details", { class: "pilot-later", id: "patient-question-history", hidden: !fresh() },
    summary, h("p", { class: "helper" }, "这里保留你在这个入口打开过的旧版留言回复。涉及时间或准备事项，请核对本次复诊安排。"),
    notice, entries, pages, h("div", { class: "care-actions" }, current));
  let sequence = 0;
  let loading = false;

  function close() {
    sequence++;
    loading = false;
    panel.open = false;
    entries.replaceChildren();
    pages.replaceChildren();
    notice.textContent = "";
  }

  async function readPage(before) {
    if (loading || !fresh()) return;
    const attempt = ++sequence;
    const active = () => attempt === sequence && panel.isConnected && panel.open && fresh();
    loading = true;
    const control = pages.querySelector("button");
    if (control) control.disabled = true;
    const query = new URLSearchParams({ revision: scope.revision });
    if (before) query.set("before", before);
    notice.textContent = "正在读取既往留言回复…";
    try {
      const result = await request("/api/visits/" + scope.id + "/question-history?" + query,
        undefined, headers, followupRequestTimeoutMs);
      if (!active()) return;
      const added = result.entries.map(entry => h("li", { class: "care-message", tabindex: "-1" },
        h("strong", {}, "原随访计划第 " + entry.revision + " 版"),
        h("p", { class: "helper" }, "原留言时间 ", h("time", { datetime: entry.asked_at },
          shanghaiInputTime.format(new Date(entry.asked_at)))),
        h("div", { class: "signed-message-copy" }, entry.question),
        h("p", { class: "helper" }, entry.author + " · " + roleNames[entry.role] + "签发"),
        h("p", { class: "helper" }, "签发时间（上海时间） ", h("time", { datetime: entry.signed_at },
          shanghaiInputTime.format(new Date(entry.signed_at)))),
        h("div", { class: "signed-message-copy" }, entry.reply)));
      if (added.length) entries.append(...added);
      else entries.replaceChildren();
      pages.replaceChildren(...(result.before
        ? [button("读取更早的留言回复", "subtle", () => void readPage(result.before))] : []));
      notice.textContent = entries.children.length ? "" : "这个入口暂无可核对的既往留言回复。";
      if (before && document.activeElement === document.body) added[0]?.focus();
    } catch (problem) {
      if (!active()) return;
      if (problem.status === 401) {
        await handleConflict(problem);
        return;
      }
      if (problem.status === 409) {
        entries.replaceChildren();
        pages.replaceChildren();
        notice.textContent = "随访安排已更新或停止。请更新计划后再查看。";
      } else {
        notice.textContent = "暂时读不到既往留言回复，可以重试。";
        pages.replaceChildren(button("重试读取既往留言回复", "subtle", () => void readPage(before)));
      }
    } finally {
      if (attempt === sequence) loading = false;
      if (control) control.disabled = false;
    }
  }

  panel.addEventListener("toggle", () => {
    if (panel.open) void readPage();
    else close();
  });
  panel.addEventListener("question-history-close", () => {
    const focused = panel.contains(document.activeElement);
    close();
    panel.hidden = !fresh();
    if (focused) (panel.hidden ? workspace.querySelector("#reload-followup-plan:not([hidden]), #visit-title") : summary)?.focus();
  });
  return panel;
}

function closePatientQuestionHistory() {
  workspace.querySelector("#patient-question-history")?.dispatchEvent(new Event("question-history-close"));
}

function reportReplyAnchor(checkin, amendment) {
  return "report-reply-" + checkin + (amendment ? "-" + amendment : "");
}

function pendingPatientReportReply() {
  return updates?.cadence?.direct_replies?.find(item =>
    !item.opened && !openedReportReplies.has(reportReplyAnchor(item.checkin, item.amendment)));
}

function reportOpenMarkers() {
  try {
    const markers = JSON.parse(sessionStorage.getItem(reportOpenMarkerKey));
    if (!Array.isArray(markers)) return [];
    return markers.filter(item => item && [item.actor, item.visit, item.checkin]
      .every(value => typeof value === "string" && opaqueId.test(value))
      && (item.amendment === null || (typeof item.amendment === "string" && opaqueId.test(item.amendment))))
      .map(({ actor, visit, checkin, amendment }) => ({ actor, visit, checkin, amendment }));
  } catch { return []; }
}

function saveReportOpenMarkers(markers) {
  try {
    if (markers.length) sessionStorage.setItem(reportOpenMarkerKey, JSON.stringify(markers));
    else sessionStorage.removeItem(reportOpenMarkerKey);
  } catch { /* Pending openings still retry while this page is open. */ }
}

function queueReportOpening(opening) {
  const id = reportReplyAnchor(opening.checkin, opening.amendment);
  if (pendingReportOpens.has(id)) return;
  openedReportReplies.add(id);
  pendingReportOpens.set(id, opening);
  void saveReportOpening(id, opening);
}

function restoreReportOpenMarkers() {
  for (const marker of reportOpenMarkers()) {
    if (marker.actor === overview.actor.id && marker.visit === visit.id) queueReportOpening(marker);
  }
}

async function saveReportOpening(id, opening) {
  if (opening.saving || overview?.actor.id !== opening.actor || visit?.id !== opening.visit) return;
  const finish = () => {
    if (pendingReportOpens.get(id) !== opening) return;
    pendingReportOpens.delete(id);
    saveReportOpenMarkers(reportOpenMarkers().filter(marker => marker.actor !== opening.actor
      || marker.visit !== opening.visit || marker.checkin !== opening.checkin || marker.amendment !== opening.amendment));
  };
  opening.saving = true;
  try {
    const result = await request("/api/visits/" + opening.visit + "/checkins/reply-open",
      { checkin: opening.checkin, amendment: opening.amendment || "" }, { "X-Continu-Actor": opening.actor });
    if (result?.opened === true) finish();
  } catch (problem) {
    if ([400, 403, 404].includes(problem.status) || problem.code === "session_changed") finish();
  } finally {
    opening.saving = false;
  }
}

function patientReportReplyNotice() {
  const reply = pendingPatientReportReply();
  const previous = !reply && updates?.cadence?.direct_replies?.find(item =>
    item.opened || openedReportReplies.has(reportReplyAnchor(item.checkin, item.amendment)));
  return h("div", { id: "patient-report-reply-notice", class: reply ? "question-reply-notice" : null,
    "data-reply": reply ? reportReplyAnchor(reply.checkin, reply.amendment)
      : previous ? "opened:" + reportReplyAnchor(previous.checkin, previous.amendment) : null },
    reply && h("div", { class: "care-outcome" }, h("strong", {}, "医生回复了你的近况"),
      button("查看近况回复", "secondary", control => {
        control.focus({ preventScroll: true });
        return run(control, () => openPatientReportReply(control, reply));
      }, { id: "patient-open-report-reply", disabled: busy })),
    previous && button("重看近况回复", "subtle", control => {
      control.focus({ preventScroll: true });
      return run(control, () => openPatientReportReply(control, previous, { acknowledge: false }));
    }));
}

function refreshPatientReportReplyNotice() {
  const current = document.getElementById("patient-report-reply-notice");
  if (!current) return;
  const wasFocused = current.contains(document.activeElement);
  const notice = patientReportReplyNotice();
  if (current.dataset.reply !== notice.dataset.reply) {
    current.replaceWith(notice);
    if (wasFocused) workspace.querySelector("#checkin-title")?.focus({ preventScroll: true });
  }
  const live = document.getElementById("patient-report-reply-live");
  if (live) live.textContent = pendingPatientReportReply() ? "医生回复了你的近况。" : "";
  for (const item of updates.entries) {
    const entry = document.getElementById("checkin-" + item.id);
    const label = entry?.querySelector("[data-checkin-stage]");
    if (label) label.textContent = checkinStage(item);
    refreshPatientCheckinWindow(entry, item);
  }
}

async function openPatientReportReply(control, reply, { include = false, acknowledge = true } = {}) {
  const before = updates;
  const current = () => before === updates && [control, document.body].includes(document.activeElement);
  if (before.historyUnavailable) return showPatientSignedReply(reply, current, acknowledge);
  try {
    if (!await readPatientCheckins(control, include ? reply.checkin : "") || !current()) return;
  } catch (problem) {
    if ([401, 403, 404].includes(problem.status)) throw problem;
    if (!current()) return;
    return showPatientSignedReply(reply, current, acknowledge);
  }
  const target = document.getElementById(reportReplyAnchor(reply.checkin, reply.amendment));
  if (!target) return showPatientSignedReply(reply, current, acknowledge);
  revealPatientReportReply(target, reply, acknowledge);
}

function revealPatientReportReply(target, reply, acknowledge) {
  const history = target.closest("details");
  if (history) history.open = true;
  target.focus();
  if (document.activeElement !== target) return;
  if (acknowledge) recordPatientReportOpen(reply);
  for (const previous of workspace.querySelectorAll("[data-after-signed-reply]")) {
    previous.removeAttribute("data-after-signed-reply");
    updateReplyActionLink(previous);
  }
  const link = target.querySelector("[data-reply-report-link]");
  if (link) {
    link.setAttribute("data-after-signed-reply", "");
    updateReplyActionLink(link);
  }
}

async function showPatientSignedReply(reply, current, acknowledge) {
  let original;
  try {
    original = await readSignedReportVersion(reply, "patient-signed-reply");
  } catch (problem) {
    if (current()) throw problem;
    return;
  }
  if (!current()) return;
  const region = workspace.querySelector("#patient-signed-reply-preview");
  if (!region) return;
  const existing = document.getElementById(reportReplyAnchor(reply.checkin, reply.amendment));
  if (existing) return revealPatientReportReply(existing, reply, acknowledge);
  const signed = checkinReply(original.author, original.body, original.at, original.checkin, original.amendment,
    original.reply_task);
  region.replaceChildren(h("section", { class: "report-reply-archive", "aria-label": "这条近况的署名回复" },
    h("h3", {}, original.amendment ? "你这次更正的近况" : "你当时报的近况"),
    h("p", { class: "helper" }, h("time", { datetime: original.source_at }, when.format(new Date(original.source_at)))),
    original.source ? h("blockquote", {}, original.source) : h("p", { class: "helper" }, "本次只选了变化。"),
    signed,
    button("收起这条回复", "subtle", () => {
      region.replaceChildren();
      region.hidden = true;
      workspace.querySelector("#checkin-title")?.focus({ preventScroll: true });
    })));
  region.hidden = false;
  revealPatientReportReply(signed, reply, acknowledge);
}

function recordPatientReportOpen(reply) {
  const opening = { actor: overview.actor.id, visit: visit.id, checkin: reply.checkin, amendment: reply.amendment || null };
  saveReportOpenMarkers([...reportOpenMarkers(), opening]);
  queueReportOpening(opening);
  refreshPatientReportReplyNotice();
}

function patientQuestionActions() {
  const ended = visit.stopped || updates?.planEnded;
  if (ended && !updates?.planVersionChanged) return [
    visit.task?.status === "waiting" && h("div", { class: "care-outcome" },
      h("p", {}, "原留言仍在等回复。"), actionButton("撤回求助", "subtle", "withdraw")),
    !questionAttempt && draftQuestion.trim() && h("details", { class: "pilot-later" },
      h("summary", {}, "查看未发送的留言草稿"), draftReply && questionSource(draftReply), h("blockquote", {}, draftQuestion)),
  ];
  if (updates?.planNeedsRefresh) {
    return !questionAttempt && draftQuestion.trim() && h("details", { class: "pilot-later" },
      h("summary", {}, "查看本页未发送的留言草稿"),
      draftReply && questionSource(draftReply), h("blockquote", {}, draftQuestion));
  }
  if (!visit.stopped) return patientTask();
  return visit.task?.status === "waiting" && actionButton("撤回求助", "subtle", "withdraw");
}

function questionStatusTag(isPatient) {
  const tag = statusTag(visit.task.status, isPatient && visit.task.status === "returned" ? "有新回复"
    : !isPatient && visit.task.status === "closed" && !visit.task.events.length ? "无留言待回复" : undefined);
  tag.id = "question-case-status";
  return tag;
}

function refreshPatientQuestion(formChanged, answered) {
  const group = workspace.querySelector("#patient-question-actions");
  if (!group) return;
  const active = document.activeElement;
  if (!formChanged) {
    const waiting = group.querySelector("#patient-waiting-message");
    if (waiting && waiting.textContent !== patientWaitingMessage()) waiting.textContent = patientWaitingMessage();
    return;
  }
  const restore = group.contains(active);
  const selection = active.id === "message" ? [active.selectionStart, active.selectionEnd] : null;
  group.replaceChildren(...h("div", {}, patientQuestionActions()).childNodes);
  if (!restore) return;
  const replacement = active.id && document.getElementById(active.id);
  const target = replacement || (answered && workspace.querySelector("#question-latest-reply"))
    || group.querySelector("#patient-waiting-message") || workspace.querySelector("#visit-title");
  target?.focus({ preventScroll: !answered });
  if (replacement && selection) replacement.setSelectionRange(...selection);
}

function applyQuestionInbox(inbox) {
  if (!inbox) return false;
  const isPatient = overview.actor.role === "patient";
  if (inbox.revision !== visit.revision) {
    if (!updates.questionNeedsRefresh) {
      updates.questionNeedsRefresh = true;
      if (isPatient) {
        refreshPatientQuestion(true, false);
        closePatientQuestionHistory();
      } else {
        refreshStaffQuestion();
        refreshStaffAnswerReceipts();
      }
    }
    return false;
  }
  if (!inbox.task || inbox.marker === visit.inbox?.marker) return false;
  const { task, review_options: reviewOptions, ...marker } = inbox;
  const oldTask = visit.task;
  const oldQuestion = visit.inbox?.question;
  const oldOpenedAnswer = visit.inbox?.opened_answer;
  const oldOptions = visit.review_options;
  const openingChanged = isPatient && marker.opened_answer !== oldOpenedAnswer;
  if (openingChanged && Object.entries(marker).every(([key, value]) =>
    key === "opened_answer" || key === "marker" || value === visit.inbox?.[key])
    && JSON.stringify(task) === JSON.stringify(oldTask)
    && (marker.stopped || JSON.stringify(reviewOptions) === JSON.stringify(oldOptions))) {
    visit.inbox = marker;
    refreshPatientReplyNotice();
    return false;
  }
  const stoppedChanged = marker.stopped !== visit.inbox?.stopped;
  if (isPatient && (stoppedChanged || marker.coordinator_active !== visit.inbox?.coordinator_active
    || marker.doctor_available !== visit.inbox?.doctor_available)) closePatientQuestionHistory();
  visit.inbox = marker;
  visit.task = task;
  visit.escalated = marker.escalated;
  visit.coordinator = marker.coordinator;
  if (!isPatient || !updates.planNeedsRefresh) visit.coordinator_active = marker.coordinator_active;
  visit.doctor_available = marker.doctor_available;
  if (!isPatient) visit.doctor = marker.doctor;
  else visit.review_options = reviewOptions;

  const active = document.activeElement;
  const history = workspace.querySelector("#question-history");
  const historyChanged = JSON.stringify(oldTask.events) !== JSON.stringify(task.events);
  const answer = isPatient && task.events.findLast(event => event.action === "answer");
  const answered = !!answer && answer.version !== oldTask.events.findLast(event => event.action === "answer")?.version;
  if (history && historyChanged) {
    const opened = [...history.querySelectorAll("details[open][id]")].map(item => item.id);
    const restore = history.contains(active);
    history.replaceChildren(...h("div", {}, eventHistory()).childNodes);
    for (const id of opened) document.getElementById(id)?.setAttribute("open", "");
    if (restore) (document.getElementById(active.id) || history).focus({ preventScroll: true });
  }
  workspace.querySelector("#question-case-status")?.replaceWith(questionStatusTag(isPatient));
  if (answered) liveQuestionReply = questionReplyKey(answer);
  if (isPatient && (answered || task.status !== oldTask.status || openingChanged)) {
    refreshPatientReplyNotice();
  }
  if (isPatient) {
    const formChanged = stoppedChanged || oldTask.status !== task.status || oldTask.version !== task.version
      || oldQuestion !== marker.question
      || JSON.stringify(oldOptions) !== JSON.stringify(reviewOptions);
    if (personalAnswer?.preparation && personalAnswer.preparation.version !== task.version) clearPreparationReview();
    refreshPatientQuestion(formChanged, answered);
    refreshPlanDraftActions();
  } else {
    refreshStaffQuestion();
    refreshStaffAnswerReceipts();
  }
  return true;
}

function savePaperNoticeAttempts() {
  try {
    if (paperNoticeAttempts.size) sessionStorage.setItem(paperNoticeAttemptKey, JSON.stringify([...paperNoticeAttempts.values()]));
    else sessionStorage.removeItem(paperNoticeAttemptKey);
  } catch {
    // This workspace can still check a submission in memory.
  }
}

function restorePaperNoticeAttempts(desk) {
  const allowed = new Set(desk.actor.role === "nurse" ? desk.visits.map(item => item.id) : []);
  let stored;
  try {
    const raw = sessionStorage.getItem(paperNoticeAttemptKey);
    stored = raw && raw.length <= 24_000 ? JSON.parse(raw) : [];
  } catch {
    stored = [];
  }
  for (const [id, item] of paperNoticeAttempts) {
    if (!allowed.has(id) || item.actor !== desk.actor.id) paperNoticeAttempts.delete(id);
  }
  for (const item of Array.isArray(stored) ? stored : []) {
    const command = item?.command;
    if (!(item?.actor === desk.actor.id && allowed.has(item.visit) && opaqueId.test(command?.request_id || "")
      && ["open", "unreached", "informed", "stopped"].includes(command.action)
      && /^\d{1,7}$/.test(command.revision) && /^\d+:(?:[a-f0-9]{32})?$/.test(command.assignment)
      && (command.action === "open" ? command.cycle === "" : opaqueId.test(command.cycle))
      && (command.action === "informed" ? ["current", "staff"].includes(command.source) : command.source === ""))) continue;
    if (!paperNoticeAttempts.has(item.visit)) paperNoticeAttempts.set(item.visit, item);
  }
  savePaperNoticeAttempts();
}

function paperFollowupGuide() {
  const { id: caseId, revision, reply_draft_scope: assignment } = visit;
  const url = "/api/visits/" + caseId;
  let notice = visit.appointment_notice;
  let outcome = visit.appointment_notice_result;
  let latest;
  const saved = paperNoticeAttempts.get(caseId)?.command;
  let attempt = saved?.revision === String(revision) && saved.assignment === assignment ? saved : undefined;
  if (saved && !attempt) clearAttempt();
  const output = h("textarea", { id: "paper-followup-text", readonly: true, rows: 5 });
  const status = h("p", { class: "helper", role: "status", tabindex: "-1" });
  const work = h("p", { class: "helper", hidden: true });
  const completed = h("p", { class: "helper", hidden: true });
  const copy = button("复制纸面指引", "secondary", async () => {
    if (!output.value) return;
    try {
      await navigator.clipboard.writeText(output.value);
      if (status.isConnected) status.textContent = "已复制，可抄到原出院单。";
    } catch {
      if (!output.isConnected) return;
      output.focus();
      output.select();
      status.textContent = "已选中纸面指引，可以手动复制。";
    }
  }, { disabled: true });
  const review = button("核对最新安排", "subtle", control => run(control, () => readGuide()));
  const register = button("已交代，登记待补告知", "secondary", control => run(control, () => record("open")), { hidden: true });
  const unreached = button("登记未联系上", "secondary", control => run(control, () => record("unreached")), { hidden: true });
  const informed = button("确认已向患者补告知", "primary", control => run(control, () => record("informed")), { hidden: true });
  const finish = button("结束待办（未补告知）", "subtle", control => {
    if (!window.confirm("这份随访已停止。确认结束本次待办，并明确记录未向患者补告知？")) return;
    void run(control, () => record("stopped"));
  }, { hidden: true });
  const reconcile = button("核对本次登记", "secondary", control => run(control, () => record(attempt?.action)), { hidden: true });
  const panel = h("section", { class: "pilot-later", id: "paper-followup-guide", "aria-label": "纸面随访指引",
    tabindex: "-1", hidden: true },
    h("p", { class: "helper" }, "可当面讲清楚，并补记到原出院单。"),
    h("div", { class: "pilot-field" },
      h("label", { class: "field-label", for: "paper-followup-text" }, "可抄到出院单的指引"), output),
    h("div", { class: "care-actions" }, copy, review), work, completed,
    h("div", { class: "care-actions" }, register, unreached, informed, finish, reconcile), status);
  const open = button("查看纸面随访指引", "subtle", control => run(control, show));

  const current = () => panel.isConnected && visit?.id === caseId && visit.reply_draft_scope === assignment;
  const accurate = () => ["current", "staff"].includes(latest?.appointment_status) && completeTravelSlot(latest.slot);

  function clearAttempt() {
    attempt = undefined;
    paperNoticeAttempts.delete(caseId);
    savePaperNoticeAttempts();
  }

  function syncActions() {
    work.hidden = !notice;
    if (notice) {
      const next = latest?.stopped ? "随访已停止，请联系负责医生核对后续安排。"
        : "请按院内记录核对患者或已确认联系人的号码。联系后登记结果。";
      const ref = !latest?.stopped && visit.hospital_patient_ref ? "患者编号 " + visit.hospital_patient_ref + "。" : "";
      work.textContent = appointmentNoticeText(notice) + "。当前负责：" + visit.coordinator + "。" + ref + next;
    }
    completed.hidden = !outcome;
    if (outcome) {
      completed.textContent = (outcome.action === "informed" ? "最近一次已补告知" : "最近一次待办结束，未登记补告知")
        + " · " + when.format(new Date(outcome.at)) + " · " + outcome.author;
    }
    register.hidden = !!attempt || !!notice || !latest || latest.stopped || !!accurate();
    unreached.hidden = !!attempt || !notice || !latest || latest.stopped;
    informed.hidden = !!attempt || !notice || !latest || latest.stopped || !accurate();
    finish.hidden = !!attempt || !notice || !latest?.stopped;
    reconcile.hidden = !attempt;
  }

  function show() {
    panel.hidden = false;
    panel.focus();
    return readGuide();
  }

  paperFollowupReaders.set(panel, show);
  syncActions();

  async function readGuide(receipt = "") {
    latest = undefined;
    copy.disabled = true;
    review.disabled = true;
    output.value = "";
    syncActions();
    status.textContent = receipt ? receipt + " 正在刷新当前安排。" : "正在核对当前安排。";
    let state;
    try {
      state = await request(url, undefined, {}, followupRequestTimeoutMs);
    } catch (problem) {
      if (!current()) return;
      if ([401, 403, 404].includes(problem.status)) throw problem;
      status.textContent = receipt ? receipt + " 当前安排暂未刷新，可再次核对。"
        : attempt ? "本次登记结果尚未确认。请核对本次登记。"
          : "暂时无法核对随访指引。请核对原出院单，也可以在这里再试。";
      return;
    } finally {
      review.disabled = false;
    }
    if (!current()) return;
    if (state?.id !== caseId || state.revision !== revision || state.reply_draft_scope !== assignment) {
      clearAttempt();
      syncActions();
      status.textContent = (receipt ? receipt + " " : "") + "随访安排已变化，请重新打开这份随访后核对。";
      return;
    }
    latest = state;
    notice = visit.appointment_notice = state.appointment_notice;
    outcome = visit.appointment_notice_result = state.appointment_notice_result;
    syncActions();
    if (state.stopped) {
      status.textContent = receipt || "随访已停止，原安排不可继续用于纸面指引。";
      return;
    }
    const contact = state.contact?.trim() || "请查看出院小结上的电话，或致电医院官方总机转随访科室。";
    let appointment = "复诊时间和地点待核对。出发前请联系随访科室。";
    if (accurate()) {
      const { day, time, place } = state.slot;
      appointment = "已核对的复诊安排：" + day + " " + time + "（北京时间），" + place + "。";
    } else if (state.appointment_status === "staff" && /^\d{4}-\d{2}-\d{2}$/.test(state.slot?.day || "")) {
      appointment = "出院单上的复诊日期：" + state.slot.day + "。时间和地点请核对出院单或咨询随访科室。";
    }
    output.value = ["出院后随访", "联系随访科室：" + contact, appointment].join("\n");
    copy.disabled = false;
    status.textContent = receipt || (attempt ? "本次登记结果尚未确认。请核对本次登记。" : "");
  }

  async function record(action) {
    if (!attempt && (!action || !latest)) return;
    attempt ??= {
      revision: String(revision), assignment, cycle: notice?.cycle || "", action,
      source: action === "informed" ? latest.appointment_status : "", request_id: crypto.randomUUID().replaceAll("-", ""),
    };
    const expected = attempt;
    const cycle = expected.cycle || expected.request_id;
    paperNoticeAttempts.set(caseId, { actor: overview.actor.id, visit: caseId, command: attempt });
    savePaperNoticeAttempts();
    syncActions();
    let result;
    try {
      result = await request(url + "/appointment-notice", expected, {}, followupRequestTimeoutMs);
      if (result?.saved !== true || result.cycle !== cycle || result.action !== expected.action) throw errorMessage(0);
    } catch (problem) {
      if (!current()) return;
      if ([401, 403, 404].includes(problem.status)) throw problem;
      if ([400, 409].includes(problem.status)) {
        clearAttempt();
        await readGuide(expected.action === "informed" ? "本次告知未登记。请核对安排，再确认是否需要重新告知。"
          : "本次操作未登记。请核对当前待办。");
      } else {
        syncActions();
        status.textContent = "本次登记结果尚未确认。请先核对本次登记。";
        reconcile.focus();
      }
      return;
    }
    if (!current()) return;
    clearAttempt();
    const event = { cycle, revision, action, at: result.at, author: result.author };
    const closed = action === "informed" || action === "stopped";
    notice = visit.appointment_notice = closed ? undefined : event;
    outcome = visit.appointment_notice_result = closed ? event : undefined;
    const receipt = { open: "已登记待补告知。", unreached: "已登记未联系上，待办仍保留。",
      informed: "已登记补告知。", stopped: "待办已结束，未登记补告知。" };
    await readGuide(receipt[action]);
    if (current()) status.focus();
  }
  return [open, panel];
}

function teamStatus() {
  const nurseCanIssue = overview.actor.role === "nurse" && !visit.stopped;
  const canInvite = nurseCanIssue && ["current", "staff"].includes(visit.appointment_status);
  const firstOnly = nurseCanIssue && visit.appointment_read_interrupted && (!visit.invitation_at || invitationAttempt?.firstOnly);
  const caption = invitationAttempt ? "核对本次生成" : firstOnly ? "生成随访入口"
    : visit.invitation_at ? "换一个邀请链接" : "生成患者邀请";
  return h("div", { class: "care-outcome team-invitation", id: "team-invitation-status", tabindex: "-1" },
    h("strong", {}, visit.stopped ? "复诊安排已停止" : visit.patient_opened_at ? "已收到患者端打开请求"
      : visit.invitation_at ? "已生成邀请 · 尚未收到患者端打开请求" : "已签署 · 待护士生成邀请"),
    !visit.stopped && visit.patient_opened_at && h("p", { class: "helper" }, "发放邀请后，请与患者核对能否看到随访安排。"),
    h("p", { class: "helper" }, "随访编号 " + caseRef(visit.id) + " · " + visit.doctor + "负责复诊 · " + visit.coordinator + "负责随访"),
    invitationReceiptSuperseded && h("p", { class: "helper", role: "status" }, "邀请已重新生成。本页的原链接已失效。"),
    firstOnly && h("p", { class: "helper" }, "院内预约暂时读不到。可以先给患者发随访入口，复诊安排另行核对。"),
    (canInvite || firstOnly) && button(caption, "secondary", control => {
      if (visit.invitation_at && !invitationAttempt && !window.confirm("原邀请链接和已登录的患者会话将失效。继续更换？")) return;
      void run(control, async () => {
        invitationAttempt ??= { id: crypto.randomUUID().replaceAll("-", ""), firstOnly: !!firstOnly };
        const attempt = invitationAttempt;
        let result;
        try {
          result = await request(endpoint("deliver"), { revision: String(visit.revision), request_id: attempt.id,
            ...(attempt.firstOnly ? { first_only: "1" } : {}) });
          if (result?.access_code !== null && !/^[A-Za-z0-9_-]{43}$/.test(result?.access_code || "")) throw errorMessage(0);
        } catch (problem) {
          if (problem.status >= 400 && problem.status < 500) invitationAttempt = undefined;
          else render();
          throw problem;
        }
        receipt = result.access_code || (attempt.firstOnly && !canInvite
          ? "上次的入口已生成。需要重新获取链接时，请先核对复诊安排。"
          : "上次的邀请已生成。需要获取链接时，请更换一个邀请。");
        bedsideReceipt = result.access_code ? { visit: visit.id, revision: visit.revision, invitation: attempt.id } : undefined;
        invitationReceiptSuperseded = false;
        invitationAttempt = undefined;
        await loadVisit(visit.id, { preserve: true }).catch(problem => { render(); throw problem; });
        render();
        workspace.querySelector("#invite-receipt")?.focus();
      });
    }, { id: "team-invitation-action" }),
    (nurseCanIssue || (overview.actor.role === "nurse" && (visit.appointment_notice
      || visit.appointment_notice_result || paperNoticeAttempts.has(visit.id)))) && paperFollowupGuide());
}

function addVoiceToForm(form, name, kind, context, onConflict, labels) {
  if (!overview.voice_ready) return;
  const input = form.elements.namedItem(name);
  const proofHeader = {
    "report-reply": "X-Voice-Doctor-Basis", "callback-note": "X-Voice-Callback-Basis", question: "X-Voice-Question-Basis",
  }[kind];
  async function reject(response, result, signal) {
    const problem = errorMessage(response.status, result);
    if (onConflict && [401, 404, 409].includes(problem.status) && !signal.aborted && input.isConnected && !busy) {
      await onConflict(problem);
    }
    throw problem;
  }
  const entry = voiceInput({
    h, button, input, labels,
    target: () => {
      if (!visit || updates?.planNeedsRefresh) return null;
      const headers = context();
      if (!headers) return null;
      return { path: endpoint("voice/" + visit.revision + "/" + kind),
        headers: { "X-Continu-Actor": overview.actor.id, ...headers } };
    },
    transcribe: async ({ path, headers }, blob, signal) => {
      const response = await fetch(path, { method: "POST", headers: { ...headers, "Content-Type": "audio/wav" },
        body: blob, signal });
      const result = await response.json().catch(() => null);
      if (!response.ok || typeof result?.text !== "string" || !result.text.trim()
          || (proofHeader && typeof result.basis !== "string")) return reject(response, result, signal);
      return result;
    },
    validate: proofHeader ? async ({ path, headers }, basis, signal) => {
      const response = await fetch(path, { cache: "no-store", headers: { ...headers, [proofHeader]: basis }, signal });
      if (response.status !== 204) return reject(response, await response.json().catch(() => null), signal);
    } : undefined,
  });
  if (entry) form.querySelector(".care-actions").before(entry);
}

function checkinVoiceTarget() {
  if (visit.stopped || reportSubmission || staleDetailedReport()) return null;
  const day = reportDay();
  if (!day) return null;
  const occurrence = selectedOccurrence;
  return occurrence ? (occurrenceIsCurrent(occurrence)
    ? { "X-Voice-Day": occurrence.day, "X-Voice-Schedule": occurrence.schedule } : null)
    : { "X-Voice-Day": day };
}

const summaryEvents = {
  no_answer: "未联系上", reached: "已接通，需继续", contacted: "已完成回访", declined: "暂不接受回访",
  booking: "登记回拨时间", original_reply: "原近况的医生回复", amended_reply: "更正版本的医生回复",
  trend_reply: "连续变化复核后的医生回复", question_reply: "随访留言回复",
};

function summaryTimestamp(value) {
  return value && when.format(new Date(value));
}

function summaryFacts(snapshot, openCallback) {
  const visibleReports = new Set(updates.entries.map(entry => entry.id));
  const preparation = snapshot.preparation || [];
  const pendingPreparation = preparation.filter(item => item.state === "pending");
  const records = (heading, items, empty) => h("details", { class: "pilot-later" }, h("summary", {}, heading),
    items.length ? h("ul", { class: "checkin-list" }, items) : h("p", { class: "helper" }, empty));
  return h("div", { class: "summary-facts" },
    h("p", { class: "helper" }, "期间 ", snapshot.from_day, " 至 ", snapshot.through_day, "，上海时间，含首尾两日。"),
    h("p", { class: "helper" }, "已签计划第 ", snapshot.revision, " 版 · ", snapshot.plan.provenance),
    h("p", { class: "helper" }, "计划记录的复诊日期 ", snapshot.plan.date, snapshot.plan.withdrawn && " · 已撤下",
      snapshot.plan.hospital_appointment && " · 院内预约 " + snapshot.plan.hospital_appointment),
    records("患者提交 · " + snapshot.reports.length, snapshot.reports.map(item => h("li", { class: "care-message" },
      h("strong", {}, summaryTimestamp(item.at), item.reply_context ? " · 患者对医生回复的补充"
        : " · 收到患者自报 · " + trends[item.original_trend]),
      h("p", { class: "record-text" }, item.original_body || "本次只选了变化。"),
      h("p", { class: "helper" }, "原提交计划第 ", item.revision, " 版",
        item.observation_day && [" · ", item.mode === "scheduled" ? "签到日期 " : "原填写日期 ", item.observation_day]),
      item.routine_unreviewed && h("p", { class: "helper" }, "例行签到 · 尚未人工核对"),
      item.amendment_id && [h("strong", {}, summaryTimestamp(item.amended_at), " · ",
        new Date(item.amended_at).toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }) > snapshot.through_day
          ? "本期记录的期后更正" : "患者最新更正", !item.reply_context && " · " + trends[item.trend]),
        h("p", { class: "record-text" }, item.body || "本次只选了变化。")],
      item.reply_context && checkinReplyContext(item, "summary"),
      h("div", { class: "care-actions" }, h("small", { class: "helper" }, "近况记录 ", caseRef(item.id)),
        visibleReports.has(item.id) && h("a", { href: "#checkin-" + item.id, class: "source-link summary-record-link" },
          "核对原近况")))), "此期间未查到已提交近况。"),
    records("医护记录 · " + snapshot.events.length, snapshot.events.map(item => h("li", { class: "care-message" },
      h("strong", {}, summaryTimestamp(item.at), " · ", summaryEvents[item.kind], " · ", item.author),
      item.note && h("p", { class: "record-text" }, item.note),
      item.next_at && h("p", {}, "登记时约定 ", summaryTimestamp(item.next_at)),
      h("small", { class: "helper" }, "记录 ", caseRef(item.target),
        item.version && (" · 更正版本 " + caseRef(item.version))))), "此期间没有回访登记或已签回复。"),
    preparation.length > 0 && records("医生签发的复诊准备 · " + preparation.length, preparation.map(item => {
      const status = { pending: "待患者核对", completed: "患者已确认核对",
        expired: "核对期限已过", superseded: "已由新安排替代" };
      return h("li", { class: "care-message" },
        h("strong", {}, "核对本次复诊安排 · " + status[item.state]),
        h("p", {}, "期限 " + item.due_day),
        item.completed_at && h("p", {}, "患者确认时间 " + summaryTimestamp(item.completed_at)),
        h("small", { class: "helper" }, "近况记录 " + caseRef(item.checkin),
          item.amendment && " · 更正版本 " + caseRef(item.amendment)));
    }), ""),
    h("section", { "aria-label": "当前未结随访" }, h("h4", {}, "当前未结随访"),
      snapshot.open_tasks.map(item => h("div", {},
        h("p", {}, item.kind === "contact" ? "护士回访" : "医生复核", " · ",
          summaryTimestamp(item.opened_at), " · ", caseRef(item.id),
          item.missing_days && " · 缺报 " + item.missing_days.replaceAll(",", "、"),
          item.next_callback && " · 当前约定回拨 " + summaryTimestamp(item.next_callback)),
        item.kind === "contact" && openCallback &&
          button("打开这条回访", "secondary", control => openCallback(control, item.id)))),
      snapshot.open_reports.map(item => h("p", {}, item.doctor_pending ? "已有医生待复核" : "近况待核对",
        " · ", summaryTimestamp(item.amended_at || item.at), " · ", caseRef(item.id))),
      pendingPreparation.map(item => h("p", {}, "复诊准备待患者核对 · " + item.due_day + " · " + caseRef(item.checkin))),
      snapshot.overdue_cutoffs.map(item => h("p", {}, "签到截止已过，待系统登记 · ", summaryTimestamp(item.cutoff_at))),
      snapshot.open_question && h("p", {}, "有随访留言待回复 · ", summaryTimestamp(snapshot.open_question.occurred_at)),
      !snapshot.open_tasks.length && !snapshot.open_reports.length && !pendingPreparation.length
        && !snapshot.overdue_cutoffs.length && !snapshot.open_question &&
        h("p", { class: "helper" }, "当前没有仍未结的随访事项。")));
}

function handoffSummaryPanel() {
  if (!teamRole() || visit.recovery) return null;
  const { id, revision } = visit;
  const actor = overview.actor.id;
  const today = updates.cadence?.date || new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  const start = new Date(Date.parse(today + "T12:00:00+08:00") - 6 * 86_400_000)
    .toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  if (summaryDraft?.id !== id || summaryDraft?.actor !== actor) {
    summaryDraft = { id, actor, revision, start, end: today, note: "", open: false, signed: [] };
  } else if (summaryDraft.revision !== revision) {
    Object.assign(summaryDraft, { revision, preview: undefined, attempt: undefined, pending: false, canArchive: false,
      message: "计划已有更新，重新核对后可使用原补充说明。" });
  }
  const state = summaryDraft;
  const valid = () => summaryDraft === state && overview?.actor.id === actor && visit?.id === id && visit.revision === revision;
  const status = h("p", { id: "followup-summary-status", class: "helper summary-status", role: "status", tabindex: "-1" },
    state.message);
  const result = h("div", { class: "summary-preview-results" });
  const form = formNode([
    field("start", "起始日期（上海时间）", state.start, { id: "summary-start", type: "date", max: today }),
    field("end", "截止日期（含当天）", state.end, { id: "summary-end", type: "date", max: today }),
  ], "整理小结", async values => {
    const response = await request(endpoint("summary?") + new URLSearchParams(values));
    if (!valid()) return;
    if (!response.snapshot || !Array.isArray(response.signed) || typeof response.basis !== "string") throw errorMessage(0);
    Object.assign(state, { preview: response, signed: response.signed, attempt: undefined, pending: false,
      canArchive: response.can_archive === true, message: "小结已整理，请核对原记录。" });
    paint();
    status.focus();
  });
  form.addEventListener("input", () => {
    if (state.sending || state.pending) return;
    const values = Object.fromEntries(new FormData(form));
    Object.assign(state, values, { preview: undefined, attempt: undefined, message: "" });
    paint();
  });
  function archiveControl(item) {
    const labels = {
      confirmed: "已确认院内接收", pending: "院内接收结果待确认", not_found: "暂未查到院内接收回执", conflict: "院内记录不一致，请联系医院核对",
    };
    const stage = item.archive?.state || "unsent";
    const sending = item.revision === revision && (stage === "unsent" || stage === "not_found");
    const action = button(sending ? "确认送交院内归档" : "核对院内接收回执", "secondary",
      control => run(control, async () => {
        try {
          const receipt = await request(endpoint("summary/" + item.id + "/archive"),
            sending ? { confirmed: "1" } : undefined, {}, followupRequestTimeoutMs);
          if (!valid()) return;
          if (!["unsent", ...Object.keys(labels)].includes(receipt.state)) throw errorMessage(0);
          item.archive = receipt;
        } catch (problem) {
          if (!valid()) return;
          if (problem.status && ![408, 502, 503, 504].includes(problem.status)) throw problem;
          item.archive = { state: "pending" };
        }
        state.message = labels[item.archive.state] || "这份小结尚未送交院内。";
        paint();
        status.focus();
      }));
    return h("div", { class: "care-actions team-inline" },
      labels[stage] && h("p", { class: "helper" }, labels[stage],
        item.archive.document && " · " + item.archive.document,
        item.archive.checked_at && " · " + summaryTimestamp(item.archive.checked_at)),
      stage !== "confirmed" && action);
  }

  const links = () => h("ul", { class: "summary-signed-list" }, state.signed.map(item => h("li", {},
    h("a", { class: "source-link", href: endpoint("summary/" + item.id + "/print"), target: "_blank", rel: "noopener noreferrer" },
      "打开已签小结 · " + summaryTimestamp(item.signed_at) + " · " + item.author),
    state.canArchive && (item.revision === revision || item.archive) && archiveControl(item))));

  function openCallback(control, taskId) {
    const preview = state.preview;
    return run(control, async () => {
      if (!await loadVisit(id, { preserve: true, timeoutMs: followupRequestTimeoutMs }) || !valid() || state.preview !== preview) return;
      const current = updates.cadence?.tasks.some(task => task.kind === "contact" && task.id === taskId && !task.closed_at);
      const task = current && document.getElementById("cadence-work-" + taskId);
      if (task) {
        task.focus();
      } else {
        state.message = "这条回访已结束或已经交接。可以重新整理小结。";
        const notice = document.getElementById("followup-summary-status");
        if (notice) {
          notice.textContent = state.message;
          notice.focus();
        }
      }
    });
  }

  function paint() {
    status.textContent = state.message || "";
    result.replaceChildren();
    const current = state.preview;
    if (current) result.append(summaryFacts(current.snapshot, overview.actor.role === "nurse" ? openCallback : undefined));
    if (current?.can_sign) {
      const fieldset = field("note", "医生补充（可选）", state.note, {
        id: "summary-note", tag: "textarea", rows: 3, maxlength: 1200, required: null, readonly: state.pending || state.sending,
      });
      const entry = fieldset.querySelector("textarea");
      entry.addEventListener("input", () => { if (!state.sending && !state.pending) state.note = entry.value; });
      result.append(fieldset, button(state.pending ? "核对本次签署" : "签署小结", "primary", control =>
        run(control, async () => {
          const data = { ...state.attempt };
          if (!state.pending) Object.assign(data, {
            revision: String(revision), start: current.snapshot.from_day, end: current.snapshot.through_day,
            basis: current.basis, note: state.note, request_id: crypto.randomUUID(),
          });
          state.attempt = data;
          state.sending = true;
          entry.readOnly = true;
          for (const input of form.elements) input.disabled = true;
          try {
            const signed = await request(endpoint("summary"), data);
            if (!valid()) return;
            if (!opaqueId.test(signed?.id || "")) throw errorMessage(0);
            Object.assign(state, { preview: undefined, pending: false, attempt: undefined, note: "",
              message: "已签署。可以打开本次小结打印或留档。", signed: [signed, ...state.signed.filter(item => item.id !== signed.id)] });
          } catch (problem) {
            if (!valid()) return;
            if (problem.status === 409) {
              Object.assign(state, { preview: undefined, pending: false, attempt: undefined, message: problem.message });
            } else if (!problem.status || problem.status >= 500) {
              Object.assign(state, { pending: true, message: "签署结果暂未确认。可以核对本次签署。" });
            } else throw problem;
          } finally {
            state.sending = false;
            if (valid()) paint();
          }
          if (valid()) status.focus();
        })));
    }
    if (state.signed.length) result.append(links());
    for (const input of form.elements) input.disabled = !!(state.sending || state.pending);
  }
  const panel = h("details", { class: "pilot-later staff-handoff-summary", open: state.open },
    h("summary", {}, "院外随访小结"), form, status, result);
  panel.addEventListener("toggle", () => { if (valid()) state.open = panel.open; });
  paint();
  return panel;
}

function checkinPanel() {
  if (!updates) return null;
  const isPatient = overview.actor.role === "patient";
  const stale = staleDetailedReport();
  const report = isPatient && !visit.stopped && formNode([
    selector("trend", "和上次比怎么样？", Object.entries(trends), { initial: checkinDraft.trend }),
    field("body", "想告诉护士的变化", checkinDraft.body, { tag: "textarea", maxlength: maxCheckinLength, rows: 3,
      placeholder: "可以写下感觉、开始时间和已经测到的数据" }),
  ], "提交近况", values => {
    if (!checkinDraft.requireIndependent && !staleDetailedReport() && updates.available) {
      return submitReport(values, "#checkin-title", selectedOccurrence);
    }
  });
  if (report) {
    report.id = "patient-checkin-form";
    addVoiceToForm(report, "body", "checkin", checkinVoiceTarget);
    report.querySelector('button[type="submit"]').disabled = stale || !!checkinDraft.requireIndependent || !updates.available;
    if (reportSubmission) [...report.elements].forEach(control => { control.disabled = true; });
    const trend = report.elements.namedItem("trend");
    report.addEventListener("input", event => {
      const explicitTrend = event.target === trend ? !!trend.value : checkinDraft.explicitTrend;
      checkinDraft = { ...checkinDraft, trend: trend.value, body: report.elements.namedItem("body").value, explicitTrend };
      if (hasDetailedReportInput()) checkinDraftDay ??= selectedOccurrence?.day || reportDay();
      else if (!separateReport && checkinDraftDay === reportDay()) checkinDraftDay = undefined;
      if (selectedOccurrence && occurrenceIsCurrent(selectedOccurrence)) {
        if (event.target === trend) {
          scheduledDraft = { ...selectedOccurrence, trend: trend.value };
          const quick = workspace.querySelector("#scheduled-trend");
          if (quick) quick.value = trend.value;
        }
        const submit = workspace.querySelector('#scheduled-checkin-form button[type="submit"]');
        if (submit && !busy) submit.textContent = scheduledConfirmation(selectedOccurrence);
      }
    });
  }
  return h("section", { class: "panel care-detail checkin-panel", id: "followup-updates", "aria-label": "近况记录" },
    h("div", { class: "care-detail-heading" }, h("h2", { id: "checkin-title", tabindex: "-1" },
      isPatient ? visit.stopped || updates.planEnded ? "近况记录" : "报个近况" : "患者近况"),
      !isPatient && statusTag("open", "最近 " + updates.days + " 天")),
    !isPatient && updates.cadence && [cadencePanel(), cadenceReplySection(false)],
    !isPatient && handoffSummaryPanel(),
    isPatient && receptionNotice("checkin"),
    report && [
      h("div", { id: "scheduled-draft-warning", "aria-live": "polite" },
        detailedReportNotice(stale)),
      !updates.planEnded && !updates.planNeedsRefresh && [bloodPressurePanel(), bodyWeightPanel()],
      patientReportDraftControls(report),
      !updates.planEnded && !updates.planNeedsRefresh && [
        homeMeasurementDrafts["home-glucose-panel"] && bloodGlucosePanel(),
        homeMeasurementDrafts["home-temperature-panel"] && bodyTemperaturePanel(),
        homeMeasurementDrafts["home-peak-flow-panel"] && peakFlowPanel(),
        homeMeasurementDrafts["home-oxygen-panel"] && oxygenPanel(),
      ],
      h("p", { id: "report-insert-status", class: "helper", role: "status" }),
      report,
    ],
    isPatient && visit.stopped && checkinDraft.body && h("blockquote", {}, checkinDraft.body),
    isPatient && visit.recovered_history_at && h("p", { class: "helper" },
      "如果 " + when.format(new Date(visit.recovered_history_at)) + " 之后已报近况但这里找不到，可联系随访科室核对。"),
    isPatient && h("div", { id: "patient-signed-reply-preview", hidden: true }),
    checkinEntries(isPatient),
    overview.actor.role === "doctor" && archivedReportReplies());
}

function patientReportDraftControls(form) {
  const scope = patientPlanContext({ trackAction: false });
  const url = "/api/visits/" + scope.id + "/report-draft";
  if (patientReportDraftEditor?.visit !== scope.id || patientReportDraftEditor?.actor !== scope.actor) {
    patientReportDraftEditor = { visit: scope.id, actor: scope.actor, revision: scope.revision, message: "" };
  }
  const state = patientReportDraftEditor;
  if (state.revision !== scope.revision) {
    Object.assign(state, { revision: scope.revision, attempt: undefined, remote: undefined,
      message: state.attempt ? "随访安排已更新，可以核对原来保存的草稿。" : "" });
  }

  const actions = h("div", { class: "care-actions" });
  const status = h("p", { role: "status", class: "helper", tabindex: "-1" });
  const preview = h("div", {});
  const controls = h("div", { id: "patient-report-draft-controls", "data-active-followup": "" }, actions, status, preview);
  const active = () => controls.isConnected && scope.current() && patientReportDraftEditor === state;
  const metadata = () => visit.report_draft || { generation: 0, saved_at: null };
  const snapshot = () => ({
    mode: selectedOccurrence ? "scheduled" : separateReport ? "separate" : "ordinary",
    prepared_day: checkinDraftDay || selectedOccurrence?.day || reportDay(),
    origin_revision: String(checkinDraft.originRevision || selectedOccurrence?.revision || scope.revision),
    body: checkinDraft.body.trim(),
    trend: checkinDraft.explicitTrend || checkinDraft.trend !== "unsure" ? checkinDraft.trend : "",
    ...(selectedOccurrence && { schedule: selectedOccurrence.schedule, day: selectedOccurrence.day,
      schedule_revision: selectedOccurrence.revision }),
  });
  const save = button("保存草稿", "subtle", control => run(control, async () => {
    const current = metadata();
    if (current.saved_at && state.linked !== current.generation) {
      await readSaved(false);
      return;
    }
    await write("save", current.generation);
  }));
  const resume = button("", "secondary", control => run(control, () => readSaved(true)));
  const retry = button("", "secondary", control => run(control, () => write()));
  function refreshButtons() {
    const typed = hasDetailedReportInput();
    save.disabled = !typed || !!reportSubmission;
    save.hidden = !!state.attempt;
    resume.hidden = !!state.attempt || !metadata().saved_at || !!reportSubmission;
    resume.textContent = !typed && state.linked !== metadata().generation ? "继续上次草稿" : "核对已保存草稿";
    retry.hidden = !state.attempt || !!reportSubmission;
    retry.textContent = state.attempt?.action === "discard" ? "重试移除草稿" : "重试保存草稿";
    const message = state.message || (typed && !state.linked ? "填写内容仅保留在当前页面，尚未保存。" : "");
    status.hidden = !message;
    status.textContent = message;
  }

  function setMetadata(result) {
    if (!Number.isInteger(result?.generation) || result.generation < 0
        || (result.draft !== null && (typeof result.draft?.body !== "string" || !result.draft.saved_at))) throw errorMessage(0);
    visit.report_draft = { generation: result.generation, saved_at: result.draft?.saved_at || null };
  }

  function paintChoices() {
    const saved = state.remote;
    const draft = saved?.draft;
    preview.replaceChildren();
    if (!draft) return;
    const use = button("继续这份草稿", "primary", () => {
      if (!active() || busy || reportSubmission || state.remote !== saved) return;
      if (hasDetailedReportInput() && !window.confirm("使用这份已保存草稿，并替换当前页面的文字？")) return;
      apply(saved);
    });
    const replace = button("用此页内容替换已保存草稿", "subtle", control =>
      run(control, () => write("save", saved.generation)));
    const discard = button("移除已保存草稿", "subtle", control => {
      if (!window.confirm("移除账号中的草稿？当前页面填写的内容会保留。")) return;
      void run(control, () => write("discard", saved.generation));
    });
    preview.append(h("div", { class: "care-outcome" },
      h("strong", {}, "已保存的草稿"),
      h("p", { class: "helper" }, "原填写日期 " + draft.prepared_day + " · 保存于 " + when.format(new Date(draft.saved_at))),
      h("p", { class: "helper" }, (draft.occurrence ? draft.occurrence.day + " 的签到"
        : draft.mode === "separate" ? "独立近况" : "近况")
        + (draft.trend ? " · " + trends[draft.trend] : "")),
      draft.body && h("blockquote", {}, draft.body),
      h("div", { class: "care-actions" }, use, hasDetailedReportInput() && replace, discard)));
  }

  function apply(saved) {
    const draft = saved.draft;
    checkinDraft = { body: draft.body, trend: draft.trend || (draft.occurrence || draft.mode === "scheduled" ? "" : "unsure"),
      originRevision: draft.origin_revision, explicitTrend: !!draft.trend };
    checkinDraftDay = draft.prepared_day;
    selectedOccurrence = draft.occurrence || undefined;
    separateReport = draft.mode === "separate";
    form.elements.body.value = checkinDraft.body;
    form.elements.trend.value = checkinDraft.trend;
    if (selectedOccurrence && occurrenceIsCurrent(selectedOccurrence)) {
      scheduledDraft = { ...selectedOccurrence, trend: checkinDraft.trend };
      const quickChoice = document.getElementById("scheduled-trend");
      if (quickChoice) quickChoice.value = checkinDraft.trend;
      const quickSubmit = workspace.querySelector('#scheduled-checkin-form button[type="submit"]');
      if (quickSubmit) quickSubmit.textContent = scheduledConfirmation(selectedOccurrence);
    }
    state.linked = saved.generation;
    state.remote = undefined;
    state.message = "已打开保存的草稿，尚未提交给护士。";
    refreshScheduledDraftGate();
    paintChoices();
    refreshButtons();
    form.elements.body.focus();
  }

  async function readSaved(allowOpen, expectedGeneration) {
    if (!active() || reportSubmission) return;
    state.remote = undefined;
    paintChoices();
    state.message = "正在核对已保存的草稿…";
    refreshButtons();
    try {
      const saved = await request(url, undefined, {}, followupRequestTimeoutMs);
      if (!active()) return;
      setMetadata(saved);
      const changed = expectedGeneration !== undefined && saved.generation !== expectedGeneration;
      if (allowOpen && saved.draft && !changed && !hasDetailedReportInput()) {
        apply(saved);
        return;
      }
      state.remote = saved;
      state.message = !saved.draft ? "当前没有已保存的草稿。"
        : changed ? "已保存的草稿有更新。请核对后选择是否继续。" : "核对后可以选择保留哪一份。";
      paintChoices();
    } catch (problem) {
      if (!active()) return;
      if ([401, 404].includes(problem.status)) throw problem;
      state.message = "暂时无法核对已保存的草稿，可以重试。";
    }
    refreshButtons();
    status.focus();
  }

  async function write(action, generation) {
    if (!active() || reportSubmission) return;
    if (!state.attempt) {
      if (action === "save" && !hasDetailedReportInput()) return;
      state.attempt = { action, revision: String(scope.revision), generation: String(generation), request_id: crypto.randomUUID(),
        ...(action === "save" && snapshot()) };
    }
    const command = state.attempt;
    try {
      const result = await request(url, command, {}, followupRequestTimeoutMs);
      if (!active()) return;
      setMetadata(result);
      if (command.action === "save" && (!result.draft || result.generation !== Number(command.generation) + 1)) throw errorMessage(0);
      if (command.action === "discard" && result.draft) throw errorMessage(0);
      state.attempt = state.remote = undefined;
      state.linked = command.action === "save" ? result.generation : undefined;
      const sent = Object.fromEntries(Object.keys(snapshot()).map(key => [key, command[key]]));
      const changed = command.action === "save" && JSON.stringify(sent) !== JSON.stringify(snapshot());
      state.message = command.action === "save"
        ? "草稿已保存到随访账号，尚未提交给护士。" + (changed ? "此页有新改动，尚未保存。" : "")
        : "已移除账号中的草稿。";
    } catch (problem) {
      if (!active()) return;
      if (problem.status === 409) {
        state.attempt = undefined;
        await readSaved(false);
        return;
      }
      if ([400, 401, 403, 404].includes(problem.status)) {
        state.attempt = undefined;
        refreshButtons();
        throw problem;
      }
      state.message = command.action === "discard" ? "暂未确认草稿是否移除，可以重试。"
        : "暂未确认保存结果。这页仍保留填写内容，可以重试保存。";
    }
    paintChoices();
    refreshButtons();
    status.focus();
  }

  actions.append(save, resume, retry);
  form.addEventListener("input", () => {
    if (!active()) return;
    if (!state.attempt && state.linked && !state.remote) state.message = "此页有新改动，尚未保存。";
    refreshButtons();
  });
  refreshButtons();
  paintChoices();
  patientReportDraftReaders.set(controls, generation => readSaved(true, generation));
  return controls;
}

function homeMeasurementPanel({ id, title, fields, hint, format, invalid, independent = false, timeLabel = "测量时间（北京时间）" }) {
  const scope = patientPlanContext({ trackAction: false });
  const draft = homeMeasurementDrafts[id] ??= { open: false };
  const status = h("p", { class: "helper", role: "status", tabindex: "-1", hidden: true });
  const form = h("form", { class: "care-form pilot-form home-measurement-form" },
    fields(draft),
    field("measured_at", timeLabel, draft.measured_at || "", {
      id: id.replace("-panel", "-time"), type: "datetime-local",
    }),
    h("p", { class: "helper" }, hint),
    h("div", { class: "care-actions" },
      button("填入当前时间", "subtle", () => {
        if (busy || !scope.current()) return;
        form.elements.measured_at.value = draft.measured_at = shanghaiDateTimeInput(Date.now());
      }),
      h("button", { type: "submit", class: "secondary", "data-measurement-mode": independent ? "" : null },
        independent && !selectedOccurrence ? "加到独立近况" : "加到近况草稿")), status);
  const panel = h("details", { id, class: "pilot-later", "data-home-measurement": "", open: draft.open },
    h("summary", {}, title), form);
  panel.addEventListener("measurement-plan-update", () => {
    const locked = !scope.current();
    const editing = form.contains(document.activeElement);
    for (const control of form.elements) control.disabled = locked;
    status.hidden = !locked;
    status.textContent = locked ? (updates.planEnded ? "本次随访已结束。"
      : "随访安排有更新。已保留你填的读数，打开最新安排后可继续。") : "";
    if (locked && editing) status.focus({ preventScroll: true });
  });
  panel.addEventListener("toggle", () => {
    if (panel.isConnected && scope.current()) draft.open = panel.open;
  });
  const remember = event => {
    if (scope.current() && event.target.name) draft[event.target.name] = event.target.value;
  };
  form.addEventListener("input", remember);
  form.addEventListener("change", remember);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (busy || !scope.current()) return;
    const values = new FormData(form);
    const at = String(values.get("measured_at"));
    const note = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(at) && at <= shanghaiDateTimeInput(Date.now())
      ? format(values, at.replace("T", " ") + "（北京时间）") : "";
    if (!note) {
      status.hidden = false;
      status.textContent = invalid;
      status.focus();
      return;
    }
    if (addToReportDraft(note, status)) {
      if (independent && !selectedOccurrence) keepIndependentReport();
      form.reset();
      for (const control of form.elements) if (control.name) control.value = draft[control.name] = "";
      draft.open = false;
      panel.open = false;
    }
  });
  return panel;
}

function bloodPressurePanel() {
  const reading = (draft, name, label) => field(name, label, draft[name] || "", {
    id: "home-bp-" + name, inputmode: "numeric", pattern: "[0-9０-９]{1,3}", maxlength: 3,
  });
  return homeMeasurementPanel({
    id: "home-bp-panel", title: "记录一次自测血压",
    fields: draft => h("div", { class: "home-bp-readings" },
      reading(draft, "systolic", "高压（收缩压）"), reading(draft, "diastolic", "低压（舒张压）")),
    hint: "照血压计填写，单位为毫米汞柱（mmHg）。",
    invalid: "请核对两项读数和测量时间。",
    format: (values, time) => {
      const higher = String(values.get("systolic")).normalize("NFKC");
      const lower = String(values.get("diastolic")).normalize("NFKC");
      if (![higher, lower].every(value => /^[0-9]{1,3}$/.test(value) && Number(value) > 0)) return "";
      return "家庭自测血压 " + time + "\n高压 " + higher + " mmHg，低压 " + lower + " mmHg";
    },
  });
}

function bodyWeightPanel() {
  const units = { kg: "kg", jin: "斤" };
  return homeMeasurementPanel({
    id: "home-weight-panel", title: "记录一次居家体重", independent: true, timeLabel: "称重时间（北京时间）",
    fields: draft => [
      field("reading", "体重秤读数", draft.reading || "", { id: "home-weight-reading", inputmode: "decimal", maxlength: 12 }),
      selector("unit", "体重秤显示的单位", [["kg", "公斤（kg）"], ["jin", "斤"]], {
        id: "home-weight-unit", initial: draft.unit || "",
      }),
    ],
    hint: "照体重秤填写原数与单位。加入草稿后可以检查，再提交给随访人员。",
    invalid: "请核对读数、单位和测量时间。",
    format: (values, time) => {
      const reading = String(values.get("reading")).normalize("NFKC").trim();
      const unit = values.get("unit");
      if (!/^[0-9]+(?:\.[0-9]+)?$/.test(reading) || Number(reading) <= 0 || !Object.hasOwn(units, unit)) return "";
      return "居家体重 " + time + "\n读数 " + reading + " " + units[unit];
    },
  });
}

function bloodGlucosePanel() {
  const units = [["mmol/L", "mmol/L"], ["mg/dL", "mg/dL"], ["unknown", "单位待核对"]];
  return homeMeasurementPanel({
    id: "home-glucose-panel", title: "记录一次指尖血糖",
    fields: draft => [
      field("reading", "血糖仪读数", draft.reading || "", { id: "home-glucose-reading", inputmode: "decimal", maxlength: 12 }),
      selector("unit", "仪器显示的单位", units, { id: "home-glucose-unit", initial: draft.unit || "" }),
    ],
    hint: "填写本次随访患者的读数。提交近况后，负责该患者的随访医护可以看到。",
    invalid: "请核对仪器显示的读数、单位和测量时间。",
    format: (values, time) => {
      const reading = String(values.get("reading")).normalize("NFKC").trim();
      const unit = values.get("unit");
      if (!/^[0-9]+(?:\.[0-9]+)?$/.test(reading) || !units.some(([value]) => value === unit)) return "";
      return "家庭指尖血糖 " + time + "\n读数 " + reading + (unit === "unknown" ? "（单位待核对）" : " " + unit);
    },
  });
}

function bodyTemperaturePanel() {
  const units = [["C", "℃（摄氏度）"], ["F", "℉（华氏度）"], ["unknown", "单位待核对"]];
  const sites = [["armpit", "腋下"], ["ear", "耳温"], ["forehead", "额温"], ["mouth", "口温"],
    ["rectal", "肛温"], ["unknown", "部位待核对"]];
  return homeMeasurementPanel({
    id: "home-temperature-panel", title: "记录一次居家体温", independent: true, timeLabel: "测温时间（北京时间）",
    fields: draft => [
      field("reading", "体温计读数", draft.reading || "", { id: "home-temperature-reading", inputmode: "decimal", maxlength: 10 }),
      selector("unit", "体温计的单位", units, { id: "home-temperature-unit", initial: draft.unit || "" }),
      selector("site", "测温部位", sites, { id: "home-temperature-site", initial: draft.site || "" }),
    ],
    hint: "照抄仪器读数。看不清单位或记不准部位时，可以选待核对。",
    invalid: "请核对体温计的读数、单位、部位和时间。",
    format: (values, time) => {
      const reading = String(values.get("reading")).normalize("NFKC").trim();
      const unit = { C: "℃", F: "℉", unknown: "（单位待核对）" }[values.get("unit")];
      const site = sites.find(([key]) => key === values.get("site"));
      if (!/^[0-9]+(?:\.[0-9]+)?$/.test(reading) || !unit || !site) return "";
      return "家庭测温 " + time + "\n" + site[1] + " " + reading + " " + unit;
    },
  });
}

function peakFlowPanel() {
  const units = [["lpm", "L/min"], ["lps", "L/s"], ["unknown", "单位待核对"]];
  return homeMeasurementPanel({
    id: "home-peak-flow-panel", title: "记录一次呼气峰流速", independent: true, timeLabel: "峰流速测量时间（北京时间）",
    fields: draft => [
      field("reading", "峰流速仪读数", draft.reading || "", { id: "home-peak-flow-reading", inputmode: "decimal", maxlength: 12 }),
      selector("unit", "峰流速仪的单位", units, { id: "home-peak-flow-unit", initial: draft.unit || "" }),
    ],
    hint: "照抄仪器读数。看不清单位时，可以选待核对。",
    invalid: "请核对峰流速仪的读数、单位和测量时间。",
    format: (values, time) => {
      const reading = String(values.get("reading")).normalize("NFKC").trim();
      const unit = values.get("unit");
      const shown = units.find(([key]) => key === unit)?.[1];
      if (!/^[0-9]+(?:\.[0-9]+)?$/.test(reading) || !shown) return "";
      return "家庭呼气峰流速 " + time + "\n" + reading + (unit === "unknown" ? "（单位待核对）" : " " + shown);
    },
  });
}

function oxygenPanel() {
  const oxygenUse = [["no", "未吸氧"], ["yes", "在吸氧"], ["unknown", "不清楚"]];
  return homeMeasurementPanel({
    id: "home-oxygen-panel", title: "记录一次指夹血氧", independent: true,
    fields: draft => [
      field("reading", "血氧仪显示的 SpO₂（%）", draft.reading || "", {
        id: "home-oxygen-reading", inputmode: "decimal", maxlength: 10,
      }),
      selector("oxygen", "测量时是否在吸氧（选填）", oxygenUse, {
        id: "home-oxygen-use", initial: draft.oxygen || "", required: false,
      }),
    ],
    hint: "填写仪器 SpO₂ 栏的百分比。PR 是脉搏。近况里会显示这是你用指夹血氧仪测得的读数。",
    invalid: "请核对 SpO₂ 百分比和你测量的时间。",
    format: (values, time) => {
      const reading = String(values.get("reading")).normalize("NFKC").trim().replace(/%$/, "").trimEnd();
      if (!/^[0-9]+(?:\.[0-9]+)?$/.test(reading) || !(Number(reading) > 0 && Number(reading) <= 100)) return "";
      const use = oxygenUse.find(([key]) => key === values.get("oxygen"))?.[1];
      return "家庭指夹血氧 " + time + "\nSpO₂ " + reading + "%" + (use ? "\n测量时是否吸氧：" + use : "");
    },
  });
}

function showHomeMeasurement(id, create) {
  if (busy || !patientPlanContext({ trackAction: false }).current()) return;
  const report = workspace.querySelector("#patient-checkin-form");
  if (!report) return;
  let panel = document.getElementById(id);
  if (!panel) {
    panel = create();
    report.before(panel);
  }
  panel.open = true;
  panel.querySelector("input")?.focus();
}

function receptionRequired(control) {
  control.dataset.needsReception = "";
  control.disabled = !visit.coordinator_active;
  return control;
}

function receptionNotice(surface) {
  const id = surface + "-reception";
  const available = updates.available;
  const plannedRefresh = updates.planNeedsRefresh;
  const ended = !updates.planVersionChanged && (visit.stopped || updates.planEnded);
  const forScheduled = surface === "cadence" && !!updates.cadence?.today;
  const text = ended ? "本次随访已结束。可以查看原记录或联系科室。"
    : plannedRefresh ? "随访安排有更新。请重新打开最新安排，原草稿会保留。"
    : !available ? (forScheduled ? "签到暂不能提交。" : "线上近况暂不能提交。") + "本页填写的内容会保留。"
    : updates.receivingRestored ? "随访人员已可接收，可以继续填写和提交。" : "";
  return h("div", { id, class: text ? "care-outcome reception-notice" : null, hidden: !text },
    h("p", { id: id + "-status", tabindex: "-1", role: surface === "cadence" ? "status" : null }, text),
    !available && h("div", { class: "care-actions" },
      (!visit.stopped || plannedRefresh) && button(ended ? "查看原记录" : plannedRefresh ? "打开最新随访安排" : "重新查看能否提交", "secondary", control =>
        run(control, async () => {
          if (!await loadVisit(visit.id, { preserve: true })) return;
          const target = updates.available && (surface === "checkin" ? "#body" : "#scheduled-trend");
          (workspace.querySelector(target || "#" + id + "-status") || workspace.querySelector("#reminder-checkin-title"))?.focus();
        }), { id: id + "-refresh" }),
      h("a", { id: id + "-phone", href: "#followup-contact", class: "source-link" }, "查看随访电话")));
}

function applyPatientReception(reception) {
  const versionChanged = reception.revision !== visit.revision;
  const planChanged = versionChanged || reception.stopped !== visit.stopped;
  const ended = !versionChanged && reception.stopped && !visit.stopped;
  const available = !planChanged && reception.available;
  const active = !planChanged && reception.active;
  const coordinator = planChanged ? visit.coordinator : reception.coordinator;
  const changed = visit.coordinator_active !== active || visit.coordinator !== coordinator
    || updates.available !== available || !!updates.planNeedsRefresh !== planChanged
    || !!updates.planVersionChanged !== versionChanged || !!updates.planEnded !== ended;
  if (!changed) return false;

  const previousFocus = document.activeElement;
  const wasEnded = updates.planEnded;
  if (updates.available !== available) updates.receivingRestored = available;
  updates.available = available;
  updates.can_amend = active;
  updates.planNeedsRefresh = planChanged;
  updates.planVersionChanged = versionChanged;
  updates.planEnded = ended;
  if (planChanged || !available) refreshPatientHomeAction(null);
  if (planChanged) closePatientQuestionHistory();
  for (const panel of workspace.querySelectorAll("[data-home-measurement]")) {
    panel.dispatchEvent(new Event("measurement-plan-update"));
  }
  visit.coordinator_active = active;
  visit.coordinator = coordinator;
  const contact = workspace.querySelector("#followup-contact-heading");
  if (contact) contact.textContent = contactHeading(true);
  const contactText = workspace.querySelector("#followup-contact-text");
  if (contactText) contactText.textContent = versionChanged ? "科室联系方式待核对。" : visit.contact;
  const contactHint = workspace.querySelector("#followup-contact-fallback");
  if (contactHint) {
    contactHint.textContent = contactFallback();
    contactHint.hidden = !contactHint.textContent;
  }
  const reloadContact = workspace.querySelector("#followup-contact-reload");
  if (reloadContact) reloadContact.hidden = !versionChanged;
  for (const control of workspace.querySelectorAll("[data-followup-phone]")) control.hidden = versionChanged;
  const contactShare = workspace.querySelector("#family-contact-toggle");
  if (contactShare) contactShare.hidden = versionChanged || ended || visit.withdrawn;
  if (versionChanged || ended) {
    const panel = workspace.querySelector("#family-contact-panel");
    if (panel && !panel.hidden) {
      const focused = panel.contains(previousFocus);
      panel.replaceChildren();
      panel.hidden = true;
      contactShare?.setAttribute("aria-expanded", "false");
      if (focused) (versionChanged ? reloadContact : workspace.querySelector("#followup-contact"))?.focus({ preventScroll: true });
    }
  }
  const unverified = ["changed", "unavailable"].includes(visit.appointment_status);
  for (const control of workspace.querySelectorAll("[data-followup-slot]")) control.hidden = planChanged || unverified;
  for (const history of workspace.querySelectorAll("#patient-plan-history, #patient-timeline")) {
    const region = history.closest(".timeline-access") || history;
    region.hidden = planChanged;
    if (planChanged) {
      if (region.contains(previousFocus)) workspace.querySelector("#reload-followup-plan")?.focus({ preventScroll: true });
      history.dispatchEvent(new Event("plan-history-close"));
    }
  }
  if (planChanged) {
    for (const [selector, noticeSelector, message] of [
      ["#save-appointment-details", "#appointment-download-status", "安排需要重新核对。本次没有下载。"],
      ["#copy-appointment-place", "#appointment-copy-status", "安排需要重新核对。本次没有复制。"],
    ]) {
      const control = workspace.querySelector(selector);
      if (control && (control.disabled || previousFocus === control)) {
        const notice = workspace.querySelector(noticeSelector);
        notice.textContent = message;
        if (previousFocus === control) notice.focus({ preventScroll: true });
      }
    }
  }
  const planControls = [...workspace.querySelectorAll("[data-active-followup]")];
  const moveFromEndedPlan = ended && planControls.some(control => control.contains(previousFocus));
  for (const control of planControls) control.hidden = ended;
  for (const control of workspace.querySelectorAll("[data-followup-record-link]")) {
    if (control.hasAttribute("data-reply-report-link")) {
      updateReplyActionLink(control);
      if (control.hidden && control === previousFocus) workspace.querySelector("#checkin-title")?.focus({ preventScroll: true });
      continue;
    }
    if (!reportSubmission) {
      const label = control.querySelector(".record-label") || control;
      label.textContent = ended ? "查看近况记录" : control.dataset.followupRecordLink;
    }
  }
  const checkinTitle = workspace.querySelector("#checkin-title");
  if (checkinTitle) checkinTitle.textContent = (ended || visit.stopped) ? "近况记录" : "报个近况";
  if (ended || wasEnded) {
    const planTitle = workspace.querySelector("#visit-title");
    if (planTitle) planTitle.textContent = ended ? "当前计划已停止使用" : visit.task.title;
    if (ended) dismissBedsideAftercare();
  }
  const appointment = workspace.querySelector("#followup-appointment-source");
  if (appointment) appointment.textContent = appointmentSource();
  if (planChanged) {
    discardPhoto();
    const reader = workspace.querySelector("#patient-photo-reader");
    const paper = workspace.querySelector("#paper-appointment-check");
    if (!ended && (reader?.contains(previousFocus) || paper?.contains(previousFocus))) {
      workspace.querySelector("#guide-title")?.focus({ preventScroll: true });
    }
    reader?.remove();
    paper?.remove();
    if (paperCheck) paperCheck.result = undefined;
    retainSymptomText();
    personalAnswer = null;
    setReportFocus(undefined);
    symptomSupplement = undefined;
    visit.guide = [];
    visit.guidePreparation = undefined;
    workspace.querySelector("#patient-guide-history")?.replaceChildren();
    const answer = workspace.querySelector("#personal-answer");
    workspace.querySelector("#previous-symptom-notes")?.replaceWith(previousSymptomNotes());
    if (answer?.contains(previousFocus)) {
      (workspace.querySelector("#previous-symptom-notes summary") || workspace.querySelector("#guide-title"))
        ?.focus({ preventScroll: true });
    }
    answer?.remove();
  }
  refreshPlanDraftActions();
  if (versionChanged && previousFocus?.matches("[data-followup-phone]")) {
    (reloadContact || workspace.querySelector("#followup-contact"))?.focus({ preventScroll: true });
  }
  const waiting = workspace.querySelector("#patient-waiting-message");
  if (waiting) waiting.textContent = patientWaitingMessage();
  const action = workspace.querySelector("#followup-ask-action");
  if (action) {
    const focused = action.contains(previousFocus);
    const replacement = askStaffButton();
    action.replaceWith(replacement);
    if (focused) replacement.querySelector("button, a")?.focus({ preventScroll: true });
  }
  for (const control of workspace.querySelectorAll("[data-needs-reception]")) control.disabled = !active;
  const questionSend = workspace.querySelector("#question-send");
  if (questionSend && (questionAttempt || questionSwitch)) questionSend.disabled = true;
  for (const hint of workspace.querySelectorAll("[data-reception-help]")) hint.hidden = active;
  if (!active && previousFocus?.matches("[data-needs-reception]")) {
    const help = previousFocus.closest("form")?.querySelector("[data-reception-help]");
    (help || previousFocus.closest("li") || workspace.querySelector("#followup-contact"))?.focus({ preventScroll: true });
  }
  const detailed = workspace.querySelector('#patient-checkin-form button[type="submit"]');
  if (detailed) detailed.disabled = !available || !!reportSubmission || staleDetailedReport();
  const scheduled = workspace.querySelector('#scheduled-checkin-form button[type="submit"]');
  if (scheduled) scheduled.disabled = !available || !!reportSubmission;
  for (const form of workspace.querySelectorAll(".checkin-reply-followup form")) {
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = !canSendReplyFollowup();
    const hint = form.querySelector("[data-reply-followup-gate]");
    hint.hidden = canSendReplyFollowup();
    if (submit.disabled && previousFocus === submit) hint.focus({ preventScroll: true });
  }
  for (const control of workspace.querySelectorAll("[data-reply-followup-toggle]")) {
    control.hidden = ended && control.getAttribute("aria-expanded") !== "true";
    if (control.hidden && control === previousFocus) control.closest(".checkin-reply")?.focus({ preventScroll: true });
  }
  for (const hint of workspace.querySelectorAll("[data-checkin-instruction]")) hint.hidden = !available || !!reportSubmission;

  for (const [surface, submit, input] of [["checkin", detailed, "#body"], ["cadence", scheduled, "#scheduled-trend"]]) {
    const notice = workspace.querySelector("#" + surface + "-reception");
    if (!notice) continue;
    const focused = notice.contains(previousFocus) || (!available && previousFocus === submit);
    const replacement = receptionNotice(surface);
    notice.replaceWith(replacement);
    if (focused) {
      const previous = previousFocus.id ? document.getElementById(previousFocus.id) : null;
      const target = replacement.contains(previous) ? previous : available ? workspace.querySelector(input) : null;
      (target || replacement.querySelector("p"))?.focus({ preventScroll: true });
    }
  }
  if (moveFromEndedPlan) workspace.querySelector("#cadence-reception-status")?.focus({ preventScroll: true });
  return true;
}

function showFollowupUnavailable(selector) {
  lastCadencePoll = cadencePollSequence;
  if (!updates.planNeedsRefresh) {
    applyPatientReception({ coordinator: visit.coordinator, revision: visit.revision, stopped: visit.stopped,
      available: false, active: false });
  }
  render();
  workspace.querySelector(selector)?.focus();
}

function checkinEntries(isPatient) {
  return h("div", { id: "checkin-entries", class: isPatient ? "patient-records" : null },
    !isPatient && h("dl", { class: "checkin-counts" }, Object.entries(trends).map(([key, label]) =>
      h("div", {}, h("dt", {}, label), h("dd", {}, String(updates.counts[key] || 0))))),
    overview.actor.role === "doctor" && unlistedReportReplyReceipts(),
    ["nurse", "doctor"].includes(overview.actor.role) && checkinReadStatus(),
    isPatient && updates.entries.length > 0 && h("h3", {}, "已提交的近况"),
    updates.entries.length ? h("ol", { class: "checkin-list", id: "checkin-history", tabindex: "-1" }, updates.entries.map(checkinEntry))
      : isPatient && updates.historyUnavailable ? h("div", { class: "care-outcome" },
        h("p", { class: "helper", role: "status" }, "近况列表暂时无法读取。可以继续查看已有回复。"),
        button("重新读取近况列表", "secondary", control => {
          control.focus({ preventScroll: true });
          return run(control, async () => {
            if (await readPatientCheckins(control)) {
              (workspace.querySelector("#checkin-history") || workspace.querySelector("#checkin-title"))?.focus({ preventScroll: true });
            }
          });
        }))
      : h("p", { class: "helper team-inline" }, "这里会显示患者主动提交的近况。"));
}

async function readPatientCheckins(control, include = "") {
  const before = updates;
  const entries = workspace.querySelector("#checkin-entries");
  const path = "checkins" + (include ? "?include=" + encodeURIComponent(include) : "");
  const result = await request(endpoint(path), undefined, { "X-Continu-Actor": overview.actor.id }, followupRequestTimeoutMs);
  if (before !== updates || !control.isConnected || !entries?.isConnected
      || (entries.contains(document.activeElement) && document.activeElement !== control)) return false;
  if (!Array.isArray(result?.entries)) throw errorMessage(0);
  updates.entries = retainAmendmentRecords(result.entries);
  updates.historyUnavailable = false;
  if (Number.isInteger(result.cadence?.checkin_version) && updates.cadence) {
    updates.cadence = { ...updates.cadence, checkin_version: result.cadence.checkin_version };
  }
  const preview = workspace.querySelector("#patient-signed-reply-preview");
  if (preview) {
    preview.replaceChildren();
    preview.hidden = true;
  }
  entries.replaceWith(checkinEntries(true));
  paintScheduledRecordSummary();
  return true;
}

async function readScheduledCheckin(link, target) {
  const before = updates;
  const notice = workspace.querySelector("#scheduled-record-read");
  if (!notice) return;
  const initialFocus = document.activeElement;
  const mayFocus = () => document.activeElement === initialFocus || document.activeElement === document.body;
  const reportId = /^checkin-([a-f0-9]{32})$/.exec(target)?.[1];
  try {
    if (!await readPatientCheckins(link, reportId)) return;
  } catch (problem) {
    if (before !== updates || !link.isConnected) return;
    if ([401, 404].includes(problem.status)) throw problem;
    notice.textContent = "近况暂时无法读取。你可以再次选择查看。";
    notice.hidden = false;
    if (mayFocus()) notice.focus();
    return;
  }
  const record = document.getElementById(target);
  if (record) {
    notice.hidden = true;
    if (mayFocus()) {
      const item = reportId && updates.entries.find(entry => entry.id === reportId);
      if (link.dataset.scheduledRecord === "amend" && item && !amendmentAwaitingHistory(item)) {
        openCheckinAmendment(item);
        return;
      }
      record.scrollIntoView({ block: "start" });
      record.focus({ preventScroll: true });
    }
  } else {
    notice.textContent = "暂未找到这次签到的记录。可以更新计划后再查看。";
    notice.hidden = false;
    if (mayFocus()) notice.focus();
  }
}

function restartDetailedReport() {
  if (reportSubmission) return;
  clearDetailedReportDraft();
  render();
  workspace.querySelector("#body")?.focus();
}

function detailedReportNotice(stale) {
  const today = updates.cadence?.today;
  const quickEntry = !reportSubmission && !updates.planEnded && !visit.stopped && !updates.cadence?.patient_pause
    && ["due", "reminded", "overdue"].includes(today?.stage)
    && h("a", { class: "source-link", href: "#scheduled-trend" }, "返回今天的签到");
  if (!stale) {
    if (separateReport) return h("div", { class: "care-outcome" },
      h("p", {}, "将补记 " + checkinDraftDay + " 填写的近况。今天的签到可以另填。"),
      h("div", { class: "care-actions" }, quickEntry, button("清空并填写今天", "subtle", restartDetailedReport)));
    if (selectedOccurrence) return h("div", { class: "care-outcome" },
      h("p", {}, selectedOccurrence.day + " 签到 · 说明会随本次签到发送。"), quickEntry);
    if (checkinDraft.requireIndependent) return h("div", { class: "care-outcome" },
      h("p", {}, "这页已有一份尚未提交的近况。今天的签到可以另填。"),
      h("div", { class: "care-actions" }, quickEntry, button("作为独立近况继续", "secondary", keepIndependentReport)));
    return null;
  }
  const state = updates.cadence;
  const sameOccurrence = sameCheckinOccurrence(selectedOccurrence, state?.today && {
    day: state.today.day, schedule: String(state.schedule.id), revision: String(visit.revision),
  });
  const dayResult = sameOccurrence && { answered: "今天的签到已记录。", skipped: "今天已跳过签到。" }[state.today.stage];
  const reason = selectedOccurrence ? dayResult || (state?.patient_pause
    ? "计划签到已暂停。" : "这次签到的日期或安排已变化。")
    : checkinDraft.originRevision && checkinDraft.originRevision !== visit.revision
      ? "这份草稿采用了之前的随访安排。" : "原填写日期 " + checkinDraftDay + " 已过。";
  const hasDraft = hasDetailedReportInput();
  return h("div", { class: "care-outcome" },
    h("p", { tabindex: "-1" }, reason, hasDraft && "原先填写的内容还在。"),
    h("div", { class: "care-actions" },
      button("作为独立近况继续", "secondary", keepIndependentReport),
      button("清空草稿，重新填写", "subtle", restartDetailedReport), quickEntry));
}

function keepIndependentReport() {
  if (busy || reportSubmission) return;
  checkinDraftDay ??= selectedOccurrence?.day || reportDay();
  selectedOccurrence = undefined;
  separateReport = true;
  checkinDraft.requireIndependent = false;
  refreshScheduledDraftGate();
  workspace.querySelector("#body")?.focus();
}

function refreshScheduledDraftGate() {
  const warning = workspace.querySelector("#scheduled-draft-warning");
  const submit = workspace.querySelector('#patient-checkin-form button[type="submit"]');
  if (!warning || !submit) return;
  for (const control of workspace.querySelectorAll("[data-measurement-mode]")) {
    control.textContent = selectedOccurrence ? "加到近况草稿" : "加到独立近况";
  }
  const stale = staleDetailedReport();
  const focus = stale && document.activeElement === submit;
  submit.disabled = stale || !!checkinDraft.requireIndependent || !!reportSubmission || !updates.available;
  warning.replaceChildren();
  const notice = detailedReportNotice(stale);
  if (notice) warning.append(notice);
  if (focus) notice?.querySelector("p")?.focus({ preventScroll: true });
}

function checkinStage(item) {
  if (item.newerAmendment) return "这条近况有更正。更新计划后可查看。";
  const directReply = overview.actor.role === "patient" && updates.cadence?.direct_replies?.some(reply =>
    reply.checkin === item.id && reply.amendment === item.amendment_id);
  return item.amendment_id
    ? item.amendments[0].replied_at || item.signedStatusAt || directReply ? "医生已回复更正" : item.doctor_pending ? "更正待医生核对"
      : item.reviewed_at ? "更正已核对" : "更正待核对"
    : item.replied_at || item.signedStatusAt || directReply ? "医生已回复" : item.referred_at ? "已转给负责医生"
      : item.reviewed_at ? "护士已核对 · " + when.format(new Date(item.reviewed_at))
        : item.routine ? "例行签到已记录 · 尚未人工核对" : "已记录 · 等待护士查看";
}

function hasUnloadedPatientReportReply(item) {
  return !item.newerAmendment && item.signedStatusAt && !(item.amendment_id ? item.amendments[0].replied_at : item.replied_at);
}

function unloadedPatientReportReply(item) {
  return h("div", { class: "care-actions team-inline", "data-unloaded-report-reply": "" },
    button("查看这条医生回复", "subtle", control => {
      control.focus({ preventScroll: true });
      return run(control, () => openPatientReportReply(
        control, { checkin: item.id, amendment: item.amendment_id }, { include: true },
      ));
    }));
}

function updatePatientCheckinStages(version, statuses) {
  if (!Number.isInteger(version)) return;
  if (updates.cadence.checkin_version !== version) {
    updates.cadence = { ...updates.cadence, checkin_version: version };
  }
  if (!Array.isArray(statuses)) return;
  const byId = new Map(statuses.map(status => [status.id, status]));
  for (const item of updates.entries) {
    const status = byId.get(item.id);
    if (!status) continue;
    if (status.amendment_id === item.amendment_id) {
      item.reviewed_at = status.reviewed_at;
      item.referred_at = status.referred_at;
      item.doctor_pending = status.doctor_pending;
      item.signedStatusAt = status.signed_at;
    } else item.newerAmendment = true;
    const entry = document.getElementById("checkin-" + item.id);
    const label = entry?.querySelector("[data-checkin-stage]");
    const message = checkinStage(item);
    if (label && label.textContent !== message) label.textContent = message;
    refreshPatientCheckinWindow(entry, item);
    const action = entry?.querySelector("[data-unloaded-report-reply]");
    if (hasUnloadedPatientReportReply(item)) {
      if (!action) label?.after(unloadedPatientReportReply(item));
    } else if (action) {
      if (action.contains(document.activeElement)) entry.focus({ preventScroll: true });
      action.remove();
    }
  }
  paintScheduledRecordSummary();
}

function openCheckinAmendment(item) {
  if (amendmentDraft?.pending) {
    document.getElementById("amend-receipt-" + amendmentDraft.id)?.focus();
    return;
  }
  if (amendmentDraft?.id !== item.id) {
    if (amendmentDraft && (amendmentDraft.trend !== amendmentDraft.from.trend || amendmentDraft.body !== amendmentDraft.from.body)
        && !window.confirm("要放弃另一条近况中未保存的更正吗？")) return;
    amendmentDraft = { id: item.id, previous: item.amendment_id || "",
      from: { trend: item.trend, body: item.body }, trend: item.trend, body: item.body };
    render();
  }
  workspace.querySelector((item.reply_context ? "#amend-body-" : "#amend-trend-") + item.id)?.focus();
}

function checkinNeedsResponseWindow(item) {
  const replied = item.amendment_id ? item.amendments?.[0]?.replied_at : item.replied_at;
  const signed = item.signedStatusAt || updates.cadence?.direct_replies?.some(reply =>
    reply.checkin === item.id && reply.amendment === item.amendment_id);
  return !visit.stopped && !updates.planNeedsRefresh && !item.routine && !item.newerAmendment && !replied && !signed
    && (!item.reviewed_at || item.doctor_pending);
}

function refreshPatientCheckinWindow(entry, item) {
  const window = entry?.querySelector("[data-checkin-response-window]");
  if (!window) return;
  const visible = checkinNeedsResponseWindow(item);
  if (visible === !window.hidden) return;
  if (!visible && window.contains(document.activeElement)) entry.focus({ preventScroll: true });
  window.hidden = !visible;
  window.replaceChildren(...(visible ? [patientResponseWindow()] : []));
}

function checkinEntry(item) {
  const role = overview.actor.role;
  const updated = !!item.amendment_id;
  const latest = item.amendments?.[0];
  const showResponseWindow = role === "patient" && checkinNeedsResponseWindow(item);
  return h("li", { class: "care-message", id: "checkin-" + item.id, tabindex: "-1",
    "data-checkin-amendment": item.amendment_id || "" },
    h("div", { class: "care-message-meta" },
      item.reply_context ? statusTag("open", updated ? "补充医生回复 · 已更正" : "补充医生回复")
        : statusTag(item.trend === "worse" ? "waiting" : "open", (updated ? "更正后 · " : "") + trends[item.trend]),
      !!item.separate && !item.reply_context && statusTag("open", "独立近况"),
      h("time", { datetime: item.at }, when.format(new Date(item.at)))),
    item.draft_day && h("p", { class: "helper" }, "原填写日期 " + item.draft_day),
    item.body ? h("p", {}, item.body) : h("p", { class: "helper" }, "本次只选了变化。"),
    item.reply_context && checkinReplyContext(item),
    h("small", { class: "helper", "data-checkin-stage": "", hidden: savedReportReplyWaitingToRead(item) },
      (visit.recovery ? "备份时 · " : "") + checkinStage(item)),
    role === "patient" && h("div", { "data-checkin-response-window": "", hidden: !showResponseWindow },
      showResponseWindow && patientResponseWindow()),
    role === "patient" && hasUnloadedPatientReportReply(item) && unloadedPatientReportReply(item),
    updated && h("p", { class: "helper" }, "更正于 ", h("time", { datetime: item.amended_at }, when.format(new Date(item.amended_at)))),
    role === "patient" && amendmentRecordReceipt(item),
    updated && amendmentHistory(item),
    !updated && item.replied_at && checkinReply(item.reply_by, item.reply, item.replied_at, item.id, null, item.reply_task),
    latest?.replied_at && checkinReply(latest.reply_by, latest.reply, latest.replied_at, item.id, latest.id, latest.reply_task),
    role === "patient" && (amendmentDraft?.id === item.id
      ? amendmentForm(item)
      : !amendmentAwaitingHistory(item) && h("div", { class: "care-actions team-inline" },
        receptionRequired(button(item.reply_context ? "更正这条补充" : "更正这条近况", "subtle", () => {
          if (!busy) openCheckinAmendment(item);
        })))),
    role === "nurse" && !visit.recovery && nurseCheckinActions(item),
    role === "doctor" && !visit.recovery && reportReplyWork(item));
}

function canSendReplyFollowup() {
  return !!updates?.available && !updates.planNeedsRefresh && !updates.planEnded && !visit.stopped && !reportSubmission;
}

function checkinReplyContext(item, prefix = "checkin") {
  const { author, at, body, signed_source: source } = item.reply_context;
  return h("details", { class: "pilot-later", id: prefix + "-reply-source-" + item.id },
    h("summary", {}, "查看对应医生原回复"),
    h("div", { class: "amendment-history" },
      source && h("div", {},
        h("strong", {}, source.trend ? "签发时对应的患者自述 · " + trends[source.trend] : "签发时对应的患者补充"),
        h("p", {}, source.body || (source.trend ? "本次只选了变化。" : "暂无原补充文字。")),
        h("time", { datetime: source.at }, when.format(new Date(source.at)))),
      h("div", {},
        h("strong", {}, author + " · 医生回复"),
        h("p", {}, body),
        h("time", { datetime: at }, when.format(new Date(at))))));
}

function replyFollowupEditor(checkin, amendment, anchor) {
  const regionId = "followup-" + anchor;
  const source = { checkin, amendment };
  const toggle = button("就这条回复补充", "subtle", () => {
    if (busy) return;
    const draft = replyFollowupDrafts.get(anchor) || { text: "", open: false };
    draft.open = !draft.open;
    replyFollowupDrafts.set(anchor, draft);
    paint();
    if (draft.open) region.querySelector("textarea")?.focus();
  }, { "aria-controls": regionId, "data-reply-followup-toggle": "" });
  const region = h("div", { class: "checkin-reply-followup", id: regionId });
  function paint() {
    const draft = replyFollowupDrafts.get(anchor);
    const open = !!draft?.open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "收起补充" : draft?.text.trim() ? "继续补充" : "就这条回复补充";
    toggle.hidden = !!(visit.stopped || updates.planEnded) && !open;
    region.replaceChildren();
    if (!open) return;
    const form = formNode([
      field("body", "想补充什么？", draft.text, { id: regionId + "-text", tag: "textarea",
        maxlength: maxCheckinLength, rows: 3 }),
      h("p", { class: "helper" }, "随访人员会同时看到这条医生回复与您的补充。"),
      h("p", { id: regionId + "-gate", class: "helper", tabindex: "-1", "data-reply-followup-gate": "",
        hidden: canSendReplyFollowup() }, reportSubmission ? "请先核对上次提交。" : "暂时无法发送，已输入的内容还在。"),
    ], "发送补充", values => submitReport({ trend: "unsure", body: values.body }, "#" + anchor, undefined, source));
    form.addEventListener("input", () => { draft.text = form.elements.namedItem("body").value; });
    form.querySelector('button[type="submit"]').disabled = !canSendReplyFollowup();
    addVoiceToForm(form, "body", "checkin", () => canSendReplyFollowup() && reportDay()
      ? { "X-Voice-Day": reportDay() } : null);
    region.append(form);
  }
  paint();
  return [toggle, region];
}

function otherDoctorReportCases() {
  const waiting = new Set(doctorReplyMarkers().filter(marker => marker.actor === overview.actor.id)
    .map(marker => reportReplyAnchor(marker.checkin, marker.amendment)));
  return overview.visits.filter(item => {
    const report = item.doctor_work?.report;
    return item.id !== visit.id && !item.recovery_history && report && !waiting.has(reportReplyAnchor(report.id, report.amendment));
  });
}

function paintDoctorReportNext(context, notice) {
  context.notice = notice;
  const signed = document.getElementById(context.origin);
  const panel = doctorReportNextPanel(context.origin);
  signed?.closest("details")?.setAttribute("open", "");
  signed?.querySelector("[data-doctor-report-next]")?.replaceWith(panel);
  (panel?.isConnected ? panel.querySelector("[role=status]") : workspace.querySelector("#checkin-title"))?.focus();
}

async function openNextDoctorReportCase(context) {
  if (doctorReportNext !== context) return;
  await reloadOverview();
  if (doctorReportNext !== context) return;
  const candidates = otherDoctorReportCases();
  for (const item of candidates.slice(0, 3)) {
    const expected = item.doctor_work.report;
    const canOpen = (next, data) => next.revision === item.revision && !next.recovery && data?.entries.some(entry =>
      entry.id === expected.id && entry.amendment_id === expected.amendment && entry.doctor_pending);
    try {
      if (await loadVisit(item.id, { change: true, canOpen, timeoutMs: followupRequestTimeoutMs })) {
        (workspace.querySelector("#report-" + expected.id) || workspace.querySelector("#checkin-" + expected.id))?.focus();
        return;
      }
    } catch (problem) {
      if (![403, 404].includes(problem.status)) throw problem;
    }
    if (doctorReportNext !== context) return;
  }
  paintDoctorReportNext(context, candidates.length ? "待办刚有更新。可返回工作台核对。"
    : "已核对工作台，当前没有其他待回复的近况。");
}

function doctorReportNextPanel(origin) {
  const context = doctorReportNext;
  if (context?.origin !== origin) return null;
  const next = updates.entries.find(item => {
    const version = reportReplyAnchor(item.id, item.amendment_id);
    return item.doctor_pending && version !== origin && !reportReplySubmissions.has(version);
  });
  return h("div", { "data-doctor-report-next": "" },
    context.notice && h("p", { class: "helper", role: "status", tabindex: "-1" }, context.notice),
    !next && otherDoctorReportCases().length > 0 && button("打开下一位的待回复近况", "secondary",
      control => run(control, () => openNextDoctorReportCase(context))),
    next && button("打开下一条待回复近况", "secondary", control => run(control, async () => {
      if (doctorReportNext !== context) return;
      const id = visit.id;
      if (!await loadVisit(id, { preserve: true, timeoutMs: followupRequestTimeoutMs })
          || doctorReportNext !== context) return;
      const latest = updates.entries.find(item => item.id === next.id);
      const editor = latest?.doctor_pending && latest.amendment_id === next.amendment_id
        && document.getElementById("report-" + next.id);
      if (editor) {
        editor.focus();
        return;
      }
      paintDoctorReportNext(context, "这条近况已更新。请核对当前待办。");
    })));
}

function replyTaskPanel(task, checkin, amendment) {
  const patient = overview.actor.role === "patient";
  const actor = overview.actor.id, caseId = visit.id;
  const panel = h("section", { class: "care-outcome", "aria-label": "医生签发的复诊准备",
    "data-patient-reply-task": patient ? "" : null });
  const fields = { checkin, ...(amendment && { amendment }) };
  const path = "/api/visits/" + caseId + "/checkins/reply-task";
  const current = () => panel.isConnected && visit?.id === caseId && overview?.actor.id === actor;
  let displayedAvailability;
  let needsReceiptRead = false;
  const canCheckAppointment = () => !visit.hospital_bound || visit.appointment_status === "current";

  function paint(next, notice = "", verify = false) {
    const labels = {
      pending: patient ? "待核对" : "患者尚未确认",
      completed: patient ? "你已确认核对" : "患者已确认核对",
      superseded: "安排已更新", expired: "已过期限或随访已结束",
      unavailable: "暂时无法核对准备结果，请稍后再试。",
    };
    displayedAvailability = canCheckAppointment();
    needsReceiptRead = verify;
    panel.replaceChildren(...[
      h("strong", {}, "核对本次复诊安排"),
      h("p", { class: "helper" }, "期限 ", h("time", { datetime: next.due_day }, next.due_day), "（北京时间）"),
      h("p", { role: "status", tabindex: "-1" }, notice || (patient && next.state === "pending" && !displayedAvailability
        ? "暂时无法核对本次复诊安排。请更新计划或联系随访科室。" : labels[next.state]),
        next.completed_at && [" · ", h("time", { datetime: next.completed_at }, when.format(new Date(next.completed_at)))]),
      patient && next.state === "unavailable" && button("核对准备结果", "secondary", control => run(control, () => read(true))),
      patient && next.state === "pending" && h("div", { class: "care-actions" },
        h("a", { class: "source-link", href: "#followup-appointment-header" }, "查看本次复诊"),
        verify
          ? button("核对准备结果", "secondary", control => run(control, () => read(true)))
          : displayedAvailability
            ? button("我已核对本次安排", "secondary", control => run(control, () => read(false)))
            : h("a", { class: "source-link", href: "#followup-contact" }, "联系随访科室")),
    ].filter(Boolean));
    task = next;
  }

  if (patient) panel.addEventListener("appointmentauthority", () => {
    if (task.state !== "pending" || needsReceiptRead || displayedAvailability === canCheckAppointment()) return;
    const focused = panel.contains(document.activeElement);
    paint(task);
    if (focused) panel.querySelector("[role=status]").focus({ preventScroll: true });
  });

  async function read(verify) {
    const readPath = path + "?" + new URLSearchParams(fields);
    try {
      const result = await request(verify ? readPath : path, verify ? undefined : fields, {}, followupRequestTimeoutMs);
      if (!current()) return;
      if (!result || result.due_day !== task.due_day
          || !["pending", "completed", "superseded", "expired"].includes(result.state)
          || (result.state === "completed" && !Number.isFinite(Date.parse(result.completed_at)))) throw errorMessage(0);
      const entry = updates.entries.find(item => item.id === checkin);
      const signed = amendment ? entry?.amendments?.find(item => item.id === amendment) : entry;
      if (signed) signed.reply_task = result;
      paint(result);
    } catch (problem) {
      if (!current()) return;
      if ([401, 403, 404].includes(problem.status)) throw problem;
      if (problem.code === "appointment_unconfirmed") {
        markAppointmentUnverified(problem.appointmentStatus === "changed" ? "changed" : "unavailable");
        paint(task, problem.message);
      } else if (!verify && problem.status === 409) {
        await read(true);
        return;
      } else {
        paint(task, verify ? "暂时无法核对，请稍后重试。" : "完成结果待核对，可以先查看是否已保存。", true);
      }
    }
    if (current()) panel.querySelector("[role=status]").focus();
  }

  paint(task);
  return panel;
}

function checkinReply(author, body, at, checkin, amendment, task) {
  const isPatient = overview.actor.role === "patient";
  const id = reportReplyAnchor(checkin, amendment);
  const editor = isPatient && replyFollowupEditor(checkin, amendment, id);
  return h("div", { class: "checkin-reply care-message-answer", id, tabindex: "-1" }, h("strong", {}, author + " · 医生回复"),
    h("p", { class: isPatient ? "signed-message-copy" : null }, body),
    h("time", { datetime: at }, when.format(new Date(at))),
    task && replyTaskPanel(task, checkin, amendment),
    isPatient && patientReplyAudio(body),
    isPatient && h("div", { class: "care-actions reply-actions" }, editor[0], patientReplyLinks()),
    isPatient && editor[1],
    overview.actor.role === "doctor" && doctorReportNextPanel(id));
}

function patientReplyAudio(text) {
  return signedReplyAudio(h, button, text, () => voiceInputActiveIn(workspace));
}

function amendmentHistory(item) {
  const olderReplies = [undefined, ...item.amendments.slice(1).map(change => change.id)];
  return h("details", { class: "pilot-later", id: "amendment-history-" + item.id,
    open: olderReplies.some(amendment => replyFollowupDrafts.get(reportReplyAnchor(item.id, amendment))?.open) },
    h("summary", {}, "查看原始提交和更正历史"),
    h("div", { class: "amendment-history" },
      h("div", {}, h("strong", {}, item.reply_context ? "原始补充" : "原始提交 · " + trends[item.original_trend]),
        h("p", {}, item.original_body || "本次只选了变化。"),
        item.original_reviewed_at && h("small", { class: "helper" }, "原记录已核对"),
        item.replied_at && checkinReply(item.reply_by, item.reply, item.replied_at, item.id, null, item.reply_task)),
      item.amendments.slice(1).map(change => h("div", {},
        h("strong", {}, "更正 · " + when.format(new Date(change.at)), !item.reply_context && " · " + trends[change.trend]),
        h("p", {}, change.body || "本次只选了变化。"),
        change.replied_at &&
          checkinReply(change.reply_by, change.reply, change.replied_at, item.id, change.id, change.reply_task)))));
}

function amendmentAwaitingHistory(item) {
  const receipt = amendmentReceipts.get(item.id);
  return !!receipt && item.amendment_id !== receipt.id
    && !item.amendments?.some(change => change.id === receipt.id);
}

function retainAmendmentRecords(entries) {
  const missing = updates?.entries.filter(item => (amendmentDraft?.pending && amendmentDraft.id === item.id
    || amendmentAwaitingHistory(item)) && !entries.some(entry => entry.id === item.id));
  return missing?.length ? [...entries, ...missing] : entries;
}

function amendmentRecordReceipt(item) {
  const receipt = amendmentReceipts.get(item.id);
  if (!receipt) return null;
  const awaiting = amendmentAwaitingHistory(item);
  const message = "更正已保存。" + (awaiting
    ? receipt.reading ? "正在读取最新近况。" : "暂时无法读取最新近况。" : "");
  return h("section", { class: "care-outcome", id: "amend-receipt-" + item.id,
    "aria-label": "更正回执", tabindex: "-1" },
    h("p", { class: "helper", role: "status" }, message),
    awaiting && !receipt.reading && button("重新读取近况", "secondary", control => {
      control.focus({ preventScroll: true });
      return run(control, () => refreshAmendmentHistory(item, receipt, control));
    }));
}

function paintAmendmentRecord(item) {
  const record = document.getElementById("checkin-" + item.id);
  if (!record) return null;
  const opened = [...record.querySelectorAll("details[open][id]")].map(details => details.id);
  const focus = record.contains(document.activeElement) || document.activeElement === document.body;
  const next = checkinEntry(item);
  record.replaceWith(next);
  paintScheduledRecordSummary();
  for (const id of opened) document.getElementById(id)?.setAttribute("open", "");
  const receipt = next.querySelector("#amend-receipt-" + item.id);
  if (focus) (receipt || next).focus({ preventScroll: true });
  return receipt;
}

async function refreshAmendmentHistory(item, receipt, control) {
  if (amendmentReceipts.get(item.id) !== receipt || !control?.isConnected) return;
  try {
    const read = await readPatientCheckins(control, item.id);
    if (amendmentReceipts.get(item.id) !== receipt || !read) return;
    if (document.activeElement === document.body) {
      document.getElementById("checkin-" + item.id)?.focus({ preventScroll: true });
    }
  } catch (problem) {
    if (amendmentReceipts.get(item.id) !== receipt) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
  } finally {
    if (amendmentReceipts.get(item.id) === receipt && receipt.reading) {
      receipt.reading = false;
      const shown = updates.entries.find(entry => entry.id === item.id);
      if (shown && amendmentAwaitingHistory(shown)) paintAmendmentRecord(shown);
    }
  }
}

async function submitAmendment(item, draft) {
  const visitId = visit.id;
  const current = () => amendmentDraft === draft && visit?.id === visitId;
  const attempt = draft.attempt;
  let saved;
  try {
    saved = await request(endpoint("checkins/amend"), { ...attempt.payload, request_id: attempt.id },
      {}, followupRequestTimeoutMs);
    if (!saved?.notice && saved?.id !== attempt.id.replaceAll("-", "")) throw errorMessage(0);
  } catch (problem) {
    if (!current()) return;
    if (!problem.status || problem.status === 408 || problem.status >= 500) {
      draft.pending = true;
      paintAmendmentRecord(item);
      return;
    }
    if (draft.pending) {
      draft.pending = false;
      paintAmendmentRecord(item);
    }
    if (problem.code !== "followup_unavailable") throw problem;
    showFollowupUnavailable("#amend-reception-" + item.id);
    return;
  }
  if (!current()) return;
  if (saved.notice) {
    draft.pending = false;
    urgent = saved.notice;
    render();
    workspace.querySelector("#urgent-result")?.focus();
    return;
  }
  amendmentDraft = undefined;
  const receipt = { id: saved.id, reading: true };
  amendmentReceipts.set(item.id, receipt);
  urgent = null;
  await refreshAmendmentHistory(item, receipt, paintAmendmentRecord(item));
}

function amendmentForm(item) {
  const draft = amendmentDraft;
  const stale = draft.previous !== (item.amendment_id || "");
  const changed = ["trend", "body"].filter(key => draft[key] !== draft.from[key]);
  const overlaps = changed.filter(key => item[key] !== draft.from[key] && item[key] !== draft[key]);
  function rebase(useDraft) {
    for (const key of ["trend", "body"]) {
      if (!changed.includes(key) || (!useDraft && overlaps.includes(key))) draft[key] = item[key];
    }
    draft.previous = item.amendment_id || "";
    draft.from = { trend: item.trend, body: item.body };
    render();
    workspace.querySelector((item.reply_context ? "#amend-body-" : "#amend-trend-") + item.id)?.focus();
  }
  const form = formNode([
    item.reply_context ? h("input", { type: "hidden", name: "trend", value: draft.trend })
      : selector("trend", "更正后的变化", Object.entries(trends), { id: "amend-trend-" + item.id, initial: draft.trend }),
    field("body", "更正后的说明", draft.body, { id: "amend-body-" + item.id, tag: "textarea",
      maxlength: 600, rows: 3, required: !!item.reply_context }),
    h("p", { id: "amend-reception-" + item.id, tabindex: "-1", class: "helper", "data-reception-help": "",
      hidden: visit.coordinator_active }, "暂时不能提交更正。原内容仍在，可以继续填写。"),
  ], "保存更正", async values => {
    if (stale || draft.pending) return;
    const payload = { checkin: item.id, previous: draft.previous, ...values };
    const fingerprint = JSON.stringify(payload);
    if (draft.attempt?.fingerprint !== fingerprint) draft.attempt = { payload, fingerprint, id: crypto.randomUUID() };
    await submitAmendment(item, draft);
  });
  const submit = form.querySelector('button[type="submit"]');
  if (draft.pending) {
    for (const input of form.elements) input.disabled = true;
  } else if (stale) submit.disabled = true;
  else receptionRequired(submit);
  form.addEventListener("input", () => {
    draft.trend = form.elements.namedItem("trend").value;
    draft.body = form.elements.namedItem("body").value;
  });
  return h("section", { class: "amendment-form", "aria-label": "更正这条近况" },
    h("h3", {}, "更正 " + when.format(new Date(item.at)) + (item.reply_context ? " 的补充" : " 的近况")),
    h("p", { class: "helper" }, "更正会放在原记录下方，并交给随访人员核对。"),
    !draft.pending && stale && [
      h("p", { class: "helper" }, "这条近况已有新的更正。请先核对本条记录当前显示的内容。"),
      overlaps.length
        ? [h("p", { class: "helper" }, "两个版本都修改了" + overlaps.map(key => key === "trend" ? "变化选项" : "说明").join("和") + "。"),
          button("保留我填写的冲突项", "secondary", () => rebase(true)),
          button("采用已保存的冲突项", "subtle", () => rebase(false))]
        : button("合并我的改动", "secondary", () => rebase(true)),
    ],
    form, draft.pending ? h("section", { class: "care-outcome", id: "amend-receipt-" + item.id,
      "aria-label": "更正回执", tabindex: "-1" },
      h("p", { class: "helper", role: "status" }, "更正结果待确认。填写的内容还在。"),
      button("重试这次更正", "secondary", control => {
        control.focus({ preventScroll: true });
        return run(control, () => submitAmendment(item, draft));
      })) : button("取消更正", "subtle", () => {
      if (busy) return;
      amendmentDraft = undefined;
      render();
      workspace.querySelector("#checkin-" + item.id)?.focus();
    }));
}

function addFollowupReplyDraft(form, target, adopt, refreshSource) {
  const input = form.elements.namedItem("message");
  let draft;
  const note = h("p", { class: "helper", role: "status" });
  const preview = h("div");
  const start = button("起草回复", "subtle", () => void prepare());
  const root = h("div", { class: "followup-reply-draft" }, start, note, preview);
  form.querySelector(":scope > .care-actions").before(root);
  const current = context => root.isConnected && JSON.stringify(target()) === JSON.stringify(context);

  function reconcile() {
    const focused = root.contains(document.activeElement);
    const obsolete = draft && !current(draft.context);
    if (obsolete) {
      draft = undefined;
      preview.replaceChildren();
      note.textContent = "";
      start.removeAttribute("aria-disabled");
    }
    root.hidden = !target();
    if (focused && (root.hidden || obsolete)) {
      const next = root.hidden ? form.parentElement.querySelector(".cadence-review-gate button") || input : start;
      next.focus({ preventScroll: true });
    }
  }

  async function check(context, proof) {
    const result = await request(context.path, { ...context.fields, draft_basis: proof });
    if (result?.current !== true) throw errorMessage(0);
  }

  async function showError(context, problem) {
    if (!current(context)) return;
    const focused = root.contains(document.activeElement);
    draft = undefined;
    preview.replaceChildren();
    start.removeAttribute("aria-disabled");
    note.textContent = problem.status === 409 ? "拟稿依据已有变化，请重新核对。"
      : "暂时无法起草，可以继续手写。";
    if (focused) start.focus({ preventScroll: true });
    if ([401, 404, 409].includes(problem.status) && !busy) await refreshSource(problem).catch(() => {});
  }

  async function prepare() {
    const context = target();
    if (busy || !context || draft?.loading) return;
    const pending = { context, loading: true };
    draft = pending;
    preview.replaceChildren();
    start.setAttribute("aria-disabled", "true");
    note.textContent = "正在起草回复。";
    try {
      const suggestion = await request(context.path, context.fields);
      if (!current(context) || draft !== pending) return;
      if (!suggestion?.text || !suggestion.basis || !suggestion.source?.label) throw errorMessage(0);
      await check(context, suggestion.basis);
      if (!current(context) || draft !== pending) return;
      pending.loading = false;
      start.removeAttribute("aria-disabled");
      note.textContent = "拟稿已就绪。";
      const source = suggestion.source;
      const dates = source.days?.map(day =>
        h("time", { datetime: day }, dateDisplay.format(new Date(day + "T12:00:00+08:00"))));
      const insert = button("加入回复草稿", "secondary", () => void apply(pending, suggestion));
      preview.replaceChildren(h("section", { class: "care-outcome", "aria-label": "回复建议" },
        h("blockquote", {}, suggestion.text),
        h("p", { class: "helper followup-draft-source" }, source.label,
          source.at && h("time", { datetime: source.at }, when.format(new Date(source.at))), dates), insert));
      if (document.activeElement === start) insert.focus();
    } catch (problem) {
      if (draft === pending) await showError(context, problem);
    }
  }

  async function apply(pending, suggestion) {
    const { context } = pending;
    if (busy || draft !== pending || !current(context) || pending.loading) return;
    const initialFocus = document.activeElement;
    pending.loading = true;
    note.textContent = "正在核对拟稿依据。";
    try {
      await check(context, suggestion.basis);
      if (!current(context) || draft !== pending || busy) return;
      const text = input.value.includes(suggestion.text) ? input.value
        : [input.value, suggestion.text].filter(value => value.trim()).join("\n\n");
      if (text.length > input.maxLength) {
        note.textContent = "草稿超过 800 字，请先精简已有内容。";
        return;
      }
      const focused = document.activeElement === initialFocus || root.contains(document.activeElement);
      input.value = text;
      adopt(text, suggestion.basis, context);
      draft = undefined;
      preview.replaceChildren();
      note.textContent = "已加入草稿，发送前仍可修改。";
      if (focused) input.focus();
    } catch (problem) {
      if (draft === pending) await showError(context, problem);
    } finally {
      pending.loading = false;
    }
  }

  form.addEventListener("followup-draft-context", reconcile);
  root.hidden = !target();
}

const evidenceSourceLabels = { patient: "这次患者近况", record: "院内出院病历", followup: "院内随访问卷", knowledge: "医学出处" };
const evidenceSourceStates = { offline: "接口暂不可达", busy: "查证服务暂忙，可稍后再次查证",
  invalid: "返回内容无法核实", denied: "院内接口未授权",
  unbound: "当前计划未绑定院内来源", disabled: "院内查证未开启", stopped: "计划已撤下", empty: "未找到对应资料" };

function caseEvidenceSources(sources) {
  return sources.map(group => {
    const label = evidenceSourceLabels[group.kind];
    if (!group.citations.length) return h("p", { class: "helper" }, label + " · " + evidenceSourceStates[group.state]);
    return h("details", { class: "pilot-later case-evidence-source" },
      h("summary", {}, label + " · " + group.citations.length + " 条"),
      group.citations.map(citation => h("div", { class: "care-outcome" },
        h("strong", {}, citation.label), h("p", {}, citation.text),
        h("p", { class: "helper" }, [
          citation.dated && (group.kind === "followup" ? "问卷填报于 " + citation.dated : citation.dated),
          citation.freshness, citation.retrieved_at,
        ].filter(Boolean).join(" · ")),
        citation.url && safeLink(citation.source_title, citation.url),
        citation.credit && h("p", { class: "helper" }, citation.credit),
        citation.reuse_policy && safeLink("查看资料使用说明", citation.reuse_policy),
        citation.section && h("p", { class: "helper" }, citation.section),
        group.kind !== "patient" && h("p", { class: "helper" }, citation.reference),
        citation.encounter && h("p", { class: "helper" }, "院内就诊 " + citation.encounter))));
  });
}

function caseEvidenceResults(result, selectTopic) {
  return [result.topic && h("strong", {}, result.topic),
    result.next_step && h("p", { class: "helper" }, result.next_step),
    result.topic_choices?.length > 0 && h("div", { class: "care-actions case-topic-picks" },
      result.topic_choices.map(topic => button(topic.title, "secondary", () => selectTopic(topic.title)))),
    (result.topic_groups || []).map(topic => h("section", { class: "case-evidence-topic", "aria-label": topic.title },
      h("h4", {}, topic.title),
      topic.note && h("p", { class: "helper" }, topic.note),
      caseEvidenceSources(topic.sources))),
    ...caseEvidenceSources(result.sources)];
}

function clinicianEvidencePanel(kind, item, currentBasis) {
  const site = { actor: overview.actor.id, visit: visit.id, revision: visit.revision };
  const key = [site.actor, site.visit, site.revision, kind, item].join(":");
  const previous = openCaseEvidence?.key === key ? openCaseEvidence : undefined;
  let state = previous;
  let operation;
  let checking = false;
  const summary = h("summary", { id: "case-evidence-summary-" + item }, "核对依据");
  const notice = h("p", { role: "status", class: "helper case-evidence-status" });
  const result = h("div", { class: "case-evidence-results" });
  const prompt = field("question", "追问当前待办", previous?.question || "", { id: "case-evidence-" + kind + "-" + item,
    maxlength: 320, placeholder: "例如这个指标代表什么？" });
  const input = prompt.querySelector("input");
  const ask = h("button", { type: "submit", class: "secondary" }, "查证");
  const retry = button("重查这次问题", "secondary", () => {
    if (state?.retry) void read(state.retry.question, false, state.retry.continuation);
  }, { hidden: true });
  const reread = button("更新待办", "secondary", () => void refresh(), { hidden: true });
  const form = h("form", { class: "case-evidence-form" }, prompt, h("div", { class: "care-actions" }, ask, retry, reread));
  const root = h("details", { class: "pilot-later case-evidence", "data-evidence-kind": kind, open: previous?.open },
    summary, notice, result, form);
  const scopeBasis = () => overview?.actor.id === site.actor && visit?.id === site.visit && visit.revision === site.revision
    ? currentBasis() : null;
  const visible = () => !!state && root.isConnected && root.open && openCaseEvidence === state && scopeBasis() !== null;
  const fields = basis => ({ revision: String(site.revision), kind, item, basis, question: "" });
  const path = "/api/visits/" + site.visit + "/evidence";

  function clear(message, needsReload = false) {
    const focus = result.contains(document.activeElement) || document.activeElement === retry
      || (needsReload && document.activeElement === ask);
    state.response = undefined;
    state.continuation = "";
    state.retry = undefined;
    state.needsReload = needsReload;
    result.replaceChildren();
    notice.textContent = message;
    ask.disabled = needsReload;
    retry.hidden = true;
    reread.hidden = !needsReload;
    if (focus) (needsReload ? reread : summary).focus({ preventScroll: true });
  }

  function reconcile() {
    if (!root.open || !state || state !== openCaseEvidence) return;
    const basis = scopeBasis();
    if (basis === state.basis) return;
    operation = undefined;
    ask.removeAttribute("aria-disabled");
    retry.removeAttribute("aria-disabled");
    state.basis = basis;
    clear(basis === null ? "当前待办已更新。请重读工作台。" : "依据已更新，可以重新查证。", basis === null);
  }

  async function failure(problem, retryTurn) {
    if (problem.code === "evidence_context_changed") {
      clear("之前的追问已失效。请写明要核对的指标再查。");
    } else if (problem.status === 409) {
      clear("依据或查证上下文已变化。请更新待办后再查。", true);
    } else if ([401, 404].includes(problem.status)) {
      clear("暂时无法访问这项待办。", true);
      if (!busy) await handleConflict(problem);
    } else {
      const focus = result.contains(document.activeElement);
      state.response = undefined;
      state.retry = retryTurn || state.retry;
      retry.hidden = !state.retry;
      result.replaceChildren();
      notice.textContent = "暂时无法查证。可以重试或继续编辑回复。";
      if (focus) summary.focus({ preventScroll: true });
    }
  }

  async function check(basis, proof) {
    const verified = await request(path, { ...fields(basis), verify: proof }, {}, followupRequestTimeoutMs);
    if (verified?.current !== true) throw errorMessage(0);
  }

  async function read(question, reuse = false, continuation = question ? state?.continuation : "") {
    if (busy || !visible() || operation || state.needsReload) return;
    const basis = scopeBasis();
    const turn = state;
    const pending = {};
    operation = pending;
    ask.setAttribute("aria-disabled", "true");
    retry.setAttribute("aria-disabled", "true");
    notice.textContent = "正在核对依据。";
    if (!reuse) {
      result.replaceChildren();
    }
    const current = () => operation === pending && state === turn && visible() && scopeBasis() === basis;
    try {
      const response = reuse ? state.response : await request(path, {
        ...fields(basis), question, continuation,
      }, {}, followupRequestTimeoutMs);
      if (!current()) return;
      if (!Array.isArray(response?.sources) || !/^[0-9a-f]{64}$/.test(response.scope || "")) throw errorMessage(0);
      await check(basis, response.scope);
      if (!current()) return;
      state.response = response;
      state.continuation = response.continuation || "";
      if (!reuse) {
        const groups = [...response.sources, ...(response.topic_groups || []).flatMap(group => group.sources)];
        state.retry = groups.some(group => ["busy", "offline"].includes(group.state)) ? { question, continuation } : undefined;
      }
      const moveFocus = !state.retry && document.activeElement === retry;
      retry.hidden = !state.retry;
      if (moveFocus) ask.focus({ preventScroll: true });
      if (input.value.trim() === question) input.value = state.question = "";
      notice.textContent = "";
      const content = caseEvidenceResults(response, title => {
        input.focus({ preventScroll: true });
        void read("再查" + title);
      });
      result.replaceChildren(...content.flat().filter(Boolean));
    } catch (problem) {
      if (current()) {
        if (reuse) state.response = undefined;
        await failure(problem, reuse ? undefined : { question, continuation });
      }
    } finally {
      if (operation === pending) {
        operation = undefined;
        ask.removeAttribute("aria-disabled");
        retry.removeAttribute("aria-disabled");
      }
    }
  }

  async function refresh() {
    if (busy || !root.isConnected || !root.open) return;
    const current = overview?.actor.id === site.actor && visit?.id === site.visit;
    if (!current || reread.disabled) return;
    reread.disabled = true;
    state.needsReload = false;
    try {
      if (!await loadVisit(site.visit, { preserve: true, returnFocus: summary.id }) && root.isConnected) {
        state.needsReload = true;
      }
    } catch (problem) {
      state.needsReload = true;
      await failure(problem);
    } finally {
      if (root.isConnected) reread.disabled = false;
    }
  }

  function activate() {
    if (!root.isConnected || !root.open || scopeBasis() === null) return;
    for (const other of workspace.querySelectorAll(".case-evidence[open]")) if (other !== root) other.open = false;
    if (openCaseEvidence?.key !== key) {
      openCaseEvidence = { key, open: true, basis: scopeBasis(), continuation: "", question: "" };
    }
    state = openCaseEvidence;
    const reopening = !state.open;
    state.open = true;
    reconcile();
    if (state.needsReload) clear("依据或查证上下文已变化。请更新待办后再查。", true);
    else void read("", !reopening && !!state.response);
  }

  root.addEventListener("toggle", () => {
    if (root.open) activate();
    else {
      if (root.isConnected && state && state === openCaseEvidence) state.open = false;
      operation = undefined;
      ask.removeAttribute("aria-disabled");
      retry.removeAttribute("aria-disabled");
      result.replaceChildren();
      notice.textContent = "";
    }
  });
  root.addEventListener("case-evidence-context", reconcile);
  root.addEventListener("check-evidence-scope", async () => {
    if (!visible() || operation || checking || !state.response || state.needsReload) return;
    const turn = state;
    const response = state.response;
    const basis = scopeBasis();
    checking = true;
    try {
      await check(basis, response.scope);
    } catch (problem) {
      if (!operation && visible() && state === turn && scopeBasis() === basis && state.response === response) {
        await failure(problem);
      }
    } finally {
      checking = false;
    }
  });
  input.addEventListener("input", () => { if (state) state.question = input.value; });
  form.addEventListener("submit", event => {
    event.preventDefault();
    void read(input.value.trim());
  });
  return root;
}

function doctorCheckinResponse(item) {
  const id = item.id;
  const fieldId = "report-" + id;
  const basis = item.amendment_id || "";
  const visitId = visit.id;
  const revision = visit.revision;
  const drafts = reportReplyDrafts;
  const draft = drafts.get(id);
  const plan = replyPlanStamp();
  const planChanged = draft?.plan && draft.plan !== plan;
  const stale = draft && (planChanged || draft.basis !== basis || draft.reviewRequired);
  const label = basis ? "写下给患者的更正回复" : "写下给患者的近况回复";
  const contextId = fieldId + "-context";
  const source = Array.from(item.body || "");
  const excerpt = source.slice(0, 36).join("") + (source.length > 36 ? "…" : "");
  const context = h("div", { id: contextId, class: "helper" },
    h("strong", {}, visit.label), " · 随访编号 " + caseRef(visitId),
    excerpt && h("p", {}, "患者自述：" + excerpt),
    excerpt && h("a", { class: "source-link", href: "#checkin-" + id }, "查看完整患者自述"));
  const stoppedDue = visit.stopped && draft?.taskDue;
  const dueWarning = h("p", { id: fieldId + "-due-warning", class: "helper", hidden: true, role: "status" },
    "原期限不在当前安排的可选范围内。请更新期限，或清空期限以只发送回复。");
  const taskDue = !visit.stopped && h("details", { class: "pilot-later", open: !!draft?.taskDue },
    h("summary", {}, "附上复诊准备"),
    h("p", { class: "helper" }, "请患者核对本次复诊安排。留空时只发送回复。"),
    field("task_due", "核对本次复诊安排的期限", draft?.taskDue || "", {
      id: fieldId + "-task-due", type: "date", required: null, min: updates.date, max: visit.appointment,
      "aria-describedby": dueWarning.id,
    }), dueWarning);
  const form = formNode([context, field("message", label, draft?.text || "", {
    id: fieldId, tag: "textarea", maxlength: 800, rows: 3, "aria-describedby": contextId + " " + fieldId + "-hint",
  }), h("p", { id: fieldId + "-hint", class: "helper" }, "发送前患者看不到草稿，退出账号会清除草稿。"),
  taskDue, stoppedDue && h("div", { class: "care-outcome" },
    h("p", {}, "原准备期限 " + stoppedDue + "。安排已停止，请确认移除此期限后再发送回复。"),
    button("移除复诊准备期限", "secondary", () => {
      drafts.set(id, { ...drafts.get(id), text: form.elements.message.value, taskDue: "" });
      render();
      document.getElementById(fieldId)?.focus();
    }))], basis ? "回复这次更正" : "回复这条近况", values => {
    const pending = drafts.get(id);
    if (stoppedDue || (pending && ((pending.plan && pending.plan !== plan) || pending.basis !== basis || pending.reviewRequired))) return;
    return submitReportReply(item, values.message, values.task_due);
  });
  if (stale || stoppedDue) form.querySelector('button[type="submit"]').disabled = true;
  const due = form.elements.namedItem("task_due");
  if (due) dueWarning.hidden = due.validity.valid;
  function currentReport() {
    const latest = updates?.entries.find(entry => entry.id === id);
    if (overview.actor.role !== "doctor" || visit?.id !== visitId || visit.revision !== revision ||
        !latest?.doctor_pending || (latest.amendment_id || "") !== basis ||
        (drafts.get(id)?.plan ?? plan) !== replyPlanStamp() || drafts.get(id)?.reviewRequired
        || (drafts.get(id)?.basis ?? basis) !== basis) return false;
    return true;
  }
  async function refreshSource(problem) {
    if (problem.status === 409) await refreshCheckinRecord(visitId, id, problem);
    else await handleConflict(problem);
  }
  if (!stale) {
    addVoiceToForm(form, "message", "report-reply", () => currentReport()
      ? { "X-Voice-Checkin": id, ...(basis && { "X-Voice-Amendment": basis }) } : null, refreshSource);
    addFollowupReplyDraft(form, () => currentReport() ? {
      path: endpoint("checkins/reply-draft"), actor: overview.actor.id,
      fields: { revision: String(revision), checkin: id, amendment: basis },
    } : null, (text, draftBasis) => drafts.set(id, { ...drafts.get(id), basis, text, draftBasis, plan }), refreshSource);
  }
  form.elements.namedItem("message").addEventListener("input", event => {
    drafts.set(id, { basis, plan, ...drafts.get(id), text: event.target.value });
  });
  due?.addEventListener("input", () => {
    dueWarning.hidden = due.validity.valid;
    drafts.set(id, { basis, plan, ...drafts.get(id), text: form.elements.message.value, taskDue: due.value });
  });
  return [
    clinicianEvidencePanel("report", id, () => {
      const latest = updates?.entries.find(entry => entry.id === id);
      return latest?.doctor_pending ? latest.amendment_id || "" : null;
    }),
    stale && h("div", { class: "amendment-history" },
      h("p", {}, planChanged ? "随访安排已更新。请核对当前安排，你写的回复还在。"
        : draft.draftBasis ? "拟稿依据已变化。请按当前近况核对整份回复。" : "近况已经更正，你写的回复还在。请先阅读更新后的内容。"),
      button(planChanged ? "已核对当前安排，继续编辑回复"
        : draft.draftBasis ? "已核对最新依据，继续编辑回复" : "已核对更正，继续编辑回复", "secondary", () => {
        drafts.set(id, { text: form.elements.message.value, basis, plan, taskDue: due?.value || stoppedDue || "" });
        render();
        workspace.querySelector("#" + fieldId)?.focus();
      }, { "data-report-review-continue": "" })),
    form,
  ];
}

function savedReportReplyWaitingToRead(item) {
  return overview.actor.role === "doctor" && item.doctor_pending > 0
    && reportReplySubmissions.get(reportReplyAnchor(item.id, item.amendment_id))?.saved === true;
}

function reportReplyWork(item) {
  const receipts = reportReplyReceipts().filter(submission => submission.checkin === item.id);
  if (!receipts.length && !item.doctor_pending) return null;
  const key = reportReplyAnchor(item.id, item.amendment_id);
  return h("div", { id: "report-reply-work-" + item.id },
    receipts.map(reportReplyReceipt),
    item.doctor_pending > 0 && !reportReplySubmissions.has(key) && doctorCheckinResponse(item));
}

function reportReplyReceipts() {
  return [...reportReplySubmissions.values()].filter(submission => submission.actor === overview?.actor.id
    && submission.visit === visit?.id);
}

function unlistedReportReplyReceipts() {
  const listed = new Set(updates.entries.map(entry => entry.id));
  return h("div", { id: "unlisted-report-reply-receipts" },
    reportReplyReceipts().filter(submission => !listed.has(submission.checkin)).map(reportReplyReceipt));
}

function doctorReplyMarkers() {
  try {
    const raw = sessionStorage.getItem(doctorReplyMarkerKey);
    if (!raw || raw.length > 48000) return [];
    const markers = JSON.parse(raw);
    if (!Array.isArray(markers)) return [];
    return markers.filter(record => record && ["actor", "visit", "requestId", "checkin"].every(
      key => typeof record[key] === "string" && opaqueId.test(record[key]),
    ) && (record.amendment === null || (typeof record.amendment === "string" && opaqueId.test(record.amendment))))
      .map(({ actor, visit, requestId, checkin, amendment }) => ({ actor, visit, requestId, checkin, amendment }));
  } catch {
    return [];
  }
}

function saveDoctorReplyMarkers(markers) {
  try {
    if (markers.length) sessionStorage.setItem(doctorReplyMarkerKey, JSON.stringify(markers));
    else sessionStorage.removeItem(doctorReplyMarkerKey);
  } catch {
    // This tab can still use its in-memory receipt.
  }
}

function storeDoctorReplyMarker({ actor, visit, requestId, checkin, amendment }) {
  const markers = doctorReplyMarkers();
  if (!markers.some(marker => marker.requestId === requestId)) {
    markers.push({ actor, visit, requestId, checkin, amendment });
    saveDoctorReplyMarkers(markers);
  }
}

function removeDoctorReplyMarker(requestId) {
  saveDoctorReplyMarkers(doctorReplyMarkers().filter(marker => marker.requestId !== requestId));
}

function restoreDoctorReplyMarkers() {
  let restored;
  for (const marker of doctorReplyMarkers()) {
    if (marker.actor !== overview.actor.id || marker.visit !== visit.id) continue;
    const key = reportReplyAnchor(marker.checkin, marker.amendment);
    if (reportReplySubmissions.has(key)) continue;
    const item = updates.entries.find(record => record.id === marker.checkin);
    const sourceAt = marker.amendment ? item?.amendments?.find(change => change.id === marker.amendment)?.at : item?.at;
    const submission = { ...marker, key, sourceAt, revision: visit.revision };
    reportReplySubmissions.set(key, submission);
    restored ??= submission;
  }
  return restored;
}

function isCurrentReportReply(submission) {
  return submission.actor === overview?.actor.id && submission.visit === visit?.id
    && reportReplySubmissions.get(submission.key) === submission;
}

function reportReplyPending(submission) {
  const item = updates?.entries.find(entry => entry.id === submission.checkin);
  return visit?.revision === submission.revision && item?.doctor_pending > 0 && (item.amendment_id || null) === submission.amendment;
}

function canRetryReportReply(submission) {
  return !!submission.payload && isCurrentReportReply(submission) && !submission.needsRead && !submission.checking
    && reportReplyPending(submission);
}

function reportReplyReceipt(submission) {
  const id = "report-reply-receipt-" + submission.requestId;
  const heading = submission.sending ? "正在发送医生回复" : submission.saved ? "这次回复已保存"
    : submission.closed ? "本次提交已结束" : submission.rejected ? "这次回复未发送" : "回复发送结果待核对";
  return h("section", { class: "care-outcome callback-receipt", id, tabindex: "-1", "aria-label": "医生近况回复回执" },
    h("strong", {}, heading),
    h("p", { class: "helper" }, submission.amendment ? "回复这次更正" : "回复这条近况",
      submission.sourceAt && [" · ", h("time", { datetime: submission.sourceAt }, when.format(new Date(submission.sourceAt)))]),
    submission.note && h("p", { class: "helper", role: "status" }, submission.note),
    submission.saved && h("p", { class: "helper" }, "保存时间 ",
      h("time", { datetime: submission.at }, when.format(new Date(submission.at)))),
    !submission.sending && !submission.saved && !submission.payload && !submission.closed &&
      h("p", { class: "helper" }, "页面刷新前的回复原文已清除。"),
    !submission.sending && !submission.saved && !submission.checkingAccess && submission.payload &&
      h("details", { class: "pilot-later" },
      h("summary", {}, "查看本次回复原文"), h("blockquote", {}, submission.payload.body)),
    submission.archive && archivedReportReply(submission.archive),
    !submission.sending && h("div", { class: "care-actions" },
      submission.archive ? button(submission.olderRecord ? "收起回执" : "收起原文", "subtle", () => {
        if (busy || !isCurrentReportReply(submission)) return;
        if (submission.olderRecord) {
          reportReplySubmissions.delete(submission.key);
          removeDoctorReplyMarker(submission.requestId);
          document.getElementById(id)?.remove();
          workspace.querySelector("#checkin-title")?.focus();
        } else {
          delete submission.archive;
          paintReportReplyReceipt(submission);
          document.getElementById(id)?.querySelector("[data-open-signed-reply]")?.focus();
        }
      }) : submission.saved
        ? button("查看已署名回复", "secondary", control => run(control, () => openArchivedReportReply(submission)),
          { "data-open-signed-reply": "", disabled: submission.reading })
        : !submission.rejected && !submission.closed && [
          button("核对本次回复", "secondary", control => run(control, () => checkReportReply(submission)),
          { disabled: submission.checking }),
          canRetryReportReply(submission) && button("重试原回复", "subtle",
            control => run(control, () => sendReportReply(submission))),
          (!submission.payload || !reportReplyPending(submission)) && submission.unrecorded && !submission.needsRead &&
            button(reportReplyPending(submission) ? "结束旧提交并重新写" : "结束旧提交", "subtle",
              control => run(control, () => checkReportReply(submission, { finish: true })), { disabled: submission.checking })],
      !submission.olderRecord && (submission.saved || submission.rejected || submission.closed) &&
        button("重新读取近况", submission.saved ? "subtle" : "secondary",
          control => run(control, () => refreshAfterReportReply(submission)), { disabled: submission.reading })));
}

function archivedReportReply(record) {
  return h("section", { class: "report-reply-archive", "aria-label": "已署名回复原文", tabindex: "-1" },
    h("h4", {}, record.amendment ? "对应的患者更正" : "对应的患者近况"),
    h("p", { class: "helper" }, h("time", { datetime: record.source_at }, when.format(new Date(record.source_at)))),
    h("p", { class: "helper" }, "患者当时选择「" + trends[record.trend] + "」。"),
    record.source && h("blockquote", {}, record.source),
    h("h4", {}, "已署名回复"),
    h("p", { class: "helper" }, record.author),
    h("blockquote", {}, record.body),
    record.reply_task && replyTaskPanel(record.reply_task, record.checkin, record.amendment));
}

async function readSignedReportVersion({ checkin, amendment, at }, route) {
  const path = "checkins/" + route + "/" + checkin + (amendment ? "?" + new URLSearchParams({ amendment }) : "");
  const record = await request(endpoint(path), undefined, {}, followupRequestTimeoutMs);
  if (record?.checkin !== checkin || record?.amendment !== (amendment || null)
    || !Number.isFinite(Date.parse(record.at)) || (at !== undefined && record.at !== at)
    || !Number.isFinite(Date.parse(record.source_at)) || !Object.hasOwn(trends, record.trend)
    || typeof record.source !== "string" || typeof record.body !== "string" || typeof record.author !== "string") throw errorMessage(0);
  return record;
}

async function openArchivedReportReply(submission) {
  const assignment = visit.reply_draft_scope;
  const record = await readSignedReportVersion(submission, "signed-reply");
  if (!isCurrentReportReply(submission) || visit.reply_draft_scope !== assignment) return;
  submission.archive = record;
  submission.sourceAt = record.source_at;
  if (submission.olderRecord) submission.note = "";
  paintReportReplyReceipt(submission);
  document.getElementById("report-reply-receipt-" + submission.requestId)
    ?.querySelector(".report-reply-archive")?.focus();
}

function archivedReportReplies() {
  const visitId = visit.id;
  const assignment = visit.reply_draft_scope;
  const doctor = overview.actor.id;
  let loaded = false;
  let loading = false;
  let previewSequence = 0;
  const notice = h("p", { class: "helper", role: "status" });
  const list = h("ol", { class: "checkin-list" });
  const paging = h("div", { class: "care-actions" });
  const viewing = h("div", {});
  const panel = h("details", { class: "pilot-later", "aria-label": "署名回复记录" },
    h("summary", {}, "署名回复记录"), notice, viewing, list, paging);
  const current = () => panel.isConnected && panel.open && visit?.id === visitId
    && visit.reply_draft_scope === assignment && overview?.actor.id === doctor;

  function entry(item) {
    const action = button("查看署名原文", "secondary", control => run(control, async () => {
      const selected = ++previewSequence;
      viewing.replaceChildren();
      const record = await readSignedReportVersion(item, "signed-reply");
      if (!current() || selected !== previewSequence) return;
      const detail = archivedReportReply(record);
      viewing.replaceChildren(detail);
      detail.focus();
    }));
    return h("li", { class: "care-message" },
      h("strong", {}, item.amendment ? "更正回复" : "近况回复"),
      h("p", { class: "helper" }, h("time", { datetime: item.at }, when.format(new Date(item.at))), " · ", item.author),
      action);
  }

  async function readPage(before = "") {
    if (loading || !current()) return;
    loading = true;
    const control = paging.querySelector("button");
    if (control) control.disabled = true;
    notice.textContent = "正在读取署名回复…";
    try {
      const { replies, before: next } = await request(endpoint("checkins/signed-replies" +
        (before ? "?" + new URLSearchParams({ before }) : "")));
      if (!current()) return;
      if (!Array.isArray(replies) || (next !== null && typeof next !== "string")
        || replies.some(item => !opaqueId.test(item?.checkin || "") || typeof item.author !== "string"
          || !Number.isFinite(Date.parse(item.at)) || (item.amendment !== null && !opaqueId.test(item.amendment || "")))) {
        throw errorMessage(0);
      }
      const added = replies.map(entry);
      list.append(...added);
      paging.replaceChildren(...(next ? [button("读取更早的回复", "secondary", () => void readPage(next))] : []));
      loaded = true;
      notice.textContent = list.children.length ? "" : "这份随访暂无署名的近况回复。";
      if (before && document.activeElement === document.body) added[0]?.querySelector("button")?.focus();
    } catch (problem) {
      if (!current()) return;
      if ([401, 404].includes(problem.status)) {
        await handleConflict(problem);
        if (!current()) return;
      }
      notice.textContent = "署名回复暂时读不到，可以重试。";
      paging.replaceChildren(button("重试读取署名回复", "secondary", () => void readPage(before)));
    } finally {
      loading = false;
      if (control) control.disabled = false;
    }
  }

  panel.addEventListener("toggle", () => {
    if (panel.open && !loaded) void readPage();
    if (!panel.open) {
      previewSequence += 1;
      viewing.replaceChildren();
      if (loading) notice.textContent = "";
    }
  });
  return panel;
}

function paintReportReplyReceipt(submission) {
  if (!isCurrentReportReply(submission)) return;
  const id = "report-reply-receipt-" + submission.requestId;
  const existing = document.getElementById(id);
  const opened = existing?.querySelector("details")?.open;
  const focus = !existing || existing.contains(document.activeElement) || document.activeElement === document.body;
  const item = updates.entries.find(entry => entry.id === submission.checkin);
  if (existing) existing.replaceWith(reportReplyReceipt(submission));
  else if (item) document.getElementById("report-reply-work-" + item.id)?.replaceWith(reportReplyWork(item));
  else document.getElementById("unlisted-report-reply-receipts")?.replaceWith(unlistedReportReplyReceipts());
  const stage = document.getElementById("checkin-" + submission.checkin)?.querySelector("[data-checkin-stage]");
  if (stage && item) stage.hidden = savedReportReplyWaitingToRead(item);
  const receipt = document.getElementById(id);
  if (opened) receipt?.querySelector("details")?.setAttribute("open", "");
  if (focus) receipt?.focus();
}

function replyPlanFields() {
  return { revision: String(visit.revision), stopped: visit.stopped ? "1" : "0", scope: visit.reply_draft_scope };
}

function replyPlanStamp() {
  const { revision, stopped } = replyPlanFields();
  return revision + ":" + stopped;
}

async function submitReportReply(item, body, taskDue) {
  const amendment = item.amendment_id || null;
  const key = reportReplyAnchor(item.id, amendment);
  if (reportReplySubmissions.has(key)) return;
  const payload = { ...replyPlanFields(), checkin: item.id, body, request_id: crypto.randomUUID().replaceAll("-", "") };
  if (taskDue) payload.task_due = taskDue;
  if (amendment) Object.assign(payload, { amendment, kind: "reply" });
  const proof = reportReplyDrafts.get(item.id)?.draftBasis;
  if (proof) payload.draft_basis = proof;
  const submission = { key, checkin: item.id, amendment, sourceAt: amendment ? item.amended_at : item.at,
    revision: visit.revision, visit: visit.id, actor: overview.actor.id, payload, requestId: payload.request_id,
    path: endpoint(amendment ? "checkins/amend/action" : "checkins/reply") };
  reportReplySubmissions.set(key, submission);
  storeDoctorReplyMarker(submission);
  await sendReportReply(submission);
}

function acceptReportReply(submission, receipt) {
  if (receipt?.saved !== true || receipt.request_id !== submission.requestId || !receipt.at
      || receipt.checkin !== submission.checkin || receipt.amendment !== submission.amendment) return false;
  submission.saved = true;
  submission.at = receipt.at;
  submission.note = "";
  if (reportReplyDrafts.get(submission.checkin)?.basis === (submission.amendment || "")) {
    reportReplyDrafts.delete(submission.checkin);
  }
  return true;
}

async function sendReportReply(submission) {
  if (!canRetryReportReply(submission)) return;
  submission.sending = true;
  submission.note = "";
  paintReportReplyReceipt(submission);
  let receipt;
  try {
    receipt = await request(submission.path, submission.payload);
  } catch (problem) {
    if (!isCurrentReportReply(submission)) return;
    submission.sending = false;
    if (problem.status === 401) throw problem;
    if ([403, 404].includes(problem.status)) {
      submission.needsRead = submission.checkingAccess = true;
      submission.note = "暂时不能发送，请核对这次提交。";
      paintReportReplyReceipt(submission);
      if (problem.status === 404) await handleConflict(problem);
      return;
    }
    if (problem.status >= 400 && problem.status < 500 && ![408, 429].includes(problem.status)) {
      submission.rejected = problem;
      removeDoctorReplyMarker(submission.requestId);
      submission.note = problem.message;
      const draft = reportReplyDrafts.get(submission.checkin);
      if (draft && problem.code === "reply_draft_changed") draft.reviewRequired = true;
      await refreshAfterReportReply(submission);
    } else paintReportReplyReceipt(submission);
    return;
  }
  if (!isCurrentReportReply(submission)) return;
  submission.sending = false;
  if (acceptReportReply(submission, receipt)) await refreshAfterReportReply(submission);
  else paintReportReplyReceipt(submission);
}

async function checkReportReply(submission, { finish = false, automatic = false } = {}) {
  if (!isCurrentReportReply(submission) || submission.checking || submission.saved || submission.closed) return;
  submission.checking = true;
  paintReportReplyReceipt(submission);
  try {
    const input = { request_id: submission.requestId };
    if (finish) Object.assign(input, { action: "close", checkin: submission.checkin, amendment: submission.amendment || "" });
    const receipt = await request(endpoint("checkins/reply-receipt"), input);
    if (!isCurrentReportReply(submission)) return;
    if (acceptReportReply(submission, receipt)) {
      await refreshAfterReportReply(submission, { automatic });
      return;
    }
    if (receipt?.closed === true) {
      submission.closed = true;
      submission.note = "本次提交已结束。";
      await refreshAfterReportReply(submission, { automatic });
      return;
    }
    submission.unrecorded = receipt?.saved === false;
    submission.note = submission.unrecorded ? "暂未查到本次提交。" : "暂时无法核对本次提交。";
    if (submission.unrecorded) {
      submission.needsRead = true;
      if (await loadVisit(submission.visit, { preserve: true, background: automatic }) && isCurrentReportReply(submission)) {
        submission.needsRead = submission.checkingAccess = false;
      }
    }
  } catch (problem) {
    if (!isCurrentReportReply(submission)) return;
    if (problem.status === 401) throw problem;
    if ([403, 404].includes(problem.status)) {
      submission.needsRead = submission.checkingAccess = true;
      submission.note = "暂时不能核对这次回复，请核对工作区权限后再试。";
      paintReportReplyReceipt(submission);
      if (problem.status === 404) await handleConflict(problem);
      return;
    }
    if (!submission.needsRead) submission.note = "暂时无法核对本次提交。";
  } finally {
    submission.checking = false;
    paintReportReplyReceipt(submission);
  }
}

async function refreshAfterReportReply(submission, { automatic = false } = {}) {
  if (!isCurrentReportReply(submission)) return;
  submission.reading = true;
  paintReportReplyReceipt(submission);
  try {
    if (!await loadVisit(submission.visit, { preserve: true, background: automatic }) || !isCurrentReportReply(submission)) return;
    const reply = document.getElementById(submission.key);
    if (submission.saved && !reply) {
      submission.olderRecord = true;
      submission.note = "可查看本次签发对应的原记录和回复。";
      return;
    }
    reportReplySubmissions.delete(submission.key);
    removeDoctorReplyMarker(submission.requestId);
    if (submission.saved && reply) {
      const previous = doctorReportNext && document.getElementById(doctorReportNext.origin);
      previous?.querySelector("[data-doctor-report-next]")?.remove();
      doctorReportNext = { origin: submission.key };
      reply.append(doctorReportNextPanel(submission.key));
    }
    const record = document.getElementById("checkin-" + submission.checkin);
    const receipt = document.getElementById("report-reply-receipt-" + submission.requestId);
    if ((submission.rejected || submission.closed) && record) {
      const item = updates.entries.find(entry => entry.id === submission.checkin);
      const work = reportReplyWork(item);
      const area = document.getElementById("report-reply-work-" + submission.checkin);
      if (work) area.replaceWith(work);
      else area.remove();
      record.prepend(h("p", { class: "helper", role: "status" }, submission.note));
    } else receipt?.remove();
    const blank = submission.closed && reportReplyPending(submission) && record?.querySelector("textarea");
    const target = reply || blank || record || workspace.querySelector("#checkin-title");
    target?.closest("details")?.setAttribute("open", "");
    target?.focus();
  } catch (problem) {
    if (!isCurrentReportReply(submission)) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
    if (submission.saved || submission.closed) submission.note = "近况暂时无法刷新，请重新读取。";
  } finally {
    submission.reading = false;
    paintReportReplyReceipt(submission);
  }
}

async function handleCheckin(item, kind, assignment, continueReview = false) {
  if (assignment !== visit.reply_draft_scope) return;
  const caseView = updates;
  const visitId = visit.id;
  const revision = visit.revision;
  const fields = { checkin: item.id, assignment };
  const current = () => caseView === updates && visit?.id === visitId;
  const path = "checkins/" + (item.amendment_id ? "amend/action" : kind);
  if (item.amendment_id) Object.assign(fields, { amendment: item.amendment_id, kind, body: "" });
  let changed;
  try {
    const result = await request(endpoint(path), fields, {}, followupRequestTimeoutMs);
    if (result?.saved !== true) throw errorMessage(0);
  } catch (problem) {
    if (!current()) return;
    if (["checkin_changed", "checkin_assignment_changed"].includes(problem.code)) changed = problem;
    else if (!problem.status || problem.status === 408 || problem.status >= 500) {
      showNurseCheckinReceipt(item, { kind, saved: false });
      return;
    } else throw problem;
  }
  if (!current()) return;
  if (!changed) showNurseCheckinReceipt(item, { kind, saved: true, reading: true });
  try {
    if (!await refreshCheckinRecord(visitId, item.id, changed)) return;
  } catch (problem) {
    if (!current()) return;
    if (changed || [401, 403, 404].includes(problem.status)) throw problem;
    showNurseCheckinReceipt(item, { kind, saved: true });
    return;
  }
  if (continueReview && !changed) await openNextNurseCheckin(visitId, revision, item, assignment, kind);
}

function nurseCheckinKey(item) {
  return item.id + ":" + (item.amendment_id || "");
}

function otherNurseCheckinWork(visitId) {
  return overview.visits.find(item => item.id !== visitId && !item.recovery_history && item.unread_checkins > 0);
}

async function openNextNurseCheckin(visitId, revision, reviewed, assignment, kind) {
  const current = () => overview?.actor.role === "nurse" && visit?.id === visitId;
  const record = () => document.getElementById("checkin-" + reviewed.id) || workspace.querySelector("#checkin-title");
  const saved = kind === "refer" ? "这条近况已转交给医生。" : "这条近况已核对。";
  const notice = (message, retry = false) => {
    if (!current()) return;
    const panel = h("div", { class: "care-outcome", "data-nurse-next-notice": "" },
      h("p", { class: "helper", role: "status", tabindex: "-1" }, message),
      retry && button("重新打开下一条", "secondary", control => run(control, () =>
        openNextNurseCheckin(visitId, revision, reviewed, assignment, kind))));
    const anchor = record();
    anchor?.querySelector("[data-nurse-next-notice]")?.remove();
    anchor?.append(panel);
    panel.querySelector("[role=status]").focus();
  };
  const exact = updates?.entries.find(item => item.id === reviewed.id);
  if (!current()) return;
  if (revision !== visit.revision || assignment !== visit.reply_draft_scope
      || !exact?.reviewed_at || nurseCheckinKey(exact) !== nurseCheckinKey(reviewed)) {
    notice("这条近况或接手人已更新。请核对当前记录后继续。");
    return;
  }
  try {
    await reloadOverview(followupRequestTimeoutMs);
    if (!current()) return;
    const source = overview.visits.find(item => item.id === visitId);
    if (!source || source.revision !== visit.revision) {
      notice("当前随访已变更。请返回工作台核对接手人和待办。");
      return;
    }
    const target = source.unread_checkins ? source : otherNurseCheckinWork(visitId);
    if (!target) {
      notice(saved + "当前没有其他待核对近况。");
      return;
    }
    let nextReport;
    let assignmentChanged = false;
    const sameCase = target.id === visitId;
    const canOpen = (next, data) => {
      assignmentChanged = sameCase && next.reply_draft_scope !== assignment;
      if (next.recovery || next.revision !== target.revision || assignmentChanged) return false;
      const pending = nursePendingReports(data?.entries || []);
      nextReport = pending.worsening || pending.next;
      return !!nextReport && nextReport.id !== reviewed.id;
    };
    if (await loadVisit(target.id, {
      change: !sameCase, preserve: sameCase, canOpen, timeoutMs: followupRequestTimeoutMs,
    })) {
      document.getElementById("checkin-" + nextReport.id)?.focus();
    } else if (assignmentChanged) {
      notice("当前随访的接手人已更新。请先更新计划再继续。");
    } else {
      notice(saved + "下一条待办有更新，请重新打开。", true);
    }
  } catch (problem) {
    if (problem.status === 401) throw problem;
    notice(saved + "暂时无法打开下一条待办。", true);
  }
}

function nurseCheckinActions(item) {
  const updated = !!item.amendment_id;
  const actions = { class: "care-actions team-inline", "data-nurse-checkin-actions": "" };
  const receipt = updates.nurseCheckinReceipts?.get(nurseCheckinKey(item));
  if (receipt) {
    const subject = updated ? "这次更正" : "这条近况";
    const outcome = receipt.kind === "review" ? "已核对" : "已转交给医生";
    const message = receipt.saved ? subject + outcome + "。" + (receipt.reading ? "正在读取最新近况。" : "暂时无法读取最新近况。")
      : "这次提交的结果待核对。请先重新读取近况。";
    return h("div", { ...actions, "data-nurse-checkin-receipt": "" },
      h("p", { class: "helper", role: "status", tabindex: "-1" }, message),
      !receipt.reading && button("重新读取近况", "secondary", control => run(control, () =>
        refreshCheckinRecord(visit.id, item.id))));
  }
  if (!updated && item.referred_at) return null;
  const assignment = visit.reply_draft_scope;
  const canRefer = !item.doctor_pending && !item.amendments?.[0]?.replied_at;
  const canContinue = !item.reviewed_at && !deskSearchQuery && !staffQueueFiltered(false)
    && (updates.entries.some(entry => entry.id !== item.id && !entry.reviewed_at && !entry.routine)
      || otherNurseCheckinWork(visit.id));
  return h("div", actions,
    !item.reviewed_at && button(updated ? "核对这次更正" : "标记已核对", "subtle", control =>
      run(control, () => handleCheckin(item, "review", assignment))),
    canContinue && button("核对并打开下一条", "secondary", control =>
      run(control, () => handleCheckin(item, "review", assignment, true))),
    canRefer && button(updated ? "转交这次更正" : item.reply_context ? "转交这条补充" : "转交这条近况", "subtle",
      control => run(control, () => handleCheckin(item, "refer", assignment))),
    canRefer && canContinue && button("转交并打开下一条", "secondary", control =>
      run(control, () => handleCheckin(item, "refer", assignment, true))));
}

function showNurseCheckinReceipt(item, receipt) {
  updates.nurseCheckinReceipts = new Map(updates.nurseCheckinReceipts);
  updates.nurseCheckinReceipts.set(nurseCheckinKey(item), receipt);
  const record = document.getElementById("checkin-" + item.id);
  if (record?.dataset.checkinAmendment !== (item.amendment_id || "")) return;
  const controls = nurseCheckinActions(item);
  record?.querySelector("[data-nurse-checkin-actions]")?.replaceWith(controls);
  if (!receipt.reading) controls.querySelector("[role=status]")?.focus({ preventScroll: true });
}

async function refreshCheckinRecord(visitId, id, changed) {
  const sourceId = "checkin-reply-source-" + id;
  const sourceOpen = document.getElementById(sourceId)?.open;
  if (!await loadVisit(visitId, { preserve: true, timeoutMs: followupRequestTimeoutMs })) return false;
  const source = document.getElementById(sourceId);
  if (sourceOpen && source) source.open = true;
  const record = document.getElementById("checkin-" + id);
  if (!record && changed) throw changed;
  if (changed) record.prepend(h("p", { class: "helper", role: "status" }, changed.message));
  (record || workspace.querySelector("#checkin-title"))?.focus();
  return true;
}

function sameCheckinOccurrence(left, right) {
  return !!left && !!right && left.day === right.day && left.schedule === right.schedule && left.revision === right.revision;
}

function hasDetailedReportInput() {
  return !!checkinDraft.body.trim() || !!checkinDraft.explicitTrend
    || (!!checkinDraft.trend && checkinDraft.trend !== "unsure");
}

function occurrenceIsCurrent(occurrence) {
  const state = updates?.cadence;
  return !state?.patient_pause && ["due", "reminded", "overdue"].includes(state?.today?.stage)
    && sameCheckinOccurrence(occurrence, { schedule: String(state.schedule.id), day: state.today.day,
      revision: String(visit.revision) });
}

function reportDay() {
  return updates?.cadence?.date || updates?.date;
}

function staleDetailedReport() {
  return selectedOccurrence ? !occurrenceIsCurrent(selectedOccurrence)
    : !separateReport && ((checkinDraftDay && checkinDraftDay !== reportDay())
      || (checkinDraft.originRevision && checkinDraft.originRevision !== visit?.revision));
}

function readTabReportMarker(visitId) {
  try {
    const value = sessionStorage.getItem(reportMarkerKey);
    const marker = /^([a-f0-9]{32}):([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})(?::(\d{4}-\d{2}-\d{2}):([01])|:reply:([a-f0-9]{32})(?::([a-f0-9]{32}))?)?$/.exec(value || "");
    if (marker?.[1] === visitId) return { visit: visitId, requestId: marker[2], sourceDay: marker[3],
      separate: marker[4] === "1", replySource: marker[5] ? { checkin: marker[5], amendment: marker[6] } : undefined };
  } catch {
    // Restricted browser storage leaves the current page's retry available.
  }
}

function reopenedReportMarkers(details) {
  const scope = details?.report_receipt_scope;
  if (!receiptScopePattern.test(scope || "")) return [];
  const now = Date.now();
  const found = [];
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith(reopenedReceiptPrefix)) continue;
      const [owner, caseScope, requestId] = key.slice(reopenedReceiptPrefix.length).split(".");
      const value = /^(\d{13}):(\d{4}-\d{2}-\d{2}):([01])$/.exec(localStorage.getItem(key) || "");
      const expires = value ? Number(value[1]) : 0;
      if (expires <= now || expires > now + reopenedReceiptLifetime) {
        localStorage.removeItem(key);
      } else if (owner + "." + caseScope === scope && reportRequestId.test(requestId)) {
        found.push({ visit: details.id, requestId, sourceDay: value[2], separate: value[3] === "1",
          receiptScope: scope, expires });
      }
    }
  } catch {
    // An unavailable local store does not block reporting or account access.
  }
  return found.sort((first, second) => first.expires - second.expires);
}

function findReportMarker(details) {
  const tab = readTabReportMarker(details?.id);
  const saved = reopenedReportMarkers(details);
  if (!tab) return saved[0];
  return { ...tab, receiptScope: saved.find(item => item.requestId === tab.requestId)?.receiptScope };
}

function saveReopenedReportMarker(submission, day) {
  if (!receiptScopePattern.test(submission.receiptScope || "") || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return;
  try {
    const expires = Date.now() + reopenedReceiptLifetime;
    localStorage.setItem(reopenedReceiptPrefix + submission.receiptScope + "." + submission.requestId,
      expires + ":" + day + ":" + (submission.payload.separate ? "1" : "0"));
  } catch {
    // A browser that denies local storage can still use this page or the authenticated record list.
  }
}

function clearReopenedReportMarkers(scope, requestId) {
  if (!scope) return;
  try {
    const prefix = reopenedReceiptPrefix + scope + ".";
    if (requestId) {
      localStorage.removeItem(prefix + requestId);
      return;
    }
    for (const key of Object.keys(localStorage)) if (key.startsWith(prefix)) localStorage.removeItem(key);
  } catch {
    // Storage may already be unavailable.
  }
}

function clearOwnedReportMarkers() {
  const owners = new Set([overview?.report_receipt_owner, visit?.report_receipt_scope?.split(".")[0]]);
  for (const owner of owners) if (opaqueId.test(owner || "")) clearReopenedReportMarkers(owner);
}

function writeReportMarker(submission) {
  const day = submission.payload.day || submission.payload.prepared_day;
  saveReopenedReportMarker(submission, day);
  try {
    const source = submission.replySource;
    const origin = source ? ":reply:" + source.checkin + (source.amendment ? ":" + source.amendment : "")
      : /^\d{4}-\d{2}-\d{2}$/.test(day) ? ":" + day + ":" + (submission.payload.separate ? "1" : "0") : "";
    sessionStorage.setItem(reportMarkerKey, submission.visit + ":" + submission.requestId + origin);
  } catch {
    // Restricted browser storage leaves the current page's retry available.
  }
}

function clearReportMarker() {
  try {
    sessionStorage.removeItem(reportMarkerKey);
  } catch {
    // Storage may be unavailable.
  }
}

function clearReportSubmission(submission) {
  if (reportSubmission !== submission) return;
  if (readTabReportMarker(submission.visit)?.requestId === submission.requestId) clearReportMarker();
  if (submission.saved && submission.payload?.draft_request
      && patientReportDraftEditor?.attempt?.request_id === submission.payload.draft_request) {
    patientReportDraftEditor.attempt = undefined;
  }
  clearReopenedReportMarkers(submission.receiptScope, submission.requestId);
  reportSubmission = undefined;
}

async function submitReport(values, focus, occurrence, replySource) {
  if (reportSubmission || (replySource && !canSendReplyFollowup())) return;
  const receiptScope = focus === "#checkin-title" ? visit.report_receipt_scope : undefined;
  const pending = receiptScope && reopenedReportMarkers(visit)[0];
  if (pending) {
    reportSubmission = { ...pending, checking: true, anotherDraft: true };
    showReportFeedback();
    await resolveReportReceipt(reportSubmission, "lookup", { automatic: true });
    return;
  }
  const revision = occurrence?.revision ?? String(visit.revision);
  const payload = { ...values, revision, request_id: crypto.randomUUID() };
  if (focus === "#checkin-title" && !replySource) {
    const editor = patientReportDraftEditor;
    if (editor?.linked) payload.draft_generation = String(editor.linked);
    if (editor?.attempt?.action === "save") payload.draft_request = editor.attempt.request_id;
  }
  if (occurrence) Object.assign(payload, { schedule: occurrence.schedule, day: occurrence.day });
  else if (replySource) Object.assign(payload, { separate: "1", reply_checkin: replySource.checkin,
    reply_amendment: replySource.amendment || "" });
  else {
    payload.prepared_day = checkinDraftDay || reportDay();
    if (separateReport) payload.separate = "1";
  }
  reportSubmission = { visit: visit.id, requestId: payload.request_id, focus, payload, replySource, receiptScope,
    path: endpoint(occurrence ? "cadence/report" : "checkins") };
  writeReportMarker(reportSubmission);
  updateScheduledReportLock(workspace.querySelector("#scheduled-checkin-form"));
  if (sameCheckinOccurrence(selectedOccurrence, occurrence)) {
    for (const input of workspace.querySelectorAll("#scheduled-checkin-form select, #scheduled-checkin-form button, "
      + "#patient-checkin-form select, #patient-checkin-form textarea, #patient-checkin-form button")) input.disabled = true;
  }
  await sendReport(reportSubmission);
}

async function sendReport(submission) {
  let result;
  try {
    result = await request(submission.path, submission.payload, {}, followupRequestTimeoutMs);
  } catch (problem) {
    if (reportSubmission !== submission) return;
    if (problem.code === "followup_unavailable") {
      clearReportSubmission(submission);
      const gate = submission.replySource ? "#followup-" + submission.focus.slice(1) + "-gate"
        : submission.focus === "#cadence-status" ? "#cadence-reception-status" : "#checkin-reception-status";
      showFollowupUnavailable(gate);
      return;
    }
    if (problem.status >= 400 && problem.status < 500 && problem.status !== 408) {
      if (problem.status === 401) throw problem;
      clearReportSubmission(submission);
      render();
      throw problem;
    }
    showReportFeedback();
    return;
  }
  if (reportSubmission !== submission) return;
  if (result?.notice) {
    clearReportSubmission(submission);
    urgent = result.notice;
    render();
    workspace.querySelector("#urgent-result")?.focus();
    return;
  }
  if (!/^[a-f0-9]{32}$/.test(result?.id || "")) {
    showReportFeedback();
    return;
  }
  submission.saved = result.id;
  if (submission.replySource) replyFollowupDrafts.delete(submission.focus.slice(1));
  else if (submission.focus === "#checkin-title") clearDetailedReportDraft();
  if (submission.payload.schedule) scheduledDraft = undefined;
  urgent = null;
  await refreshAfterReport(submission);
}

async function refreshAfterReport(submission) {
  try {
    if (!await loadVisit(submission.visit, { preserve: true, timeoutMs: followupRequestTimeoutMs })) return;
    if (reportSubmission === submission) {
      clearReportSubmission(submission);
      render();
    }
    const savedRecord = (submission.replySource || submission.focus === "#checkin-title")
      && document.getElementById("checkin-" + submission.saved);
    (savedRecord || workspace.querySelector(submission.focus) || workspace.querySelector("#visit-title"))?.focus();
  } catch (problem) {
    if ([401, 404].includes(problem.status)) throw problem;
    showReportFeedback();
  }
}

function showReportFeedback() {
  render();
  const receipt = workspace.querySelector("#report-submission");
  receipt?.scrollIntoView({ block: "start" });
  receipt?.focus({ preventScroll: true });
}

function reportEntryLink(label, style = "source-link", attrs = {}) {
  return h("a", { class: style, href: reportSubmission ? "#report-submission" : "#checkin-title", ...attrs },
    attrs["data-followup-record-link"] && icon("heart"),
    h("span", { class: "record-label" }, reportSubmission ? "查看提交状态" : label));
}

function patientReplyLinks(contactId) {
  const ended = visit.stopped || updates?.planEnded;
  const action = "报个新近况";
  return [
    h("a", { href: "#followup-contact", class: "source-link", id: contactId },
      contactId ? "联系随访人员" : "查看随访科室联系方式"),
    updates && (!ended || reportSubmission) && reportEntryLink(action, "source-link", {
      "data-followup-record-link": action, "data-reply-report-link": "",
    }),
  ];
}

function updateReplyActionLink(link) {
  const action = link.hasAttribute("data-after-signed-reply")
    ? safePatientAction(updates?.cadence?.after_reply_action) : null;
  link.setAttribute("href", action?.target || (reportSubmission ? "#report-submission" : "#checkin-title"));
  const label = action?.target_label || (reportSubmission ? "查看提交状态" : link.dataset.followupRecordLink);
  if (link.textContent !== label) link.textContent = label;
  link.hidden = !!(visit.stopped || updates?.planEnded) && !reportSubmission;
}

function refreshReplyActions(action) {
  if (updates?.cadence) updates.cadence.after_reply_action = action;
  for (const link of workspace.querySelectorAll("[data-after-signed-reply]")) updateReplyActionLink(link);
}

async function resolveReportReceipt(submission, action, { automatic = false, draftGeneration } = {}) {
  submission.checking = true;
  let closed = false;
  try {
    const result = await request("/api/visits/" + submission.visit + "/checkin-receipt",
      { request_id: submission.requestId, action });
    const recorded = result?.state === "recorded" && /^[a-f0-9]{32}$/.test(result.id || "")
      && typeof result.at === "string" && Number.isFinite(Date.parse(result.at));
    if (!recorded && !["unknown", "closed"].includes(result?.state)) throw errorMessage(0);
    submission.outcome = result;
    submission.failedCheck = false;
    closed = action === "finish" && result.state === "closed";
  } catch (problem) {
    if (problem.status === 401 && !automatic) throw problem;
    submission.failedCheck = true;
  } finally {
    submission.checking = false;
    if (!closed && reportSubmission === submission) {
      const panel = workspace.querySelector("#report-submission");
      const focused = panel?.contains(document.activeElement) || (!automatic && document.activeElement === document.body);
      const refreshed = reportFeedback();
      panel?.replaceWith(refreshed);
      if (focused && panel) refreshed.focus();
    }
  }
  if (closed && reportSubmission === submission) await openRecoveredRecord(submission, undefined, draftGeneration);
}

function recoveryDraftGeneration(submission) {
  const draft = visit.report_draft;
  if (!submission.replySource && !submission.anotherDraft && !hasDetailedReportInput() && !visit.stopped
      && !updates?.planEnded && !updates?.planNeedsRefresh && draft?.saved_at && Number.isInteger(draft.generation)) {
    return draft.generation;
  }
}

async function openRecoveredRecord(submission, control, draftGeneration) {
  const id = submission.outcome?.id;
  if (id && !submission.outsideHistory && !updates.entries.some(entry => entry.id === id)) {
    if (!await readPatientCheckins(control, id) || reportSubmission !== submission) return;
    if (!updates.entries.some(entry => entry.id === id)) {
      submission.outsideHistory = true;
      showReportFeedback();
      return;
    }
  }
  if (!id && submission.sourceDay && submission.sourceDay <= reportDay() && !checkinDraft.body.trim()
      && checkinDraft.trend === "unsure") {
    checkinDraftDay = submission.sourceDay;
    separateReport = submission.separate;
  }
  clearReportSubmission(submission);
  const source = !id && submission.replySource;
  const anchor = source && reportReplyAnchor(source.checkin, source.amendment);
  if (anchor && !visit.stopped && !updates.planEnded) replyFollowupDrafts.set(anchor, { text: "", open: true });
  render();
  const target = id ? "#checkin-" + id : anchor ? "#followup-" + anchor + "-text" : "#body:not(:disabled)";
  (workspace.querySelector(target) || workspace.querySelector(id ? "#checkin-history" : "#checkin-title")
    || workspace.querySelector("#checkin-title") || workspace.querySelector("#visit-title"))?.focus();
  if (!id && draftGeneration !== undefined && recoveryDraftGeneration(submission) !== undefined) {
    await patientReportDraftReaders.get(workspace.querySelector("#patient-report-draft-controls"))?.(draftGeneration);
  }
}

function reportFeedback() {
  const submission = reportSubmission;
  if (!submission) return null;
  const panel = (heading, ...content) => h("section", {
    class: "panel cadence-card", id: "report-submission", tabindex: "-1",
    "aria-label": submission.replySource ? "本次补充提交" : "本次近况提交",
  }, h("h2", {}, heading), content);
  const clinic = () => h("a", { href: "#followup-contact", class: "source-link" }, "联系随访人员");
  if (!submission.payload) {
    const result = submission.outcome;
    const draftGeneration = recoveryDraftGeneration(submission);
    const savedDraftNote = draftGeneration !== undefined
      && "可打开账号中已保存的草稿。未保存的改动需要重新填写。";
    if (result?.state === "recorded") {
      const day = typeof result.day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(result.day) ? result.day : "";
      return panel(submission.replySource ? "上次补充已记录" : "上次提交已记录",
        h("p", {}, "记录时间 ", h("time", { datetime: result.at }, when.format(new Date(result.at))), "。"),
        day && h("p", {}, "签到日期 " + day + "。"),
        submission.outsideHistory && h("p", {}, "最近的近况列表里已看不到这条记录。"),
        button(submission.outsideHistory ? "返回近况记录" : submission.replySource ? "查看这条补充" : "查看这条近况", "secondary", control =>
          run(control, () => openRecoveredRecord(submission, control))));
    }
    if (result?.state === "closed") return panel("上次提交已结束",
      h("p", {}, savedDraftNote || (submission.replySource ? "可以回到原回复重新填写。" : submission.sourceDay
        ? "可以重新填写近况。" : "原填写日期无法恢复。可以填写今天的近况。")),
      savedDraftNote && button("打开已保存草稿", "secondary", control =>
        run(control, () => openRecoveredRecord(submission, undefined, draftGeneration))),
      button(submission.replySource ? "返回原医生回复" : submission.sourceDay ? "重新填写近况" : "填写今天的近况", "secondary", control =>
        run(control, () => openRecoveredRecord(submission))));
    return panel("核对上次提交",
      h("p", { role: "status" }, submission.checking ? "正在核对上次提交…"
        : submission.failedCheck ? "暂时无法核对。连接恢复后可重试。"
          : "暂未查到这次提交。可以等一会儿再核对。"),
      h("p", { class: "helper" }, submission.anotherDraft
        ? "这页新填写的近况还在。先核对上次提交，再继续。"
        : savedDraftNote || "页面关闭后，未送达的文字需要重填。已经保存的近况会显示原记录。"),
      !submission.checking && h("div", { class: "care-actions" },
        button("核对这次提交", "secondary", control => run(control, () => resolveReportReceipt(submission, "lookup"))),
        savedDraftNote && button("结束这次提交并打开已保存草稿", "secondary", control =>
          run(control, () => resolveReportReceipt(submission, "finish", { draftGeneration }))),
        button(submission.replySource || submission.sourceDay ? "结束这次提交并重新填写" : "结束这次提交并填写今天", "subtle", control =>
          run(control, () => resolveReportReceipt(submission, "finish"))), clinic()));
  }
  const confirmed = !!submission.saved;
  return panel(
    confirmed ? submission.replySource ? "补充已记录" : "近况已记录" : "提交结果待确认",
    h("p", {}, confirmed ? "暂时无法读取最新近况。可以重新读取。"
      : submission.replySource ? "补充内容还在。连接恢复后，可以重试这次提交。"
        : "你的选择和文字仍在本页。连接恢复后，可重试这次提交。"),
    h("div", { class: "care-actions" },
      button(confirmed ? "重新读取近况" : "重试这次提交", "secondary", control => run(control, () =>
        confirmed ? refreshAfterReport(submission) : sendReport(submission))),
      !confirmed && clinic()));
}

function scheduledConfirmation(occurrence) {
  return sameCheckinOccurrence(selectedOccurrence, occurrence) && checkinDraft.body.trim()
    ? "签到并发送说明" : "确认签到";
}

function updateScheduledReportLock(form) {
  if (!form) return;
  form.querySelector('button[type="submit"]').disabled = !updates.available || !!reportSubmission;
  const notice = form.querySelector("#scheduled-other-report");
  notice.textContent = reportSubmission && !reportSubmission.payload?.schedule ? "先确认上一份近况，再签到。" : "";
  notice.hidden = !notice.textContent;
}

function scheduledReportForm(occurrence) {
  const form = formNode([
    selector("trend", "选择今天的变化", Object.entries(trends), {
      id: "scheduled-trend", placeholder: "请选择",
      initial: sameCheckinOccurrence(scheduledDraft, occurrence) ? scheduledDraft.trend : "",
    }),
    h("p", { id: "scheduled-other-report", class: "helper", role: "status", hidden: true }),
  ], scheduledConfirmation(occurrence), values => {
    const detailed = sameCheckinOccurrence(selectedOccurrence, occurrence);
    const detailForm = workspace.querySelector("#patient-checkin-form");
    if (detailed && detailForm && voiceBlocksSubmit(detailForm)) return;
    return submitReport({ ...values, body: detailed ? checkinDraft.body : "" },
      detailed ? "#checkin-title" : "#cadence-status", occurrence);
  });
  form.id = "scheduled-checkin-form";
  updateScheduledReportLock(form);
  const choice = form.elements.namedItem("trend");
  choice.addEventListener("change", () => {
    scheduledDraft = { ...occurrence, trend: choice.value };
    if (sameCheckinOccurrence(selectedOccurrence, occurrence)) {
      checkinDraft.trend = choice.value;
      checkinDraft.explicitTrend = !!choice.value;
      const detail = workspace.querySelector('#patient-checkin-form select[name="trend"]');
      if (detail) detail.value = choice.value;
    }
  });
  if (reportSubmission) [...form.elements].forEach(control => { control.disabled = true; });
  return form;
}

const slotCopy = {
  upcoming: ["今天的随访签到", "到了计划时间，随访页会询问今天的近况。"],
  due: ["今天怎么样？", "选一下和上次比的变化就能签到。想解释发生了什么，也可以再写。"],
  reminded: ["补问一次今天的近况", "如果方便，现在可以补填。不方便时，也可以跳过今天。"],
  overdue: ["今天的近况还没填写", "今天的签到时间已过。"],
  answered: ["今天已记录"],
  skipped: ["已跳过今天", "有新情况仍可另报近况。"],
  paused: ["今天的签到已暂停", "你仍可以随时报近况。"],
};

function nextCheckinTime(state) {
  return state.next && h("time", { datetime: state.next.due_at }, when.format(new Date(state.next.due_at)));
}

function shanghaiDateTimeInput(value) {
  return shanghaiInputTime.format(new Date(value)).replace(/\s+/, "T");
}

function patientCallbackCopy(callback, awaitingCadence = false) {
  if (!callback) return [];
  if (awaitingCadence) return ["回访状态待更新"];
  const at = callback.at && h("time", { datetime: callback.at }, when.format(new Date(callback.at)));
  if (callback.state === "handoff") {
    const scheduled = at ? ["回访待交接 · 原安排 ", at] : ["回访待交接"];
    return [...scheduled, "。交接完成前，回拨时间待确认。"];
  }
  if (callback.state === "planned") return ["下次回拨安排 ", at, "（北京时间）。可以先记下最近的变化和想问的问题。"];
  if (callback.state === "due") return ["已到回拨时间 ", at, "。随访页暂未记录本次通话结果。"];
  if (callback.state === "awaiting_result") {
    return ["原约回拨 ", at, "。随访页暂未记录本次通话结果，后续时间待确认。"];
  }
  if (callback.state === "attempted") return ["护士未联系上 ", at, "。下一次回拨时间待安排。"];
  if (callback.state === "reached") return ["护士已与你通话。后续回访时间待安排。"];
  return ["待护士回访，电话时间待安排。"];
}

function patientCallbackContact(callback, awaitingCadence = false) {
  return callback?.state === "handoff" && !awaitingCadence ? "查看随访科室联系方式" : "联系随访人员";
}

function canMessageAfterMissedCall(callback, awaitingCadence) {
  return callback?.state === "attempted" && !awaitingCadence && !callbackReadFailed
    && !updates?.planEnded && canPreparePlanMessage();
}

function refreshMissedCallMessage() {
  const control = workspace.querySelector("#patient-missed-call-message");
  if (!control) return;
  control.hidden = !canMessageAfterMissedCall(updates.cadence.callback, control.closest("#patient-callback")
    .hasAttribute("data-awaiting-cadence"));
  if (control.hidden && control === document.activeElement) {
    workspace.querySelector("#patient-callback-contact")?.focus({ preventScroll: true });
  }
}

function patientCallbackCard(callback, awaitingCadence) {
  return h("section", { class: "panel cadence-card", id: "patient-callback", "aria-label": "护士回访进展",
    hidden: !callback && !patientCallbackDraft?.attempt && !patientCallbackReceipt,
    "data-awaiting-cadence": awaitingCadence, tabindex: "-1" },
    h("p", { class: "patient-callback-update", role: "status" }, callback
      ? patientCallbackCopy(callback, awaitingCadence) : callbackReplyCopy(null, awaitingCadence)),
    h("p", { class: "helper patient-callback-freshness", hidden: awaitingCadence || !callbackReadFailed }, "暂时无法更新回访进展。"),
    patientCallbackSuggestion(awaitingCadence ? null : updates.cadence.callback_availability, callbackReadFailed),
    h("div", { class: "care-actions" },
      button("留言告诉护士方便接听时间", "secondary", control => {
        if (!control.hidden && canMessageAfterMissedCall(updates.cadence.callback, false)) {
          openQuestion(undefined, undefined, "例如：周二下午 2 点到 4 点方便接听。");
        }
      }, { id: "patient-missed-call-message", hidden: !canMessageAfterMissedCall(callback, awaitingCadence) }),
      h("a", { id: "patient-callback-contact", href: "#followup-contact", class: "source-link" },
        patientCallbackContact(callback, awaitingCadence))));
}

function refreshPatientCallback(panel, callback, failed = false, availability) {
  const card = panel.querySelector("#patient-callback");
  refreshCallbackReply(callback, failed);
  if (!card) return;
  const wasWaiting = card.hasAttribute("data-awaiting-cadence");
  const stillWaiting = wasWaiting && failed;
  const changed = JSON.stringify(callback) !== JSON.stringify(updates.cadence.callback);
  if (changed || (wasWaiting && !failed)) {
    const active = document.activeElement;
    const fallback = panel.querySelector("[data-callback-fallback]");
    if (!stillWaiting) card.removeAttribute("data-awaiting-cadence");
    card.querySelector(".patient-callback-update").replaceChildren(...(callback
      ? patientCallbackCopy(callback, stillWaiting) : callbackReplyCopy(null, stillWaiting)));
    card.querySelector("#patient-callback-contact").textContent = patientCallbackContact(callback, stillWaiting);
    card.hidden = !callback && !patientCallbackDraft?.attempt && !patientCallbackReceipt;
    if (fallback) fallback.hidden = !!callback;
    if (callback && active === fallback) card.querySelector("a").focus({ preventScroll: true });
    else if (card.hidden && card.contains(active)) (fallback || panel).focus({ preventScroll: true });
    updates.cadence = { ...updates.cadence, callback };
  }
  refreshPatientCallbackSuggestion(card, availability === undefined
    ? (changed ? null : updates.cadence.callback_availability) : availability, failed);
  callbackReadFailed = failed;
  card.querySelector(".patient-callback-freshness").hidden = !failed || stillWaiting;
  refreshMissedCallMessage();
}

async function checkPatientCallbackSuggestionReceipt(editor) {
  const attempt = editor.attempt;
  try {
    const query = new URLSearchParams({ revision: attempt.revision, booking: attempt.booking, previous: attempt.previous });
    const { state, receipt } = await request(endpoint("cadence/callback-suggestion/" + attempt.request_id + "?" + query));
    if (patientCallbackDraft !== editor || editor.attempt !== attempt) return;
    if (state === "recorded" && receipt?.id === attempt.request_id) {
      patientCallbackReceipt = receipt;
      patientCallbackDraft = undefined;
    } else if (state === "unrecorded") {
      patientCallbackReceipt = { missing: true };
      patientCallbackDraft = undefined;
    } else if (state === "pending") editor.message = "暂未查到这次建议，可以稍后再核对。";
    else throw errorMessage(0);
  } catch (problem) {
    if (patientCallbackDraft !== editor || editor.attempt !== attempt) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
    editor.message = "暂时无法核对这次建议，可以重试。";
  }
  const card = workspace.querySelector("#patient-callback");
  if (!card) return;
  refreshPatientCallbackSuggestion(card, updates.cadence.callback_availability, callbackReadFailed, true);
  card.querySelector("#patient-callback-suggestion-message")?.focus({ preventScroll: true });
}

function patientCallbackSuggestion(current, failed) {
  const draft = patientCallbackDraft;
  const prior = current?.suggestion;
  const accepted = prior?.id && draft?.attempt?.request_id === prior.id;
  if (accepted) patientCallbackDraft = undefined;
  const editor = patientCallbackDraft;
  const stale = editor && (editor.booking !== current?.booking || editor.previous !== (prior?.id || ""));
  const allowed = !!current?.can_suggest && !failed && !updates.planNeedsRefresh && !updates.planEnded;
  const receipt = patientCallbackReceipt;
  const container = h("div", { id: "patient-callback-suggestion", class: "callback-suggestion", tabindex: "-1" },
    prior && h("p", { class: "helper", role: "status" },
      ...(prior.expired ? ["建议时间已过。回拨时间请看上方。"]
        : ["你建议 ", h("time", { datetime: prior.suggested_at }, when.format(new Date(prior.suggested_at))),
          " 接听，待护士确认。原回拨安排仍有效。"])));
  if (receipt) {
    const message = receipt.missing ? "未收到这次建议。请以上方回拨安排为准。"
      : !failed && receipt.adopted_booking && receipt.adopted_booking === current?.booking
        ? "护士已采用这次建议。请以上方回拨安排为准。"
        : "已收到这次建议。请以上方回拨安排为准。";
    container.append(h("p", { class: "helper", role: "status", id: "patient-callback-suggestion-message", tabindex: "-1" }, message));
  }
  if (!allowed && !editor) return container;
  if (!editor) {
    container.append(button(prior && !prior.expired ? "修改建议接听时间" : "这个时间不方便", "secondary", () => {
      patientCallbackReceipt = undefined;
      patientCallbackDraft = { booking: current.booking, previous: prior?.id || "",
        time: prior && !prior.expired ? shanghaiDateTimeInput(prior.suggested_at) : "" };
      redraw();
      workspace.querySelector("#suggested-callback-time")?.focus();
    }));
    return container;
  }
  if ((stale || !allowed) && editor.attempt) {
    container.append(
      h("p", { class: "helper", role: "status", id: "patient-callback-suggestion-message", tabindex: "-1" },
        editor.message || "先核对原先提交的建议。"),
      button("核对这次建议", "secondary", control => run(control, () => checkPatientCallbackSuggestionReceipt(editor))));
    return container;
  }
  if (stale || !allowed) {
    container.append(h("p", { class: "helper", role: "status" }, failed
      ? "连接恢复后可核对建议。填写的时间还在。"
      : "原回拨或建议有更新。你填写的时间还在。"));
    if (allowed) container.append(button("按当前安排核对", "secondary", () => {
      patientCallbackDraft = { ...editor, booking: current.booking, previous: prior?.id || "", attempt: undefined, message: "" };
      redraw();
      workspace.querySelector("#suggested-callback-time")?.focus();
    }));
  }
  const input = field("time", "方便接听的时间（北京时间）", editor.time, {
    id: "suggested-callback-time", type: "datetime-local",
  });
  const submit = editor.attempt ? "重试这次建议" : "提交建议时间";
  const form = formNode(input, submit, async values => {
    if (!allowed || stale || patientCallbackDraft !== editor) return;
    editor.attempt ??= { booking: editor.booking, previous: editor.previous, revision: String(visit.revision),
      request_id: crypto.randomUUID().replaceAll("-", ""), time: values.time };
    try {
      const result = await request(endpoint("cadence/callback-suggestion"), editor.attempt);
      if (patientCallbackDraft !== editor) return;
      if (!opaqueId.test(result?.id || "") || !Number.isFinite(Date.parse(result.suggested_at))) throw errorMessage(0);
      patientCallbackDraft = undefined;
      const card = workspace.querySelector("#patient-callback");
      const latest = updates.cadence.callback_availability;
      if (card && latest?.booking === editor.booking && (latest.suggestion?.id || "") === editor.previous) {
        refreshPatientCallbackSuggestion(card, { ...latest, suggestion: result }, callbackReadFailed, true);
      } else {
        patientCallbackReceipt = result;
        if (card) refreshPatientCallbackSuggestion(card, latest, callbackReadFailed, true);
      }
      workspace.querySelector("#patient-callback-suggestion")?.focus({ preventScroll: true });
    } catch (problem) {
      if (patientCallbackDraft !== editor) return;
      if ([401, 403, 404].includes(problem.status)) throw problem;
      if (problem.status === 409 || problem.status === 400) {
        editor.attempt = undefined;
        editor.message = problem.message;
      } else editor.message = "提交结果待核对。连接恢复后可重试这次建议。";
      redraw();
      workspace.querySelector("#patient-callback-suggestion-message")?.focus({ preventScroll: true });
    }
  });
  const control = form.elements.namedItem("time");
  const commit = form.querySelector('button[type="submit"]');
  control.readOnly = !allowed || !!stale || !!editor.attempt;
  const gate = () => {
    commit.disabled = !allowed || !!stale || (!editor.attempt && !!prior &&
      control.value === shanghaiDateTimeInput(prior.suggested_at));
  };
  control.addEventListener("input", () => { editor.time = control.value; gate(); });
  gate();
  container.append(form);
  if (editor.message) container.append(h("p", {
    class: "helper", role: "status", id: "patient-callback-suggestion-message", tabindex: "-1",
  }, editor.message));
  container.append(button("收起建议", "subtle", () => {
    if (editor.attempt) {
      editor.message = "请先核对已提交的建议。";
      redraw();
      return;
    }
    patientCallbackDraft = undefined;
    redraw();
    workspace.querySelector("#patient-callback-suggestion button")?.focus({ preventScroll: true });
  }));
  return container;

  function redraw(next = current) {
    const card = workspace.querySelector("#patient-callback");
    if (!card?.contains(container)) return;
    refreshPatientCallbackSuggestion(card, next, failed, true);
  }
}

function refreshPatientCallbackSuggestion(card, availability, failed, redraw = false) {
  const old = card.querySelector("#patient-callback-suggestion");
  if (!old) return;
  if (!redraw && JSON.stringify(availability) === JSON.stringify(updates.cadence.callback_availability)
      && failed === callbackReadFailed) return;
  updates.cadence = { ...updates.cadence, callback_availability: availability };
  const active = old.contains(document.activeElement) ? document.activeElement : null;
  const fresh = patientCallbackSuggestion(availability, failed);
  old.replaceWith(fresh);
  if (active) (active.id ? fresh.querySelector("#" + active.id) || fresh : fresh).focus({ preventScroll: true });
}

function callbackReplyCopy(callback, failed) {
  if (failed) return ["回访状态待更新。可以查看随访科室的联系方式。"];
  return callback ? patientCallbackCopy(callback) : ["暂未查到已安排的电话回访。"];
}

function refreshCallbackReply(callback, failed) {
  const replies = personalAnswer?.replies || (personalAnswer ? [personalAnswer] : []);
  for (const reply of replies) {
    if (!("callback_status" in reply)) continue;
    reply.callback_stale = failed;
    if (!failed) reply.callback_status = callback || null;
  }
  for (const reply of workspace.querySelectorAll("[data-callback-reply]")) {
    const answer = reply.querySelector("[data-callback-copy]");
    const key = JSON.stringify([callback || null, !!failed]);
    if (answer.dataset.snapshot !== key) {
      answer.dataset.snapshot = key;
      answer.replaceChildren(...callbackReplyCopy(callback, failed));
    }
    reply.querySelector("[data-callback-jump]").hidden = !callback || failed;
  }
}

async function savePatientPause(path, payload) {
  const key = JSON.stringify([path, payload]);
  if (!cadenceAttempts.has(key)) cadenceAttempts.set(key, crypto.randomUUID());
  await request(endpoint(path), { ...payload, request_id: cadenceAttempts.get(key) });
  cadenceAttempts.delete(key);
  patientPauseDraft = undefined;
  await loadVisit(visit.id, { preserve: true });
  workspace.querySelector("#cadence-status")?.focus();
}

function patientPauseEditor(state) {
  const schedule = String(state.schedule.id);
  const draft = patientPauseDraft?.schedule === schedule ? patientPauseDraft : undefined;
  const form = formNode(field("through", "暂停到哪一天（含当天）", draft?.through ?? state.date, {
    id: "patient-pause-through", type: "date", min: state.date, max: state.schedule.ends,
  }), "确认暂停", values => savePatientPause("cadence/patient-pause", { ...values, schedule }));
  form.addEventListener("input", event => { patientPauseDraft = { schedule, through: event.target.value }; });
  return h("details", { class: "pilot-later cadence-editor", open: !!draft },
    h("summary", {}, "暂停计划签到"),
    h("p", { class: "helper" }, "暂停期间不提醒签到，也不会因未签到新增回访。之前已经安排的回访照常。"),
    form);
}

function patientPauseCard(state) {
  const pause = state.patient_pause;
  return h("section", { class: "panel cadence-card", "aria-label": "计划签到已暂停", "data-active-followup": "" },
    h("h2", { id: "reminder-checkin-title", tabindex: "-1" }, "计划签到已暂停"),
    h("p", {}, "暂停至 " + pause.through_day + "（含当天）。"),
    state.next && h("p", {}, "下次签到 ", nextCheckinTime(state)),
    !state.schedule?.active && h("p", { class: "helper" }, "医护的签到安排目前未生效。下次签到以医护确认的日程为准。"),
    h("p", { class: "helper" }, updates.available ? "你仍可报近况或联系随访人员。暂停前已经安排的回访照常。"
      : "你仍可联系随访人员。暂停前已经安排的回访照常。"),
    h("div", { class: "care-actions" },
      h("a", { href: updates.available ? "#checkin-title" : "#followup-contact", class: "source-link" },
        updates.available ? "报一条新近况" : "联系随访人员"),
      button(state.schedule?.active ? "提前恢复签到" : "结束我的暂停", "secondary", control => run(control, () =>
        savePatientPause("cadence/patient-resume", { pause: pause.id })))));
}

function reminderDeviceId(create = false) {
  try {
    const old = localStorage.getItem("continu-reminder-device");
    if (old) return old;
    if (create) {
      const bytes = crypto.getRandomValues(new Uint8Array(32));
      const next = btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
      localStorage.setItem("continu-reminder-device", next);
      return next;
    }
  } catch {
    // Browser storage may be disabled on shared devices.
  }
  return "";
}

function pushKey(value) {
  return Uint8Array.from(atob(value.replaceAll("-", "+").replaceAll("_", "/") +
    "=".repeat((4 - value.length % 4) % 4)), character => character.charCodeAt(0));
}

function refreshReminderCard() {
  const current = workspace.querySelector("#device-reminders");
  if (!current || !reminderSettings) return;
  const next = deviceReminderCard();
  if (next) current.replaceWith(next);
  else current.remove();
}

function reminderContext() {
  const actor = overview.actor.id;
  const { id, revision } = visit;
  const epoch = accountReadSequence;
  const worker = reminderWorker;
  return {
    worker, path: `/api/visits/${id}/device-reminders`,
    current: () => epoch === accountReadSequence && overview?.actor.id === actor && visit?.id === id
      && visit.revision === revision && worker === reminderWorker,
  };
}

async function subscriptionFingerprint(subscription) {
  if (!subscription || !crypto.subtle) return undefined;
  const { endpoint: address, keys } = subscription.toJSON();
  if (!address || !keys?.p256dh || !keys?.auth) return undefined;
  const registration = JSON.stringify([address, keys.p256dh, keys.auth]);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(registration)).catch(() => undefined);
  return digest && [...new Uint8Array(digest)].map(value => value.toString(16).padStart(2, "0")).join("");
}

async function initializeReminderSubscription() {
  if (!reminderWorker || !window.Notification || !reminderSettings?.public_key || !overview || !visit) return;
  const scope = reminderContext();
  const settings = reminderSettings;
  const subscription = await scope.worker.pushManager?.getSubscription().catch(() => undefined);
  const fingerprint = await subscriptionFingerprint(subscription);
  if (!scope.current() || settings !== reminderSettings) return;
  reminderSubscription = subscription;
  reminderSubscriptionFingerprint = fingerprint;
  refreshReminderCard();
}

async function closeReminderNotifications(worker, current) {
  const visible = await worker?.getNotifications?.({ tag: "continucare-reminder" })?.catch(() => []);
  if (current()) visible?.forEach(item => item.close());
}

async function resetDeviceReminder() {
  const scope = reminderContext();
  const subscription = reminderSubscription;
  reminderSubscription = reminderSubscriptionFingerprint = undefined;
  await subscription?.unsubscribe().catch(() => {});
  if (!scope.current()) return;
  await closeReminderNotifications(scope.worker, scope.current);
  if (scope.current()) refreshReminderCard();
}

async function enableDeviceReminder() {
  const scope = reminderContext();
  const settings = reminderSettings;
  const device = reminderDeviceId(true);
  if (!device) throw new Error("浏览器无法保存设备设置，请继续使用站内随访。");
  let subscription = reminderSubscription;
  try {
    subscription ||= await scope.worker.pushManager.subscribe({
      userVisibleOnly: true, applicationServerKey: pushKey(settings.public_key),
    });
  } catch {
    if (!scope.current()) return;
    refreshReminderCard();
    throw new Error("未能开启设备提醒。请检查浏览器通知权限。");
  }
  if (!scope.current() || visit.stopped || updates?.planEnded || settings !== reminderSettings) return;
  const fingerprint = await subscriptionFingerprint(subscription);
  if (!scope.current() || visit.stopped || updates?.planEnded || settings !== reminderSettings) return;
  const { endpoint: address, keys } = subscription.toJSON();
  const saved = await request(scope.path, {
    endpoint: address, p256dh: keys.p256dh, auth: keys.auth, device,
  });
  if (!scope.current()) return;
  reminderSubscription = subscription;
  reminderSubscriptionFingerprint = fingerprint;
  reminderSettings = saved;
  refreshReminderCard();
  workspace.querySelector("#device-reminders")?.focus();
}

async function verifyDeviceReminder(control) {
  const scope = reminderContext();
  const before = reminderSettings;
  const current = () => scope.current() && before === reminderSettings && control.isConnected;
  let settings, subscription, fingerprint;
  try {
    settings = await request(scope.path, undefined, { "X-Continu-Reminder-Device": reminderDeviceId() });
    if (!current()) return;
    subscription = await scope.worker?.pushManager?.getSubscription();
    fingerprint = await subscriptionFingerprint(subscription);
  } catch (problem) {
    if (!current()) return;
    if ([401, 404].includes(problem.status)) throw problem;
    settings = { ...before, unverified: true };
    subscription = reminderSubscription;
    fingerprint = reminderSubscriptionFingerprint;
  }
  if (!current()) return;
  const restoreFocus = [control, document.body].includes(document.activeElement);
  reminderSettings = settings;
  reminderSubscription = subscription;
  reminderSubscriptionFingerprint = fingerprint;
  refreshReminderCard();
  if (restoreFocus) (workspace.querySelector("#verify-device-reminder") || workspace.querySelector("#reminder-checkin-title"))
    ?.focus({ preventScroll: true });
}

function deviceReminderCard() {
  const settings = reminderSettings;
  if (visit.stopped || updates.planEnded || !settings || (!settings.public_key && !settings.previous_device)) return null;
  const active = settings.enabled;
  const denied = window.Notification?.permission === "denied";
  const allowed = window.Notification?.permission === "granted";
  const supported = !!reminderWorker?.pushManager && !!window.Notification;
  const existingKey = reminderSubscription?.options?.applicationServerKey;
  const expectedKey = settings.public_key ? pushKey(settings.public_key) : null;
  const stale = expectedKey && existingKey && (existingKey.byteLength !== expectedKey.length
    || new Uint8Array(existingKey).some((value, index) => value !== expectedKey[index]));
  const current = active && settings.this_device && !!reminderSubscriptionFingerprint && allowed && !stale
    && settings.subscription_fingerprint === reminderSubscriptionFingerprint;
  const label = settings.unverified ? "提醒状态暂时无法核对"
    : active && settings.this_device && denied ? "本机通知已关闭"
    : current ? "这台设备已开启"
    : active && settings.this_device ? "需重新开启这台设备"
    : active ? "已在另一台设备开启" : "未开启";
  return h("section", {
    id: "device-reminders", tabindex: "-1", class: "panel cadence-card", "aria-label": "设备提醒", "data-active-followup": "",
  },
    h("div", { class: "care-detail-heading" }, h("h2", {}, "设备提醒"),
      h("span", { class: "helper", role: "status" }, label)),
    h("p", {}, "开启后，签到到点会尝试发送提醒。锁屏仅显示「您有一条提醒。打开应用查看。」"),
    h("p", { class: "helper" }, "共用设备请保持关闭。主动退出工作区时会关闭设备提醒。"),
    denied && h("p", { class: "helper" }, "浏览器已阻止通知。可在设备设置中允许后再开启。"),
    !supported && h("p", { class: "helper" }, "当前浏览器无法开启设备提醒。iPhone 或 iPad 可添加到主屏幕后再试。"),
    h("div", { class: "care-actions" },
      button("核对提醒设置", "subtle", control => {
        control.focus({ preventScroll: true });
        return run(control, () => verifyDeviceReminder(control));
      }, { id: "verify-device-reminder" }),
      !visit.stopped && settings.public_key && supported && !denied && (!current || stale) && (stale
        ? button("重置这台设备的通知权限", "secondary", control => run(control, resetDeviceReminder))
        : button(active ? "在这台设备接收" : "开启这台设备的提醒", "secondary", control => run(control, enableDeviceReminder))),
      settings.previous_device && button("关闭设备提醒", "subtle", control => run(control, async () => {
        const scope = reminderContext();
        await request(scope.path + "/disable", { device: reminderDeviceId() });
        if (!scope.current()) return;
        reminderSettings = { ...settings, enabled: false, previous_device: false, this_device: false };
        await closeReminderNotifications(scope.worker, scope.current);
        if (!scope.current()) return;
        refreshReminderCard();
        workspace.querySelector("#device-reminders")?.focus();
      }))));
}

function reviewEvidenceVersion(label, version) {
  return h("div", { class: "review-version" },
    h("strong", {}, label + " · " + trends[version.trend]),
    h("p", {}, version.body || "本次只选了变化。"),
    h("time", { class: "helper", datetime: version.at }, when.format(new Date(version.at))));
}

function reviewEvidenceItem(reply, id) {
  const target = id + "-evidence";
  const action = reply.review_event ? "复核" : "签发";
  const record = reply.review_event ? "复核记录" : "回复";
  const current = selectedReviewEvidence?.reply.id === reply.id && selectedReviewEvidence.anchor === id
    ? selectedReviewEvidence : null;
  return h("div", { id: id + "-evidence-controls" },
    button(current ? "收起复核依据" : "查看复核依据", "subtle", control => {
      if (busy) return;
      if (current) {
        setReviewEvidence(undefined);
        document.getElementById(id + "-evidence-toggle")?.focus();
      } else void run(control, () => readReviewEvidence(reply, id));
    }, { id: id + "-evidence-toggle", "aria-expanded": String(!!current) }),
    current && h("section", { id: target, class: "review-evidence", tabindex: "-1", "aria-label": "本次复核依据" },
      h("h3", {}, "本次复核依据"),
      current.error ? h("div", { class: "care-outcome" },
        h("p", { role: "status" }, "复核依据暂时无法读取。"),
        button("重新读取复核依据", "secondary", control => run(control, () => readReviewEvidence(reply, id)),
          { id: id + "-evidence-retry" }))
        : current.entries.length ? h("ol", { class: "checkin-list" }, current.entries.map(entry =>
          h("li", { class: "cadence-evidence" },
            h("h4", {}, "签到日期 " + entry.day),
            reviewEvidenceVersion(entry.phase === "added" ? "后续加入的近况"
              : entry.phase === "context" ? "前次近况 · 用于核对连续变化" : "触发时的近况", entry.trigger),
            !entry.signed ? h("p", { class: "helper" }, "这条历史" + record + "未保存" + action + "时的依据。")
              : entry.same_version ? h("p", { class: "helper" }, action + (entry.phase ? "时沿用上述版本。" : "时沿用触发版本。"))
                : reviewEvidenceVersion(action + "时的依据", entry.signed),
            entry.later.map(version => reviewEvidenceVersion(action + "后患者更正", version)),
            entry.current && reviewEvidenceVersion("目前的更正", entry.current))))
          : h("p", { class: "helper" }, "这条历史" + record + "未保存触发复核的近况。")));
}

function setReviewEvidence(selection) {
  const previous = selectedReviewEvidence;
  selectedReviewEvidence = selection;
  for (const item of [previous?.anchor !== selection?.anchor && previous, selection]) {
    if (item) document.getElementById(item.anchor + "-evidence-controls")?.replaceWith(reviewEvidenceItem(item.reply, item.anchor));
  }
  const recent = updates?.cadence?.latest_review;
  if (recent) workspace.querySelector("#latest-trend-evidence-notice")?.replaceWith(latestTrendEvidenceNotice(recent));
}

async function readReviewEvidence(reply, anchor) {
  const origin = visit.id;
  let result;
  try {
    const record = reply.review_event ? "review" : "reply";
    result = await request(endpoint("cadence/" + record + "-evidence"), { [record]: reply.id });
    if (result?.[record] !== reply.id || !Array.isArray(result.entries)) throw errorMessage(0);
  } catch (problem) {
    if (visit?.id !== origin) return;
    if ([401, 403, 404].includes(problem.status)) {
      staffReplyArchive = undefined;
      setReviewEvidence(undefined);
      updateCadenceReplies(false);
      throw problem;
    }
    const previous = selectedReviewEvidence;
    result = reply.review_event && previous?.anchor === anchor && Array.isArray(previous.entries)
      ? { ...previous, reloadFailed: true } : { error: true };
  }
  if (visit?.id !== origin) return;
  if (result.seen_at) {
    const shown = updates.cadence.replies.find(item => item.id === reply.id);
    if (shown) shown.seen_at ??= result.seen_at;
    retainStaffReplyReceipts([{ id: reply.id, seen_at: result.seen_at }]);
    updateCadenceReplies(false);
  }
  setReviewEvidence({ ...result, reply, anchor });
  document.getElementById(anchor + "-evidence")?.focus();
}

async function readStaffReplyArchive(before = "") {
  const origin = visit.id;
  let result;
  try {
    result = await request(endpoint("cadence/reply-history"), { before });
    if (!Array.isArray(result?.replies)) throw errorMessage(0);
  } catch (problem) {
    if (visit?.id !== origin) return;
    if ([401, 403, 404].includes(problem.status)) throw problem;
    const notice = workspace.querySelector(before ? "#staff-archive-more-status" : "#staff-archive-open-status");
    notice.textContent = "暂时无法读取回复记录。可以重试。";
    notice.hidden = false;
    notice.focus();
    return;
  }
  if (visit?.id !== origin) return;
  const previous = before ? staffReplyArchive.replies : [];
  staffReplyArchive = { replies: [...previous, ...result.replies], before: result.before };
  updateCadenceReplies(false);
  if (result.replies.length) focusCadenceReply(result.replies[0].id);
  else workspace.querySelector("#staff-reply-archive-back")?.focus();
}

function retainStaffReplyReceipts(replies) {
  if (!staffReplyArchive || !replies?.length) return;
  const receipts = new Map(replies.filter(reply => reply.seen_at).map(reply => [reply.id, reply.seen_at]));
  for (const reply of staffReplyArchive.replies) {
    if (!reply.seen_at && receipts.has(reply.id)) reply.seen_at = receipts.get(reply.id);
  }
}

function cadenceReplyItem(reply, isPatient) {
  const id = "cadence-reply-" + reply.id;
  const characters = Array.from(reply.message);
  const long = isPatient && characters.length > 130;
  const confirmation = isPatient && !reply.seen_at &&
    button("我已看到", "primary", control => run(control, () => confirmCadenceReply(reply)), { id: id + "-confirm" });
  const canAsk = isPatient && !visit.stopped && !updates?.planNeedsRefresh && !updates?.planEnded
    && visit.coordinator_active && visit.task?.status !== "waiting";
  return h("article", { id, class: "care-message cadence-reply", tabindex: "-1" },
    h("div", { class: "care-message-meta" },
      h("strong", {}, reply.author + " · 医生回复"),
      h("time", { datetime: reply.at }, when.format(new Date(reply.at)))),
    long ? [h("p", {}, characters.slice(0, 96).join("") + "…"),
      h("details", { id: id + "-full", class: "pilot-later cadence-reply-full" },
        h("summary", { id: id + "-expand" }, "阅读完整回复"),
        patientReplyAudio(reply.message),
        h("p", { class: "signed-message-copy" }, reply.message), confirmation,
        h("div", { class: "care-actions reply-actions" }, patientReplyLinks(canAsk ? undefined : id + "-ask")))]
      : [h("p", { class: isPatient ? "signed-message-copy" : null }, reply.message),
        isPatient && patientReplyAudio(reply.message)],
    reply.seen_at
      ? h("p", { class: "helper" }, isPatient ? "你已确认看到 · " : "患者已确认看到 · ",
        h("time", { datetime: reply.seen_at }, when.format(new Date(reply.seen_at))))
      : !isPatient && h("p", { class: "helper" }, "已发出 · 待患者确认"),
    isPatient && h("div", { class: "care-actions reply-actions" },
      !long && confirmation,
      canAsk && button("我有疑问", "subtle", () => openQuestion(reply), { id: id + "-ask" }),
      !long && patientReplyLinks(canAsk ? undefined : id + "-ask")),
    !isPatient && reviewEvidenceItem(reply, id));
}

function cadenceReplyContents(isPatient) {
  const replies = updates.cadence.replies;
  const current = isPatient && replies.find(reply => !reply.seen_at);
  const archive = !isPatient && staffReplyArchive;
  const history = archive ? archive.replies : current ? replies.filter(reply => reply.id !== current.id) : replies;
  const otherUnread = isPatient ? history.filter(reply => !reply.seen_at).length : 0;
  const archiveControl = !isPatient && (archive
    ? button("返回近期复核回复", "subtle", () => {
      if (busy) return;
      staffReplyArchive = undefined;
      setReviewEvidence(undefined);
      updateCadenceReplies(false);
      workspace.querySelector("#staff-reply-archive-open")?.focus();
    }, { id: "staff-reply-archive-back" })
    : [h("p", { id: "staff-archive-open-status", class: "helper", role: "status", tabindex: "-1", hidden: true }),
      button("浏览全部复核回复", "subtle", control => run(control, () => readStaffReplyArchive()),
        { id: "staff-reply-archive-open" })]);
  return h("div", { id: "cadence-reply-contents" },
    isPatient && h("h2", { id: "cadence-reply-heading", tabindex: "-1" }, current ? "医生有新回复" : "医生回复"),
    current && cadenceReplyItem(current, true),
    history.length > 0 && h("details", { class: "pilot-later", id: "cadence-reply-history" },
      h("summary", { id: "cadence-reply-summary" },
        h("span", {}, isPatient ? (current ? "其他医生回复" : "查看医生回复记录") : "已发出的复核回复"),
        otherUnread > 0 && h("small", { class: "helper" }, " · " + otherUnread + " 条待确认")),
      archiveControl,
      history.map(item => cadenceReplyItem(item, isPatient)),
      archive?.before && [
        h("p", { id: "staff-archive-more-status", class: "helper", role: "status", tabindex: "-1", hidden: true }),
        button("加载更早的回复", "secondary", control =>
          run(control, () => readStaffReplyArchive(archive.before)), { id: "staff-reply-archive-more" }),
      ]));
}

function cadenceReplySection(isPatient) {
  return h("div", { id: "cadence-replies" },
    h("span", { id: "cadence-reply-status", class: "visually-hidden", role: "status" }),
    h("section", { id: "cadence-reply-block", class: isPatient ? "panel cadence-card" : "staff-cadence-replies",
      hidden: !updates.cadence.replies.length, "aria-label": isPatient ? "医生的随访回复" : "复核回复记录" },
      cadenceReplyContents(isPatient)));
}

function focusCadenceReply(id) {
  const item = workspace.querySelector("#cadence-reply-" + id.replaceAll("-", ""));
  const history = item?.closest("details");
  if (history) history.open = true;
  item?.focus();
}

function updateCadenceReplies(announce = true) {
  const section = workspace.querySelector("#cadence-replies");
  if (!section) return;
  retainStaffReplyReceipts(updates.cadence.replies);
  const previousFocus = document.activeElement;
  const restoreFocus = section.contains(previousFocus);
  const focusedReply = restoreFocus && previousFocus.closest(".cadence-reply");
  const expanded = [...section.querySelectorAll("details[open][id]")].map(item => item.id);
  const isPatient = overview.actor.role === "patient";
  section.querySelector("#cadence-reply-contents").replaceWith(cadenceReplyContents(isPatient));
  for (const id of expanded) document.getElementById(id)?.setAttribute("open", "");
  section.querySelector("#cadence-reply-block").hidden = !updates.cadence.replies.length;
  const waiting = isPatient && updates.cadence.replies.filter(reply => !reply.seen_at).length;
  section.querySelector("#cadence-reply-status").textContent = announce && waiting ? "有 " + waiting + " 条医生回复待查看。" : "";
  if (!restoreFocus) return;
  const control = document.getElementById(previousFocus.id);
  if (control && section.contains(control) && control.getClientRects().length) control.focus({ preventScroll: true });
  else if (focusedReply && document.getElementById(focusedReply.id)) {
    focusCadenceReply(focusedReply.id.slice("cadence-reply-".length));
  } else (section.querySelector("#cadence-reply-summary") ||
    section.querySelector("#cadence-reply-heading"))?.focus({ preventScroll: true });
}

async function confirmCadenceReply(reply) {
  const result = await request(endpoint("cadence/reply-receipt"), { reply: reply.id });
  const state = updates.cadence;
  updates.cadence = { ...state, replies: state.replies.map(item =>
    item.id === reply.id ? { ...item, seen_at: result.seen_at } : item) };
  updateCadenceReplies(false);
  focusCadenceReply(reply.id);
}

function cadencePanel() {
  const state = updates.cadence;
  const schedule = state.schedule;
  const role = overview.actor.role;
  if (role === "patient") {
    const ended = visit.stopped || updates.planEnded;
    const today = ended || state.patient_pause ? null : state.today;
    const payload = reportSubmission?.saved && !reportSubmission.cadenceRead && reportSubmission.payload;
    const awaitingCadence = !!payload && payload.separate !== "1";
    const awaitingToday = awaitingCadence && today && ["upcoming", "due", "reminded", "overdue"].includes(today.stage)
      && payload.revision === String(visit.revision) && (payload.day || payload.prepared_day) === today.day
      && (!payload.schedule || payload.schedule === String(schedule.id));
    const [heading, description] = awaitingToday ? [payload.day ? "这次签到已记录" : "签到状态待更新"]
      : today ? slotCopy[today.stage] : [];
    const canFill = !awaitingToday && today && ["due", "reminded", "overdue"].includes(today.stage);
    const canReport = canFill && updates.available && !reportSubmission;
    const instruction = canFill && today.stage !== "overdue";
    const occurrence = today && { schedule: String(schedule.id), day: today.day, revision: String(visit.revision) };
    return h("div", { id: "cadence-status", class: "patient-cadence", "aria-live": "polite", tabindex: "-1",
      "data-awaiting-cadence": !!awaitingToday },
      receptionNotice("cadence"),
      !ended && state.patient_pause && patientPauseCard(state),
      today && h("section", { class: "panel cadence-card", "aria-label": "出院计划签到", "data-active-followup": "" },
        h("div", { class: "care-detail-heading" }, h("h2", { id: "reminder-checkin-title", tabindex: "-1" }, icon("heart"), heading),
          statusTag("open", when.format(new Date(today.due_at)) + " 签到")),
        description && h("p", { "data-checkin-instruction": instruction ? "" : null, hidden: instruction && !canReport },
          description, canFill && today.stage === "overdue" && h("span", {
            "data-checkin-instruction": "", hidden: !canReport,
          }, "仍可补填。")),
        ["answered", "paused", "skipped"].includes(today.stage) && state.next && h("p", {}, "下次签到 ", nextCheckinTime(state)),
        canFill && scheduledReportForm(occurrence),
        today.stage === "answered" && scheduledRecordSummary(today.report_id),
        today.stage === "answered" && h("p", { id: "scheduled-record-read", class: "helper", role: "status",
          tabindex: "-1", hidden: true }),
        h("div", { class: "care-actions" },
          today.stage === "answered" && h("a", {
            href: today.report_id ? "#checkin-" + today.report_id : "#checkin-history",
            "data-scheduled-record": "", class: "source-link",
          }, "查看这次签到的近况"),
          today.stage === "answered" && today.report_id && h("a", {
            href: "#checkin-" + today.report_id, "data-scheduled-record": "amend", class: "source-link",
          }, "更正这次签到"),
          canFill && reportEntryLink("填写今天的近况", "source-link",
            { "data-checkin-schedule": occurrence.schedule, "data-checkin-day": occurrence.day }),
          awaitingToday && reportEntryLink("查看提交状态"),
          (["answered", "overdue"].includes(today.stage) || !updates.available) &&
            h("a", { href: "#followup-contact", class: "source-link", "data-callback-fallback": "",
              hidden: !!state.callback }, "联系随访人员")),
        !reportSubmission && ["due", "reminded"].includes(today.stage) && scheduledSkip(occurrence),
        !awaitingToday && state.schedule.active && patientPauseEditor(state)),
      !ended && !state.patient_pause && !today && state.next && h("section", {
        class: "panel cadence-card", "aria-label": "下一次签到", "data-active-followup": "",
      },
        h("h2", { id: "reminder-checkin-title", tabindex: "-1" }, "下一次签到"), h("p", {},
          nextCheckinTime(state), "。有新情况，也能随时报近况。"), patientPauseEditor(state)),
      reminderLanding && !ended && !state.patient_pause && !today && !state.next &&
        h("section", { class: "panel cadence-card", "data-active-followup": "" },
          h("h2", { id: "reminder-checkin-title", tabindex: "-1" }, "目前没有需填写的签到"),
          h("p", {}, schedule?.needs_resign ? "医护正在核对签到安排。有新情况也可随时报近况。" :
            "有新情况也可随时报近况，或联系随访人员。"),
          h("a", { href: updates.available ? "#checkin-title" : "#followup-contact", class: "source-link" },
            updates.available ? "报个近况" : "联系随访人员")),
      patientCallbackCard(state.callback, awaitingCadence && !reportSubmission.callbackRead),
      !ended && deviceReminderCard());
  }
  const tasks = state.tasks.filter(task => !task.closed_at || task.completed_today
    || (role === "doctor" && hasTrendDraft(task.id)));
  const ownKind = role === "nurse" ? "contact" : "trend";
  const ownTasks = tasks.filter(task => task.kind === ownKind);
  const relatedTasks = tasks.filter(task => task.kind !== ownKind);
  const retainedDrafts = role === "doctor" ? [...cadenceReviewDrafts].filter(([id, draft]) =>
    (draft.text.trim() || draft.requestId) && !state.tasks.some(task => task.id === id)) : [];
  const hiddenReceipts = role === "nurse" ? [...callbackSubmissions.values()]
    .filter(submission => submission.visit === visit.id && !tasks.some(task => task.id === submission.payload.task)) : [];
  return h("div", { id: "cadence-status", class: "staff-cadence", tabindex: "-1" },
    h("h3", {}, "按计划跟进"),
    schedule?.needs_resign && h("p", { class: "helper" }, "复诊计划已更新。请医生重新确认签到，已生成的待办仍可处理。"),
    state.patient_pause && h("p", { class: "care-outcome" }, "患者已暂停计划签到至 " + state.patient_pause.through_day +
      "（含当天）。暂停前的待办照常处理。", state.next && h("span", {}, "下次签到 ", nextCheckinTime(state))),
    hiddenReceipts.map(callbackReceipt),
    ownTasks.map(task => cadenceTask(task, role)),
    retainedDrafts.map(([, draft]) => h("section", { class: "care-outcome", "aria-label": "保留的复核草稿" },
      h("strong", {}, "暂时无法核对这项复核的最新状态。"),
      h("p", {}, draft.requestId ? "本页提交结果待核对。" : "本页草稿未发送。"),
      h("blockquote", {}, draft.text))),
    h("div", { id: "cadence-latest-review" }, state.latest_review && latestTrendReview(state.latest_review)),
    relatedTasks.length > 0 && h("details", { class: "pilot-later cadence-history", id: "cadence-related-work" },
      h("summary", {}, role === "nurse" ? "查看医生复核进展" : "查看护士回访进展"),
      relatedTasks.map(task => cadenceTask(task, role))),
    schedule?.active && h("details", { class: "pilot-later" }, h("summary", {}, "查看签到安排"),
      h("p", {}, schedule.starts + " 至 " + schedule.ends + " · " + cadenceRepeats[schedule.repeat_kind]),
      h("p", {}, "签到 " + schedule.prompt + " · 补问 " + schedule.reminder + " · 回访 " + schedule.cutoff)),
    role === "doctor" && !visit.stopped && cadenceForm(state),
    role === "nurse" && !ownTasks.length && !hiddenReceipts.length && h("p", { class: "helper" }, "暂无签到回访。"));
}

function scheduledRecordSummary(reportId) {
  const item = reportId && updates.entries.find(entry => entry.id === reportId);
  return h("div", { id: "scheduled-record-summary", hidden: !item },
    item && (amendmentAwaitingHistory(item)
      ? h("p", { class: "helper" }, "更正已保存，最新签到内容待核对。")
      : [
        !item.newerAmendment && h("p", {}, "这次签到选择 · " + trends[item.trend]),
        h("p", { class: "helper" }, checkinStage(item)),
      ]));
}

function paintScheduledRecordSummary() {
  const summary = workspace.querySelector("#scheduled-record-summary");
  if (!summary) return;
  const next = scheduledRecordSummary(updates.cadence?.today?.report_id);
  if (next.textContent !== summary.textContent || next.hidden !== summary.hidden) summary.replaceWith(next);
}

function scheduledSkip(occurrence) {
  const details = h("details", { class: "pilot-later", id: "scheduled-skip" },
    h("summary", {}, "今天先跳过"),
    h("p", { class: "helper" }, "今天会记为跳过。之后有新情况仍可另报近况。"),
    h("div", { class: "care-actions" },
      button("继续填签到", "secondary", () => {
        if (busy) return;
        details.open = false;
        workspace.querySelector("#scheduled-trend")?.focus();
      }),
      button("确认跳过今天", "subtle", control => run(control, async () => {
        await request(endpoint("cadence/skip"), { schedule: occurrence.schedule, day: occurrence.day },
          {}, followupRequestTimeoutMs);
        await loadVisit(visit.id, { preserve: true, timeoutMs: followupRequestTimeoutMs });
        workspace.querySelector("#cadence-status")?.focus();
      }))));
  return details;
}

function latestTrendReview(review) {
  return h("section", { class: "care-message", "aria-label": "最近一次连续变化复核" },
    h("h4", {}, "最近一次连续变化复核"),
    h("p", { class: "helper" }, review.author + " · ", h("time", { datetime: review.at }, when.format(new Date(review.at)))),
    h("p", { class: "latest-trend-reply-status" }, latestTrendReplyStatus(review)),
    latestTrendEvidenceNotice(review),
    reviewEvidenceItem({ ...review, review_event: true }, "staff-latest-review-" + review.id));
}

function latestTrendReplyStatus(review) {
  if (!review.reply_sent) return "未向患者发送回复";
  return review.seen_at ? "患者已确认看到回复" : "已发出回复 · 待患者确认";
}

function latestTrendEvidenceNotice(review) {
  const anchor = "staff-latest-review-" + review.id;
  const current = selectedReviewEvidence?.anchor === anchor && selectedReviewEvidence;
  const changed = current && !current.error && current.basis !== review.basis;
  return h("div", { id: "latest-trend-evidence-notice", "aria-live": "polite" },
    changed && h("p", {}, current.reloadFailed ? "暂时无法读取新的更正。下方仍显示上次读到的依据。"
      : "患者又提交了更正。请重新读取本次复核后的更正。"),
    changed && button("读取新的更正", "secondary", control =>
      run(control, () => readReviewEvidence({ ...review, review_event: true }, anchor)), { id: "latest-trend-evidence-reload" }));
}

const actionLabels = {
  contacted: "已联系并完成回访", reached: "已接通，需继续", no_answer: "未联系上",
  declined: "患者婉拒", reviewed: "已复核", reported: "患者已补填",
};

function currentCallback(id) {
  return updates.cadence.tasks.find(task => task.id === id && task.kind === "contact" && !task.closed_at);
}

function callbackNeedsReview(task) {
  const draft = callbackDrafts.get(task.id);
  return !!draft && draft.basis !== task.basis;
}

function adoptedSuggestionChanged(task) {
  const adopted = callbackDrafts.get(task.id)?.suggestion;
  return !!adopted && task.patient_suggestion?.id !== adopted;
}

function callbackDraftGate(task) {
  const draft = callbackDrafts.get(task.id);
  return h("div", { class: "cadence-editor-gate" }, !callbackSubmissions.has(task.id) &&
    (callbackNeedsReview(task) || adoptedSuggestionChanged(task)) &&
    h("div", { class: "care-outcome" },
      h("p", { role: "status" }, adoptedSuggestionChanged(task) ? "患者的接听时间建议已更新或过期。"
        : draft.newAttempt ? "此回访已新增拨打记录。" : "回访已有更新。",
        draft.time ? "你填的时间还在。请先核对上方的回访情况。" : "请先核对上方的回访情况。"),
      button("已核对，继续调整回拨", "secondary", control =>
        acknowledgeCallbackChanges(task, control.closest(".cadence-editor").querySelector("input")))));
}

function updateCallbackEditor(editor, task) {
  const pending = callbackSubmissions.has(task.id);
  const stale = callbackNeedsReview(task) || adoptedSuggestionChanged(task);
  editor.querySelector("summary").textContent = pending ? "本页填写的回拨时间"
    : stale ? "回访有更新，先核对"
    : task.next_callback ? "调整下次回拨" : "安排下次回拨";
  editor.querySelector(".cadence-editor-gate").replaceWith(callbackDraftGate(task));
  editor.querySelector('button[type="submit"]').disabled = stale || pending;
  editor.querySelector("input").readOnly = pending;
}

function callbackEditor(task) {
  const draft = callbackDrafts.get(task.id);
  const form = formNode(field("time", "回拨时间（上海时间）", draft?.time || "", {
    id: "callback-" + task.id, type: "datetime-local",
  }), "保存回拨时间", async values => {
    const current = currentCallback(task.id);
    const adopted = callbackDrafts.get(task.id)?.suggestion;
    if (current && !callbackNeedsReview(current) && !adoptedSuggestionChanged(current)) {
      await submitCallback(current, "booking", { time: values.time, ...(adopted && { suggestion: adopted }) });
    }
  });
  form.elements.namedItem("time").addEventListener("input", event => {
    const current = currentCallback(task.id);
    if (current && !callbackSubmissions.has(task.id)) callbackDrafts.set(task.id, {
      ...callbackDrafts.get(task.id), time: event.target.value, suggestion: undefined,
      basis: callbackDrafts.get(task.id)?.basis ?? current.basis,
    });
  });
  const editor = h("details", { class: "pilot-later cadence-editor", open: !!draft },
    h("summary"), h("div", { class: "cadence-editor-gate" }), form);
  updateCallbackEditor(editor, task);
  return editor;
}

function callbackCanSchedule(task) {
  return !task.closed_at && ["no_answer", "reached"].includes(task.outcome);
}

function callbackNoteNeedsReview(task) {
  const draft = callbackNotes.get(task.id);
  return !!draft?.text.trim() && draft.basis !== task.basis;
}

function acknowledgeCallbackChanges(task, target) {
  if (busy || currentCallback(task.id)?.basis !== task.basis) return;
  const time = callbackDrafts.get(task.id);
  const note = callbackNotes.get(task.id);
  if (time) callbackDrafts.set(task.id, { time: time.time, basis: task.basis });
  if (note) callbackNotes.set(task.id, { text: note.text, basis: task.basis });
  const card = target.closest(".cadence-task");
  const timeEditor = card.querySelector(".cadence-editor");
  const noteEditor = card.querySelector(".callback-note-editor");
  if (timeEditor) updateCallbackEditor(timeEditor, task);
  if (noteEditor) updateCallbackNoteEditor(noteEditor, task);
  card.querySelector(".cadence-contact-actions").replaceWith(callbackActions(task));
  target.focus({ preventScroll: true });
}

function updateCallbackNoteEditor(editor, task) {
  const input = editor.querySelector("textarea");
  const gate = editor.querySelector(".callback-note-gate");
  input.readOnly = callbackSubmissions.has(task.id) || !!task.closed_at;
  if (input.readOnly || !callbackNoteNeedsReview(task)) {
    gate.replaceChildren();
    return;
  }
  gate.replaceChildren(
    h("p", { class: "helper", role: "status" }, "回访有更新。你写的交班记录还在，请先核对上方情况。"),
    button("已核对，继续登记交班记录", "secondary", () => acknowledgeCallbackChanges(task, input)));
}

function callbackNoteEditor(task) {
  const draft = callbackNotes.get(task.id);
  const visitId = visit.id;
  const revision = visit.revision;
  const assignment = visit.reply_draft_scope;
  const form = h("form", { class: "callback-note-fields" },
    field("staff_note", "交班记录", draft?.text || "", {
      id: "callback-note-" + task.id, tag: "textarea", maxlength: 400, required: false, rows: 2,
      placeholder: "例如患者白天不方便接听，晚上可以联系",
    }), h("div", { class: "care-actions" }));
  form.addEventListener("submit", event => event.preventDefault());
  if (!task.closed_at) {
    addVoiceToForm(form, "staff_note", "callback-note", () => {
      const current = currentCallback(task.id);
      if (!current || visit?.id !== visitId || visit.revision !== revision || !assignment
          || visit.reply_draft_scope !== assignment || callbackNoteNeedsReview(current)
          || callbackSubmissions.has(task.id)) return null;
      return { "X-Voice-Task": task.id, "X-Voice-Basis": current.basis, "X-Voice-Callback-Assignment": assignment };
    }, handleConflict);
  }
  const editor = h("details", { class: "pilot-later callback-note-editor", open: !!draft?.text },
    h("summary", {}, task.closed_at ? "本页未登记的交班记录" : "添加交班记录"),
    h("p", { class: "helper" }, task.closed_at ? "回访已结束，可查看本页写下的内容。"
      : "选填。登记联系结果时一起保存，当前负责的随访医护可见。"),
    form, h("div", { class: "callback-note-gate" }));
  editor.querySelector("textarea").addEventListener("input", event => {
    const current = currentCallback(task.id);
    if (!current || callbackSubmissions.has(task.id)) return;
    const old = callbackNotes.get(task.id);
    if (event.target.value.trim()) callbackNotes.set(task.id, { text: event.target.value, basis: old?.basis ?? current.basis });
    else callbackNotes.delete(task.id);
    if (old?.basis !== current.basis) {
      updateCallbackNoteEditor(editor, current);
      editor.closest(".cadence-task")?.querySelector(".cadence-contact-actions")?.replaceWith(callbackActions(current));
    }
  });
  updateCallbackNoteEditor(editor, task);
  return editor;
}

function callbackActions(task) {
  const disabled = callbackSubmissions.has(task.id) || callbackNeedsReview(task) || callbackNoteNeedsReview(task);
  const outcomes = [["reached", ""], ["contacted", ""], ["no_answer", task.next_callback ? "keep" : ""], ["declined", ""]];
  if (task.next_callback && !task.callback_planned) outcomes.push(["no_answer", "due"]);
  if (task.active_booking && !visit.stopped) outcomes.push(["contacted", "completed_booking"]);
  return h("div", { class: "care-actions team-inline cadence-contact-actions" },
    outcomes.map(([outcome, disposition]) =>
      button(callbackAttemptLabel(outcome, disposition), outcome === "no_answer" ? "subtle" : "secondary", control =>
        run(control, async () => {
          const noteForm = control.closest(".cadence-task")?.querySelector(".callback-note-fields");
          if (noteForm && voiceBlocksSubmit(noteForm)) return;
          if (currentCallback(task.id)?.basis === task.basis && !callbackNeedsReview(task) && !callbackNoteNeedsReview(task)) {
            const note = callbackNotes.get(task.id)?.text.trim();
            await submitCallback(task, "attempt", {
              outcome, message: "", ...(disposition === "completed_booking"
                ? { completed_booking: task.active_booking } : disposition && { disposition }), ...(note && { staff_note: note }),
            });
          }
        }), { disabled, "data-callback-action": disposition || outcome })));
}

function callbackAttemptLabel(outcome, disposition) {
  if (disposition === "completed_booking") return "登记这笔预约回拨已完成";
  if (disposition === "keep") return "提前拨打未接";
  if (disposition === "due") return "按约回拨未接";
  return actionLabels[outcome];
}

function callbackReason(task) {
  if (task.missing === 0) return "患者已补填近况。仍需完成后续联系。";
  const initial = { not_invited: "未生成邀请", unopened: "未收到患者端打开请求" }[task.reason];
  if (!initial) return "本次签到未收到近况。";
  const day = Number(task.day.slice(5, 7)) + "月" + Number(task.day.slice(8)) + "日";
  const history = day + "签到截止时" + initial + "。";
  if (visit.recovery || visit.stopped) return history;
  return history + (visit.patient_opened_at ? "已收到患者端打开请求。"
    : visit.invitation_at ? "邀请已生成，尚未收到患者端打开请求。" : "当前尚未生成邀请。请先核对患者入口。");
}

function callbackSnapshot(task) {
  const dates = (task.missing_days || []).map(day => Number(day.slice(5, 7)) + "月" + Number(day.slice(8)) + "日");
  return h("div", { class: "cadence-contact-summary" },
    !callbackSubmissions.has(task.id) && [
      !task.closed_at && task.missing > 0 && (dates.length > 4
        ? h("details", { class: "pilot-later" }, h("summary", {}, task.missing + " 天待核对，查看日期"),
          h("p", { class: "helper" }, dates.join("、")))
        : h("p", { class: "helper" }, task.missing + " 天待核对 · " + (dates.join("、") || task.last_day))),
    task.last_attempt && h("p", { class: "helper" }, "最近一次处理 · " + when.format(new Date(task.last_attempt)) +
      " · " + task.last_attempt_by + " · " + callbackAttemptLabel(task.last_attempt_outcome, task.attempts[0]?.disposition)),
    task.latest_staff_note && h("div", { class: "care-outcome", "aria-label": "最近交班记录", role: "region" },
      h("strong", {}, "最近交班记录"), h("p", { class: "record-text" }, task.latest_staff_note.text),
      h("small", { class: "helper" }, task.latest_staff_note.author, " · ",
        when.format(new Date(task.latest_staff_note.at)))),
    !task.closed_at && task.next_callback && h("p", { class: "helper", role: "status" },
      (task.callback_planned ? "下次回拨 · " : "已到回拨时间 · ") + when.format(new Date(task.next_callback))),
    task.patient_suggestion && h("div", { class: "callback-suggestion", "aria-label": "患者建议接听时间", role: "region", tabindex: "-1" },
      h("p", { class: "helper" }, "患者建议 ", h("time", { datetime: task.patient_suggestion.suggested_at },
        when.format(new Date(task.patient_suggestion.suggested_at))), " 接听。"),
      button("填入患者建议时间", "secondary", control => {
        const current = currentCallback(task.id);
        if (busy || !current || current.patient_suggestion?.id !== task.patient_suggestion.id
            || callbackSubmissions.has(task.id)) return;
        const editor = control.closest(".cadence-task").querySelector(".cadence-editor");
        if (!editor) return;
        const input = editor.querySelector("input");
        const time = shanghaiDateTimeInput(current.patient_suggestion.suggested_at);
        callbackDrafts.set(task.id, { time, basis: current.basis, suggestion: current.patient_suggestion.id });
        input.value = time;
        editor.open = true;
        updateCallbackEditor(editor, current);
        input.focus();
      }, { id: "apply-patient-suggestion-" + task.id })),
    callbackCanSchedule(task) && !task.next_callback &&
      h("p", { class: "helper", role: "status" }, "未安排下次回拨"),
    ]);
}

function currentCallbackMarkers() {
  return [...callbackSubmissions.values()].map(({ actor, visit, operation, payload }) =>
    ({ actor, visit, operation, task: payload.task, requestId: payload.request_id }));
}

function saveCallbackMarkers() {
  try {
    if (!callbackSubmissions.size) sessionStorage.removeItem(callbackMarkerKey);
    else sessionStorage.setItem(callbackMarkerKey, JSON.stringify(currentCallbackMarkers()));
  } catch {
    // The current page can still check its own receipt.
  }
}

function restoreCallbackMarkers(desk) {
  const allowed = new Set(desk.actor.role === "nurse" ? desk.visits.map(item => item.id) : []);
  for (const [task, submission] of callbackSubmissions) {
    if (!allowed.has(submission.visit)) callbackSubmissions.delete(task);
  }
  const candidates = expiredCallbackMarkers;
  expiredCallbackMarkers = [];
  try {
    const raw = sessionStorage.getItem(callbackMarkerKey);
    const stored = raw && raw.length <= 48000 ? JSON.parse(raw) : [];
    if (Array.isArray(stored)) candidates.push(...stored);
  } catch {
    // Browser storage may be unavailable.
  }
  for (const marker of candidates) {
    if (!marker || !["actor", "visit", "task", "requestId"].every(key =>
      typeof marker[key] === "string" && opaqueId.test(marker[key])) || marker.actor !== desk.actor.id
      || !allowed.has(marker.visit) || !["attempt", "booking"].includes(marker.operation)
      || callbackSubmissions.has(marker.task)) continue;
    callbackSubmissions.set(marker.task, {
      actor: marker.actor, visit: marker.visit, operation: marker.operation,
      payload: { task: marker.task, request_id: marker.requestId }, uncertain: true,
    });
  }
  saveCallbackMarkers();
}

function callbackReceipt(submission) {
  const booking = submission.operation === "booking";
  const heading = submission.sending ? "正在保存回访提交…"
    : submission.saved ? (booking ? "回拨安排已保存" : "本次联系结果已记录")
    : submission.finished ? "旧提交已结束"
    : submission.rejected ? (booking ? "本次改约未受理" : "本次登记未受理")
      : (booking ? "回拨安排保存待确认" : "联系结果保存待确认");
  const detail = submission.path && (booking
    ? "本次提交的时间 · " + submission.payload.time.replace("T", " ") + "（上海时间）"
    : "本次登记 · " + callbackAttemptLabel(submission.payload.outcome, submission.payload.disposition));
  const unresolved = !submission.saved && !submission.finished;
  return h("section", { id: "callback-receipt-" + submission.payload.task, class: "care-outcome callback-receipt",
    "aria-label": "回访提交回执", tabindex: "-1" },
    h("strong", {}, heading), detail && h("p", {}, detail),
    submission.payload.staff_note && h("p", { class: "record-text" }, submission.payload.staff_note),
    submission.at && h("p", { class: "helper" }, "记录时间 ",
      h("time", { datetime: submission.at }, when.format(new Date(submission.at)))),
    h("p", { class: "helper", role: "status" }, submission.sending ? "正在等待这次提交的回执。"
      : submission.reading ? "正在读取回访的最新状态。"
      : submission.saved ? "请重新读取，查看这次回访的最新状态。"
      : submission.finished ? "请读取当前回访，再继续处理。"
      : submission.checking ? "正在核对本次提交…"
      : submission.message || (submission.path ? "暂无法确认本次提交是否保存。可以核对记录，或重试同一次提交。"
        : "核对原请求后再登记。刷新前填写的内容需要重新录入。")),
    !submission.sending && !submission.checking && h("div", { class: "care-actions" },
      unresolved && (!submission.rejected || submission.uncertain)
        && button("核对本次提交", "secondary", control => run(control, () => checkCallbackReceipt(submission))),
      unresolved && submission.path && !submission.finishRequested && !submission.rejected
        && button(booking ? "重试保存原时点" : "重试原登记", "subtle",
        control => run(control, () => sendCallback(submission))),
      unresolved && submission.notFound && button("结束旧提交，继续处理回访", "subtle", control =>
        run(control, () => checkCallbackReceipt(submission, true))),
      (submission.saved || submission.finished || submission.rejected) && button("重新读取回访", "secondary", control =>
        run(control, () => refreshAfterCallback(submission)), { disabled: submission.reading })));
}

function showCallbackReceipt(submission) {
  render();
  workspace.querySelector("#callback-receipt-" + submission.payload.task)?.focus();
}

function currentCallbackSubmission(submission) {
  return overview?.actor.id === submission.actor && visit?.id === submission.visit
    && callbackSubmissions.get(submission.payload.task) === submission;
}

function removeCallbackSubmission(task) {
  callbackSubmissions.delete(task);
  saveCallbackMarkers();
}

function markCallbackSaved(submission, at) {
  submission.saved = true;
  submission.at = at;
  if (submission.operation === "booking") callbackDrafts.delete(submission.payload.task);
  else if (submission.payload.staff_note === callbackNotes.get(submission.payload.task)?.text.trim()) {
    callbackNotes.delete(submission.payload.task);
  }
}

async function submitCallback(task, operation, values) {
  if (callbackSubmissions.has(task.id)) return;
  const payload = { ...values, task: task.id, basis: task.basis, request_id: crypto.randomUUID().replaceAll("-", "") };
  const path = endpoint(operation === "booking" ? "cadence/callback" : "cadence/action");
  const submission = { actor: overview.actor.id, visit: visit.id, operation, path, payload };
  callbackSubmissions.set(task.id, submission);
  saveCallbackMarkers();
  await sendCallback(submission);
}

async function sendCallback(submission) {
  if (!currentCallbackSubmission(submission) || !submission.path || submission.finishRequested) return;
  submission.notFound = false;
  submission.sending = true;
  showCallbackReceipt(submission);
  let result;
  try {
    result = await request(submission.path, submission.payload);
  } catch (problem) {
    if (!currentCallbackSubmission(submission)) return;
    submission.sending = false;
    if ([401, 403, 404].includes(problem.status)) {
      submission.message = "当前无法核对这次提交，请确认你的访问权限。";
      showCallbackReceipt(submission);
      throw problem;
    }
    if (problem.status === 409) {
      if (problem.code === "contact_request_closed") {
        submission.finished = true;
        await refreshAfterCallback(submission);
        return;
      }
      submission.rejected = true;
      submission.message = "回访已有更新。请先重新读取，再核对你刚才的操作。";
      if (await refreshAfterCallback(submission) && error) error.textContent = problem.message;
      return;
    }
    if (problem.status >= 400 && problem.status < 500 && ![408, 429].includes(problem.status)) {
      if (!submission.uncertain) {
        removeCallbackSubmission(submission.payload.task);
        render();
        throw problem;
      }
      submission.rejected = true;
      submission.message = "原请求未获保存回执。可以继续核对，或读取最新回访状态。";
    }
    submission.uncertain = true;
    showCallbackReceipt(submission);
    return;
  }
  if (!currentCallbackSubmission(submission)) return;
  submission.sending = false;
  if (result?.saved !== true) {
    submission.uncertain = true;
    showCallbackReceipt(submission);
    return;
  }
  markCallbackSaved(submission);
  await refreshAfterCallback(submission);
}

async function checkCallbackReceipt(submission, finish = false) {
  if (!currentCallbackSubmission(submission) || submission.checking || submission.saved || submission.finished) return;
  const { task, request_id } = submission.payload;
  submission.checking = true;
  if (finish) {
    submission.finishRequested = true;
    submission.notFound = false;
    showCallbackReceipt(submission);
  }
  let result;
  try {
    result = await request(endpoint("cadence/contact-receipt"), {
      task, operation: submission.operation, request_id, ...(finish && { action: "finish" }),
    });
  } catch (problem) {
    if (!currentCallbackSubmission(submission)) return;
    if ([401, 403, 404].includes(problem.status)) {
      submission.checking = false;
      submission.message = "当前无法核对这次提交，请确认你的访问权限。";
      showCallbackReceipt(submission);
      throw problem;
    }
  } finally {
    submission.checking = false;
  }
  if (!currentCallbackSubmission(submission)) return;
  if (result?.saved === true) markCallbackSaved(submission, result.at);
  else if (result?.saved === false && result.finished === true) {
    submission.finished = true;
    await refreshAfterCallback(submission);
    return;
  } else {
    submission.notFound = result?.saved === false;
    submission.message = submission.notFound ? "暂未查到本次提交的记录。"
      : "暂时无法核对本次提交。";
  }
  showCallbackReceipt(submission);
}

async function refreshAfterCallback(submission) {
  if (!currentCallbackSubmission(submission)) return;
  const task = submission.payload.task;
  submission.reading = true;
  showCallbackReceipt(submission);
  try {
    if (!await loadVisit(submission.visit, { preserve: true }) || !currentCallbackSubmission(submission)) return;
    removeCallbackSubmission(task);
    const current = currentCallback(task);
    if (!current && nurseDueCase?.task === task && nurseDueCase.visit === submission.visit && nurseDueCase.actor === submission.actor
        && submission.saved && submission.operation === "attempt" && ["contacted", "declined"].includes(submission.payload.outcome)
        && !callbackDrafts.get(task)?.time && !callbackNotes.get(task)?.text.trim()) {
      nurseDueCase.completed = true;
    }
    if (!current) callbackDrafts.delete(task);
    render();
    const card = workspace.querySelector("#cadence-work-" + task);
    const panel = workspace.querySelector("#cadence-status");
    if (submission.finished) {
      const previous = submission.path && submission.operation === "attempt"
        && callbackAttemptLabel(submission.payload.outcome, submission.payload.disposition);
      const message = h("p", { class: "helper", role: "status" }, "旧提交已结束。",
        current && previous ? "上次选择「" + previous + "」，请核对当前回访后继续。" : "");
      if (card) card.prepend(message);
      else panel?.append(message);
    }
    (card || panel)?.focus();
    return true;
  } catch (problem) {
    if ([401, 403, 404].includes(problem.status)) throw problem;
  } finally {
    submission.reading = false;
    if (currentCallbackSubmission(submission)) showCallbackReceipt(submission);
  }
}

function callbackHistory(task) {
  const label = callbackSubmissions.has(task.id) ? "上次读取的回访记录" : "查看回访记录";
  return h("details", { id: "cadence-history-" + task.id, class: "pilot-later cadence-history" },
    h("summary", {}, label + "（已尝试 " + task.attempt_count + " 次）"),
    task.attempts.length > 0 && h("ol", { class: "checkin-list", "aria-label": "联系记录" }, task.attempts.map(item =>
      h("li", {}, h("time", { datetime: item.at }, when.format(new Date(item.at))),
        " · " + item.author + " · " + callbackAttemptLabel(item.outcome, item.disposition),
        item.staff_note && h("p", { class: "record-text" }, item.staff_note)))),
    task.bookings.length > 0 && h("ul", { class: "checkin-list", "aria-label": "预约记录" }, task.bookings.map(item =>
      h("li", {}, h("time", { datetime: item.at }, when.format(new Date(item.at))),
        " · " + item.author + " 约定回拨 ", h("time", { datetime: item.next_at }, when.format(new Date(item.next_at))),
        item.used_patient_suggestion && " · 采用患者建议"))));
}

function currentTrend(id) {
  return updates?.cadence?.tasks.find(task => task.id === id && task.kind === "trend");
}

function focusedTrendStillCurrent(cadence) {
  const input = document.activeElement;
  if (!input?.matches(".cadence-review-editor textarea[id^='review-note-']") || input.readOnly) return false;
  const id = input.id.slice("review-note-".length);
  const current = currentTrend(id);
  const next = cadence?.tasks?.find(task => task.kind === "trend" && task.id === id);
  const draft = cadenceReviewDrafts.get(id);
  return !!current && !!next && current.basis === next.basis && !next.closed_at && !next.unavailable
    && (!draft || (draft.basis === current.basis && !draft.reviewRequired && !draft.planReviewRequired
      && (!draft.plan || draft.plan === replyPlanStamp())));
}

function hasTrendDraft(id) {
  const draft = cadenceReviewDrafts.get(id);
  return !!(draft?.text.trim() || draft?.requestId);
}

function paintTrendEditor(editor, task) {
  const input = editor.querySelector("textarea");
  const submit = input.form.querySelector('button[type="submit"]');
  const draft = cadenceReviewDrafts.get(task.id);
  const plan = replyPlanStamp();
  const planChanged = draft?.plan && draft.plan !== plan;
  const awaitingPlan = draft?.planReviewRequired && !planChanged;
  const resolved = !!task.closed_at || !!task.unavailable || !!draft?.saved;
  const stale = !resolved && !!draft && (planChanged || awaitingPlan || draft.basis !== task.basis || draft.reviewRequired);
  const includesLater = task.evidence.some(item => item.phase === "added");
  const gate = editor.querySelector(".cadence-review-gate");
  input.readOnly = resolved || (!!draft?.requestId && !stale);
  submit.disabled = resolved || stale;
  submit.hidden = resolved;
  const receiptText = draft?.requestId && !task.review_id ? "本页提交结果待核对。" : "本页草稿未发送，可查看或复制。";
  const ownReview = draft?.requestId && task.review_id === draft.requestId.replaceAll("-", "");
  gate.querySelector("[role=status]").textContent = task.closed_at
    ? "这项复核已完成。" + (ownReview ? "本页提交的复核已保存。" : receiptText)
    : draft?.saved ? (draft.reading ? "本页提交的复核已保存。正在读取最新记录。"
      : "本页提交的复核已保存，可以重新读取复核。")
      : task.unavailable ? "暂时无法核对这项复核的最新状态。" + receiptText
      : stale ? planChanged || awaitingPlan ? "随访安排已更新。请核对当前安排，你写的回复还在。"
        : draft.draftBasis ? "拟稿依据已变化。请按当前近况核对整份回复。"
        : includesLater ? "复核依据已更新。请核对最新近况，本页草稿仍在。"
        : "患者更新了近况。请核对上方的更正，本页草稿仍在。"
        : draft?.requestId ? "本页提交结果待核对。沿用原文确认可核对同一次提交。" : "";
  const acknowledge = gate.querySelector("button");
  acknowledge?.remove();
  if (draft?.saved && !task.closed_at) gate.append(button("重新读取复核", "secondary",
    control => run(control, () => reloadAfterTrendReview(task.id, draft)), { disabled: draft.reading }));
  else if (awaitingPlan) gate.append(button("重新读取随访安排", "secondary", control =>
    run(control, () => loadVisit(visit.id, { preserve: true, returnFocus: input.id }))));
  else if (stale) gate.append(button(planChanged ? "已核对当前安排，继续编辑回复"
    : draft.draftBasis ? "已核对最新依据，继续编辑回复"
    : includesLater ? "已核对近况，继续编辑回复" : "已核对更正，继续编辑回复", "secondary", () => {
    const latest = currentTrend(task.id);
    if (busy || !latest || latest.closed_at || latest.unavailable || latest.basis !== task.basis) return;
    cadenceReviewDrafts.set(task.id, { basis: latest.basis, text: input.value, plan });
    paintTrendEditor(editor, latest);
    input.focus({ preventScroll: true });
  }));
  input.form.dispatchEvent(new Event("followup-draft-context"));
  editor.querySelector(".case-evidence")?.dispatchEvent(new Event("case-evidence-context"));
}

function trendEditor(task) {
  const visitId = visit.id;
  const revision = visit.revision;
  const plan = replyPlanStamp();
  function usableTrend() {
    const latest = currentTrend(task.id);
    const draft = cadenceReviewDrafts.get(task.id);
    if (!latest || latest.closed_at || latest.unavailable || draft?.requestId || draft?.reviewRequired
        || draft?.planReviewRequired || (draft?.plan && draft.plan !== plan) ||
        latest.basis !== (draft?.basis ?? task.basis) || visit?.id !== visitId || visit.revision !== revision) return null;
    return latest;
  }
  const form = formNode(field("message", "如需回复患者，可写在这里", cadenceReviewDrafts.get(task.id)?.text || "", {
    id: "review-note-" + task.id, tag: "textarea", maxlength: 800, rows: 3, required: false,
  }), "确认复核", values => {
    const latest = currentTrend(task.id);
    const draft = cadenceReviewDrafts.get(task.id);
    const basis = draft?.basis ?? task.basis;
    if (latest && !latest.closed_at && !latest.unavailable && !draft?.saved && !draft?.reviewRequired
        && !draft?.planReviewRequired && (!draft?.plan || draft.plan === plan) && latest.basis === basis) {
      return finishCadenceTask(latest, "reviewed", values.message);
    }
  });
  form.elements.message.addEventListener("input", event => {
    if (event.target.readOnly) return;
    cadenceReviewDrafts.set(task.id, { basis: task.basis, plan, ...cadenceReviewDrafts.get(task.id),
      text: event.target.value });
  });
  addVoiceToForm(form, "message", "review", () => {
    const latest = usableTrend();
    return latest ? { "X-Voice-Task": task.id, "X-Voice-Basis": latest.basis } : null;
  });
  addFollowupReplyDraft(form, () => {
    const latest = usableTrend();
    return latest ? { path: endpoint("cadence/reply-draft"), actor: overview.actor.id,
      fields: { revision: String(revision), task: task.id, basis: latest.basis || "" } } : null;
  }, (text, draftBasis, context) => {
    cadenceReviewDrafts.set(task.id, { basis: context.fields.basis, text, draftBasis, plan });
  }, async problem => {
    if (problem.status !== 409) return handleConflict(problem);
    if (await loadVisit(visitId, { preserve: true })) workspace.querySelector("#cadence-work-" + task.id)?.focus();
  });
  const editor = h("div", { class: "cadence-review-editor" },
    !task.closed_at && clinicianEvidencePanel("trend", task.id, () => {
      const latest = currentTrend(task.id);
      return latest && !latest.closed_at && !latest.unavailable ? latest.basis || "" : null;
    }),
    h("div", { class: "cadence-review-gate" }, h("p", { class: "helper", role: "status", tabindex: "-1" })), form);
  paintTrendEditor(editor, task);
  return editor;
}

function trendHeader(task) {
  const corrected = task.evidence.some(item => item.correction);
  const description = task.reason === "continuing_worse" ? "复核后仍自报变差"
    : corrected ? "连续变化复核" : "连续多天自报变差";
  return h("div", { class: "care-message-meta" },
    h("strong", {}, description + (corrected ? " · 患者已更正" : "")),
    statusTag(task.closed_at ? "done" : "waiting", task.closed_at ? actionLabels[task.outcome] : "医生复核"));
}

function trendEvidence(task) {
  return h("ol", { class: "checkin-list" }, task.evidence.map(item =>
    h("li", { class: "cadence-evidence" }, h("time", { datetime: item.at }, item.day),
      item.phase && h("small", { class: "helper" }, item.phase === "added" ? " · 后续签到" : " · 前次近况"),
      item.captured_at && h("small", { class: "helper" }, " · 使用了当时已提交的更正 " + when.format(new Date(item.captured_at))),
      h("p", {}, item.body || "患者选择了「变重了」。"),
      item.correction && h("div", { class: "amendment-history" },
        h("strong", {}, "患者后来更正 · " + trends[item.correction.trend]),
        h("p", {}, item.correction.body || "本次只选了变化。")))));
}

function trendEvidenceTitle(task) {
  return task.evidence.some(item => item.phase) ? "复核近况原话" : "触发复核的近况原话";
}

function trendCard(task, role) {
  return h("section", { id: "cadence-work-" + task.id, tabindex: "-1",
    class: "care-message cadence-task cadence-trend", "aria-label": "连续变化复核" },
    trendHeader(task),
    trendCompletion(task),
    h("details", { class: "pilot-later evidence-details", open: !task.closed_at },
      h("summary", {}, trendEvidenceTitle(task)), trendEvidence(task)),
    role === "doctor" && !visit.recovery && (!task.closed_at || hasTrendDraft(task.id)) && trendEditor(task));
}

function trendCompletion(task) {
  return h("p", { class: "helper cadence-review-completed", hidden: !task.last_attempt }, task.last_attempt &&
    ("最近一次处理 · " + when.format(new Date(task.last_attempt)) + " · " + actionLabels[task.outcome]));
}

function nurseCallbackNumber(task) {
  const state = visit;
  const actor = overview.actor.id;
  const output = h("p", { class: "helper", role: "status", tabindex: "-1" });
  const actions = h("div", { class: "care-actions" });
  const details = h("details", { class: "pilot-later callback-number", "data-callback-number": "" },
    h("summary", {}, "查看患者回访号码"), output, actions);
  let sequence = 0;
  const current = (id) => {
    const latest = currentCallback(task.id);
    return id === sequence && details.isConnected && details.open && !document.hidden && state === visit
      && actor === overview?.actor.id && !!latest && latest.basis === task.basis && !latest.closed_at;
  };
  function readNumber() {
    return request(endpoint("cadence/callback-phone"), {
      revision: String(state.revision), task: task.id, basis: task.basis, assignment: state.reply_draft_scope,
    });
  }
  function showDial(label, number, id, focus = false) {
    const control = button(label, "secondary", () => void dial(number, id, control));
    actions.replaceChildren(control);
    if (focus) control.focus({ preventScroll: true });
  }
  async function dial(number, id, control) {
    if (!current(id) || control.disabled) return;
    control.focus({ preventScroll: true });
    control.disabled = true;
    output.textContent = "正在核对当前号码…";
    const actionFocused = () => [control, document.body].includes(document.activeElement);
    try {
      const latest = await readNumber();
      if (!current(id)) return;
      if (latest?.telephone !== number) {
        const focus = actionFocused();
        actions.replaceChildren();
        output.textContent = "号码或授权已有变化。请收起后重新查看。";
        if (focus) output.focus({ preventScroll: true });
        return;
      }
      const focus = actionFocused();
      output.textContent = "刚核对的号码 " + number + "。也可手动拨打。";
      if (navigator.userActivation?.isActive !== false && focus) {
        const link = h("a", { href: "tel:" + number, hidden: true });
        document.body.append(link);
        try { link.click(); } finally { link.remove(); }
        actions.replaceChildren();
        output.focus({ preventScroll: true });
      } else {
        showDial("重新核对并拨打", number, id, focus);
      }
    } catch (problem) {
      if (!current(id)) return;
      if ([401, 404].includes(problem.status)) await handleConflict(problem);
      else if ([403, 409].includes(problem.status)) {
        actions.replaceChildren();
        output.textContent = "号码或授权已有变化。请收起后重新查看。";
      } else {
        output.textContent = "当前号码暂时无法核对。可以重试。";
        showDial("重新核对并拨打", number, id, actionFocused());
      }
    }
  }
  async function read() {
    const id = ++sequence;
    output.textContent = "正在核对患者同意提供的号码…";
    try {
      const result = await readNumber();
      if (!current(id)) return;
      if (result?.telephone === null) {
        output.textContent = "患者暂未提供可用回访号码。";
        return;
      }
      const number = result?.telephone;
      if (!/^(?:1[3-9][0-9]{9}|0[0-9]{9,11})$/.test(number || "")) throw errorMessage(0);
      output.textContent = "";
      showDial("核对并拨打 " + number, number, id);
      window.setTimeout(() => {
        if (id !== sequence || !details.isConnected) return;
        if (output === document.activeElement || actions.contains(document.activeElement)) {
          details.querySelector("summary")?.focus({ preventScroll: true });
        }
        details.open = false;
        output.replaceChildren();
        actions.replaceChildren();
      }, 45_000);
    } catch (problem) {
      if (!current(id)) return;
      if ([401, 404].includes(problem.status)) {
        await handleConflict(problem);
        return;
      }
      output.textContent = problem.status === 409 ? problem.message : "暂时读不到回访号码。可收起后再查看。";
    }
  }
  details.addEventListener("toggle", () => {
    if (details.open) void read();
    else {
      sequence += 1;
      output.replaceChildren();
      actions.replaceChildren();
    }
  });
  return details;
}

function cadenceTask(task, role, cancelledDraft = false) {
  if (task.kind === "trend") return trendCard(task, role);
  const submission = role === "nurse" && callbackSubmissions.get(task.id);
  const reportClosed = task.outcome === "reported";
  const heading = reportClosed ? "患者已补填近况" : task.closed_at ? "回访已结束"
    : visit.recovery ? "备份时未结的回访" : "请电话核对近况";
  const canAct = role === "nurse" && !visit.recovery;
  const dueCase = canAct && task.closed_at && nurseDueCase?.completed && nurseDueCase.task === task.id ? nurseDueCase : null;
  const callback = canAct && callbackCanSchedule(task) && callbackEditor(task);
  const reports = task.completion_reports || [];
  const openReport = (label, report) => button(label, "secondary", control => run(control, async () => {
    const contactReport = report && { task: task.id, checkin: report.id };
    if (!await loadVisit(visit.id, { preserve: true, contactReport, timeoutMs: followupRequestTimeoutMs })) return;
    const target = report ? document.getElementById("checkin-" + report.id) : workspace.querySelector("#checkin-title");
    if (!target) throw new Error("暂时读不到这条补填近况。可以重试。");
    target.focus();
  }));
  return h("section", { id: "cadence-work-" + task.id, tabindex: "-1",
    class: "care-message cadence-task", "aria-label": heading },
    h("div", { class: "care-message-meta" }, h("strong", {}, submission && !task.closed_at ? "回访登记回执" : heading),
      statusTag(task.closed_at ? "done" : "waiting", task.closed_at ? actionLabels[task.outcome] : "护士回访")),
    !task.closed_at && h("p", { class: "cadence-contact-reason" }, callbackReason(task)),
    canAct && !task.closed_at && !submission && h("p", { class: "helper" },
      visit.hospital_patient_ref ? "在院内名册核实患者电话 · 患者编号 " + visit.hospital_patient_ref
        : "请通过科室留存的联系方式核实患者电话。"),
    canAct && !task.closed_at && !submission && nurseCallbackNumber(task),
    callbackSnapshot(task),
    submission && callbackReceipt(submission),
    reportClosed && h("p", { class: "helper", role: "status" },
      "患者于 " + when.format(new Date(task.closed_at)) + " 补填近况，回访待办已结束。"),
    cancelledDraft && h("p", { class: "helper" }, "你正在填写的回拨时间已取消。"),
    reportClosed && (reports.length > 1
      ? h("details", { class: "pilot-later" }, h("summary", {}, "查看患者补填"),
          reports.map(report => openReport(when.format(new Date(report.at)) + " 提交的近况", report)))
      : openReport(reports.length ? "查看患者补填" : "查看近况记录", reports[0])),
    callback,
    canAct && (!task.closed_at || callbackNotes.has(task.id)) && callbackNoteEditor(task),
    (task.attempts.length > 0 || task.bookings.length > 0) && callbackHistory(task),
    dueCase && h("div", { class: "care-actions team-inline" },
      button("打开下一位到时回拨", "secondary", control => run(control, () => openNextNurseDueCallback(dueCase)))),
    canAct && !task.closed_at && callbackActions(task));
}

async function finishCadenceTask(task, outcome, message = "") {
  const basis = task.basis || "";
  const previous = cadenceReviewDrafts.get(task.id);
  const plan = replyPlanStamp();
  const draftBasis = message.trim() ? previous?.draftBasis : undefined;
  const key = JSON.stringify([task.id, outcome, message, basis, draftBasis, plan]);
  const original = previous?.basis === basis && previous.text === message && previous.draftBasis === draftBasis && previous.plan === plan
    ? previous.requestId : undefined;
  const actionId = original || cadenceAttempts.get(key) || crypto.randomUUID();
  cadenceAttempts.set(key, actionId);
  const pending = { basis, text: message, draftBasis, requestId: actionId, plan };
  cadenceReviewDrafts.set(task.id, pending);
  let result;
  try {
    result = await request(endpoint("cadence/action"),
      { ...replyPlanFields(), task: task.id, outcome, message, basis, request_id: actionId,
        ...(draftBasis && { draft_basis: draftBasis }) });
    if (result?.saved !== true) throw errorMessage(0);
  } catch (problem) {
    if (cadenceReviewDrafts.get(task.id) === pending) {
      if ([400, 409].includes(problem.status)) delete pending.requestId;
      if (problem.code === "reply_draft_changed") pending.reviewRequired = true;
      if (problem.code === "reply_plan_changed") pending.planReviewRequired = true;
      const editor = workspace.querySelector("#cadence-work-" + task.id + " .cadence-review-editor");
      if (editor) paintTrendEditor(editor, currentTrend(task.id));
    }
    throw problem;
  }
  if (cadenceReviewDrafts.get(task.id) !== pending) return;
  cadenceAttempts.delete(key);
  pending.saved = true;
  if (message.trim()) staffReplyArchive = selectedReviewEvidence = undefined;
  await reloadAfterTrendReview(task.id, pending);
}

async function reloadAfterTrendReview(id, draft) {
  function paint() {
    const editor = workspace.querySelector("#cadence-work-" + id + " .cadence-review-editor");
    const task = currentTrend(id);
    if (editor && task) paintTrendEditor(editor, task);
  }
  draft.reading = true;
  paint();
  try {
    if (!await loadVisit(visit.id, { preserve: true }) || cadenceReviewDrafts.get(id) !== draft) return;
    cadenceReviewDrafts.delete(id);
    render();
    if (draft.text.trim()) focusCadenceReply(draft.requestId);
    else workspace.querySelector("#checkin-title")?.focus();
  } finally {
    draft.reading = false;
    if (cadenceReviewDrafts.get(id) === draft) paint();
  }
}

function cadenceForm(state) {
  const plan = state.schedule;
  const payload = { revision: String(visit.revision), schedule: String(plan?.id || 0) };
  const draft = cadenceEditor?.schedule === payload.schedule ? cadenceEditor : null;
  const saved = draft?.values || {};
  const max = visit.appointment;
  const repeat = saved.repeat ?? plan?.repeat_kind ?? "daily";
  const cutoff = plan?.cutoff || "17:00";
  const nextDay = repetition => state.signing_days?.[repetition];
  const storedEnd = plan?.ends > max ? max : plan?.ends;
  const defaultEnd = day => storedEnd >= day ? storedEnd : day;
  const start = saved.starts ?? nextDay(repeat) ?? state.date;
  let datesEdited = !!draft?.datesEdited;
  const hint = h("p", { class: "helper", role: "status" });
  const editor = formNode([
      field("starts", "开始日期", start, { id: "cadence-starts", type: "date", min: state.date, max }),
      field("ends", "最后一天", saved.ends ?? defaultEnd(start), { id: "cadence-ends", type: "date", min: start, max }),
      selector("repeat", "在哪些天签到", Object.entries(cadenceRepeats), {
        id: "cadence-repeat", initial: repeat, placeholder: "",
      }),
      field("prompt", "每天首次提问", saved.prompt ?? (plan?.prompt || "09:00"), { id: "cadence-prompt", type: "time" }),
      field("reminder", "未填时补问一次", saved.reminder ?? (plan?.reminder || "13:00"), { id: "cadence-reminder", type: "time" }),
      field("cutoff", "仍未填时交护士", saved.cutoff ?? cutoff, { id: "cadence-cutoff", type: "time" }),
      selector("threshold", "连续自报变差时", [
        ["0", "由护士决定是否转交"], ...[2, 3, 4, 5, 6, 7].map(n => [String(n), n + " 次后加入医生复核"]),
      ], { id: "cadence-threshold", initial: saved.threshold ?? String(plan?.threshold || 0), placeholder: "" }),
      overview.routine_checkins && selector("routine", "按时且无附言的稳定签到", [
        ["0", "逐条进入护士待核对"], ["1", "按科室安排汇总为例行签到"],
      ], { id: "cadence-routine", initial: saved.routine ?? (plan?.routine ? "1" : "0"), placeholder: "" }),
    ], "签署签到安排", async values => {
      await request(endpoint("cadence"), { ...payload, ...values, enabled: "1" });
      cadenceEditor = undefined;
      await loadVisit(visit.id, { preserve: true });
      workspace.querySelector("#checkin-title")?.focus();
    });
  const fields = editor.elements;
  const starting = fields.namedItem("starts");
  const ending = fields.namedItem("ends");
  function showDefaultDate() {
    const suggested = nextDay(fields.namedItem("repeat").value);
    const standard = fields.namedItem("cutoff").value === cutoff;
    let message = "";
    if (standard && !suggested) {
      message = state.signing_days?.cutoff_passed && max === state.date
        ? "今天的默认签到时段已结束。可核对接收时间后调整转交时间。"
        : "所选周期在复诊日前没有可用的默认签到日。请核对日期和时间。";
    } else if (standard && !datesEdited && suggested > state.date && starting.value === suggested) {
      message = "首次签到日期 " + suggested + "。";
    }
    hint.textContent = message;
    hint.hidden = !hint.textContent;
  }
  editor.addEventListener("input", event => {
    if (["starts", "ends"].includes(event.target.name)) datesEdited = true;
    if (event.target.name === "repeat" && !datesEdited) {
      const suggested = nextDay(event.target.value);
      if (suggested) {
        starting.value = suggested;
        ending.value = defaultEnd(suggested);
      }
    }
    ending.min = starting.value || state.date;
    showDefaultDate();
    cadenceEditor = { schedule: payload.schedule, datesEdited, values: Object.fromEntries(new FormData(editor)) };
  });
  showDefaultDate();
  return h("details", { class: "pilot-later cadence-editor", open: !!draft },
    h("summary", {}, plan?.active ? "调整签到安排" : "设定出院签到"),
    h("p", { class: "helper" }, "使用上海时间。系统在站内提问和补问，超过最后时点给护士建回访待办。请按团队接听时段设置。"),
    hint, editor,
    plan?.active && button("暂停后续签到", "subtle", control => run(control, async () => {
      await request(endpoint("cadence/pause"), payload);
      cadenceEditor = undefined;
      await loadVisit(visit.id, { preserve: true });
    })));
}

function urgentBox(notice, inline = false) {
  const alert = inline || urgent;
  return h("aside", { class: "urgent" + (alert ? " urgent-strong" : ""), id: inline ? null : "urgent-result", tabindex: "-1",
    role: alert ? "alert" : null }, h("span", { class: "urgent-icon", "aria-hidden": "true" }, "!"),
  h("span", {}, notice.text),
  h("div", { class: "care-actions" }, h("a", { href: "tel:120", class: "call-emergency" }, "拨打 120"),
    safeLink("急救说明", notice.url)));
}

function addToReportDraft(note, notice, longSource = "原问题还在，可以先缩短再加入。") {
  if (!notice.isConnected || visit?.stopped || updates?.planEnded || updates?.planNeedsRefresh) return false;
  notice.hidden = true;
  if (reportSubmission) {
    workspace.querySelector("#report-submission")?.focus();
    return false;
  }
  const body = workspace.querySelector("#patient-checkin-form textarea[name='body']");
  if (!body) return false;

  const previous = body.value;
  const recorded = "\n\n" + previous.trim() + "\n\n";
  const segments = note.trim().split("\n\n");
  let overlap = segments.length;
  if (!recorded.includes("\n\n" + note.trim() + "\n\n")) {
    for (overlap -= 1; overlap > 0; overlap -= 1) {
      const prefix = segments.slice(0, overlap).join("\n\n");
      if (recorded.endsWith("\n\n" + prefix + "\n\n")) break;
    }
  }
  const addition = segments.slice(overlap).join("\n\n");
  const combined = !addition ? previous : previous.trim() ? previous + "\n\n" + addition : addition;
  const needsReview = staleDetailedReport() || (checkinDraftDay && checkinDraftDay !== reportDay());
  if (needsReview || combined.length > body.maxLength) {
    notice.textContent = needsReview ? "请先处理已有的近况草稿，再加入这段内容。"
      : note.length > body.maxLength ? "这段原话超过近况的字数限制。" + longSource
        : "草稿放不下这段内容。可以缩短后再加入。";
    notice.hidden = false;
    notice.focus();
    return false;
  }
  body.value = combined;
  body.dispatchEvent(new Event("input", { bubbles: true }));
  body.focus();
  body.setSelectionRange(combined.length, combined.length);
  return true;
}

function retainSymptomText({ unfinishedOnly = false } = {}) {
  let changed = false;
  for (const reply of personalAnswer?.replies || [personalAnswer]) {
    if (!reply?.report) continue;
    const pending = symptomSupplement?.reply === reply && symptomSupplement.text.trim();
    if (unfinishedOnly && !pending) continue;
    const note = pending && !reply.report.split("\n\n").includes(pending)
      ? reply.report + "\n\n" + pending : reply.report;
    const state = previousSymptoms.get(note);
    if (!state || (pending && state === "archived")) {
      previousSymptoms.set(note, pending ? "unfinished" : "archived");
      changed = true;
    }
  }
  return changed;
}

function attachReviewedNote(note, notice, longSource) {
  if (!addToReportDraft(note, notice, longSource)) return false;
  if (!selectedOccurrence) keepIndependentReport();
  const status = workspace.querySelector("#report-insert-status");
  if (status) status.textContent = "已加入近况草稿。核对后可提交给医护。";
  return true;
}

function previousSymptomNotes() {
  const scope = patientPlanContext({ trackAction: false });
  const canAttach = updates && !urgent && scope.current();
  return h("div", { id: "previous-symptom-notes" }, previousSymptoms.size > 0 &&
    h("details", { class: "pilot-later" },
      h("summary", {}, "查看之前填写的症状"),
      Array.from(previousSymptoms, ([text, state]) => {
        const notice = h("p", { class: "helper", role: "status", tabindex: "-1", hidden: true });
        const action = canAttach && state === "unfinished" && button("加到近况草稿", "secondary", control => {
          if (busy || !control.isConnected || !scope.current()) return;
          if (attachReviewedNote("之前填写的症状\n" + text, notice, "原文还在，可以摘出需要核对的部分。")) {
            previousSymptoms.set(text, "added");
            control.remove();
          }
        });
        return h("div", {}, h("p", { class: "record-text" }, text), action, action && notice);
      })));
}

function directToSymptomSupplement() {
  const notice = workspace.querySelector("#symptom-supplement-notice");
  if (notice) {
    notice.hidden = false;
    notice.focus();
  }
}

function symptomFollowup(reply) {
  if (!reply.report || urgent || visit.stopped || updates?.planNeedsRefresh) return null;
  const remaining = 798 - reply.report.length;
  if (remaining < 1) return null;
  if (symptomSupplement?.reply !== reply) {
    return button("补充情况", "secondary", () => {
      if (symptomSupplement?.text.trim()) {
        directToSymptomSupplement();
        return;
      }
      symptomSupplement = { reply, text: "" };
      render();
      workspace.querySelector("#symptom-supplement")?.focus();
    });
  }
  const form = formNode([field("supplement", "再补充一点", symptomSupplement.text, {
    id: "symptom-supplement", tag: "textarea", rows: 2, maxlength: remaining,
    placeholder: "例如：昨晚开始，今天变得更明显。",
  }), h("p", { id: "symptom-supplement-notice", role: "status", tabindex: "-1", hidden: true },
    "请先把已填写的补充加入说明。")], "加入说明", values => lookup("local", values.supplement, { symptomReply: reply }));
  form.addEventListener("input", event => { symptomSupplement.text = event.target.value; });
  return form;
}

function canPreparePlanMessage() {
  return visit.coordinator_active && !visit.stopped && !urgent && !updates?.planNeedsRefresh && visit.task?.status !== "waiting";
}

function canReportWhileWaiting() {
  return updates?.available && !updates.planEnded && !updates.planNeedsRefresh
    && !visit.stopped && !urgent && visit.task?.status === "waiting";
}

function refreshPlanDraftActions() {
  refreshMissedCallMessage();
  const separate = canReportWhileWaiting();
  for (const note of workspace.querySelectorAll("[data-separate-symptom-note]")) note.hidden = !separate;
  for (const control of workspace.querySelectorAll("[data-symptom-report]")) {
    control.textContent = separate ? "另报这次近况" : "用来填近况";
    control.classList.toggle("primary", !!separate);
    control.classList.toggle("subtle", !separate);
  }
  for (const control of workspace.querySelectorAll("[data-plan-draft]")) {
    const focused = control === document.activeElement;
    control.hidden = !canPreparePlanMessage();
    if (focused && control.hidden) {
      (control.closest("section")?.querySelector("[data-plan-contact]")
        || workspace.querySelector("#personal-answer [data-plan-contact]"))?.focus();
    }
  }
}

function openPatientCheckinButton(id, label, { remember = false } = {}) {
  return button(label, "secondary", control => {
    control.focus({ preventScroll: true });
    return run(control, async () => {
      if (!await readPatientCheckins(control, id) || ![control, document.body].includes(document.activeElement)) return;
      const saved = document.getElementById("checkin-" + id);
      if (!saved) throw new Error("暂时未能打开这条近况，请重试。");
      const record = remember && updates.entries.find(entry => entry.id === id);
      if (record) setReportFocus({ id, at: record.at, immediate: true });
      saved.focus();
    });
  });
}

function datedCheckinStatusAnswer(reply) {
  const labels = {
    on_time: "已按时签到", late: "截止后已补填", skipped: "已跳过当天签到", paused: "当天暂停签到",
    cutoff_passed: "签到时间已过，未查到当天的签到记录", pending: "还未签到，仍可填写", upcoming: "签到还未开始",
    no_schedule: "未查到当天有签到安排",
  };
  return h("section", { class: "pilot-evidence", "aria-label": "分日签到状态" },
    h("p", {}, reply.answer),
    h("ol", { class: "checkin-list" }, reply.scheduled_checkin_days.map(item => {
      const label = dateDisplay.format(new Date(item.day + "T12:00:00+08:00"));
      return h("li", { class: "care-message" },
        h("time", { datetime: item.day }, label),
        h("p", {}, labels[item.state]),
        item.report_id && h("div", { class: "care-actions" },
          openPatientCheckinButton(item.report_id, "查看该次签到 · " + label, { remember: true })));
    })),
    h("small", {}, reply.source));
}

function datedCallbackHistoryAnswer(reply) {
  const { day, hours, attempts } = reply.callback_history;
  const labels = {
    no_answer: "护士登记未接通", reached: "护士登记已接通，待后续回访",
    contacted: "护士登记已完成回访", declined: "护士登记暂不接受回访",
  };
  return h("section", { class: "pilot-evidence", "aria-label": "指定日期的回访记录" },
    h("p", {}, h("time", { datetime: day }, dateDisplay.format(new Date(day + "T12:00:00+08:00"))),
      hours && (" · 北京时间 " + hours.map(hour => String(hour).padStart(2, "0") + ":00").join("–"))),
    attempts.length ? h("ol", { class: "checkin-list" }, attempts.map(item =>
      h("li", { class: "care-message" },
        h("time", { datetime: item.at }, when.format(new Date(item.at))),
        h("p", {}, labels[item.outcome])))) : h("p", {}, reply.answer),
    h("small", {}, reply.source));
}

function checkinMemoryAnswer(reply) {
  const memory = reply.checkin_memory;
  const stillChecking = !reply.checkin_day && reportSubmission && !reportSubmission.saved
    && !["recorded", "closed"].includes(reportSubmission.outcome?.state);
  const source = reply.source && h("small", {}, reply.source);
  const reportLink = updates && (reply.checkin_draft ? reportEntryLink("返回填写近况")
    : updates.entries.length && h("a", { href: "#checkin-history", class: "source-link" }, "打开近况记录"));
  const day = reply.checkin_day && h("p", { class: "helper" }, "提交日期 ",
    h("time", { datetime: reply.checkin_day }, dateDisplay.format(new Date(reply.checkin_day + "T12:00:00+08:00"))));
  if (reply.checkin_choice) return h("section", {}, h("p", {}, reply.answer), h("div", { class: "care-actions" },
    button("查最近一条近况", "secondary", control => run(control, () => lookup("local", "我上次报了什么？"))),
    h("a", { href: "#visit-title", class: "source-link" }, "查看随访留言")));
  if (reply.checkin_options) return h("section", { "aria-label": "该日提交的近况" },
    day, h("p", {}, reply.answer),
    h("div", { class: "care-actions checkin-date-options" }, reply.checkin_options.map((option, index) =>
      button(when.format(new Date(option.at)) + " · 第 " + (reply.checkin_options.length - index) + " 条",
        "secondary", control => run(control, () => lookup("local", "查看这条近况的原话。", { chosenReport: option.id }))))));
  if (reply.checkin_archive || !memory) return h("section", {},
    stillChecking && h("p", { class: "helper" }, "这次提交还在核对。", " ",
      h("a", { href: "#report-submission", class: "source-link" }, "核对这次提交")),
    day, h("p", {}, reply.answer), reportLink, source);

  const open = openPatientCheckinButton(memory.id, "查看这条近况");
  return h("section", { "aria-label": "已提交近况", class: "pilot-evidence" },
    stillChecking && h("p", { class: "helper" }, "本次提交还在核对。以下是已确认保存的记录。", " ",
      h("a", { href: "#report-submission", class: "source-link" }, "核对这次提交")),
    day, h("p", {}, reply.answer), h("p", { class: "helper" },
      "提交时间 ", h("time", { datetime: memory.at }, when.format(new Date(memory.at))),
      memory.amended_at && [" · 更正于 ", h("time", { datetime: memory.amended_at }, when.format(new Date(memory.amended_at)))]),
    memory.status !== "recorded" && memory.status_at && h("p", { class: "helper" },
      { reviewed: "核对时间", referred: "转交时间", replied: "回复时间" }[memory.status], " ",
      h("time", { datetime: memory.status_at }, when.format(new Date(memory.status_at)))),
    h("details", { class: "pilot-later", open: reply.show_checkin_text ? "" : null },
      h("summary", {}, "你提交的内容"), statusTag("open", memory.reply_followup ? "补充医生回复" : trends[memory.trend]),
      h("p", { class: "record-text" }, memory.body || "本次只选了变化。")),
    h("div", { class: "care-actions" }, open,
      memory.status === "replied" && button("打开这条医生回复", "subtle", control => {
        control.focus({ preventScroll: true });
        return run(control, () => openPatientReportReply(control,
          { checkin: memory.id, amendment: memory.amendment }, { include: true }));
      })),
    source);
}

function clearPreparationReview() {
  if (!personalAnswer?.preparation) return;
  personalAnswer = null;
  workspace.querySelector("#personal-answer")?.remove();
}

function readTimeline(path, fields) {
  return request(endpoint("timeline") + path, fields, {}, followupRequestTimeoutMs);
}

function planReply(reply, showContact) {
  if (reply.callback_history) return datedCallbackHistoryAnswer(reply);
  if (reply.scheduled_checkin_days) return datedCheckinStatusAnswer(reply);
  if ("checkin_memory" in reply || reply.checkin_choice || reply.checkin_archive || reply.checkin_options) return checkinMemoryAnswer(reply);
  if (!reply.answer) {
    const source = personalAnswer?.guideReference;
    return knowledgeReply(reply, true, source?.run, source?.card);
  }
  const reportNotice = reply.report && updates && !visit.stopped && !urgent
    ? h("p", { class: "helper", role: "status", tabindex: "-1", hidden: true }) : null;
  const medicationScope = reply.medication_quote && updates && !urgent ? patientPlanContext({ trackAction: false }) : null;
  const medicationNotice = medicationScope?.current() && h("p", { class: "helper", role: "status", tabindex: "-1", hidden: true });
  const separate = reportNotice && canReportWhileWaiting();
  const callback = "callback_status" in reply;
  const target = reply.today_action && reply.target === "#patient-question-reply-notice"
    ? button(reply.target_label, "secondary", () => {
      const open = workspace.querySelector("#patient-question-reply-notice button");
      if (open) open.click();
      else refreshTodayAction(null);
    })
    : reply.target === "#patient-report-reply-notice" && reply.today_action
    ? button(reply.target_label, "secondary", control => run(control, async () => {
      const pending = pendingPatientReportReply();
      if (!pending) {
        refreshTodayAction(null);
        return;
      }
      await openPatientReportReply(control, pending);
    }))
    : reply.target && h("a", { href: reply.target, class: "source-link" }, reply.target_label || "查看准备事项");
  return h("section", { class: reply.question ? "pilot-evidence" : null, tabindex: reply.today_action ? "-1" : null,
    "data-today-action": reply.today_action ? "" : null,
    "data-callback-reply": callback ? "" : null,
    "data-hospital-appointment": reply.hospital_appointment ? "" : null },
    reply.question && h("h4", {}, reply.question),
    reply.notice ? urgentBox(reply.notice, true) : callback ? h("p", { "data-callback-copy": "", "data-snapshot": JSON.stringify([reply.callback_status, !!reply.callback_stale]) },
      callbackReplyCopy(reply.callback_status, reply.callback_stale)) : h("p", {}, reply.answer),
    reply.preparation && preparationEvidence(reply.preparation, {
      h, button, urgentBox, handleConflict, scope: reply.reviewScope, read: readTimeline, question: reply.reviewQuestion,
      clarify: control => {
        if (busy || !control.isConnected || !reply.reviewScope.current()) return;
        const input = workspace.querySelector("#guide-question");
        if (!input) return;
        if (!input.value && !voiceInputActiveIn(input.form)) {
          input.value = reply.reviewQuestion;
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        input.focus();
      },
      retry: (control, ticket) => run(control, () =>
        lookup("local", reply.reviewQuestion, { preparationRetry: ticket })),
    }),
    reply.prompt && h("small", {}, reply.prompt),
    reply.source && (reply.source_url ? safeLink(reply.source, reply.source_url) : h("small", {}, reply.source)),
    reply.source_credit && h("p", { class: "helper" }, reply.source_credit),
    reply.source_reuse_policy && safeLink("查看资料使用说明", reply.source_reuse_policy),
    reportNotice && h("p", { class: "helper", "data-separate-symptom-note": "", hidden: !separate },
      "原留言仍在等回复。可单独报告这次变化。"),
    h("div", { class: "care-actions" },
      showContact && h("a", { href: "#followup-contact", class: "source-link", "data-plan-contact": "" }, "查看随访联系方式"),
      callback && h("a", { href: "#patient-callback", class: "source-link", hidden: !reply.callback_status || reply.callback_stale,
        "data-callback-jump": "" }, "查看回访进展"),
      reply.callback_change && updates?.cadence?.callback_availability?.can_suggest &&
        h("a", { href: "#patient-callback-suggestion", class: "source-link" }, "提供方便接听的时间"),
      reply.rebooking && button("打开改约申请", "secondary", openRebooking),
      target,
      reply.preparation?.stage === "draft" && visit.previsit_specialty &&
        h("a", { href: "#orthopedic-previsit", class: "source-link" }, "打开诊前资料"),
      !reply.preparation?.clarify && (reply.draft || reply.report) && button("整理给护士", "secondary", () => {
        if (!canPreparePlanMessage()) return;
        if (symptomSupplement?.reply === reply && symptomSupplement.text.trim()) directToSymptomSupplement();
        else openQuestion(undefined, reply.draft || reply.report);
      }, { "data-plan-draft": "", hidden: !canPreparePlanMessage() }),
      medicationNotice && button("加到近况草稿", "secondary", control => {
        if (busy || !control.isConnected || !medicationScope.current()) return;
        attachReviewedNote(medicationQuoteLabel + reply.medication_quote, medicationNotice, "可以先缩短问题再加入。");
      }, { "data-medication-draft": "" }),
      reportNotice && button(separate ? "另报这次近况" : "用来填近况", separate ? "primary" : "subtle", () => {
        if (symptomSupplement?.reply === reply && symptomSupplement.text.trim()) directToSymptomSupplement();
        else addToReportDraft(reply.report, reportNotice);
      }, { "data-symptom-report": "" })),
    reportNotice, medicationNotice,
    reply.report?.includes("\n\n") && h("details", { class: "pilot-later" },
      h("summary", {}, "查看已整理的原话"), h("p", { class: "record-text" }, reply.report)),
    symptomFollowup(reply));
}

function planAnswerContent() {
  if (!personalAnswer) return null;
  const replies = personalAnswer.replies || [personalAnswer];
  const contactReply = replies.find(reply => reply.contact && reply.report) || replies.find(reply => reply.contact);
  return h("div", { class: "care-outcome patient-answer", id: "personal-answer", tabindex: "-1", role: "status" },
    replies.map(reply => planReply(reply, reply === contactReply)));
}

function safePatientAction(action) {
  if (!action || !updates || !visit || visit.stopped || updates.planEnded || updates.planNeedsRefresh || reportSubmission) return null;
  const checkin = action.target === "#reminder-checkin-title" && action.target_label === "填写今天的签到" && updates.available;
  const callback = action.target === "#patient-callback";
  const previsit = action.target === "#orthopedic-previsit" && visit.previsit_specialty
    && action.previsit_revision === visit.revision && !urgent && !visit.recovery;
  return checkin || callback || previsit ? action : null;
}

function patientHomeAction(action) {
  const next = safePatientAction(action);
  if (next?.target === "#orthopedic-previsit") {
    return h("a", { class: "previsit-resume", href: next.target, "aria-label": next.target_label,
      "aria-describedby": "previsit-next-prompt", "data-warning": next.previsit_step === "urgent_help" },
    h("span", {}, h("small", {}, next.source), h("strong", { id: "previsit-next-prompt" }, next.answer)),
    h("span", { class: "primary" }, next.target_label));
  }
  return next && h("a", { class: "primary", href: next.target }, next.target_label, icon("next"));
}

function refreshPatientHomeAction(action) {
  const slot = workspace.querySelector("#patient-home-action");
  if (!slot) return;
  const current = slot.querySelector("a");
  const next = patientHomeAction(action);
  if (current ? current.isEqualNode(next || null) : !next) return;
  const restore = current === document.activeElement;
  slot.replaceChildren(...(next ? [next] : []));
  slot.hidden = !next;
  if (restore) (next || workspace.querySelector(".page-heading h1"))?.focus({ preventScroll: true });
}

function refreshTodayAction(action, paint = true) {
  if (paint) {
    if (updates?.cadence) updates.cadence.next_action = action;
    refreshPatientHomeAction(action);
  }
  if (!personalAnswer) return;
  const replies = personalAnswer.replies || [personalAnswer];
  if (!replies.some(reply => reply.today_action)) return;
  const current = action || (action === undefined
    ? { answer: "今天的随访状态暂未更新。可以稍后再问。", target: "#followup-contact", target_label: "查看科室联系方式" }
    : { answer: "今天的随访状态有更新。可以查看当前安排。", target: "#cadence-status", target_label: "查看随访安排" });
  const next = replies.map(reply => reply.today_action
    ? { ...(reply.question && { question: reply.question }), ...current, today_action: true } : reply);
  if (JSON.stringify(replies) === JSON.stringify(next)) return;
  personalAnswer = personalAnswer.replies ? { ...personalAnswer, replies: next } : next[0];
  if (!paint) return;
  const areas = workspace.querySelectorAll("#personal-answer [data-today-action]");
  next.filter(reply => reply.today_action).forEach((reply, index) => {
    const area = areas[index];
    if (!area) return;
    const restoreFocus = area.contains(document.activeElement);
    const replacement = planReply(reply, false);
    area.replaceWith(replacement);
    if (restoreFocus) (replacement.querySelector("a,button") || replacement).focus({ preventScroll: true });
  });
}

function educationPanel(label, bodyId, getContent) {
  const scope = patientPlanContext({ trackAction: false });
  const body = h("div", bodyId ? { id: bodyId } : {});
  const status = h("p", { class: "helper", role: "status" });
  const panel = h("details", { class: "pilot-later" }, h("summary", {}, label), status, body);
  let reading = false;

  async function read() {
    if (reading || !scope.current() || !panel.open) return;
    reading = true;
    body.replaceChildren();
    status.textContent = "正在读取公开资料…";
    const isCurrent = () => panel.isConnected && scope.current() && panel.open;
    try {
      const content = await getContent(scope);
      if (isCurrent()) {
        body.replaceChildren(...content);
        status.textContent = "";
      }
    } catch (problem) {
      if (!isCurrent()) return;
      if ([401, 404].includes(problem.status)) {
        await handleConflict(problem);
        return;
      }
      status.textContent = problem.status === 409 ? problem.message : "暂时无法读取，可以重试。";
      body.replaceChildren(button("重新读取资料", "subtle", () => void read()));
    } finally {
      reading = false;
    }
  }

  panel.addEventListener("toggle", () => { if (panel.open) void read(); });
  return panel;
}

function educationTopic(reference, title, bodyId = "") {
  return educationPanel(title, bodyId, async scope => {
    const url = "/api/visits/" + scope.id + "/education/" + encodeURIComponent(reference) + "?revision=" + scope.revision;
    const card = await request(url, undefined, {}, followupRequestTimeoutMs);
    if (card?.reference !== reference || typeof card.summary !== "string") throw errorMessage(0);
    return [h("p", {}, card.summary), safeLink(card.source_title + " · " + card.publisher, card.url),
      h("p", { class: "helper" }, "原文位置 " + card.section + " · 资料版本 " + card.version + " · 复核期限 " + card.review_by),
      card.credit && h("p", { class: "helper" }, card.credit), card.reuse_policy && safeLink("查看资料使用说明", card.reuse_policy)];
  });
}

function educationLibrary() {
  return educationPanel("按主题查随访资料", "education-library", async scope => {
    const url = "/api/visits/" + scope.id + "/education?revision=" + scope.revision;
    const library = await request(url, undefined, {}, followupRequestTimeoutMs);
    if (!Array.isArray(library?.groups)) throw errorMessage(0);
    if (!library.groups.length) return [h("p", {}, "资料正在复核，请稍后再查。")];
    return library.groups.map(group => h("details", { class: "pilot-later" },
      h("summary", {}, group.title), group.topics.map(topic => educationTopic(topic.reference, topic.title))));
  });
}

function guidePanel() {
  const question = h("textarea", {
    id: "guide-question", name: "question", rows: 3, maxlength: 800,
    placeholder: "例如：复诊几点到？今天伤口比昨天更红。",
  });
  question.value = guideDraft;
  question.addEventListener("input", () => { guideDraft = question.value; });
  const form = formNode([h("label", { for: question.id, class: "field-label" }, "我想问"), question],
    "提问", values => values.question.trim() && lookup("local", values.question));
  form.id = "patient-question-form";
  const submit = form.querySelector('button[type="submit"]');
  submit.id = "guide-ask-local";
  submit.disabled = busy;
  if ("escalated" in visit) {
    addVoiceToForm(form, "question", "patient-guide",
      () => visit.stopped || updates?.planEnded ? null : {}, handleConflict,
      { start: "说出问题", insert: "加到问题", inserted: "已加到问题。点「提问」才会发送。" });
  }
  const ask = (control, mode, text) => {
    if (!voiceBlocksSubmit(form)) void run(control, () => lookup(mode, text));
  };
  const publicHelp = overview.public_model && h("details", { class: "pilot-later" },
    h("summary", {}, "公开指南"),
    h("p", { class: "helper" }, "联网时只发送相关公开资料。你的问题和随访计划留在这里。"),
    button("查看公开指南", "secondary", control => ask(control, "public", "")));
  const prompts = "escalated" in visit
    ? ["今天先做什么", "复诊在哪儿", "我有点不舒服", "我上次报了什么？", "复诊还缺哪些材料？"]
    : ["复诊在哪儿", "几点到", "需要带什么"];
  const canReadPhoto = !visit.stopped && !updates?.planNeedsRefresh && !updates?.planEnded;
  const browserPhoto = canReadPhoto && overview.browser_ocr_ready
    && typeof createImageBitmap === "function" && typeof Worker === "function";
  return h("section", { class: "panel care-detail pilot-guide", "data-active-followup": "" },
    h("h2", { tabindex: "-1", id: "guide-title" }, "escalated" in visit ? "问随访助手" : "问这次复诊"),
    h("div", { class: "care-actions quick-questions" },
      prompts.map(text =>
        button(text, "subtle", control => ask(control, "local", text)))),
    h("div", { id: "guide-source-context" }, guideSourceContext()),
    h("div", { id: "patient-report-focus" }, reportFocusContext()),
    form,
    browserPhoto && localPhotoPanel(question),
    canReadPhoto && paperCheckPanel(),
    h("div", { id: "personal-answer-slot" }, planAnswerContent()),
    publicHelp,
    canReadPhoto && educationLibrary(),
    canReadPhoto && educationTopic("stroke-rehab-log", "查看中风（脑卒中）出院后康复记录", "stroke-rehabilitation-source"),
    canReadPhoto && !browserPhoto && overview.ocr_ready && photoPanel(question),
    h("div", { id: "patient-guide-history" }, visit.guide.length > 0 && guideRuns()),
  );
}

function reportFocusContext() {
  if (!focusedReport) return null;
  return h("div", { class: "guide-source-context", role: "group", "aria-label": "正在查看的近况" },
    h("span", { class: "helper" }, "正在查看 " + when.format(new Date(focusedReport.at)) + " 的近况"),
    button("结束追问", "subtle", () => {
      if (busy) return;
      setReportFocus(undefined);
      workspace.querySelector("#guide-question")?.focus();
    }));
}

function setReportFocus(next) {
  focusedReport = next;
  const marker = reportFocusContext();
  const slot = workspace.querySelector("#patient-report-focus");
  if (marker) slot?.replaceChildren(marker);
  else slot?.replaceChildren();
}

function updateReportFocus(result) {
  const lookups = (result.replies || [result]).filter(reply => "checkin_memory" in reply
    || reply.checkin_archive || reply.checkin_options);
  if (!lookups.length) {
    if (focusedReport) focusedReport.immediate = false;
    return;
  }
  const memory = lookups.at(-1).checkin_memory;
  const records = new Set(lookups.map(reply => reply.checkin_memory?.id).filter(Boolean));
  setReportFocus(records.size === 1 && opaqueId.test(memory?.id || "") && Number.isFinite(Date.parse(memory.at))
    ? { id: memory.id, at: memory.at, immediate: true } : undefined);
}

function guideSourceContext() {
  if (guideSourceMissing) return h("p", { class: "helper", role: "status" },
    "原来选的资料暂时找不到。你可以重新选一条资料，或直接问一个新问题。");
  if (!selectedGuideSource) return null;
  return h("div", { class: "guide-source-context" },
    h("p", { class: "helper" }, "接着问 · " + selectedGuideSource.title),
    button("换个问题", "subtle", () => {
      if (busy) return;
      guideThreadRun = null;
      selectGuideSource(undefined);
    }));
}

function saveGuideSourceMarker(source) {
  try {
    if (source) sessionStorage.setItem(guideSourceMarkerKey, JSON.stringify({
      actor: overview.actor.id, visit: visit.id, revision: visit.revision, run: source.run, card: source.card,
    }));
    else sessionStorage.removeItem(guideSourceMarkerKey);
  } catch {
    // Browsers without tab storage can continue within the current page.
  }
}

function restoreGuideSource() {
  let marker;
  try {
    const saved = sessionStorage.getItem(guideSourceMarkerKey);
    marker = saved && saved.length <= 512 ? JSON.parse(saved) : undefined;
  } catch {
    return;
  }
  if (!marker) return;
  if (marker.actor !== overview.actor.id || marker.visit !== visit.id || marker.revision !== visit.revision || visit.stopped
      || !opaqueId.test(marker.run || "") || !/^[a-z][a-z0-9-]{1,59}$/.test(marker.card || "")) {
    saveGuideSourceMarker(undefined);
    return;
  }
  const run = visit.guide.find(item => item.id === marker.run);
  const card = run?.result.answers.flatMap(answer => answer.citations || []).find(item => item.reference === marker.card);
  const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  const available = card && (!card.review_by || card.review_by >= today);
  guideThreadRun = available ? run.id : null;
  setGuideSource(available ? { run: run.id, card: card.reference, title: card.title } : undefined, false);
  guideSourceMissing = !available;
}

function setGuideSource(source, persist = true) {
  if (selectedGuideSource !== source && voiceInputActiveIn(workspace.querySelector("#patient-question-form"))) {
    cancelVoiceInput();
  }
  selectedGuideSource = source;
  guideSourceMissing = false;
  if (persist) saveGuideSourceMarker(source);
}

function selectGuideSource(source) {
  setGuideSource(source);
  const tag = workspace.querySelector("#guide-source-context");
  tag?.replaceChildren(...(source ? [guideSourceContext()] : []));
  workspace.querySelector("#guide-question")?.focus();
}

function sharedGuideSource() {
  if (selectedGuideSource) return selectedGuideSource;
  const id = guideThreadRun === undefined ? visit.guide[0]?.id : guideThreadRun;
  const run = id && visit.guide.find(item => item.id === id);
  if (!run) return undefined;
  const citations = run.result.answers.flatMap(answer => answer.citations || []);
  const choices = new Set(citations.map(card => card.reference).filter(Boolean));
  if (choices.size === 1) return { run: run.id, card: [...choices][0] };
  return undefined;
}

function clearGuideSource() {
  setGuideSource(undefined);
  workspace.querySelector("#guide-source-context")?.replaceChildren();
}

function typedSymptomReply(question) {
  if (urgent || !personalAnswer?.report || personalAnswer.replies || symptomSupplement?.text.trim()) return undefined;
  const continuation = /^(?:我想|我再|再)?补充(?:一下)?(?:刚才(?:的情况|的症状|那条)?|上一条(?:情况|症状)?)[：:，,\s]+\S/u;
  if (continuation.test(question.trim())) return personalAnswer;
  return undefined;
}

async function lookup(mode, question, { symptomReply, chosenReport, organizeSource, preparationRetry } = {}) {
  const { id, revision } = visit;
  const actor = overview.actor.id;
  const headers = { "X-Continu-Actor": actor };
  const current = () => overview?.actor.id === actor && visit?.id === id && visit.revision === revision && !visit.stopped;
  const waitingFocus = document.activeElement;
  const continuedSymptom = symptomReply || (mode === "local" && !chosenReport && typedSymptomReply(question));
  const source = mode === "public" ? organizeSource : !continuedSymptom ? sharedGuideSource() : undefined;
  const evidence = source ? { evidence_run: source.run, evidence_card: source.card } : {};
  if (mode === "local" && visit.appointment_status === "checking"
      && ["复诊在哪儿", "几点到", "需要带什么"].includes(question)) {
    openingPlanQuestion = { visit, question, action: actionSequence };
    workspace.querySelector("#appointment-verification-notice")?.focus();
    return;
  }
  const keepPhoto = problem => {
    if (current() && problem.code === "guide_learning_changed") {
      guideAttempt = undefined;
      guideThreadRun = null;
      clearGuideSource();
    }
    if (current() && photo && !problem.status) throw errorMessage(0, { error: "照片和问题已保留。连接恢复后可再次提问。" });
    throw problem;
  };
  if (mode === "local") {
    const symptomContext = continuedSymptom?.report;
    const previousAnswer = personalAnswer;
    const reportContext = !symptomContext && (chosenReport || (focusedReport?.immediate && focusedReport.id));
    const reportFocus = !symptomContext && !reportContext && focusedReport?.id;
    const callbackContext = !symptomContext && !previousAnswer?.replies && previousAnswer?.callback_history;
    const personal = await request(`/api/visits/${id}/ask-plan`, {
      question, revision: String(revision), ...(symptomContext && { symptom_context: symptomContext }),
      ...(preparationRetry && { preparation_retry: preparationRetry }),
      ...(reportContext && { report_context: reportContext }), ...(reportFocus && { report_focus: reportFocus }),
      ...(callbackContext && { callback_context_day: callbackContext.day, callback_context_period: callbackContext.period }),
      ...evidence,
    }, headers).catch(keepPhoto);
    if (!current() || (personal.preparation && (updates?.planNeedsRefresh || updates?.planEnded))) return;
    if (personal.preparation) {
      personal.reviewQuestion = question;
      personal.reviewScope = patientPlanContext({ trackAction: false });
    }
    if (personal.notice) {
      guideThreadRun = null;
      clearGuideSource();
      setReportFocus(undefined);
      urgent = personal.notice;
      render();
      workspace.querySelector("#urgent-result")?.focus();
      return;
    }
    updateReportFocus(personal);
    const answerSlot = workspace.querySelector("#personal-answer-slot");
    const historyOnly = answerSlot && (personal.replies || [personal]).every(reply =>
      "checkin_memory" in reply || reply.checkin_choice || reply.checkin_archive || reply.checkin_options
        || reply.scheduled_checkin_days || reply.callback_history);
    const notesChanged = !symptomContext && retainSymptomText({ unfinishedOnly: true });
    if (personal.answer && previousAnswer?.replies?.includes(continuedSymptom)) {
      personalAnswer = { ...previousAnswer, replies: previousAnswer.replies.map(reply =>
        reply === continuedSymptom ? { ...personal, question: reply.question } : reply) };
    } else personalAnswer = personal.answer || personal.replies?.length ? personal : null;
    if (personalAnswer) {
      guideThreadRun = null;
      clearGuideSource();
      const replies = personal.replies || [personal];
      const today = replies.find(reply => reply.today_action);
      if (today?.previsit_specialty && today.previsit_revision === visit.revision && !visit.recovery) {
        visit.previsit_specialty = today.previsit_specialty;
        if (updates?.cadence) updates.cadence.next_action = today;
      }
      const carriedCard = source && personal.continued_reference === source.card
        && replies.flatMap(reply => reply.citations || []).find(card => card.reference === source.card);
      const guideReference = carriedCard ? { ...source, title: carriedCard.title } : undefined;
      personalAnswer = { ...personalAnswer, guideReference };
      if (guideReference) setGuideSource(guideReference);
      const callback = replies.find(reply => "callback_status" in reply);
      const cadencePanel = updates?.cadence && workspace.querySelector("#cadence-status");
      if (callback && cadencePanel) refreshPatientCallback(cadencePanel, callback.callback_status);
    }
    symptomSupplement = undefined;
    markAppointmentUnverified(personal.appointment_status);
    if (personalAnswer && historyOnly) {
      const active = document.activeElement;
      const input = workspace.querySelector("#guide-question");
      if (active !== input && guideDraft.trim() === question.trim() && input) {
        guideDraft = "";
        input.value = "";
      }
      const answer = planAnswerContent();
      answerSlot.replaceChildren(answer);
      if (notesChanged) {
        workspace.querySelector("#previous-symptom-notes")?.replaceWith(previousSymptomNotes());
      }
      if ([waitingFocus, document.body].includes(active) && !active.matches("input, select, textarea")) answer.focus();
      return;
    }
    if (personalAnswer) {
      const needsShortening = (personalAnswer.replies || [personalAnswer]).some(reply => reply.report?.length > maxCheckinLength
        || reply.medication_quote?.length > maxCheckinLength - medicationQuoteLabel.length);
      if (!preparationRetry && guideDraft.trim() === question.trim() && !needsShortening) guideDraft = "";
      urgent = null;
      render();
      const added = preparationRetry && workspace.querySelector("#earlier-replies-title");
      if (added) {
        added.focus({ preventScroll: true });
        added.scrollIntoView({ block: "center" });
      } else workspace.querySelector("#personal-answer")?.focus();
      return;
    }
  }
  const fingerprint = JSON.stringify([id, revision, mode, question, source?.run, source?.card]);
  if (guideAttempt?.fingerprint !== fingerprint) guideAttempt = { fingerprint, id: crypto.randomUUID().replaceAll("-", "") };
  const guideRequest = guideAttempt.id;
  const result = await request(`/api/visits/${id}/guide`, {
    mode, question, revision: String(revision), request_id: guideRequest, ...evidence,
  }, headers).catch(keepPhoto);
  if (!current()) return;
  if (result.notice) {
    guideThreadRun = null;
    clearGuideSource();
    urgent = result.notice;
    render();
    workspace.querySelector("#urgent-result")?.focus();
    return;
  }
  const history = await request(`/api/visits/${id}/guide?revision=${revision}`, undefined, headers).catch(keepPhoto);
  if (!current()) return;
  if (!Array.isArray(history?.entries) || !Number.isInteger(history.reception?.revision)) throw errorMessage(0);
  const receipt = history.reception;
  if (receipt.revision !== revision || receipt.stopped) {
    guideAttempt = undefined;
    if (updates && applyPatientReception(receipt)) updateCadenceReplies(false);
    else if (!updates) await loadVisit(id, { preserve: true });
    return;
  }
  if (updates && applyPatientReception(receipt)) updateCadenceReplies(false);
  if (updates?.planNeedsRefresh || updates?.planEnded) return;
  if (!Number.isInteger(history.preparation?.version) || !Array.isArray(history.preparation?.checklist)) throw errorMessage(0);
  visit.guidePreparation = history.preparation;
  const notesChanged = retainSymptomText({ unfinishedOnly: true });
  symptomSupplement = undefined;
  personalAnswer = null;
  workspace.querySelector("#personal-answer-slot")?.replaceChildren();
  if (notesChanged) {
    workspace.querySelector("#previous-symptom-notes")?.replaceWith(previousSymptomNotes());
  }
  if (mode === "local" && guideDraft.trim() === question.trim()) {
    guideDraft = "";
    const input = workspace.querySelector("#guide-question");
    if (input) input.value = "";
  }
  visit.guide = history.entries;
  guideThreadRun = history.entries.some(run => run.id === guideRequest) ? guideRequest : null;
  clearGuideSource();
  guideAttempt = undefined;
  const slot = workspace.querySelector("#patient-guide-history");
  slot?.replaceChildren(guideRuns());
  if ([waitingFocus, document.body].includes(document.activeElement)) slot?.querySelector("#guide-result-title")?.focus();
}

function knowledgeReply(answer, showQuestion, runId, cardId) {
  const today = new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  const canContact = visit.coordinator_active && ["open", "returned"].includes(visit.task.status);
  return h("section", { class: "pilot-evidence" },
    showQuestion && h("h4", {}, answer.question),
    answer.organization_note && h("p", { class: "helper", role: "status" }, answer.organization_note),
    (answer.citations || []).map(card => {
      const pastReview = card.review_by && card.review_by < today;
      const retired = card.archived === "retired";
      const canRecord = !retired && !pastReview && updates && !visit.stopped && !updates.planEnded && !updates.planNeedsRefresh;
      return h("div", {}, retired
        ? h("p", { class: "helper" }, "这条资料已下线。可核对当时的出处和版本，也可在资料库查看当前资料。")
        : pastReview
        ? h("p", { class: "helper" }, "这条资料已过复核日期。请以当前随访安排为准。")
        : answer.organization === "steps"
          ? h("ol", {}, card.summary.split(/(?<=[。！？])(?=.)/u).map(sentence => h("li", {}, sentence)))
          : h("p", {}, card.summary), safeLink(card.title + " · " + card.publisher, card.url),
      card.section && h("details", { class: "source-details" },
        h("summary", {}, "核对出处与版本"),
        h("p", {}, card.source_title + " · " + card.section),
        h("p", { class: "helper" }, [card.version && "资料版本 " + card.version,
          card.checked_on && "核对日期 " + card.checked_on, card.review_by && "复核期限 " + card.review_by]
          .filter(Boolean).join(" · ")),
        card.credit && h("p", { class: "helper" }, card.credit), card.reuse_policy && safeLink("查看资料使用说明", card.reuse_policy)),
      canRecord && card.reference === "home-bp-recording" && button("把自测血压加到近况", "subtle",
        () => showHomeMeasurement("home-bp-panel", bloodPressurePanel)),
      canRecord && card.reference === "home-glucose-recording" && button("把自测血糖加到近况", "subtle",
        () => showHomeMeasurement("home-glucose-panel", bloodGlucosePanel)),
      canRecord && card.reference === "home-temperature-recording" && button("把体温记录加到近况", "subtle",
        () => showHomeMeasurement("home-temperature-panel", bodyTemperaturePanel)),
      canRecord && card.reference === "home-peak-flow-recording" && button("把峰流速记录加到近况", "subtle",
        () => showHomeMeasurement("home-peak-flow-panel", peakFlowPanel)),
      canRecord && card.reference === "home-oxygen-recording" && button("把指夹血氧加到近况", "subtle",
        () => showHomeMeasurement("home-oxygen-panel", oxygenPanel)),
      canRecord && card.reference === "heart-failure-weight" && button("记录一次居家体重", "subtle",
        () => showHomeMeasurement("home-weight-panel", bodyWeightPanel)),
      runId && card.reference && (!cardId || card.reference === cardId) && !retired && !pastReview && [
        button("追问这条资料", "subtle", () => {
          if (!busy) selectGuideSource({ run: runId, card: card.reference, title: card.title });
        }, { "aria-label": "追问这条资料 · " + card.title }),
        !answer.organization && overview.public_model && h("div", {},
          button("联网整理这条资料", "subtle", control => run(control, () =>
            lookup("public", "", { organizeSource: { run: runId, card: card.reference } })),
          { "aria-label": "联网整理这条资料 · " + card.title }),
          h("span", { class: "helper" }, "仅发送这条公开资料的标题、编号和摘要。")),
        !answer.organization && !overview.public_model && h("p", { class: "helper" }, "当前未启用联网整理，可查看资料摘要与出处。"),
      ]);
    }),
    answer.next_step && h("p", {}, answer.next_step),
    answer.can_ask_staff && (canContact
      ? button("请随访人员确认", "subtle", () => openQuestion(undefined, answer.question))
      : h("a", { href: "#followup-contact", class: "source-link" }, "查看随访联系方式")));
}

function guideRuns() {
  const preparation = visit.guidePreparation?.version > visit.task.version ? visit.guidePreparation : visit.task;
  const checklistCurrent = preparation.version === visit.task.version;
  const openedRun = visit.guide.find(run => run.id === guideThreadRun) || visit.guide[0];
  return h("div", { class: "pilot-results" },
    h("h3", { tabindex: "-1", id: "guide-result-title" }, "资料与出处"),
    visit.guide.map((run, index) => {
      const result = run.result;
      const proposed = preparation.checklist.find(item => item.id === result.proposed_check);
      const canCheck = index === 0 && proposed && !proposed.checked && checklistCurrent
        && ["open", "returned"].includes(preparation.status);
      return h("details", { class: "pilot-later pilot-run", open: run === openedRun && !personalAnswer },
        h("summary", {}, result.answers[0]?.organization && result.answers[0].citations.length
          ? "联网整理 · " + result.answers[0].citations[0].title : run.question),
        proposed && h("div", { class: "pilot-evidence" },
          h("p", {}, proposed.label + (proposed.checked ? "，已标记。" : canCheck ? "，可以标记为已准备。"
            : "。可打开当前准备清单核对。")),
          canCheck && actionButton("确认标记已准备", "secondary", "check", proposed.id)),
        result.answers.filter(answer => !proposed || result.answers.length > 1 || answer.citations.length)
          .map(answer => knowledgeReply(answer, result.answers.length > 1, run.id)),
      );
    }),
  );
}

function patientPlanContext({ trackAction = true } = {}) {
  const actor = overview.actor.id;
  const { id, revision } = visit;
  const epoch = accountReadSequence;
  const operation = actionSequence;
  return {
    actor, id, revision,
    current: () => epoch === accountReadSequence && (!trackAction || operation === actionSequence) && overview?.actor.id === actor
      && visit?.id === id && visit.revision === revision && !visit.stopped && !updates?.planEnded && !updates?.planNeedsRefresh,
  };
}

function requirePhoto(file) {
  if (!file) throw new Error("请先选择一张图片。");
  const mime = file.type || (/\.hei[cf]$/i.test(file.name) ? "image/heic" : "");
  if (!["image/jpeg", "image/png", "image/heic", "image/heif"].includes(mime) || file.size > 8 * 1024 ** 2) {
    throw new Error("请选择 8 MB 以内的 JPG、PNG 或 HEIC 图片。");
  }
  return mime;
}

function refreshPhotoPanel() {
  for (const panel of workspace.querySelectorAll("[data-photo-reader]")) {
    panel.dispatchEvent(new Event("photo-review-update"));
  }
}

async function readLocalPhoto(state) {
  const scope = patientPlanContext({ trackAction: false });
  if (!scope.current() || photo !== state || state.reading || state.rotating) return;
  const job = Symbol();
  const current = () => photo === state && state.reading === job && scope.current();
  state.reading = job;
  state.attempted = true;
  state.message = "正在本机取字。";
  refreshPhotoPanel();
  try {
    const reader = browserPhotoReader ??= browserScanner();
    const result = await reader.read(state.file, state.turns);
    if (!current()) return;
    if (state.text.trim()) state.edited = true;
    state.lines = result.text.split(/\r?\n/).map(line => line.trim()).filter(Boolean).slice(0, 100);
    state.selected.clear();
    const found = state.lines.length > 0;
    state.message = found ? (result.uncertain ? "有些文字可能没认清。请对照照片核对。" : "取字完成，可以勾选需要的行。")
      : "这张图片没读出文字。可以换一张，或照原图手填。";
  } catch {
    if (!current()) return;
    closeBrowserPhotoReader();
    state.message = navigator.onLine
      ? "这张图片暂时无法识别。可以重试、换一张，或照原图填写。"
      : "本机识别资源还没就绪。连接恢复后可重试，也可以照原图填写。";
  } finally {
    if (photo === state && state.reading === job) {
      if (!scope.current()) state.message = "取字已经停止。可以重新取字，或对照照片填写。";
      state.reading = undefined;
      refreshPhotoPanel();
    }
  }
}

async function rotateLocalPhoto(state) {
  if (photo !== state || state.rotating) return;
  const scope = patientPlanContext({ trackAction: false });
  if (!scope.current()) return;
  if (state.reading) closeBrowserPhotoReader();
  state.reading = undefined;
  state.rotating = true;
  state.message = "正在旋转照片。";
  refreshPhotoPanel();
  try {
    const turns = (state.turns + 1) % 4;
    const rotated = await rotatedPreview(state.file, turns);
    if (!scope.current() || photo !== state) return;
    URL.revokeObjectURL(photoUrl);
    photoUrl = URL.createObjectURL(rotated);
    state.turns = turns;
    state.lines = [];
    state.selected.clear();
    if (state.text.trim()) state.edited = true;
    state.message = "照片已旋转。可以取字，或对照填写。";
  } catch {
    state.message = "暂时没能旋转照片。可以对照原图填写。";
  } finally {
    state.rotating = false;
    if (scope.current() && photo === state) refreshPhotoPanel();
  }
}

async function readServicePhoto(state, control) {
  const { actor, id, revision, current: samePlan } = patientPlanContext();
  const current = () => photo === state && samePlan();
  if (!current()) return;
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 18000);
  state.recognized = "";
  state.message = "正在取字。也可以对照照片填写。";
  refreshPhotoPanel();
  try {
    const response = await fetch(`/api/visits/${id}/photo/${revision}`, {
      method: "POST", headers: { "Content-Type": state.mime, "X-Continu-Actor": actor }, body: state.file,
      signal: controller.signal,
    });
    const result = await response.json().catch(() => ({}));
    if (!current()) return;
    if (!response.ok) throw errorMessage(response.status, result);
    if (typeof result.text !== "string" || !result.text.trim()) throw errorMessage(502);
    if (state.edited) state.recognized = result.text;
    else state.text = result.text;
    state.message = state.edited ? "取字完成。已保留你填写的文字。"
      : result.uncertain || result.truncated ? "有些文字可能没认清。请对照照片核对。" : "取字完成，请对照照片核对。";
    if (document.activeElement === control || document.activeElement === document.body) {
      workspace.querySelector('textarea[aria-label="核对识别文字"]')?.focus();
    }
  } catch (problem) {
    if (!current()) return;
    if ([401, 404, 409].includes(problem.status)) throw problem;
    state.message = problem.status === 422 ? "这张图片没读出文字。可以换一张，或照原图手填。"
      : "暂时无法取字。可以重试，或照原图手填。";
  } finally {
    window.clearTimeout(timeout);
    if (current()) refreshPhotoPanel();
  }
}

function reviewedPhotoWording(review) {
  const selection = review.value.slice(review.selectionStart, review.selectionEnd).trim();
  return selection || review.value.trim();
}

function insertPhotoWording(question, review) {
  const wording = reviewedPhotoWording(review);
  if (!wording) return review.focus();
  const combined = [question.value.trim(), wording].filter(Boolean).join("\n");
  if (combined.length > question.maxLength) {
    error.textContent = "问题框最多 800 字。请先选出需要查问的一段文字。";
    error.focus();
    return;
  }
  question.value = combined;
  guideDraft = combined;
  question.focus();
}

function localPhotoPanel(question, reportTarget) {
  let currentPhoto, displayedPhotoUrl, recognizedLines;
  const scope = patientPlanContext({ trackAction: false });
  const ortho = !!reportTarget;
  const id = ortho ? "ortho-photo-reader" : "patient-photo-reader";
  const canRecognize = overview.browser_ocr_ready && typeof createImageBitmap === "function" && typeof Worker === "function";
  const canDraftReport = !ortho && "escalated" in visit && !!updates;
  const selectedWording = state => state.lines.filter((_, index) => state.selected.has(index)).join("\n");
  const section = h("details", { class: "pilot-later photo-review", id, "data-photo-reader": "", open: !!photo?.lines && !ortho });
  const picker = h("input", { type: "file", accept: "image/jpeg,image/png,image/heic,image/heif",
    "aria-label": "选择资料图片", hidden: true });
  const choose = button("拍照或选图", "secondary", () => picker.click());
  const rotate = button("顺时针旋转 90°", "secondary", () => { if (photo) void rotateLocalPhoto(photo); });
  const zoom = button("放大照片", "subtle", () => {
    if (!photo) return;
    photo.zoom = !photo.zoom;
    paint();
  });
  const extract = button("识别文字", "secondary", () => { if (photo) void readLocalPhoto(photo); });
  const stop = button("停止取字", "subtle", () => {
    if (!photo?.reading) return;
    closeBrowserPhotoReader();
    photo.reading = undefined;
    photo.message = "已停止取字。可以对照照片填写。";
    refreshPhotoPanel();
    (canRecognize ? extract : entry).focus();
  });
  const remove = button("移除照片", "subtle", () => {
    discardPhoto();
    refreshPhotoPanel();
    choose.focus();
  });
  const picture = h("img", { class: "pilot-photo", alt: "本机待核对的原图" });
  const preview = h("div", { class: "photo-review-preview", role: "region", "aria-label": "照片预览" }, picture);
  const status = h("p", { class: "helper photo-review-status", role: "status", id: ortho ? "ortho-photo-status" : "local-photo-status" });
  const lines = h("div", { class: "photo-review-lines" });
  const lineOptions = h("fieldset", { class: "photo-review-pick" }, h("legend", {}, "勾选需要的文字"), lines);
  const entry = h("textarea", { id: ortho ? "ortho-verify-photo-text" : "verify-photo-text", maxlength: 4000, rows: 4,
    "aria-label": "对照照片填写（核对识别文字）", placeholder: "可勾选上方的行，也可对照照片手填。" });
  const appendLines = button("把勾选的行追加到核对框", "subtle", () => {
    if (!photo?.selected.size) return;
    const next = [entry.value.trim(), selectedWording(photo)].filter(Boolean).join("\n");
    if (next.length > entry.maxLength) {
      status.textContent = "核对框最多可填写 4000 字。请减少选中的行。";
      return;
    }
    photo.text = next;
    photo.selected.clear();
    for (const control of lines.querySelectorAll("input")) control.checked = false;
    refreshPhotoPanel();
    entry.focus();
  });
  const add = button(ortho ? "加入纸面报告摘录" : "加入问题", "primary", () => {
    if (!section.isConnected || !scope.current()) return;
    if (!ortho) return insertPhotoWording(question, entry);
    const wording = reviewedPhotoWording(entry);
    if (wording) reportTarget(wording, status);
  });
  const appendNotice = h("p", { class: "helper", role: "status", tabindex: "-1", hidden: true });
  const addToReport = button("加入近况草稿", "secondary", () => {
    if (busy || !photo || !section.isConnected || !scope.current()) return;
    const wording = reviewedPhotoWording(entry);
    if (wording) attachReviewedNote("照片核对文字\n" + wording, appendNotice, "核对框里的文字还在，可以选一小段再加入。");
  });
  const review = h("div", { class: "photo-review-body", hidden: true },
    preview,
    h("div", { class: "care-actions" }, typeof createImageBitmap === "function" && rotate, zoom, canRecognize && extract, stop, remove),
    status, lineOptions, appendLines,
    h("label", { for: entry.id, class: "field-label" }, "对照照片填写"),
    entry, h("p", { class: "helper" }, "请对照照片核对日期、数字和单位。"),
    h("div", { class: "care-actions" }, add, canDraftReport && addToReport), appendNotice);
  section.append(h("summary", { id: ortho ? "ortho-photo-reader-title" : "photo-reader-title" },
    ortho ? "用照片核对纸面原文" : "拍照取字"),
    h("p", { class: "helper" }, ortho ? "照片留在此设备。可以照图抄录，再把核对过的文字加到本次资料。" : canDraftReport
      ? "照片留在此设备。核对文字后，可以加入问题或近况草稿。"
      : "照片留在此设备。点提问后，问题框里的文字会发给随访服务。"),
    picker, choose, review);

  function paint() {
    const state = photo?.lines ? photo : null;
    review.hidden = !state;
    choose.textContent = state ? "换一张照片" : "拍照或选图";
    if (!state) {
      displayedPhotoUrl = currentPhoto = recognizedLines = undefined;
      picture.removeAttribute("src");
      picture.remove();
      lines.replaceChildren();
      entry.value = "";
      appendNotice.hidden = true;
      return;
    }
    if (displayedPhotoUrl !== photoUrl) {
      picture.src = displayedPhotoUrl = photoUrl;
    }
    if (picture.parentNode !== preview) preview.append(picture);
    preview.classList.toggle("photo-review-zoom", !!state.zoom);
    preview.tabIndex = state.zoom ? 0 : -1;
    zoom.textContent = state.zoom ? "还原照片大小" : "放大照片";
    zoom.setAttribute("aria-pressed", String(!!state.zoom));
    rotate.disabled = !!state.rotating;
    extract.disabled = !!state.reading || !!state.rotating;
    extract.textContent = state.attempted ? "重新取字" : "识别文字";
    stop.hidden = !state.reading;
    if (status.textContent !== state.message) status.textContent = state.message;
    if (currentPhoto !== state || recognizedLines !== state.lines) {
      lines.replaceChildren(...state.lines.map((line, index) => {
        const box = h("input", { type: "checkbox", checked: state.selected.has(index) });
        box.addEventListener("change", () => {
          if (photo !== state) return;
          if (box.checked) state.selected.add(index);
          else state.selected.delete(index);
          if (!state.edited) state.text = selectedWording(state);
          refreshPhotoPanel();
        });
        return h("label", {}, box, h("span", {}, line));
      }));
      currentPhoto = state;
      recognizedLines = state.lines;
    }
    lineOptions.hidden = !state.lines.length;
    appendLines.hidden = !state.edited || !state.selected.size;
    if (entry.value !== state.text) entry.value = state.text;
    addToReport.disabled = add.disabled = !state.text.trim();
  }
  picker.addEventListener("change", () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file || !section.isConnected || !scope.current()) return;
    try {
      requirePhoto(file);
    } catch (problem) {
      error.textContent = problem.message;
      error.focus();
      return;
    }
    if (photo?.reading) closeBrowserPhotoReader();
    clearPhoto();
    photoUrl = URL.createObjectURL(file);
    photo = { file, turns: 0, lines: [], selected: new Set(), text: "",
      message: "先核对照片方向，再取字或手填。" };
    refreshPhotoPanel();
    (canRecognize ? extract : entry).focus();
  });
  entry.addEventListener("input", () => {
    if (!photo) return;
    photo.text = entry.value;
    photo.edited = true;
    appendLines.hidden = !photo.selected.size;
    appendNotice.hidden = true;
    addToReport.disabled = add.disabled = !entry.value.trim();
    for (const other of workspace.querySelectorAll("[data-photo-reader]")) {
      if (other !== section) other.dispatchEvent(new Event("photo-review-update"));
    }
  });
  section.addEventListener("photo-review-update", paint);
  paint();
  return section;
}

function photoPanel(question) {
  const scope = patientPlanContext({ trackAction: false });
  const picker = h("input", {
    type: "file", accept: "image/jpeg,image/png,image/heic,image/heif", "aria-label": "选择资料图片",
  });
  const text = h("textarea", { maxlength: 4000, rows: 4, "aria-label": "核对识别文字" });
  const preview = h("div", { class: "photo-review-preview" });
  const status = h("p", { class: "helper", role: "status" });
  const recognizedText = h("p", { class: "record-text" });
  const recognized = h("details", { class: "pilot-later", hidden: true },
    h("summary", {}, "查看识别文字"), recognizedText);
  const insert = button("把核对文字带到问题框", "secondary", () => insertPhotoWording(question, text));
  const resultPanel = h("div", {}, preview, status,
    h("p", { class: "helper" }, "请核对原图中的日期、数字和单位。"),
    text, insert, recognized);
  const extract = button("识别并核对", "subtle", control => {
    if (photo?.mime && scope.current()) void run(control, () => readServicePhoto(photo, control));
  }, { disabled: !photo?.mime });
  const section = h("details", { class: "pilot-later", id: "patient-photo-reader", "data-photo-reader": "", open: !!photo?.mime },
    h("summary", { id: "photo-reader-title" }, "照片转文字"),
    h("p", { class: "helper" }, "可以由当前随访服务识别，也可以对照照片填写。"), picker, extract, resultPanel);

  let displayedPhotoUrl;
  function paint() {
    const state = photo?.mime ? photo : null;
    const url = state && photoUrl;
    resultPanel.hidden = !state;
    if (displayedPhotoUrl !== url) {
      displayedPhotoUrl = url;
      preview.replaceChildren(...(url
        ? [h("img", { class: "pilot-photo", src: url, alt: "本机待核对的原图" })] : []));
    }
    if (!busy) extract.disabled = !state;
    const message = state?.message || "";
    if (status.textContent !== message) status.textContent = message;
    const wording = state?.text || "";
    if (text.value !== wording) text.value = wording;
    insert.disabled = !wording.trim();
    recognized.hidden = !state?.recognized;
    if (recognized.hidden) recognized.open = false;
    const generated = state?.recognized || "";
    if (recognizedText.textContent !== generated) recognizedText.textContent = generated;
  }
  picker.addEventListener("change", () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file || !section.isConnected || !scope.current()) return;
    let mime;
    try {
      mime = requirePhoto(file);
    } catch (problem) {
      error.textContent = problem.message;
      error.focus();
      return;
    }
    discardPhoto();
    photoUrl = URL.createObjectURL(file);
    photo = { file, mime, text: "", message: "可以先取字，也可以对照照片填写。" };
    refreshPhotoPanel();
  });
  text.addEventListener("input", () => {
    if (!photo?.mime) return;
    photo.text = text.value;
    photo.edited = true;
    insert.disabled = !text.value.trim();
  });
  section.addEventListener("photo-review-update", paint);
  paint();
  return section;
}

function paperComparisonResult(result) {
  const info = {
    matching: "已填写的项目相符。",
    different: "纸面与当前安排有差别，请在出发前联系随访科室核对。",
    incomplete: "当前安排有项目暂时查不到，可联系随访科室确认。",
    unavailable: "当前复诊安排暂时无法核对。请保留纸面，并在出发前联系随访科室确认。",
  };
  const names = { day: "复诊日期", time: "报到时间", place: "到诊地点" };
  const source = result.source === "hospital" ? "院内已核对" : "医护签署的计划";
  return h("div", {},
    h("p", { class: result.state === "different" ? "paper-difference" : "" }, info[result.state]),
    result.fields.map(item => h("section", { class: "paper-field-result" },
      h("strong", {}, names[item.name] + (item.state === "different" ? "有差别" : "")),
      h("dl", { class: "paper-value-pair" },
        h("div", {}, h("dt", {}, "照纸填写"), h("dd", {}, item.paper)),
        item.authority && h("div", {}, h("dt", {}, source), h("dd", {}, item.authority))))),
    result.state !== "matching" &&
      h("a", { href: "#followup-contact", class: "source-link" }, "联系随访科室"));
}

function paperCheckPanel() {
  const state = paperCheck ??= { open: false, fields: {} };
  const output = h("div", { id: "paper-comparison-result", role: "status", tabindex: "-1", hidden: true });
  const paint = (problem = "") => {
    const content = problem ? h("p", {}, problem) : state.result && paperComparisonResult(state.result);
    if (content) output.replaceChildren(content);
    else output.replaceChildren();
    output.hidden = !problem && !state.result;
  };
  const form = formNode([
    field("day", "纸面复诊日期", state.fields.day, { id: "paper-day", type: "date", required: false, autocomplete: "off" }),
    field("time", "纸面报到时间", state.fields.time, { id: "paper-time", type: "time", required: false, autocomplete: "off" }),
    field("place", "纸面到诊地点", state.fields.place, { id: "paper-place", maxlength: 160, required: false, autocomplete: "off" }),
  ], "核对填写的项目", async values => {
    const scope = patientPlanContext();
    const before = document.activeElement;
    state.result = undefined;
    paint("正在核对当前安排…");
    try {
      const result = await request(endpoint("compare-paper"), { ...values, revision: String(scope.revision) });
      if (!scope.current() || paperCheck !== state || !output.isConnected) return;
      if (!Array.isArray(result?.fields)) throw errorMessage(0);
      state.result = result;
      markAppointmentUnverified(result.appointment_status);
      if (result.verified_plan && !visit.slot) restoreVerifiedAppointment(result);
      else if (result.appointment_status) refreshPatientPlanActions();
      paint();
    } catch (problem) {
      if (!scope.current() || paperCheck !== state || !output.isConnected) return;
      if (problem.status === 409) {
        if (await loadVisit(scope.id, { preserve: true })) {
          const fresh = workspace.querySelector("#paper-appointment-check");
          if (fresh) {
            const notice = fresh.querySelector("#paper-comparison-result");
            notice.replaceChildren(h("p", {}, "安排刚更新。可以用原来填写的纸面内容再次核对。"));
            notice.hidden = false;
            fresh.querySelector("summary").focus();
          } else workspace.querySelector("#visit-title")?.focus();
        }
        return;
      }
      if ([401, 403, 404].includes(problem.status)) throw problem;
      state.result = undefined;
      paint(problem.status === 400 ? problem.message : "暂时无法连接。填写的纸面内容还在，可再次核对。");
    }
    if ([before, document.body].includes(document.activeElement)) output.focus();
  });
  form.addEventListener("input", () => {
    state.fields = Object.fromEntries(new FormData(form));
    state.result = undefined;
    paint();
  });
  const panel = h("details", { id: "paper-appointment-check", class: "pilot-later", open: state.open },
    h("summary", {}, "核对纸面安排"),
    h("p", { class: "helper" }, "照纸填写看清的项目。至少填一项，再核对当前安排。"),
    form, output);
  panel.addEventListener("toggle", () => { if (panel.isConnected) state.open = panel.open; });
  paint();
  return panel;
}

function withoutHospitalAppointmentAnswers(answer) {
  if (!answer?.replies) return answer?.hospital_appointment ? null : answer;
  const available = answer.replies.filter(reply => !reply.hospital_appointment);
  if (available.length === answer.replies.length) return answer;
  return available.length ? { ...answer, replies: available } : null;
}

function markAppointmentUnverified(status) {
  if (status !== "changed" && status !== "unavailable") return;
  Object.assign(visit, { appointment_status: status, slot: undefined, appointment: undefined,
    instruction: undefined, checked_at: undefined });
  refreshRebookingAuthority();
  refreshReplyTaskAppointmentAuthority();
  for (const section of workspace.querySelectorAll("[data-followup-slot]")) section.hidden = true;
  const label = workspace.querySelector("#followup-appointment-source");
  if (label) label.textContent = appointmentSource();
  const available = withoutHospitalAppointmentAnswers(personalAnswer);
  if (available !== personalAnswer) {
    personalAnswer = available;
    for (const stale of workspace.querySelectorAll("#personal-answer [data-hospital-appointment]")) {
      if (stale.contains(document.activeElement)) workspace.querySelector("#guide-title")?.focus();
      stale.remove();
    }
    if (!personalAnswer) workspace.querySelector("#personal-answer")?.remove();
  }
}

function refreshReplyTaskAppointmentAuthority() {
  for (const panel of workspace.querySelectorAll("[data-patient-reply-task]")) {
    panel.dispatchEvent(new Event("appointmentauthority"));
  }
}

function appointmentVerificationText(status) {
  if (status === "checking") return "正在核对院内预约。你可以先报近况或联系随访科室。";
  if (status === "changed") return "医院安排有变化，请联系随访科室确认后再出发。";
  return "现在无法核对医院预约。请在出发前联系随访科室。";
}

function anchorPatientEditor() {
  const editor = document.activeElement;
  if (!editor?.matches("#patient-checkin-form textarea, #guide-question, #patient-question-actions textarea, " +
      ".checkin-reply-followup textarea, #verify-photo-text, #suggested-callback-time, " +
      "[data-home-measurement] input, [data-home-measurement] select")) return;
  const box = editor.getBoundingClientRect();
  const top = window.visualViewport?.offsetTop || 0;
  const bottom = top + (window.visualViewport?.height || window.innerHeight);
  if (box.bottom <= top || box.top >= bottom) return;
  return () => {
    if (editor !== document.activeElement || !editor.isConnected) return;
    const offset = editor.getBoundingClientRect().top - box.top;
    if (Math.abs(offset) >= 1) window.scrollBy(0, offset);
  };
}

async function verifyOpeningAppointment(state) {
  const epoch = accountReadSequence;
  const current = () => epoch === accountReadSequence && visit === state && state.appointment_status === "checking"
    && !state.stopped && !updates?.planNeedsRefresh && !updates?.planEnded;
  let result;
  let problem;
  try {
    result = await readVerifiedAppointment(state);
  } catch (error) {
    problem = error;
  }
  if (!current()) return;
  const queued = openingPlanQuestion?.visit === state ? openingPlanQuestion : undefined;
  if (queued) openingPlanQuestion = undefined;
  if (problem?.status === 401 || problem?.status === 403 || problem?.status === 404) {
    await handleConflict(problem);
    return;
  }
  if (result?.id === state.id && result.revision === state.revision && result.appointment_status === "current"
      && result.verified_plan?.slot?.day) {
    const restoreEditor = anchorPatientEditor();
    state.checked_at = result.checked_at;
    restoreVerifiedAppointment({ source: "hospital", verified_plan: result.verified_plan });
    restoreEditor?.();
    if (queued) window.setTimeout(() => {
      if (busy || queued.action !== actionSequence || visit !== state || state.stopped
          || state.appointment_status !== "current" || updates?.planNeedsRefresh || updates?.planEnded
          || document.activeElement.matches("textarea, input, select")) return;
      const control = [...workspace.querySelectorAll(".quick-questions button")].find(node => node.textContent === queued.question)
        || workspace.querySelector("#guide-ask-local");
      if (control) void run(control, () => lookup("local", queued.question));
    }, 0);
    return;
  }
  const status = result?.appointment_status === "changed" || problem?.status === 409 ? "changed" : "unavailable";
  markAppointmentUnverified(status);
  const notice = workspace.querySelector("#appointment-verification-notice");
  if (notice) notice.textContent = appointmentVerificationText(status);
  const title = workspace.querySelector("#visit-title");
  if (title) title.textContent = "复诊安排待核对";
}

function appointmentSource() {
  if (updates?.planEnded) return "本次随访已结束";
  if (updates?.planNeedsRefresh || visit.appointment_status === "changed") return "安排有更新，待核对";
  if (visit.appointment_status === "unavailable") return "暂时无法核对";
  if (visit.appointment_status === "current") return "已核对院内预约";
  if (!visit.slot?.day) return "复诊日期待核对";
  if (!visit.slot.time && !visit.slot.place) return "复诊日期已确认";
  if (!visit.slot.time) return "报到时间待核对";
  if (!visit.slot.place) return "到诊地点待核对";
  return "医护已确认";
}

function readVerifiedAppointment({ id, revision }) {
  return request("/api/visits/" + id + "/appointment?revision=" + revision);
}

function validTravelPlace(place) {
  return typeof place === "string" && place.trim() && place.length <= 240
    && !/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u.test(place);
}

function completeTravelSlot(slot) {
  return slot && /^\d{4}-\d{2}-\d{2}$/.test(slot.day || "") && Number.isFinite(Date.parse(slot.day + "T12:00:00+08:00"))
    && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(slot.time || "") && validTravelPlace(slot.place);
}

function appointmentTravelActions() {
  if (!["current", "staff"].includes(visit.appointment_status) || !validTravelPlace(visit.slot?.place)) return [];
  const place = visit.slot.place;
  const attributes = { "data-followup-slot": "", hidden: !!updates?.planNeedsRefresh };
  const manualPlace = h("input", { readonly: true, hidden: true, "aria-label": "已核对的到诊地点" });
  const manualField = h("div", { class: "appointment-manual-copy", ...attributes }, manualPlace);
  function travelAction(label, id, statusId, action) {
    const output = h("p", { id: statusId, class: "helper appointment-action-status", role: "status", tabindex: "-1" });
    const control = button(label, "subtle", control => {
      if (!busy && !control.disabled) void perform(control, output, action);
    }, { id, ...attributes });
    return [control, output];
  }
  async function perform(control, output, action) {
    const copy = action === "复制";
    const scope = patientPlanContext();
    const initial = visit;
    const current = () => scope.current() && visit === initial && control.isConnected && !control.hidden;
    if (!current()) return;
    control.disabled = true;
    manualPlace.hidden = true;
    manualPlace.value = "";
    output.textContent = "正在核对当前安排…";

    function unable(message, state) {
      const restoreEditor = anchorPatientEditor();
      const focus = document.activeElement === control || document.activeElement === document.body;
      if (state) markAppointmentUnverified(state);
      output.textContent = message + "本次没有" + action + "。";
      if (focus && state) output.focus({ preventScroll: true });
      restoreEditor?.();
    }
    async function verify() {
      const result = await readVerifiedAppointment(scope);
      if (result?.id !== scope.id || result.revision !== scope.revision) {
        return { message: "安排需要重新核对。", state: "changed" };
      }
      const authority = result.appointment_status;
      if (authority === "changed" || authority === "unavailable") {
        return { message: authority === "changed" ? "医院安排有变化，请先更新计划。" : "暂时无法核对医院预约。",
          state: authority };
      }
      const slot = authority === "current" ? result.verified_plan?.slot : authority === "staff" ? result.signed_slot : null;
      const checked = Date.parse(result.checked_at || "");
      if (authority !== initial.appointment_status || !Number.isFinite(checked)
          || (copy ? !validTravelPlace(slot?.place) || slot.place !== place : !completeTravelSlot(slot))) {
        return { message: "当前安排缺少可核对的到院信息。", state: "changed" };
      }
      return { slot, authority, checked };
    }
    const verified = verify();
    let written;
    if (copy && navigator.clipboard?.write && typeof ClipboardItem === "function") {
      // Safari requires starting a clipboard write in the click. Resolve its content only after the source check.
      const data = verified.then(({ slot }) => {
        if (!slot || !current()) throw new Error();
        return new Blob([slot.place], { type: "text/plain" });
      });
      data.catch(() => {});
      try {
        written = navigator.clipboard.write([new ClipboardItem({ "text/plain": data })]).then(() => true, () => false);
      } catch {
        written = Promise.resolve(false);
      }
    }
    try {
      const { slot, authority, checked, message, state } = await verified;
      if (!current()) return;
      if (message) {
        unable(message, state);
        return;
      }
      if (copy) {
        const copied = written && await written;
        if (!current()) return;
        if (copied) {
          output.textContent = "已复制到诊地点。";
        } else {
          manualPlace.value = slot.place;
          manualPlace.hidden = false;
          if ([control, document.body].includes(document.activeElement)) {
            manualPlace.focus();
            manualPlace.select();
          }
          output.textContent = "可以手动复制已核对的地点。";
        }
        return;
      }
      const localChecked = new Date(checked).toLocaleString("sv-SE", {
        timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short",
      });
      const file = ["复诊到院信息", "", "日期　" + slot.day, "报到时间　" + slot.time + "（上海时间）",
        "到诊地点　" + slot.place, "核对时间　" + localChecked + "（上海时间）",
        "依据　" + (authority === "current" ? "医院预约" : "医护已确认的安排"), "",
        "出发前请重新核对最新安排。", ""].join("\n");
      const url = URL.createObjectURL(new Blob([file], { type: "text/plain;charset=utf-8" }));
      const link = h("a", { href: url, download: "复诊到院信息.txt", hidden: true });
      document.body.append(link);
      try {
        link.click();
      } finally {
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
      }
      output.textContent = "已准备好下载。可以在设备的下载记录中打开。";
    } catch (problem) {
      if (!current()) return;
      if ([401, 404].includes(problem.status)) {
        await handleConflict(problem);
        return;
      }
      if (problem.status === 403) {
        unable("当前无法核对这份预约，请更新计划或联系随访科室。", "unavailable");
        return;
      }
      if (problem.status === 409) {
        unable("随访安排已更新，请先更新计划。", "changed");
        return;
      }
      unable("连接暂时中断。恢复后请更新计划。", "unavailable");
    } finally {
      if (control.isConnected) control.disabled = false;
    }
  }
  const [copy, copyStatus] = travelAction("复制到诊地点", "copy-appointment-place", "appointment-copy-status", "复制");
  const [download, downloadStatus] = completeTravelSlot(visit.slot)
    ? travelAction("下载到院信息", "save-appointment-details", "appointment-download-status", "下载") : [];
  return [copy, download, copyStatus, manualField, downloadStatus];
}

function observeDisplayedPlanDate() {
  planDateObserver?.disconnect();
  const proof = visit?.plan_display_proof;
  if (overview?.actor.role !== "patient" || document.hidden || !proof || !window.IntersectionObserver
      || patientHistoryReceipts.has(patientHistoryReceiptKey("appointment"))) return;
  const date = workspace.querySelector("#followup-current-appointment [data-appointment='day'] time");
  if (!date) return;
  const scope = patientPlanContext({ trackAction: false });
  const observer = new IntersectionObserver(([entry]) => {
    if (!entry?.isIntersecting || entry.intersectionRatio < 1 || document.hidden || !date.isConnected
        || !scope.current() || date.closest("[hidden]")) return;
    observer.disconnect();
    queuePatientHistoryReceipt("appointment", proof);
  }, { threshold: 1 });
  planDateObserver = observer;
  observer.observe(date);
}

function patientPlanHistory() {
  const scope = patientPlanContext({ trackAction: false });
  const content = h("div", { id: "patient-plan-history-content", hidden: true });
  const heading = h("h3", { id: "patient-plan-history-title", tabindex: "-1" }, "此前显示的复诊日期");
  const status = h("p", { class: "helper", role: "status" });
  const entries = h("ol", { class: "patient-plan-history-list" });
  const prompt = h("p", { class: "helper" },
    "这里仅列出这个患者入口曾显示的最近 5 个旧版。出行前请核对本次复诊安排。");
  const current = button("返回本次复诊", "subtle", () => {
    close();
    const title = workspace.querySelector("#current-appointment-title, #visit-title");
    (title || open).focus();
  });
  const open = button("查看此前签发的日期", "subtle", async control => {
    if (!content.hidden || !scope.current()) return;
    const attempt = ++requestSequence;
    const active = () => attempt === requestSequence && scope.current() && panel.isConnected;
    content.hidden = false;
    control.hidden = true;
    control.setAttribute("aria-expanded", "true");
    status.textContent = "正在读取此前显示的日期…";
    heading.focus();
    try {
      const result = await request("/api/visits/" + scope.id + "/plan-history?revision=" + scope.revision,
        undefined, {}, followupRequestTimeoutMs);
      if (!active()) return;
      status.textContent = result.entries.length ? "" : "这个入口暂无可核对的既往日期记录。";
      entries.replaceChildren(...result.entries.map(row =>
        h("li", {}, h("strong", {}, "原随访计划第 " + row.revision + " 版"),
        h("p", {}, "当时签发的复诊日期 ", h("time", { datetime: row.appointment }, row.appointment)),
        h("p", { class: "helper" }, "签发时间（上海时间） ",
          h("time", { datetime: row.published_at }, planHistorySigningTime.format(new Date(row.published_at)))),
        h("p", { class: "helper" }, "来源 " + (row.source === "hospital" ? "院内预约核对" : "本地录入")))));
    } catch (problem) {
      if (!active()) return;
      if (problem.status === 401) {
        await handleConflict(problem);
        return;
      }
      status.textContent = problem.status === 409 ? "随访安排已更新。请更新计划后再查看。"
        : "暂时读不到既往日期。返回本次复诊后，可以重新打开。";
    }
  }, { "aria-controls": content.id, "aria-expanded": "false" });
  const panel = h("section", { class: "panel patient-plan-history", id: "patient-plan-history", hidden: !!updates?.planNeedsRefresh },
    open, content);
  let requestSequence = 0;
  content.append(heading, prompt, status, entries, current);
  function close() {
    requestSequence++;
    content.hidden = true;
    entries.replaceChildren();
    status.textContent = "";
    open.setAttribute("aria-expanded", "false");
    open.hidden = false;
  }
  panel.addEventListener("plan-history-close", close);
  return panel;
}

function appointmentPanel(isPatient, enrolled, ended) {
  return visit.slot && h("section", { class: "panel patient-appointment", "aria-label": "本次复诊安排" },
      h("div", { class: "care-detail-heading" }, h("h2", isPatient ? { id: "current-appointment-title", tabindex: "-1" } : {},
        icon("calendar"), "本次复诊"),
        h("span", { class: "appointment-source", id: "followup-appointment-source" }, appointmentSource())),
      slotDetails(visit.slot, true, { "data-followup-slot": "", hidden: !!updates?.planNeedsRefresh }),
      isPatient && [
        (!ended || enrolled) && h("div", { class: "care-actions appointment-actions" },
          enrolled && reportEntryLink(ended ? "查看近况记录" : "报个近况", "secondary", { "data-followup-record-link": "报个近况" }),
          !ended && h("a", { href: "#guide-title", class: "secondary", "data-active-followup": "" },
            icon("chat"), enrolled ? "问病症或准备事项" : "问这次复诊")),
        h("div", { class: "care-actions appointment-utilities" },
          visit.telephone ? h("a", { href: "tel:" + visit.telephone, class: "source-link", "data-followup-phone": "",
            hidden: !!updates?.planVersionChanged }, "拨打随访电话")
            : h("a", { href: "#followup-contact", class: "source-link" }, "联系随访人员"),
          !ended && appointmentTravelActions()),
      ]);
}

function preparedInstruction(isPatient) {
  return visit.instruction && h("div", {
    class: "patient-instruction", "data-followup-slot": isPatient ? "" : null,
    hidden: isPatient && !!updates?.planNeedsRefresh,
  }, h("p", {}, visit.instruction),
    h("details", { class: "pilot-later" }, h("summary", {}, "查看这份说明的出处"),
      h("p", {}, visit.provenance + " · 第 " + visit.revision + " 版")));
}

function refreshPatientPlanActions() {
  const panel = workspace.querySelector("#patient-question-actions");
  if (!panel) return;
  const update = () => {
    if (!panel.isConnected) return;
    const current = document.activeElement;
    const focused = panel.contains(current);
    if (focused && current.matches("textarea, input, select")) {
      current.addEventListener("blur", () => queueMicrotask(update), { once: true });
      return;
    }
    panel.replaceChildren(...h("div", {}, patientQuestionActions()).childNodes);
    if (focused) panel.querySelector("button, a")?.focus({ preventScroll: true });
  };
  update();
}

function restoreVerifiedAppointment(result) {
  const verified = result.verified_plan;
  Object.assign(visit, verified, { appointment: verified.slot.day,
    appointment_status: result.source === "hospital" ? "current" : "staff" });
  const header = workspace.querySelector("#followup-appointment-header");
  header?.querySelector("#followup-current-appointment")?.replaceChildren(appointmentPanel(true, "escalated" in visit, false));
  observeDisplayedPlanDate();
  const shortcuts = workspace.querySelector(".patient-shortcuts");
  const shortcut = shortcuts?.contains(document.activeElement) && document.activeElement.getAttribute("href");
  shortcuts?.remove();
  if (shortcut) [...(header?.querySelectorAll("a") || [])].find(link => link.getAttribute("href") === shortcut)
    ?.focus({ preventScroll: true });
  const previousNotice = workspace.querySelector("#appointment-verification-notice");
  if (previousNotice) {
    previousNotice.remove();
    const title = workspace.querySelector("#visit-title");
    if (title) title.textContent = visit.task.title;
  }
  const instruction = preparedInstruction(true);
  const prior = workspace.querySelector(".patient-instruction");
  if (prior) prior.remove();
  if (instruction) workspace.querySelector("#question-history")?.before(instruction);
  refreshPatientPlanActions();
  refreshRebookingAuthority();
  refreshReplyTaskAppointmentAuthority();
}

function orthopedicPrevisitPanel(isPatient) {
  const { id, revision, reply_draft_scope: assignment } = visit;
  const { id: actor, role } = overview.actor;
  if (!isPatient && role !== "doctor") return null;

  const epoch = accountReadSequence;
  const scope = JSON.stringify(isPatient ? [epoch, actor, role, id] : [epoch, actor, role, id, revision, assignment]);
  const retained = orthopedicPrevisitPanel.retained?.scope === scope
    ? orthopedicPrevisitPanel.retained : { scope, attempts: new Map() };
  orthopedicPrevisitPanel.retained = retained;
  const base = endpoint("previsit");
  const heading = isPatient ? "预问诊" : "预问诊与接诊";
  const summary = h("summary", {}, (visit.previsit_specialty || "") + heading);
  const feedback = h("p", { class: "helper", role: "status", tabindex: "-1" });
  const correction = h("a", { class: "source-link", hidden: true }, "去填写这一项");
  const content = h("div", {});
  correction.addEventListener("click", event => {
    const target = content.querySelector(correction.hash);
    if (!target) return;
    event.preventDefault();
    event.stopPropagation();
    target.closest(".pilot-field").scrollIntoView({ block: "center" });
    target.focus({ preventScroll: true });
  });
  const refresh = button("重新读取本次记录", "subtle", control => run(control, () => read(true)));
  const panel = h("details", { class: "panel pilot-later previsit-panel", id: "orthopedic-previsit", open: retained.open },
    summary, content, feedback, correction, h("div", { class: "care-actions" }, refresh));
  const active = () => panel.isConnected && visit?.id === id && visit.revision === revision
    && visit.reply_draft_scope === assignment && overview?.actor.id === actor && overview.actor.role === role
    && epoch === accountReadSequence && orthopedicPrevisitPanel.retained === retained;
  const dateCopy = value => value || "日期待核对";
  const patientFields = [
    ["reason", "这次复诊最想解决什么？", 320],
    ["changes", "最近有什么变化？", 800],
    ["daily", "日常活动有什么变化？", 400],
    ["questions", "想问医生的问题（选填）", 500],
  ];
  const paperFields = ["paper_title", "paper_date", "paper_text"];
  let state, refreshSuggestions, resumeField, reading = false, resumeRequested = false;

  function showNotice(value) {
    content.querySelector("#ortho-previsit-urgent")?.remove();
    if (!isPatient || !value) return;
    const notice = urgentBox(value);
    notice.id = "ortho-previsit-urgent";
    notice.setAttribute("role", "alert");
    content.prepend(notice);
  }

  function show(message, focus = false) {
    if (!active()) return;
    feedback.textContent = message;
    correction.hidden = true;
    const notice = content.querySelector("#ortho-previsit-urgent");
    if (notice && retained.receipt) {
      notice.scrollIntoView({ block: "center" });
      notice.focus({ preventScroll: true });
    } else if (focus) feedback.focus();
  }

  function handle(problem) {
    if (!active()) return;
    if (problem.status === 401) throw problem;
    show(problem.status ? problem.message : "暂时无法连接。本页填写仍在，可重新读取或重试。",
      !isPatient || !visitEditorFocused());
  }

  function textField(name, label, value, maxlength, options = {}) {
    return field(name, label, value || "", {
      id: "ortho-previsit-" + name, tag: "textarea", rows: 3, maxlength, required: false, ...options });
  }

  function valuesOf(form) {
    return Object.fromEntries(new FormData(form));
  }

  async function sendOnce(operation, payload) {
    const fingerprint = JSON.stringify(payload);
    let attempt = retained.attempts.get(operation);
    if (attempt?.fingerprint !== fingerprint) {
      attempt = { fingerprint, id: crypto.randomUUID() };
      retained.attempts.set(operation, attempt);
    }
    const result = await request(base + "/" + operation, { ...payload, request_id: attempt.id }, {}, 12000);
    if (retained.attempts.get(operation) === attempt) retained.attempts.delete(operation);
    return result;
  }

  async function read(focus = false) {
    if (!active() || reading) return;
    reading = true;
    show("正在读取本次" + (visit.previsit_specialty || "") + "记录…");
    try {
      const current = await request(base, undefined, {}, 12000);
      if (!active()) return;
      const editor = isPatient && visitEditorFocused() ? document.activeElement : null;
      if (String(current.revision) !== String(revision)) {
        show("复诊安排已更新。请更新计划后再打开本次记录。", focus && !editor);
        return;
      }
      const draft = retained.draft;
      if (draft && (draft.round !== current.round || (isPatient && draft.chart !== current.chart))) {
        if (isPatient && draft.chart === current.chart) {
          (retained.oldDrafts ??= new Map()).set(draft.round, draft);
        }
        delete retained.draft;
      }
      for (const [round, original] of retained.oldDrafts || []) {
        if (original.chart !== current.chart) retained.oldDrafts.delete(round);
      }
      const changed = retained.draft && retained.draft.version !== current.version;
      const unchanged = isPatient && JSON.stringify(state) === JSON.stringify(current);
      const sameForm = isPatient && state?.round === current.round && state.chart === current.chart && current.can_edit;
      if (!unchanged) {
        const selection = sameForm && editor && content.contains(editor) && editor.id
          ? [editor.selectionStart, editor.selectionEnd, editor.selectionDirection] : null;
        state = current;
        visit.previsit_specialty = state.profile?.label || "";
        paint();
        const restored = selection && content.querySelector("#" + editor.id);
        if (restored) {
          restored.focus({ preventScroll: true });
          if (selection[0] != null) restored.setSelectionRange(...selection);
        }
      }
      const focusFeedback = focus && !(editor && visitEditorFocused());
      if (retained.saved) {
        show(retained.saved, focusFeedback);
        delete retained.receipt;
        delete retained.saved;
      } else if (changed) {
        show("服务中的记录已有更新。此处保留了你的填写，请重新核对后提交。", focusFeedback);
      } else {
        show(focus ? "已读取本次" + visit.previsit_specialty + "记录。" : "", focusFeedback);
      }
      if (resumeRequested && panel.open && document.activeElement === summary) {
        const notice = content.querySelector("#ortho-previsit-urgent");
        const field = !changed && current.stage === "draft" && current.can_edit && resumeField?.();
        const target = notice || field || (changed ? feedback : summary);
        (target.closest(".pilot-field") || target).scrollIntoView({ block: "center" });
        target.focus({ preventScroll: true });
      }
    } catch (problem) {
      if (retained.receipt && active()) {
        if (problem.status === 401) throw problem;
        show("操作已保存。暂时无法读取最新记录，请点「重新读取本次记录」。", true);
      } else {
        handle(problem);
      }
    } finally {
      resumeRequested = false;
      reading = false;
    }
  }

  async function write(operation, fields, message) {
    if (!active() || !state) return;
    if (reading || retained.receipt) {
      show("请先读到最新记录，再继续操作。", true);
      return;
    }
    const payload = {
      revision: String(state.revision), version: String(state.version), round: state.round || "", ...fields,
      ...(!isPatient && { assignment: assignment || "" }),
    };
    show("正在保存本次操作…");
    try {
      const receipt = await sendOnce(operation, payload);
      if (!active()) return;
      delete retained.draft;
      retained.receipt = true;
      retained.saved = message;
      showNotice(receipt.notice);
      if (isPatient) {
        clearPreparationReview();
        lastCadencePoll = ++cadencePollSequence;
        if (operation === "submit" && updates?.cadence?.next_action?.previsit_round === state.round) {
          refreshTodayAction(null);
        }
      }
      if (active()) await read(true);
      if (isPatient && active()) window.setTimeout(() => { if (active()) void pollCadence(); }, 0);
    } catch (problem) {
      handle(problem);
    }
  }

  function continuityControls() {
    const status = h("p", { class: "helper", role: "status" });
    const controls = h("div", {});
    const section = h("details", { class: "pilot-later", id: "ortho-continuity" },
      h("summary", {}, "接续原病历"), status, controls);
    const current = () => active() && section.isConnected;
    const confirm = label => h("label", { class: "hospital-reference-confirm" },
      h("input", { type: "checkbox", name: "confirmed", value: "1", required: true }), label);
    async function update(operation, values) {
      if (!current()) return;
      try {
        const result = await sendOnce(operation, { ...values, round: state.round, revision: String(state.revision), assignment });
        if (!current()) return;
        retained.saved = result.summary;
        retained.continuityOpen = true;
        await read(true);
      } catch (problem) {
        if (!current()) return;
        if (problem.status === 401) throw problem;
        status.textContent = problem.status ? problem.message
          : "暂时无法收到回执。可重新读取接续状态，或按原内容重试。";
      }
    }
    async function load(priorRef = "") {
      if (!current()) return;
      status.textContent = "正在查找可接续的原病历…";
      try {
        const suffix = "?round=" + encodeURIComponent(state.round) + (priorRef ? "&prior=" + encodeURIComponent(priorRef) : "");
        const view = await request(base + "/continuity" + suffix, undefined, {}, 12000);
        if (!current()) return;
        status.textContent = view.summary;
        if (view.link) {
          controls.replaceChildren(formNode(
            confirm("确认停止在本次随访显示来自这条接续的历史"),
            "撤销接续", fields => update("unlink", { ...fields, link: view.link })));
          return;
        }
        const candidates = new Map(view.candidates.map(item => [item.visit, item]));
        const choices = selector("prior", "原院内随访", [...candidates.values()].map(item =>
          [item.visit, [dateCopy(item.appointment), item.author, item.visit.slice(0, 8)].join(" · ")]),
        { id: "ortho-prior-choice" });
        const paper = field("handoff", "患者原随访接续码", "",
          { id: "ortho-handoff", maxlength: 65, autocomplete: "off" });
        const selectPrior = candidates.size && formNode([
          choices, confirm("已核对是同一位患者，并确认这份原随访与本次接诊相关"),
        ], "确认院内接续", values => {
          const prior = candidates.get(values.prior);
          if (prior) return update("link", { prior: prior.visit, basis: prior.basis, confirmed: values.confirmed });
        });
        const paperForm = formNode([
          h("p", { class: "helper" }, "请对照纸面原件核对患者身份，再粘贴患者从原随访提供的接续码。"),
          paper, confirm("已对照原件核对患者和原随访"),
        ], "确认纸面接续", values => {
          const match = values.handoff.trim().match(/^([0-9a-f]{32})\.([0-9a-f]{32})$/u);
          if (!match) {
            status.textContent = "请粘贴从原随访获取的完整接续码。";
            return;
          }
          return update("link", { prior: match[1], proof: match[2], confirmed: values.confirmed });
        });
        const hospitalChanged = view.hospital && h("details", { class: "pilot-later", open: !!priorRef },
          h("summary", {}, "院内患者档案号也已变更"),
          formNode(field("prior_ref", "原 ContinuCare 随访编号", priorRef,
            { id: "ortho-prior-ref", maxlength: 36 }), "核对院内档案替换", fields => load(fields.prior_ref)));
        controls.replaceChildren(...[selectPrior, hospitalChanged,
          view.hospital ? h("details", { class: "pilot-later" }, h("summary", {}, "来自纸面随访"), paperForm) : paperForm
        ].filter(Boolean));
      } catch (problem) {
        if (!current()) return;
        if (problem.status === 401) throw problem;
        status.textContent = problem.status ? problem.message : "暂时无法查找原病历，可以重试。";
      }
    }
    const refreshLink = button("重新读取接续状态", "subtle", control => run(control, load));
    section.append(refreshLink);
    section.addEventListener("toggle", () => {
      if (section.open && current()) void load().catch(problem => { if (current()) void handleConflict(problem); });
    });
    if (retained.continuityOpen) {
      section.open = true;
      delete retained.continuityOpen;
    }
    return section;
  }

  function paperHandoff() {
    const status = h("div", { role: "status" });
    const issue = button("生成接续码", "secondary", control => run(control, async () => {
      try {
        const result = await sendOnce("handoff-code", {
          round: state.round, version: String(state.version), revision: String(state.revision) });
        if (active() && status.isConnected) status.replaceChildren(
          h("p", { class: "helper" }, "请把完整接续码交给这次接诊医生。有效期 15 分钟。"),
          field("paper-code", "完整接续码", result.visit + "." + result.code,
            { id: "ortho-paper-code", readonly: true, autocomplete: "off" }));
      } catch (problem) {
        handle(problem);
      }
    }));
    return h("details", { class: "pilot-later", id: "ortho-paper-handoff" },
      h("summary", {}, "把纸面随访接到新档案"),
      h("p", { class: "helper" }, "接续后，医生可查看最近五份" + state.profile.label + "已签署记录。接续码只能使用一次。"),
      issue, status);
  }

  function samePatientIntake(values) {
    const fields = [...patientFields.map(([name]) => name), ...state.profile.fields.map(field => field.name),
      ...paperFields, "remember"];
    return fields.every(name => (values[name] || "").trim() === (state.intake?.[name] || "").trim());
  }

  function rememberDraft(form, prompt) {
    form.addEventListener("input", () => {
      if (!active()) return;
      const values = valuesOf(form);
      if (isPatient) values.remember = values.remember || "";
      if (isPatient && samePatientIntake(values)) delete retained.draft;
      else retained.draft = { round: state.round, version: state.version, values,
        ...(isPatient && { chart: state.chart, specialty: state.specialty, appointment: state.appointment }) };
      if (prompt) prompt(values);
    });
  }

  function edited(defaults) {
    return retained.draft?.round === state.round ? { ...defaults, ...retained.draft.values } : defaults;
  }

  function meta(item) {
    const parts = [item.specialty_label, item.appointment, item.author];
    const at = new Date(item.at);
    if (item.at && !Number.isNaN(at.getTime())) parts.push(when.format(at));
    return parts.filter(Boolean).join(" · ");
  }

  function reportCard(report) {
    const timestamp = report.date?.includes("T") ? when.format(new Date(report.date)) : report.date;
    const source = [timestamp, report.reference, report.encounter, report.version && "版本 " + report.version];
    return [h("p", { class: "helper" }, source.filter(Boolean).join(" · ")),
      h("blockquote", {}, report.text || "")];
  }

  function hospitalReports(choose) {
    const result = h("div", { role: "status" });
    const load = button("读取院内报告", "secondary", control => run(control, async () => {
      if (!active() || reading) return;
      const basis = state;
      const oldSelection = choose?.();
      result.textContent = "正在核对院内来源…";
      try {
        const params = new URLSearchParams({ revision: String(basis.revision), round: basis.round });
        const found = await request(base + "/reports?" + params, undefined, {}, 12000);
        if (!active() || state !== basis) return;
        const reports = Array.isArray(found.reports) ? found.reports : [];
        if (oldSelection && !reports.some(report => report.reference === oldSelection.reference
            && report.basis === oldSelection.basis)) choose(null);
        result.replaceChildren(
          ...(reports.length ? reports.map(report => h("details", { class: "pilot-later" },
            h("summary", {}, report.title || "院内检查报告", report.date && " · " + when.format(new Date(report.date))),
            reportCard(report), choose && button("采用这份报告", "secondary", () => {
              if (active() && state === basis) choose(report);
            }))) : [h("p", { class: "helper" }, found.state === "empty"
            ? "本次未查到可核对的院内报告。"
            : "暂时无法读取院内报告。可以重试，或当面核对纸面原件。")]));
      } catch (problem) {
        if (!active() || state !== basis) return;
        if (oldSelection) choose(null);
        result.textContent = "院内报告当前无法核对。";
        handle(problem);
      }
    }));
    return h("details", { class: "pilot-later" }, h("summary", {}, "查看院内检查报告"),
      h("p", { class: "helper" }, "本次核对" + state.profile.report_label + "。"), load, result);
  }

  function patientForm() {
    const intake = edited(state.intake || {});
    const paperText = textField("paper_text", "已对照原件的文字", intake.paper_text, 3000);
    const paperInput = paperText.querySelector("textarea");
    const paperPhoto = localPhotoPanel(null, (wording, feedback) => {
      if (!active() || !paperInput.isConnected || paperInput.disabled) return;
      const combined = [paperInput.value.trim(), wording].filter(Boolean).join("\n");
      if (combined.length > paperInput.maxLength) {
        feedback.textContent = "报告摘录最多 3000 字。可选中需要加入的那一段，再试一次。";
        return;
      }
      paperInput.value = combined;
      paperInput.dispatchEvent(new Event("input", { bubbles: true }));
      paperInput.focus();
    });
    const { profile, agent } = state;
    const missing = h("p", { class: "helper", role: "status" });
    let validationMessage;
    const hint = h("p", { class: "helper", role: "status" });
    const selfReport = [...patientFields.map(([name]) => name), ...profile.fields.map(field => field.name)];
    let suppress;
    try {
      if (agent.suppress_pattern) suppress = new RegExp(agent.suppress_pattern, "u");
    } catch {
      suppress = null;
    }
    function missingField(values) {
      const pending = Object.keys(profile.prompts).filter(name => !values[name]?.trim());
      if (pending.length) return pending.includes(agent.next_action) ? agent.next_action : pending[0];
      const paper = Object.keys(agent.paper_prompts || {});
      if (paper.some(name => values[name]?.trim())) {
        return paper.find(name => !values[name]?.trim());
      }
    }
    const promptFor = name => profile.prompts[name] || agent.paper_prompts?.[name];
    function incompletePaper(values) {
      const count = paperFields.filter(name => values[name]?.trim()).length;
      return count > 0 && count < paperFields.length;
    }
    let nextField;
    function showPrompt(values) {
      const required = missingField(values);
      const pending = promptFor(required);
      const unchanged = state.stage === "submitted" && samePatientIntake(values);
      const filled = name => !!values[name]?.trim();
      const rule = suppress && !agent.notice && !pending && !unchanged && !incompletePaper(values)
        && agent.suggestions?.find(item => item.present.every(filled) && !item.absent.some(filled));
      const suggest = rule && !selfReport.some(name =>
        suppress.test((values[name] || "").normalize("NFKC").replace(/[\s，,、。.!！?？]/gu, "")));
      const optional = suggest ? profile.fields.find(field => field.name === rule.ask).prompt : "";
      nextField = required || (incompletePaper(values) && paperFields.find(name => !filled(name))) || (suggest && rule.ask);
      if (hint.textContent !== optional) hint.textContent = optional;
      const message = agent.notice || validationMessage ? "" : pending || (unchanged ? agent.summary : "请核对填写和纸面资料，再提交给医生。");
      if (missing.textContent !== message) missing.textContent = message;
    }

    const form = formNode([
      ...patientFields.map(([name, title, limit]) => textField(name, title, intake[name], limit, {
        "aria-required": !!profile.prompts[name], placeholder: name === "reason" ? null : profile.prompts[name] })),
      h("fieldset", { class: "previsit-group" },
        h("legend", {}, profile.label + "补充记录（选填）"),
        h("p", { class: "helper" }, "有记录可以填写，留空也能提交。"), hint,
        profile.fields.map(({ name, label }) => textField(name, label, intake[name], 200, { rows: 2 }))),
      h("fieldset", { class: "previsit-group" }, h("legend", {}, "纸面检查报告（选填）"),
        h("p", { class: "helper" }, "请对照纸面原件填写标题、检查日期和原文，核对数字与单位。接诊时可出示原件。"),
        field("paper_title", "报告标题", intake.paper_title || "", {
          id: "ortho-previsit-paper-title", maxlength: 120, required: false }),
        field("paper_date", "检查日期", intake.paper_date || "", {
          id: "ortho-previsit-paper-date", type: "date", required: false }),
        paperPhoto, paperText),
      h("label", { class: "hospital-reference-confirm" },
        h("input", { id: "ortho-previsit-remember", type: "checkbox", name: "remember", value: "1",
          checked: intake.remember === "1" }),
        "同意保留医生确认的事项，供下一次" + profile.label + "复诊查看"),
      missing,
    ], state.stage === "submitted" ? "更新并提交给医生" : "提交给医生", values => {
      const missingName = missingField(values) || (incompletePaper(values) && paperFields.find(name => !values[name]?.trim()));
      if (missingName) {
        const pending = promptFor(missingName) || "如填写纸面资料，请一并填写标题、检查日期和核对过的原文。";
        missing.textContent = "";
        validationMessage = pending;
        show(pending, true);
        correction.href = "#" + form.elements.namedItem(missingName).id;
        correction.hidden = false;
        return;
      }
      return write("submit", { ...values, remember: values.remember || "" }, "已提交给医生。");
    });
    const save = button(state.stage === "submitted" ? "改为草稿" : "保存草稿", "secondary", control => {
      const values = valuesOf(form);
      void run(control, () => write("save", { ...values, remember: values.remember || "" }, "草稿已保存。"));
    });
    form.querySelector(":scope > .care-actions").append(save);
    resumeField = () => nextField ? form.elements.namedItem(nextField) : form.querySelector("button[type='submit']");
    rememberDraft(form, values => {
      if (validationMessage === feedback.textContent) feedback.textContent = "";
      correction.hidden = true;
      validationMessage = undefined;
      showPrompt(values);
    });
    refreshSuggestions = rules => {
      if (JSON.stringify(agent.suggestions) === JSON.stringify(rules)) return;
      agent.suggestions = rules;
      showPrompt(valuesOf(form));
    };
    showPrompt(intake);
    return [state.stage === "submitted" && h("p", { class: "helper" },
      "医生可查看已提交的内容。改为草稿后，请再次提交给医生。"), form];
  }

  function intakeDetails(intake, submitted = true, partialPaper = false) {
    const fields = [...patientFields, ...state.profile.fields.map(field => [field.name, field.label])];
    return [
      h("h3", {}, submitted ? "患者提交的情况" : "未提交的草稿"),
      ...fields.filter(([name]) => intake[name]).map(([name, title]) =>
        h("div", {}, h("strong", {}, title.replace("（选填）", "")), h("blockquote", {}, intake[name]))),
      (intake.paper_text || (partialPaper && (intake.paper_title || intake.paper_date))) &&
      h("details", { class: "pilot-later", open: true },
        h("summary", {}, "患者核对录入的纸面报告"),
        h("p", {}, intake.paper_title, " · ", dateCopy(intake.paper_date)),
        intake.paper_text && h("blockquote", {}, intake.paper_text)),
    ];
  }

  function oldLocalDrafts() {
    if (!retained.oldDrafts?.size) return null;
    const matching = [...retained.oldDrafts.values()].filter(draft => draft.specialty === state.specialty);
    return h("section", { "data-ortho-history": "" },
      h("p", { class: "care-outcome", role: "status" }, "原预约有在本页填写但尚未保存的内容。"
        + (matching.length ? "可以打开原预约的填写核对。" : "当前科室只显示本科室的资料。")),
      matching.length > 0 && h("details", { class: "pilot-later" },
        h("summary", {}, "查看原预约未保存的填写"),
        h("p", { class: "helper" }, "这些内容仅保留在当前页面，尚未提交。可以选择并复制需要保留的原文。"),
        matching.map(draft => h("section", {}, h("p", { class: "helper" }, state.profile.label + " · " + dateCopy(draft.appointment)),
          intakeDetails(draft.values, false, true)))));
  }

  function doctorForm() {
    const draft = edited({});
    const allowCarry = state.intake?.remember === "1";
    let selected;
    const source = h("select", { name: "source", id: "ortho-previsit-source", required: true },
      h("option", { value: "" }, "请选择报告来源"),
      state.intake?.paper_text && h("option", { value: "paper" }, "已当面核对纸面原件"),
      h("option", { value: "none" }, "未核对报告"));
    const evidence = h("div", { class: "helper" });
    const confirmed = h("input", { type: "checkbox", name: "confirmed", value: "1", required: true });
    function choose(...selection) {
      if (!selection.length) return selected;
      [selected] = selection;
      source.querySelector("[data-ortho-report]")?.remove();
      if (selected) {
        source.append(h("option", { value: selected.reference, "data-ortho-report": "" },
          "院内报告 · " + (selected.title || selected.reference)));
      }
      source.value = selected?.reference || "";
      confirmed.checked = false;
      evidence.replaceChildren(...(selected ? reportCard(selected) : []));
      return selected;
    }

    const form = formNode([
      textField("note", "本次接诊记录", draft.note, 1200, { required: true }),
      allowCarry && textField("carry", "下次复诊可查看的确认事项（选填）", draft.carry, 400),
      h("div", { class: "pilot-field" },
        h("label", { for: source.id, class: "field-label" }, "本次报告核对来源"), source),
      state.hospital && hospitalReports(choose),
      evidence,
      state.feedback_allowed && h("div", {},
        selector("feedback", "补充记录反馈（选填）", [
          ["complete", "现有记录已足够"],
          ...state.profile.fields.filter(field => !state.intake[field.name]).map(field =>
            [field.name, "建议补问 · " + field.label]),
        ], { id: "previsit-feedback", required: false, placeholder: "暂不评价" }),
        h("p", { class: "helper" }, "仅用于改进填写提示，不会向患者发送补问。")),
      state.appointment_changed && h("label", { class: "hospital-reference-confirm" },
        h("input", { type: "checkbox", name: "same_appointment", value: "1", required: true }),
        "核对预约变更后，我确认这是同一次接诊，患者提交的资料仍适用"),
      h("label", { class: "hospital-reference-confirm" }, confirmed,
        "我已完成本次接诊，核对患者提交的资料，并确认上述接诊记录和报告来源"),
    ], "签署本次接诊记录", values => {
      if (!values.note?.trim()) {
        show("请填写本次接诊记录。", true);
        return;
      }
      const report = values.source === selected?.reference ? selected : undefined;
      return write("sign", { note: values.note, carry: values.carry || "", source: values.source,
        report_basis: report?.basis || "", confirmed: values.confirmed || "",
        ...(values.feedback && { feedback: values.feedback }),
        same_appointment: values.same_appointment || "" }, "本次接诊记录已签署。");
    });
    source.addEventListener("change", () => {
      confirmed.checked = false;
      evidence.replaceChildren(...(source.value === selected?.reference ? reportCard(selected) : []));
    });
    rememberDraft(form);
    return form;
  }

  function signedRecord(signed) {
    const report = signed.report;
    return [
      h("p", { class: "helper" }, meta(signed)),
      h("blockquote", {}, signed.note || ""),
      report && report.kind !== "none" ? h("details", { class: "pilot-later" },
        h("summary", {}, report.kind === "hospital" ? "签署时核对的院内报告" : "签署时核对的纸面报告",
          report.title && " · " + report.title), reportCard(report))
        : h("p", { class: "helper" }, "本次接诊未核对报告。"),
    ];
  }

  function signedDetails() {
    if (!state.signed) return null;
    return h("section", { "aria-label": "已签署的" + state.profile.label + "接诊记录" },
      h("h3", {}, "本次接诊已签署"), signedRecord(state.signed),
      state.followup?.starts && h("p", {}, "本次随访签到自 " + state.followup.starts + " 开始。"),
      isPatient ? (state.followup && h("a", { href: "#cadence-status", class: "source-link" }, "查看后续随访"))
        : h("div", {},
          h("a", { href: "#cadence-status", class: "source-link" }, state.followup ? "查看已设随访" : "安排后续随访"),
          !state.followup && h("p", { class: "helper" }, "如没有可安排的签到日期，请先更新下一次复诊预约。")));
  }

  function startForm(restart = false) {
    const choices = state.profiles.map(profile => [profile.code, profile.label]);
    const caption = restart ? "保留原资料并发起新接诊" : state.signed ? "确认发起下一次预问诊" : "确认发起本次预问诊";
    return formNode([
      selector("specialty", "预问诊科室", choices, {
        id: "previsit-specialty", initial: state.specialty || choices[0][0], placeholder: null }),
      h("p", { class: "helper" }, choices.length === 1
        ? "已接续原病历，只能选择同一科室。如需更换，请先核对并撤销接续。"
        : "请核对预约科室，发起后本次不能更换。"),
      restart && h("label", { class: "hospital-reference-confirm" },
        h("input", { type: "checkbox", name: "confirmed", value: "1", required: true }),
        "已核对这是独立的新接诊"),
    ], caption, values => {
      const profile = state.profiles.find(item => item.code === values.specialty);
      return write("start", { specialty: profile.code, confirmed: "1", ...(restart && { new_appointment: "1" }) },
        restart ? "已为新预约发起单独的预问诊。" : "已发起本次" + profile.label + "预问诊。");
    });
  }

  function paint() {
    refreshSuggestions = null;
    const { stage, signed, previous, intake = {}, can_start: canStart } = state;
    const description = {
      inactive: isPatient ? "医生发起后，你可以填写本次复诊的情况。" : "当前尚未发起本次预问诊。",
      draft: isPatient ? "请补充本次复诊的情况。" : "已发起预问诊，等待患者提交。",
      submitted: isPatient ? "本次资料已交给医生，接诊后可在这里查看记录。"
        : "患者已提交本次资料。完成接诊后，可核对并签署记录。",
    }[stage];
    summary.textContent = visit.previsit_specialty + (signed ? "接诊记录" : heading);
    content.replaceChildren(...[
      h("p", { class: "helper" }, "复诊预约 " + dateCopy(state.appointment)),
      description && h("p", {}, description),
      isPatient && stage === "draft" && !state.can_edit &&
        h("p", { class: "helper" }, "此预约当前无法填写。可联系随访科室核对日期。"),
      previous && h("details", { class: "pilot-later", "data-ortho-history": "" }, h("summary", {}, "上次复诊确认的事项"),
        h("p", { class: "helper" }, meta(previous)), h("blockquote", {}, previous.text)),
      state.appointment_changed && h("p", { class: "care-outcome" },
        "预约编号或纸面日期已变更。接诊医生将核对本次资料是否适用。"),
      isPatient && oldLocalDrafts(),
      state.can_restart && h("details", { class: "pilot-later" },
        h("summary", {}, "这个预约是另一次接诊"),
        h("p", { class: "helper" }, "此前的资料保留在原预约。新接诊将重新请患者填写。"),
        startForm(true)),
      !isPatient && stage === "submitted" && state.intake_revision !== state.revision && h("p", { class: "care-outcome" },
        "患者提交后预约安排有更新。请先核对本次预约和原资料。"),
      isPatient && state.hospital && (stage === "draft" || stage === "submitted") && hospitalReports(),
      isPatient && state.can_edit && patientForm(),
      !isPatient && stage === "submitted" && h("div", { class: "previsit-review" },
        h("section", {}, intakeDetails(intake)),
        state.can_sign ? doctorForm() : h("div", {},
          h("p", { class: "helper" }, "请在预约日期到达且完成接诊后签署。"),
          state.hospital && hospitalReports())),
      !isPatient && canStart && !signed && startForm(),
      !isPatient && !visit.stopped && continuityControls(),
      !isPatient && h("details", { class: "pilot-later" }, h("summary", {}, "本次随访编号"),
        field("visit-ref", "ContinuCare 随访编号", id, { id: "ortho-visit-ref", readonly: true })),
      isPatient && state.paper_handoff && paperHandoff(),
      signedDetails(),
      state.history?.length > 0 && h("details", { class: "pilot-later", "data-ortho-history": "" },
        h("summary", {}, "以往已签署的接诊记录"), state.history.map(record =>
          h("details", { class: "pilot-later" }, h("summary", {}, dateCopy(record.appointment)), signedRecord(record)))),
      state.superseded?.length > 0 && h("details", { class: "pilot-later" },
        h("summary", {}, "保留在原预约的资料"), state.superseded.map(record =>
          h("details", { class: "pilot-later" }, h("summary", {}, dateCopy(record.appointment)),
            Object.keys(record.intake).length ? intakeDetails(record.intake, record.submitted) : h("p", {}, "患者尚未提交。")))),
      !isPatient && signed && !canStart && h("p", { class: "helper" }, "开始下一轮预问诊前，请先更新并核对下一次复诊预约。"),
      !isPatient && canStart && signed && startForm()
    ].flat(Infinity).filter(Boolean));
    showNotice(state.agent?.notice);
  }

  panel.addEventListener("toggle", () => {
    if (!active()) return;
    retained.open = panel.open;
    if (panel.open) void read().catch(problem => { if (active()) void handleConflict(problem); });
  });
  panel.addEventListener("resume-previsit", () => {
    if (!active() || !isPatient || visit.stopped || updates?.planNeedsRefresh || updates?.planEnded) return;
    resumeRequested = true;
    const alreadyOpen = panel.open;
    panel.open = true;
    summary.scrollIntoView({ block: "start" });
    summary.focus({ preventScroll: true });
    if (alreadyOpen) void read().catch(problem => { if (active()) void handleConflict(problem); });
  });
  panel.addEventListener("orthopedic-progress", ({ detail }) => {
    if (!active()) return;
    if (!panel.open && detail.specialty_label !== visit.previsit_specialty) {
      visit.previsit_specialty = detail.specialty_label;
      summary.textContent = detail.specialty_label + heading;
    }
    if (!panel.open || !state) return;
    if (isPatient && (detail.round !== state.round || detail.version >= state.version)) {
      refreshSuggestions?.(detail.round === state.round && detail.version === state.version ? detail.suggestions || [] : []);
    }
    const chartChanged = detail.chart !== state.chart;
    if (chartChanged) for (const history of content.querySelectorAll("[data-ortho-history]")) history.remove();
    if (retained.draft || retained.attempts.size
        || (panel.contains(document.activeElement) && document.activeElement !== feedback)
        || (!chartChanged && detail.round === state.round && detail.version <= state.version)) return;
    void read().catch(problem => { if (active() && !busy) void handleConflict(problem); });
  });
  return panel;
}

function visitOverview(isPatient, enrolled, ended) {
  const plan = [
    isPatient ? h("div", { id: "followup-appointment-header" },
      h("div", { id: "followup-current-appointment" }, appointmentPanel(isPatient, enrolled, ended)),
      historyReceiptFeedback("appointment"),
      !ended && patientPlanHistory()) : appointmentPanel(isPatient, enrolled, ended),
    !visit.recovery && (isPatient ? visit.previsit_specialty : "escalated" in visit) && orthopedicPrevisitPanel(isPatient),
    overview.actor.role === "doctor" && !ended && !visit.recovery && visit.hospital_bound && visit.previsit_specialty &&
      sharedHistory({ h, button, revision: visit.revision,
        read: revision => request(endpoint("timeline/memory") + "?revision=" + revision, undefined, {}, followupRequestTimeoutMs) }),
    isPatient && enrolled && rebookingPanel(),
    isPatient && !ended && !visit.recovery && patientTimeline({
      scope: patientPlanContext({ trackAction: false }), h, button, icon, urgentBox, handleConflict,
      crossSpecialty: visit.hospital_bound && visit.previsit_specialty, sharingChanged: clearPreparationReview,
      read: readTimeline,
    }),
    enrolled && !visit.slot && h("nav", { class: "patient-shortcuts", "aria-label": "随访常用操作" },
      !ended && h("a", { href: "#guide-title", class: "secondary", "data-active-followup": "" }, "问病症或准备事项"),
      reportEntryLink(ended ? "查看近况记录" : "记录今天的变化", "secondary", { "data-followup-record-link": "记录今天的变化" })),
  ];
  if (!isPatient) return plan;
  return h("div", { class: "patient-overview" },
    h("div", { class: "visit-plan" }, plan),
    enrolled && updates?.cadence && cadencePanel());
}

function visitPage() {
  const isPatient = overview.actor.role === "patient";
  const enrolled = isPatient && "escalated" in visit;
  const ended = visit.stopped || (isPatient && updates?.planEnded);
  const bedsideAftercare = isPatient && !ended && history.state?.bedsideAftercare === overview.actor.id;
  const passkeySettings = isPatient && patientPasskeySettings({ bedside: bedsideAftercare });
  const reload = button("更新计划", "subtle", async control => {
    if (busy) return;
    const submits = [...workspace.querySelectorAll("form button[type='submit']:enabled")];
    for (const submit of submits) submit.disabled = true;
    try {
      await run(control, async () => {
        const anchor = selectedReviewEvidence?.anchor;
        await loadVisit(visit.id, { preserve: true, preserveTrendFocus: true, preserveStaffReceiptDetails: true });
        if (anchor?.startsWith("active-question-") && !document.activeElement?.closest(".cadence-review-editor")) {
          document.getElementById(anchor + "-evidence")?.focus();
        }
      });
    } finally {
      for (const submit of submits) if (submit.isConnected) submit.disabled = false;
      reconcileVoiceInput();
    }
  }, { id: "reload-followup-plan" });
  reload.prepend(icon("refresh"));
  const verifying = ["checking", "changed", "unavailable"].includes(visit.appointment_status);
  const homeAction = enrolled && patientHomeAction(updates?.cadence?.next_action);
  return h("div", { class: isPatient ? "patient-visit" : "staff-visit" },
    !isPatient && button([icon("back"), "返回计划列表"], "citation-action pilot-back", control => run(control, async () => {
      const id = visit.id;
      const search = activeDeskSearch();
      if (search) {
        const result = await readDeskSearch(search.raw, search.result.page, search.result);
        if (search !== activeDeskSearch()) return;
        // A changed case can affect the counters outside the search. An unchanged visit needs only this page.
        const currentRow = result.visits.find(row => row.id === id);
        const boardRow = overview.visits.find(row => row.id === id);
        if (!currentRow || JSON.stringify(currentRow) !== JSON.stringify(boardRow)) {
          await reloadOverview(undefined, overview);
          if (search !== activeDeskSearch()) return;
        }
        deskSearchResults = { ...search, result };
      } else await reloadOverview(undefined, overview);
      if (await loadVisit(null, { change: true })) focusDeskCase(id);
    }), { id: "staff-visit-back", disabled: busy }),
    title(isPatient ? "我的随访" : "复诊安排", visit.label,
      isPatient ? null : (visit.appointment ? "复诊日期 " + visit.appointment : "需要核对当前安排。"), reload),
    teamRole() && callbackRegisterPanel(visit.id, { caseEntry: true }),
    !isPatient && visit.recovery && h("p", { class: "care-outcome", role: "status" },
      "以下记录截至 " + when.format(new Date(visit.recovery.captured_at)) + " 的备份。"
      + (visit.recovery.decision === "keep_stopped" ? "医院终端已核对，这份计划保持停止。"
        : overview.actor.role === "doctor" ? "请核实当前安排，并在原随访重新签发。"
          : "先核对之后的联络记录。医生重新签发后，可生成新的患者入口。")),
    receipt && accessReceipt(),
    urgent && urgentBox(urgent),
    bedsideAftercare && bedsideAftercarePanel(passkeySettings),
    isPatient && reportFeedback(),
    isPatient && questionReceipt(),
    enrolled && h("div", { class: "patient-followup-notices" },
      h("span", { id: "patient-question-reply-live", class: "visually-hidden", role: "status" }),
      patientReplyNotice(), h("span", { id: "patient-report-reply-live", class: "visually-hidden", role: "status" }),
      patientReportReplyNotice()),
    enrolled && h("div", { class: "care-actions", id: "patient-home-action", hidden: !homeAction }, homeAction),
    enrolled && updates?.cadence && cadenceReplySection(true),
    visitOverview(isPatient, enrolled, ended),
    isPatient && previousSymptomNotes(),
    h("div", { class: "pilot-case-grid" + (updates ? " has-updates" : "") },
      h("article", { class: "panel care-detail" },
        ended ? h("div", { class: "care-outcome" },
          h("h2", { tabindex: "-1", id: "visit-title" }, "当前计划已停止使用"),
          h("p", {}, isPatient ? "需要新的安排时，请联系随访科室。"
            : visit.recovery ? "可以查看备份中的原计划和历史。" : "仍可处理已收到的近况和留言。"),
          visit.task && h("div", { id: "question-history", tabindex: "-1" }, eventHistory())) : [
            h("div", { class: "care-detail-heading" },
              h("h2", { tabindex: "-1", id: "visit-title" }, visit.appointment_status === "checking"
                ? "院内预约正在核对" : verifying ? "复诊安排待核对" : visit.task.title),
              questionStatusTag(isPatient)),
            verifying && h("p", { class: "care-outcome", role: "status", id: "appointment-verification-notice", tabindex: "-1" },
              appointmentVerificationText(visit.appointment_status)),
            !verifying && preparedInstruction(isPatient),
            h("div", { id: "question-history", tabindex: "-1" }, eventHistory()),
          ],
        enrolled && historyReceiptFeedback("question"),
        isPatient ? h("div", { id: "patient-question-actions" }, patientQuestionActions()) : coordinatorActions(),
        enrolled && !ended && patientQuestionHistory(),
        contactBlock(isPatient),
        isPatient && !urgent && urgentBox(overview.urgent),
      ),
      enrolled ? h("div", { class: "patient-side" }, !ended && guidePanel(), checkinPanel())
        : [isPatient && !ended && guidePanel(), checkinPanel()]),
    passkeySettings && h("div", { id: "patient-passkey-settings" }, !bedsideAftercare && passkeySettings),
  );
}

function caseRef(id) {
  return id.slice(0, 12).toUpperCase();
}

function terminalStaffNames(staff) {
  const counts = new Map();
  const nameKey = person => person.role + ":" + person.label;
  for (const person of staff) counts.set(nameKey(person), (counts.get(nameKey(person)) || 0) + 1);
  return new Map(staff.map(person => [person.id, counts.get(nameKey(person)) > 1
    ? person.label + " · " + caseRef(person.id) : person.label]));
}

function terminalOwnerPicker(role, options) {
  const label = roleNames[role];
  const current = role === "nurse" ? terminalNurseFilter : terminalDoctorFilter;
  const picker = h("select", { id: "terminal-" + role + "-filter" }, h("option", { value: "" }, "全部" + label),
    options.map(person => h("option", { value: person.id }, person.label + (person.revoked ? "（已停用）" : ""))));
  picker.value = current;
  picker.addEventListener("change", () => {
    if (busy) {
      picker.value = current;
      return;
    }
    terminalNurseFilter = role === "nurse" ? picker.value : "";
    terminalDoctorFilter = role === "doctor" ? picker.value : "";
    deskLane = "all";
    terminalShiftReceipt = undefined;
    onlyDueCallbacks = false;
    onlyPendingHandoffs = false;
    outsideDeskState = undefined;
    if (deskNotice === "outside") deskNotice = "changed";
    render();
    document.getElementById(picker.id)?.focus({ preventScroll: true });
  });
  return h("div", { class: "pilot-field" },
    h("label", { for: picker.id, class: "field-label" }, "按负责" + label + "查看"), picker);
}

function nurseShiftWork(item) {
  return !item.recovery && (item.appointment_notice || item.contact_due || item.unread_checkins || item.rebooking_phase === "nurse"
    || (item.last_action === "ask" && !item.escalated)
    || (!item.stopped && !item.invitation_at));
}

function pendingCallbackHandoffs(visits) {
  const waiting = visits.filter(item => item.callback_handoff?.state === "pending");
  const due = dueCallbacks(waiting);
  const dueIds = new Set(due.map(item => item.id));
  const upcoming = waiting.filter(item => !dueIds.has(item.id)).sort((left, right) =>
    (left.callback_at || left.callback_handoff.assigned_at).localeCompare(
      right.callback_at || right.callback_handoff.assigned_at) || left.id.localeCompare(right.id));
  return [...due, ...upcoming];
}

function terminalHandoffFilter(count) {
  return button("接班后尚无回访记录 · " + count, "secondary callback-filter", control => {
    if (busy) return;
    if (onlyPendingHandoffs && deskNotice === "outside") {
      void run(control, showFullDesk);
      return;
    }
    onlyPendingHandoffs = !onlyPendingHandoffs;
    onlyDueCallbacks = false;
    terminalNurseFilter = terminalDoctorFilter = "";
    terminalShiftReceipt = undefined;
    deskLane = "all";
    outsideDeskState = deskNotice = undefined;
    render();
    workspace.querySelector("#terminal-handoff-filter")?.focus({ preventScroll: true });
  }, { id: "terminal-handoff-filter", "aria-pressed": String(onlyPendingHandoffs) });
}

function clearTerminalHandoffMarkers() {
  try { sessionStorage.removeItem(terminalHandoffMarkerKey); } catch { /* Unavailable storage. */ }
}

function saveTerminalHandoffMarkers() {
  const actor = overview?.actor;
  if (actor?.role !== "terminal") return;
  const markers = [];
  for (const [key, draft] of terminalHandoffDrafts) {
    if (draft.requestId) markers.push({ role: key.split("-")[0], visit: draft.visit, target: draft.target,
      basis: draft.basis, requestId: draft.requestId, from: draft.from });
  }
  try {
    if (markers.length) sessionStorage.setItem(terminalHandoffMarkerKey, JSON.stringify({ actor: actor.id, markers }));
    else sessionStorage.removeItem(terminalHandoffMarkerKey);
    terminalHandoffStorageUnavailable = false;
  } catch {
    terminalHandoffStorageUnavailable = markers.length > 0;
  }
}

function restoreTerminalHandoffMarkers() {
  let stored;
  try {
    const raw = sessionStorage.getItem(terminalHandoffMarkerKey);
    stored = raw && raw.length <= 48000 ? JSON.parse(raw) : null;
  } catch { return; }
  if (!stored) return;
  if (overview?.actor.role !== "terminal" || stored.actor !== overview.actor.id) {
    clearTerminalHandoffMarkers();
    return;
  }
  if (!Array.isArray(stored.markers)) return;
  const previous = terminalHandoffDrafts.size;
  const names = terminalStaffNames(terminal.staff);
  for (const marker of stored.markers) {
    if (!marker || !["nurse", "doctor"].includes(marker.role) || !opaqueId.test(marker.visit)
      || !opaqueId.test(marker.target) || typeof marker.requestId !== "string"
      || !opaqueId.test(marker.requestId.replaceAll("-", "")) || typeof marker.basis !== "string"
      || !marker.basis || marker.basis.length > 30) continue;
    const key = marker.role + "-" + marker.visit;
    if (!terminalHandoffDrafts.has(key)) terminalHandoffDrafts.set(key, {
      visit: marker.visit, from: opaqueId.test(marker.from) ? marker.from : undefined, target: marker.target,
      basis: marker.basis, requestId: marker.requestId, uncertain: true,
      name: names.get(marker.target) || "原选择的人员",
    });
  }
  return terminalHandoffDrafts.size !== previous;
}

async function checkHandoffReceipt(key) {
  const pending = terminalHandoffDrafts.get(key);
  if (!pending?.uncertain || !pending.requestId) return;
  const role = key.split("-")[0];
  const query = new URLSearchParams({
    visit: pending.visit, role, recipient: pending.target, basis: pending.basis, request_id: pending.requestId,
  });
  const result = await request("/api/terminal/reassign-receipt?" + query, undefined, {}, followupRequestTimeoutMs);
  if (terminalHandoffDrafts.get(key) !== pending) return;
  if (result?.saved === true) {
    verifiedTerminalHandoff = { visit: pending.visit, role, requestId: pending.requestId,
      requestedName: pending.name, currentRead: false };
    terminalHandoffDrafts.set(key, { ...pending, uncertain: false, confirmed: true });
    try {
      const search = activeDeskSearch();
      const outsideWindowCase = search?.window && search.raw !== pending.visit;
      await refreshDesk(undefined, followupRequestTimeoutMs, outsideWindowCase);
    } catch (problem) {
      if (problem.status === 401 || overview?.actor.role !== "terminal") throw problem;
      render();
    }
    workspace.querySelector("#verified-terminal-handoff")?.focus();
    return;
  }
  if (result?.saved !== false) throw errorMessage(0);
  terminalHandoffDrafts.set(key, { ...pending, receiptChecked: true });
  render();
  workspace.querySelector("#review-" + key)?.focus();
}

function terminalHandoff(item, role, choices) {
  const label = roleNames[role];
  const key = role + "-" + item.id;
  const basis = item[role + "_basis"];
  const draft = terminalHandoffDrafts.get(key);
  const nurseShift = role === "nurse" && !deskSearchQuery && terminalNurseFilter;
  const leftShift = nurseShift && item.nurse_id !== terminalNurseFilter;
  const unavailable = draft?.target && !choices.some(([id]) => id === draft.target);
  const review = draft && (leftShift || draft.confirmed || draft.uncertain || draft.review || draft.basis !== basis || unavailable);
  const available = choices.filter(([id]) => id !== item[role + "_id"] || id === draft?.target);
  const missing = "暂无可接手的" + label + "。请核对院内授权。";
  if (!available.length && !draft) {
    return (nurseShift || !item[role + "_available"]) && h("p", { class: "helper team-inline" }, missing);
  }
  const details = h("details", { class: "pilot-later", open: !!draft, "data-desk-visit": item.id },
    h("summary", {}, "交接给另一位" + label));

  function mountEditor() {
    const alreadyAssigned = review && !draft.reload && !unavailable && draft.target === item[role + "_id"];
    const fieldId = "handoff-" + key;
    const reviewId = "review-" + key;

    async function reloadHandoff(completed) {
      let updated;
      await refreshDesk(() => {
        updated = (activeDeskSearch()?.result.visits ?? terminal.visits).find(row => row.id === item.id);
        if (!deskSearchQuery && onlyDueCallbacks && updated && !dueCallbacks([updated]).length) onlyDueCallbacks = false;
        if (completed || !updated) terminalHandoffDrafts.delete(key);
        else terminalHandoffDrafts.set(key, { ...terminalHandoffDrafts.get(key), reload: false, review: true });
      }, followupRequestTimeoutMs);
      if (completed && verifiedTerminalHandoff?.visit === item.id && verifiedTerminalHandoff.role === role) {
        workspace.querySelector("#verified-terminal-handoff")?.focus();
      } else if (completed && terminalShiftReceipt === item.id) {
        workspace.querySelector("#terminal-shift-receipt")?.focus();
      } else if (!updated) {
        if (!completed) throw new Error("这份随访已离开交接列表，请重新核对。");
        headingFocus();
      } else {
        workspace.querySelector(completed ? "#staffing-" + item.id : "#" + reviewId)?.focus();
      }
    }

    async function rereadHandoff(completed = false) {
      const pending = terminalHandoffDrafts.get(key);
      try {
        await reloadHandoff(completed);
      } catch (problem) {
        if (problem.status === 401 || terminalHandoffDrafts.get(key) !== pending) throw problem;
        render();
        workspace.querySelector("#" + reviewId)?.focus();
      }
    }

    async function saveHandoff(requested) {
      const selection = { ...requested, receiptChecked: false };
      const { target, basis, requestId } = selection;
      if (verifiedTerminalHandoff?.requestId !== requestId) verifiedTerminalHandoff = undefined;
      terminalHandoffDrafts.set(key, selection);
      saveTerminalHandoffMarkers();
      try {
        const result = await request("/api/terminal/reassign" + (role === "doctor" ? "-doctor" : ""),
          { visit: item.id, [role]: target, basis, request_id: requestId }, {}, followupRequestTimeoutMs);
        if (result?.saved !== true) throw errorMessage(0);
      } catch (problem) {
        if (terminalHandoffDrafts.get(key) !== selection) throw problem;
        if (!problem.status || problem.status === 408 || problem.status >= 500) {
          terminalHandoffDrafts.set(key, { ...selection, uncertain: true });
          render();
          workspace.querySelector("#" + reviewId)?.focus();
          return;
        }
        if (![400, 404, 409].includes(problem.status)) throw problem;
        terminalHandoffDrafts.set(key, { ...selection, uncertain: false, requestId: undefined, review: true, reload: true });
        saveTerminalHandoffMarkers();
        await rereadHandoff();
        return;
      }
      terminalHandoffDrafts.set(key, { ...selection, uncertain: false, confirmed: true });
      if (deskLane !== "all" || (role === "doctor" && terminalDoctorFilter)) {
        verifiedTerminalHandoff = { visit: item.id, role, requestId, requestedName: selection.name, currentRead: false };
      }
      await rereadHandoff(true);
    }

    const form = formNode(selector(role, "接手" + label, available, { id: fieldId, initial: unavailable ? "" : draft?.target }),
      role === "nurse" ? "确认交接" : "确认交接医生", async values => {
        const saved = terminalHandoffDrafts.get(key);
        if (saved && (saved.confirmed || saved.uncertain || saved.review || saved.basis !== basis)) return;
        const target = values[role];
        await saveHandoff({ target, basis, requestId: crypto.randomUUID(), visit: item.id, from: item[role + "_id"],
          name: choices.find(([id]) => id === target)?.[1] || "" });
      });

    const select = form.elements.namedItem(role);
    select.addEventListener("change", () => {
      const previous = terminalHandoffDrafts.get(key);
      terminalHandoffDrafts.set(key, { ...previous, basis: previous?.basis ?? basis, target: select.value,
        visit: item.id, from: previous?.from ?? item[role + "_id"],
        name: select.selectedOptions[0]?.textContent, requestId: undefined });
    });
    if (review || !available.length) {
      select.disabled = true;
      form.querySelector('button[type="submit"]').disabled = true;
    }
    details.append(...[
      review && h("div", { class: "care-outcome" },
        h("p", { id: reviewId, tabindex: "-1", role: "status" }, draft.confirmed
          ? "交接已保存，列表暂时无法更新。"
          : draft.uncertain ? "交接结果待确认。原接手人选择为 " + draft.name + "。"
            + (draft.receiptChecked ? "暂未查到这次交接的保存记录。可重试原交接。" : "")
            + (leftShift ? "清单当前显示由 " + item[role] + " 负责。" : "")
          : draft.reload ? "暂时无法更新当前责任人。已保留你选的接手人。"
          : "当前负责" + label + "是 " + item[role] + "。你选择了 " + draft.name + "。" +
            (leftShift ? "该随访已离开原负责护士的清单。" : unavailable ? "该接手人已不可用，请重新选择。"
              : alreadyAssigned ? "这位人员已负责该随访。" : "请核对后继续。")),
        draft.confirmed || draft.reload
          ? button(draft.confirmed ? "读取最新责任人" : "重新读取交接", "secondary",
            control => run(control, () => rereadHandoff(!!draft.confirmed)))
          : draft.uncertain ? h("div", { class: "care-actions" },
            button("核对本次交接", "secondary", control => run(control, () => checkHandoffReceipt(key))),
            button("重试原交接", "subtle", control => run(control, () => saveHandoff(draft))))
          : button(leftShift || alreadyAssigned ? "完成核对" : unavailable ? "重新选择接手人" : "已核对，继续交接",
            "secondary", () => {
            if (busy) return;
            if (leftShift || alreadyAssigned) terminalHandoffDrafts.delete(key);
            else terminalHandoffDrafts.set(key,
              { visit: item.id, from: item[role + "_id"], basis, target: unavailable ? undefined : draft.target, name: draft.name });
            render();
            const focusId = leftShift ? "desk-queue-title" : alreadyAssigned || !available.length ? "staffing-" + item.id : fieldId;
            workspace.querySelector("#" + focusId)?.focus();
          })),
      !leftShift && !available.length && h("p", { class: "helper" }, missing),
      !leftShift && form,
    ].filter(Boolean));
  }

  if (draft) mountEditor();
  else details.addEventListener("toggle", function reveal() {
    if (!details.open) return;
    details.removeEventListener("toggle", reveal);
    mountEditor();
  });
  return details;
}

function terminalRecoveryCase(item) {
  const review = item.recovery;
  const verifyId = "recovery-confirm-" + item.id;
  const choices = [...(review.ready ? [["resume", "交给医生按原随访重新签发"]] : []),
    ["keep_stopped", "保持停止"]];
  let pending;
  const confirmation = h("input", { id: verifyId, type: "checkbox", name: "confirmed", required: true });
  const summary = h("summary", {}, review.decision ? "查看或修改恢复核对" : "核对这份恢复记录");
  const note = review.decision === "resume" ? "已交给负责医生核对并重新签发。"
    : review.archive ? "备份前这份随访已停止。请对照实际联系记录核对当时的待办。"
      : review.decision === "keep_stopped" ? "已确认保持停止。"
      : !review.ready ? "核对患者仍有随访授权，并确认在岗的医生和护士有权接手。" : "";
  return h("details", { class: "pilot-later" }, summary,
    h("p", { class: "helper" }, "备份时点 " + when.format(new Date(review.captured_at))
      + "。请先核对之后的联络、医护交接、患者退出及计划撤下记录。"),
    item.callback_at && h("p", { class: "helper" }, "备份时约定回拨 " + when.format(new Date(item.callback_at))
      + "。请核对是否已经联系。"),
    note && h("p", { class: "helper" }, note),
    formNode([
      selector("decision", "本次核对结果", choices, { id: "recovery-decision-" + item.id }),
      h("label", { class: "hospital-reference-confirm", for: verifyId }, confirmation,
        "已核对备份之后的记录和当前授权"),
    ], "保存恢复核对", async values => {
      if (values.confirmed !== "on") return;
      if (pending?.decision !== values.decision) {
        pending = { visit: item.id, basis: review.basis, decision: values.decision, request_id: crypto.randomUUID() };
      }
      try {
        await request("/api/terminal/recovery", pending);
      } catch (problem) {
        if (problem.status === 409) await refreshDesk();
        throw problem;
      }
      await refreshDesk();
      workspace.querySelector("#staffing-" + item.id)?.focus();
    }));
}

async function readTerminalWindow(range) {
  const next = await request("/api/terminal/shift-window?" + new URLSearchParams(range),
    undefined, {}, followupRequestTimeoutMs);
  if (!Array.isArray(next?.cases) || ![next.start, next.end, next.as_of].every(value => Number.isFinite(Date.parse(value)))) {
    throw errorMessage(0);
  }
  return next;
}

async function resumeTerminalWindow(view) {
  const from = view.openedFrom;
  const nurse = view.openedFromNurse;
  const previous = view.result.cases;
  // Refresh the queue below the window when leaving a single case. The two reads can fail independently.
  const refreshQueue = activeDeskSearch()?.window === view || deskNotice === "unread";
  const [next, board] = await Promise.allSettled([
    readTerminalWindow(view.range),
    refreshQueue ? readDesk(true, terminal, undefined, followupRequestTimeoutMs) : undefined,
  ]);
  if (terminalWindow !== view) return;
  for (const read of [next, board]) {
    if (read.status === "rejected" && read.reason?.status === 401) throw read.reason;
  }
  if (refreshQueue) {
    const queueCurrent = board.status === "fulfilled";
    if (queueCurrent) terminal = board.value;
    if (verifiedTerminalHandoff) verifiedTerminalHandoff.currentRead = queueCurrent;
    deskNotice = queueCurrent ? undefined : "unread";
    staffPolledAt = queueCurrent ? new Date() : undefined;
  }
  view.needsRefresh = next.status === "rejected";
  if (!view.needsRefresh) view.result = next.value;
  deskSearchDraft = deskSearchQuery = "";
  deskSearchResults = deskPageAnchor = undefined;
  view.open = true;
  if (!view.needsRefresh) view.openedFrom = undefined;
  render();
  const after = previous.findIndex(item => item.id === from);
  const remaining = view.result.cases.filter(item => item.id !== from && item.eligible_successor);
  const requiresHandoff = remaining.filter(item => !item.nurse_available);
  const sameNurse = remaining.filter(item => nurse && item.nurse_id === nurse);
  const upcoming = new Set(previous.slice(after + 1).map(item => item.id));
  const nextId = (requiresHandoff.find(item => upcoming.has(item.id))
    ?? requiresHandoff[0] ?? sameNurse.find(item => upcoming.has(item.id)) ?? sameNurse[0])?.id;
  const target = view.needsRefresh ? "terminal-window-retry" : nextId ? "terminal-window-case-" + nextId : "terminal-window-title";
  workspace.querySelector("#" + target)?.focus();
}

function callbackRegisterPanel(visitId, { caseEntry = false } = {}) {
  const results = h("div", { "aria-live": "polite" });
  let generation = 0;
  function clear() {
    generation += 1;
    results.replaceChildren();
  }
  function stamp(value) {
    return h("time", { datetime: value }, planHistorySigningTime.format(new Date(value)));
  }
  async function lookup(day, before) {
    clear();
    const pending = generation;
    const action = actionSequence;
    const focused = document.activeElement;
    const current = () => generation === pending && panel.isConnected && !panel.closest("details:not([open])");
    results.textContent = "正在读取原预约回拨…";
    const params = new URLSearchParams({ visit: visitId, day });
    if (before) params.set("before", before);
    let result;
    try {
      result = await request("/api/team/callback-register?" + params, undefined, {}, followupRequestTimeoutMs);
      if (result?.visit !== visitId || result.day !== day || !Array.isArray(result.entries)) throw errorMessage(0);
    } catch (problem) {
      if (!current()) return;
      if (problem.status === 401
          || (problem.status === 404 && caseEntry && visit?.id === visitId && action === actionSequence)) {
        await handleConflict(problem);
        if (!current()) return;
      }
      results.replaceChildren(h("p", { class: "error-text" },
        problem.status === 404 ? "找不到可核对的回拨登记。" : problem.message));
      return;
    }
    if (!current()) return;
    const title = h("h4", { tabindex: "-1" }, day + " 的原预约回拨");
    results.replaceChildren(title);
    if (result.backup_stopped) results.append(h("p", { class: "helper" }, "随访已在恢复备份时停止。以下是备份保存时的回拨登记。"));
    else if (result.withdrawn) results.append(h("p", { class: "helper" }, "随访计划已撤下。以下是留存的回拨登记。"));
    if (result.entries.length) {
      results.append(h("ol", { class: "checkin-list" }, result.entries.map(row =>
        h("li", { class: "care-message" },
          h("p", {}, "原预约 ", stamp(row.scheduled_for)),
          h("p", { class: "helper" }, row.booked_by, " 登记于 ", stamp(row.booked_at), " · 原预约编号 ", row.id),
          h("p", {}, row.plan_revision ? "登记时的签发计划 · 第 " + row.plan_revision + " 版" : "未留存登记时的签发版次。"),
          row.replaced_by && h("p", {}, "本预约已改到 ", stamp(row.replacement_scheduled_for), " · 新预约编号 ", row.replaced_by),
          row.replaces && h("p", {}, "本预约承接 ", stamp(row.previous_scheduled_for), " · 上一笔预约编号 ", row.replaces),
          h("p", {}, row.linked_attempt_count ? "直接对应这笔预约的联系登记共 " + row.linked_attempt_count + " 笔。"
            : "未查到直接对应这笔预约的联系登记。"),
          row.disposition && h("p", {}, row.attempted_by,
            row.disposition === "due" ? " 登记按约未接通 · " : " 登记提前拨打未接、保留原约 · ", stamp(row.attempted_at)),
          row.completed_at ? h("p", {}, row.completed_by, " 已登记这笔预约回拨完成 · ", stamp(row.completed_at))
            : h("p", {}, "未查到直接对应这笔预约的完成登记。"),
          h("details", {}, h("summary", {}, "核对登记人员编号"),
            h("p", {}, "原预约登记人 ", row.booked_by, " · ", row.booked_by_id),
            row.attempted_by_id && h("p", {}, "最近未接登记人 ", row.attempted_by, " · ", row.attempted_by_id),
            row.completed_by_id && h("p", {}, "完成登记人 ", row.completed_by, " · ", row.completed_by_id))))));
    } else results.append(h("p", {}, "当天没有可核对原归属的预约回拨。"));
    if (result.next_before) results.append(button("查看当天更早登记的回拨", "secondary",
      () => void lookup(day, result.next_before)));
    if (action === actionSequence && (panel.contains(document.activeElement) || document.activeElement === focused)) {
      title.focus();
    }
  }
  const form = h("form", { class: "care-form pilot-form" },
    field("day", "原预约日期（北京时间）", new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }),
      { type: "date", id: caseEntry ? "case-callback-register-day" : "callback-register-day" }),
    h("div", { class: "care-actions" }, h("button", { type: "submit", class: "primary" }, "核对原预约回拨")));
  const panel = h("details", { class: caseEntry ? "panel pilot-later case-callback-register" : "pilot-later" },
    h("summary", {}, "查看本例的回拨登记"), form, results);
  form.addEventListener("submit", event => {
    event.preventDefault();
    void lookup(form.elements.day.value);
  });
  form.addEventListener("input", clear);
  panel.addEventListener("toggle", () => { if (!panel.open) clear(); });
  return panel;
}

function handoffReceiptRow(row) {
  const role = row.role === "doctor" ? "医生" : "护士";
  const actor = (label, id) => label ? label + " · " + id : id;
  const eventTime = row.assigned_at
    ? h("time", { datetime: row.assigned_at, title: row.assigned_at },
      planHistorySigningTime.format(new Date(row.assigned_at)) + (row.assigned_at.match(/\.\d+/)?.[0] || "") + "（北京时间）")
    : "原记录未保存时刻";
  return h("li", { class: "care-message" },
    h("p", {}, h("strong", {}, role + "交接"), " · ", eventTime),
    h("p", {}, "原责任人 ", actor(row.previous_owner_label, row.previous_owner)),
    h("p", {}, "接手人 ", actor(row.new_owner_label, row.new_owner)),
    h("p", { class: "helper" }, "随访编号 ", row.visit_id.toUpperCase(), " · 第 " + row.plan_revision + " 版 · 原请求号 ", row.request_id),
    h("p", { class: "helper" }, "经办终端 ", actor(row.actor_label, row.actor_id)),
    row.time_source === "callback_handoff" && h("p", { class: "helper" }, "时刻取自同笔转交的回拨交接原件。"),
    row.backup_stopped ? h("p", { class: "helper" }, "备份恢复时已停止的随访。")
      : row.withdrawn && h("p", { class: "helper" }, "随访计划已撤下。"));
}

function deskFormDraft(name, scope = "") {
  const key = scope ? name + "/search" : name;
  const draft = deskFormDrafts.get(key);
  const actor = overview.actor.id;
  if (draft?.actor === actor && draft.scope === scope) return draft;
  const fresh = { actor, scope, fields: {} };
  deskFormDrafts.set(key, fresh);
  return fresh;
}

function deskRegisterScope() {
  const result = activeDeskSearch()?.result;
  return (result?.total === 1 && result.visits[0]?.id) || deskSearchQuery;
}

function retainDeskForm(form, draft) {
  for (const [name, value] of Object.entries(draft.fields)) {
    const input = form.elements.namedItem(name);
    if (input?.tagName === "SELECT" && ![...input.options].some(option => option.value === value)) {
      delete draft.fields[name];
      if (name === "account") draft.recipientUnavailable = true;
      continue;
    }
    if (input) input.value = value;
  }
  const remember = () => { draft.fields = Object.fromEntries(new FormData(form)); };
  form.addEventListener("input", remember);
  form.addEventListener("change", remember);
  return remember;
}

function retainDeskPanel(panel, draft, defaultOpen = false) {
  panel.open = draft.open ?? defaultOpen;
  panel.addEventListener("toggle", () => { if (panel.isConnected) draft.open = panel.open; });
}

const terminalHandoffRegisterContext = new WeakMap();

function terminalHandoffRegister(selectedVisit) {
  const draft = deskFormDraft("handoff-register", deskRegisterScope());
  const results = h("section", { "aria-label": "交班核对结果", "aria-live": "polite" });
  const ledger = h("button", { type: "submit", class: "primary" }, "查交班原件");
  const ask = h("button", { type: "submit", class: "secondary" }, "问交班助手");
  const role = h("select", { id: "handoff-question-role", name: "presetRole" },
    h("option", { value: "" }, "护士和医生"), h("option", { value: "护士" }, "护士"), h("option", { value: "医生" }, "医生"));
  const help = h("p", { class: "helper", role: "status" });
  const common = h("div", { id: "handoff-common-questions", role: "group", "aria-label": "常用问题", hidden: !draft.common },
    h("p", { class: "helper" }, "按上方的编号和班次填写问题。核对后可修改，再点「问交班助手」。"),
    h("div", { class: "pilot-field" }, h("label", { for: role.id, class: "field-label" }, "历史交班人员类别"), role),
    h("div", { class: "care-actions" },
      button("已发生的交班", "secondary", () => fillQuestion("history")),
      button("当前可转交的病例", "secondary", () => fillQuestion("candidates")),
      button("同时核对两项", "secondary", () => fillQuestion("both"))), help);
  const showCommon = button("选择常用问题", "subtle", control => {
    common.hidden = !common.hidden;
    draft.common = !common.hidden;
    control.setAttribute("aria-expanded", String(!common.hidden));
  }, { "aria-controls": common.id, "aria-expanded": String(!common.hidden) });
  const form = h("form", { class: "care-form pilot-form" },
    field("visit", "交班查询编号（12 位或完整编号）", selectedVisit?.toUpperCase() || "",
      { id: "handoff-ledger-visit", required: false, maxlength: 32 }),
    field("start", "班次开始（北京时间）", "", { id: "handoff-ledger-start", type: "datetime-local", required: false }),
    field("end", "班次结束（北京时间）", "", { id: "handoff-ledger-end", type: "datetime-local", required: false }),
    showCommon, common,
    field("question", "向助手提问", "", { id: "handoff-ledger-question", required: false, maxlength: 400,
      placeholder: "例如：这个班次实际交接了哪些病例？" }),
    h("div", { class: "care-actions" }, ledger, ask));
  const panel = h("details", { id: "terminal-handoff-register", class: "panel care-detail" },
    h("summary", {}, "交班原件与助手"),
    h("p", { class: "helper" }, "原件记录终端办理改派时的人员、时间和请求号。可按随访编号、班次或两者一起查。"), form, results);
  retainDeskPanel(panel, draft);
  const remember = retainDeskForm(form, draft);
  let generation = 0;
  let lastLookup;
  function clear() {
    generation += 1;
    lastLookup = undefined;
    results.replaceChildren();
  }
  function fillQuestion(kind) {
    const { visit, start, end, question } = form.elements;
    const number = visit.value.trim();
    function missing(input, message) {
      if (question.value === draft.generatedWording) question.value = "";
      draft.generatedWording = undefined;
      remember();
      help.textContent = message;
      input.focus();
    }
    if (number && !/^(?:[a-f0-9]{12}|[a-f0-9]{32})$/i.test(number)) {
      return missing(visit, "请核对 12 位或完整随访编号。");
    }
    if (!number && !start.value && !end.value && kind === "history") {
      return missing(visit, "请填写随访编号，或选择完整的班次起止时间。");
    }
    if (kind !== "history" || start.value || end.value) {
      if (!start.value) return missing(start, "请填写要核对的班次开始时间。");
      if (!end.value || end.value <= start.value) return missing(end, "请填写晚于开始时间的班次结束时间。");
    }
    const history = number ? "请列出所选病例的" + role.value + "交班原件。"
      : role.value ? "这个班次实际发生了哪些" + role.value + "交接？" : "这个班次实际交接了哪些病例？";
    const candidates = number ? "所选病例在这个班次现在可以转交护士吗？" : "这个班次哪些病例现在可以转交护士？";
    draft.generatedWording = kind === "both" ? history + "同时，" + candidates : kind === "history" ? history : candidates;
    question.value = draft.generatedWording;
    remember();
    clear();
    help.textContent = "";
    question.focus();
    question.setSelectionRange(0, 0);
  }
  async function lookup(query, question, before, { focus = true } = {}) {
    const submitted = { query, question, before };
    const pending = ++generation;
    const current = () => generation === pending && panel.isConnected && panel.open;
    const params = new URLSearchParams(query);
    if (before) params.set("before", before);
    const data = question
      ? await request("/api/terminal/handoff-question", { ...query, question }, {}, followupRequestTimeoutMs)
      : await request("/api/team/handoff-register?" + params, undefined, {}, followupRequestTimeoutMs);
    if (!current()) return;
    lastLookup = submitted;
    if (question || !draft.fields.question) draft.fields = {};
    const heading = h("h3", { tabindex: "-1" }, question ? "助手核对结果" : "交班原件");
    const content = [heading];
    if (question) {
      content.push(h("p", {}, data.summary || data.answer));
      if (data.clarification === "case_scope") {
        const actions = h("div", { class: "care-actions" }, button(query.visit ? "修改随访编号" : "填写随访编号",
          "secondary", () => { form.elements.visit.focus(); form.elements.visit.select(); }));
        if (query.visit) actions.append(button("改问所选病例的交班原件", "secondary", () => {
          const input = form.elements.question;
          input.value = "请列出所选病例的交班原件。";
          clear();
          remember();
          input.focus();
        }));
        content.push(actions);
      }
      const facts = data.facts.map(fact => fact.kind === "transfer" ? handoffReceiptRow(fact)
        : h("li", { class: "care-message" }, fact.text));
      if (facts.length) content.push(h("ul", { class: "checkin-list" }, facts));
    } else {
      if (query.start && data.unknown_time_count) content.push(h("p", { class: "helper" },
        "授权范围内另有 " + data.unknown_time_count + " 条交接缺少时刻，无法判断是否属于这个班次。"));
      if (data.entries.length) content.push(h("ol", { class: "checkin-list" }, data.entries.map(handoffReceiptRow)));
      else content.push(h("p", {}, query.start ? "这个班次没有查到时刻可核对的交班原件。" : "该病例没有查到交班原件。"));
      if (data.next_before) content.push(button("查看更早的交班原件", "secondary", control =>
        run(control, () => lookup(query, "", data.next_before))));
    }
    results.replaceChildren(...content);
    if (focus) heading.focus();
  }
  form.elements.question.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    form.requestSubmit(ask);
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    const values = new FormData(form);
    const query = Object.fromEntries(["visit", "start", "end"].map(key => [key, values.get(key).trim()]).filter(([, value]) => value));
    const question = event.submitter === ask ? values.get("question").trim() : "";
    if (event.submitter === ask && !question) {
      form.elements.question.setCustomValidity("请先输入要核对的交班问题。");
      form.elements.question.reportValidity();
      form.elements.question.setCustomValidity("");
      return;
    }
    clear();
    void run(event.submitter || ledger, () => lookup(query, question));
  });
  form.addEventListener("input", event => {
    if (event.target === form.elements.question) draft.generatedWording = undefined;
    help.textContent = "";
    form.elements.question.setCustomValidity("");
    clear();
  });
  panel.addEventListener("toggle", () => { if (!panel.open) clear(); });
  terminalHandoffRegisterContext.set(panel, {
    read: () => panel.open ? lastLookup : undefined,
    async recheck({ query, question, before }) {
      for (const name of ["visit", "start", "end"]) form.elements[name].value = query[name] || "";
      if (question) form.elements.question.value = question;
      const loading = h("p", { class: "helper" }, "正在重新核对交班记录。");
      results.replaceChildren(loading);
      try {
        await lookup(query, question, before, { focus: false });
      } catch (problem) {
        if (problem.status === 401) throw problem;
        if (loading.isConnected && panel.open) {
          results.replaceChildren(h("p", { class: "helper" }, "暂时无法重新核对交班记录，请重试。"));
        }
      }
    },
  });
  return panel;
}

function planRegisterPanel() {
  const draft = deskFormDraft("plan-register", deskRegisterScope());
  const output = h("div", { "aria-live": "polite" });
  const originNames = { hospital: "院内预约核对", manual: "本地录入" };
  let generation = 0;
  let lastScopeUpdate;
  function clear() {
    generation += 1;
    delete panel.dataset.planRegisterVisit;
    output.replaceChildren();
  }
  async function read(number, source, { before, revision } = {}) {
    clear();
    const pending = generation;
    panel.dataset.planRegisterVisit = number.trim().toLowerCase();
    const params = new URLSearchParams({ number, source });
    if (before) params.set("before", String(before));
    if (revision) params.set("revision", revision);
    const result = await request("/api/team/plan-register?" + params, undefined, {}, followupRequestTimeoutMs);
    if (pending !== generation || !panel.isConnected || !panel.open) return;
    draft.fields = {};
    draft.case = undefined;
    panel.dataset.planRegisterVisit = result.visit;
    const heading = h("h3", { tabindex: "-1" }, "随访 " + caseRef(result.visit) + " 的签发记录");
    const status = result.backup_stopped ? "备份恢复后已停止" : result.withdrawn ? "计划已撤下" : "";
    const versionStatus = revision ? status : "最新签发为第 " + result.latest_revision + " 版" + (status ? " · " + status : "");
    const signedTime = revision ? shanghaiInputTime : when;
    output.replaceChildren(heading, ...(versionStatus ? [h("p", {}, versionStatus)] : []),
      result.entries.length ? h("ol", { class: "checkin-list" }, result.entries.map(row =>
        h("li", { class: "care-message" }, h("strong", {}, "第 " + row.revision + " 版 · " + originNames[row.source]),
          h("p", {}, "签发于 ", h("time", { datetime: row.published_at }, signedTime.format(new Date(row.published_at)))),
          h("p", {}, "该版复诊日期 ", h("time", { datetime: row.appointment }, row.appointment)))))
        : h("p", {}, revision ? "没有可核对的第 " + revision + " 版签发记录。" : "所选来源没有可查看的签发记录。"));
    if (!revision && result.next_before) {
      output.append(button("查看更早的签发记录", "secondary",
        control => run(control, () => read(result.visit, source, { before: result.next_before }))));
    }
    output.append(callbackRegisterPanel(result.visit));
    heading.focus();
  }
  const form = formNode([
    field("number", "随访编号（12 位或完整编号）", "", { id: "plan-register-number", maxlength: "32" }),
    field("revision", "签发版次（选填）", "", { id: "plan-register-revision", required: false,
      inputmode: "numeric", pattern: "[1-9][0-9]*", maxlength: "19" }),
    h("label", { class: "pilot-field" }, "签发来源", h("select", { name: "source" },
      h("option", { value: "all" }, "全部来源"), h("option", { value: "hospital" }, originNames.hospital),
      h("option", { value: "manual" }, originNames.manual))),
  ], "查询签发记录", values => read(values.number, values.source, { revision: values.revision }));
  const panel = h("details", { class: "panel care-detail", id: "plan-register" },
    h("summary", {}, icon("ledger"), "计划签发登记"), form, output);
  const available = overview.actor.role === "terminal" ? null : (activeDeskSearch()?.result.visits ?? overview.visits);
  if (draft.case && available && !available.some(row => row.id === draft.case)) {
    draft.fields = {};
    draft.case = undefined;
    output.textContent = "随访归属有更新，请重新查询。";
  }
  retainDeskPanel(panel, draft);
  retainDeskForm(form, draft);
  function trackDraftCase() {
    clear();
    const number = form.elements.number.value.trim().toLowerCase();
    const matches = /^(?:[a-f0-9]{12}|[a-f0-9]{32})$/.test(number) && available?.filter(row => row.id.startsWith(number));
    draft.case = matches?.length === 1 ? matches[0].id : undefined;
    if (draft.case) panel.dataset.planRegisterVisit = draft.case;
  }
  if (draft.case) panel.dataset.planRegisterVisit = draft.case;
  form.addEventListener("input", trackDraftCase);
  panel.addEventListener("toggle", () => {
    if (!panel.open) clear();
    if (draft.case) panel.dataset.planRegisterVisit = draft.case;
  });
  panel.addEventListener("register-scope-changed", event => {
    if (event.detail && event.detail === lastScopeUpdate) return;
    lastScopeUpdate = event.detail;
    clear();
    if (Object.keys(draft.fields).length) form.reset();
    draft.fields = {};
    draft.case = undefined;
    output.textContent = "随访归属或院内名册有更新，请重新查询。";
  });
  return panel;
}

function terminalWindowPanel() {
  const view = terminalWindow;
  function eventText(event) {
    if (event.kind === "callback") return "已约回拨";
    if (event.kind === "carried_callback") return "原约回拨 · 已到时，尚无本次结果";
    if (event.kind === "carried_contact") return "前一时段的缺报 · 尚无回访记录";
    if (event.kind === "cutoff") return event.elapsed ? "已到签到截止 · 待系统登记" : "签到截止 · 未填可能需回访";
    if (event.kind === "unscheduled") return event.contact_status === "not_reached"
      ? "未接通 · 待安排回拨" : "已接通 · 待约时间";
    if (event.next_callback) return "缺报已转入回访 · 回拨约在 " + when.format(new Date(event.next_callback));
    if (["booked", "awaiting_time"].includes(event.contact_status)) return "缺报已转入同一回访";
    if (event.contact_status === "not_reached") return "缺报已转入回访 · 未联系上，待跟进";
    return "缺报已转入回访 · 待护士处理";
  }
  const result = view.result;
  const body = result && h("section", { class: "terminal-window-results", "aria-label": "交班时段事项" },
    h("h3", { id: "terminal-window-title", tabindex: "-1" }, "交班事项"),
    h("p", { class: "helper" }, when.format(new Date(result.start)) + " 至 " + when.format(new Date(result.end))
      + "（截止前） · 核对于 " + when.format(new Date(result.as_of))),
    view.needsRefresh && h("div", { class: "care-outcome" },
      h("p", { role: "status" }, "暂时无法更新，以下是上次核对的交班事项。"),
      button("重新读取这段交班事项", "secondary", control => run(control, () => resumeTerminalWindow(view)),
        { id: "terminal-window-retry" })),
    result.checkins?.total > 0 && h("section", { class: "care-outcome" },
      h("h4", {}, "已到截止的签到 · " + result.checkins.total + " 次"),
      h("ul", { class: "shift-event-list" },
        h("li", {}, "截止前已报 " + result.checkins.on_time),
        h("li", {}, "截止后补报 " + result.checkins.late),
        h("li", {}, "患者已跳过 " + result.checkins.skipped),
        h("li", {}, "截止后仍未报 " + result.checkins.unreported))),
    result.cases.length ? h("ol", { class: "checkin-list" }, result.cases.map(item =>
      h("li", { class: "care-message" },
        h("strong", {}, "随访 " + caseRef(item.id)),
        h("p", {}, (view.needsRefresh ? "上次核对护士 " : "当前负责护士 ") + item.nurse),
        h("div", { class: "team-tags" },
          !view.needsRefresh && !item.nurse_available && statusTag("waiting", item.eligible_successor ? "护士需交接" : "暂无有权限的接手护士"),
          item.patient_entry_stopped && statusTag("waiting", "患者入口已停用 · 先核实")),
        h("ul", { class: "shift-event-list" }, item.events.map(event =>
          h("li", {}, event.at && h("time", { datetime: event.at }, when.format(new Date(event.at)) + " "), eventText(event),
            event.last_attempt && h("span", { class: "helper" },
              " · 上次登记未接通 ", h("time", { datetime: event.last_attempt }, when.format(new Date(event.last_attempt))))))),
        button("打开原随访交接", "secondary", control => run(control, async () => {
          lastDeskPoll = deskPollSequence;
          const result = await readDeskSearch(item.id);
          if (terminalWindow !== view) return;
          deskSearchDraft = deskSearchQuery = caseRef(item.id);
          deskSearchResults = { query: deskSearchQuery, result, raw: item.id, window: view };
          view.openedFrom = item.id;
          view.openedFromNurse = item.nurse_id;
          onlyDueCallbacks = false;
          deskPageKey = outsideDeskState = deskNotice = undefined;
          staffPolledAt = new Date();
          render();
          (workspace.querySelector("#staffing-" + item.id) || workspace.querySelector("#desk-queue-title"))?.focus();
        }), { id: "terminal-window-case-" + item.id, disabled: view.needsRefresh })))) : h("p", { class: "helper" }, "这个时段没有需要核对的预约、签到截止或待约回拨。"));
  const form = formNode([
    field("start", "开始时间", view.start, { id: "terminal-window-start", type: "datetime-local" }),
    field("end", "结束时间", view.end, { id: "terminal-window-end", type: "datetime-local" }),
  ], "查看交班事项", async values => {
    const range = { start: values.start, end: values.end };
    const next = await readTerminalWindow(range);
    if (terminalWindow !== view) return;
    view.range = range;
    view.result = next;
    view.needsRefresh = false;
    view.openedFrom = undefined;
    render();
    workspace.querySelector("#terminal-window-title")?.focus();
  });
  const rangeChanged = h("p", { class: "helper", role: "status", hidden: true }, "交班时段已修改，请重新查询。");
  function updateRangeVisibility() {
    if (!body) return;
    const dirty = view.start !== view.range.start || view.end !== view.range.end;
    body.hidden = dirty;
    rangeChanged.hidden = !dirty;
  }
  form.addEventListener("input", () => {
    Object.assign(view, Object.fromEntries(new FormData(form)));
    updateRangeVisibility();
  });
  const panel = h("details", { class: "panel care-detail terminal-window", id: "terminal-window", open: view.open },
    h("summary", {}, "按时间看签到与回拨"),
    h("p", { class: "helper" }, "使用北京时间。近况、留言和补告知请在下方「按负责护士查看」核对。实际值班请在院内核实。"),
    form, rangeChanged, body);
  panel.addEventListener("toggle", () => { if (panel.isConnected) view.open = panel.open; });
  updateRangeVisibility();
  return panel;
}

function paperShapePanel(profile) {
  const fields = { paper_title: "标题", paper_date: "日期", paper_text: "摘录" };
  const patterns = profile.patterns;
  const total = patterns.reduce((sum, row) => sum + row.enabled_saves + row.disabled_saves, 0);
  const panel = h("details", { class: "pilot-later" }, h("summary", {}, "本院草稿复测样本"),
    h("p", {}, total ? "本版本累计 " + total + " 次符合条件的草稿组合变化。" : "本版本尚无符合条件的草稿组合。"),
    h("p", { class: "helper" }, "必答项已填全、无需先显示紧急提示时，保存新的纸面字段组合计一次。可用这些次数挑选合成复测样本。"));
  if (total) panel.append(
    h("ul", {}, patterns.map(row => h("li", {}, (row.present.map(key => fields[key]).join("、") || "无纸面字段")
      + " · 补问启用时 " + row.enabled_saves + " 次，停用时 " + row.disabled_saves + " 次"))),
    button("导出复测字段组合", "secondary", () => {
      const url = URL.createObjectURL(new Blob([JSON.stringify(profile, null, 2)], { type: "application/json" }));
      const link = h("a", { href: url, download: "previsit-paper-shapes.json", hidden: true });
      panel.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }));
  return panel;
}

function terminalPrevisitSkill() {
  const path = "/api/terminal/previsit-skill";
  const actor = overview.actor.id;
  if (previsitSkillDesk?.actor !== actor) previsitSkillDesk = { actor, open: false };
  const state = previsitSkillDesk;
  const current = () => state === previsitSkillDesk && overview?.actor.id === actor;
  const output = h("div");
  const panel = h("details", { class: "panel pilot-form-sheet", id: "terminal-previsit-skill", open: state.open },
    h("summary", {}, "纸面报告填写提示"), output);
  const labels = { deployed: "随当前版本启用", paused: "医院终端已停用",
    resumed: "医院终端已启用", needs_review: "待本院终端重新启用" };
  function paint() {
    const data = state.data;
    const grade = data?.evaluation;
    const active = data && ["deployed", "resumed"].includes(data.state);
    output.replaceChildren(h("div", {},
      h("p", {}, "患者开始填写纸面报告后，提示补齐标题、日期和原文。全部留空时可以继续。"),
      data && h("p", {}, labels[data.state] + " · 版本 " + data.manifest.slice(0, 12)),
      data && h("p", { class: "helper" }, "合成演练中，" + grade.discovery_cases + " 个发现用例有 "
        + grade.premature_confirmations + " 个过早提示提交。另用 " + grade.total + " 个用例验收，原流程通过 "
        + grade.baseline_passed + " 个，加入补问后通过 " + grade.candidate_passed + " 个。"),
      data?.profile && paperShapePanel(data.profile),
      data && h("p", { class: "helper" }, "此设置只影响诊前填写提示，纸面资料的提交条件及医生签署流程照常执行。"),
      data?.history.length > 0 && h("details", { class: "pilot-later" }, h("summary", {}, "最近操作（最多十条）"),
        h("ul", {}, data.history.map(row => h("li", {}, row.author + " · " + when.format(new Date(row.at))
          + " · " + (row.operation === "pause" ? "停用" : "启用") + " · " + row.manifest.slice(0, 12))))),
      h("p", { role: "status", class: "helper" }, state.message || ""),
      h("div", { class: "care-actions" },
        button("重新读取提示版本", "subtle", control => run(control, refresh), { disabled: !!state.working }),
        state.pending ? button("核对上次操作", "secondary", control => run(control, change), { disabled: !!state.working }) :
          data && button(active ? "停用补问提示" : "启用补问提示", "secondary", control => run(control, () => {
            state.pending = { operation: active ? "pause" : "resume", basis: data.basis, attempt: crypto.randomUUID() };
            return change();
          }), { disabled: !!state.working }))));
  }
  state.paint = paint;
  async function readVersion() {
    const data = await request(path, undefined, {}, 12000);
    if (!data?.basis || !data.manifest || !data.evaluation || !labels[data.state] || !Array.isArray(data.history)) {
      throw errorMessage(0);
    }
    return data;
  }
  async function refresh() {
    if (!current() || state.working) return;
    state.working = true;
    state.paint();
    try {
      state.data = await readVersion();
      if (!state.pending) state.message = "";
    } catch (problem) {
      if (current() && problem.status === 401) await handleConflict(problem);
      else state.message = "暂时无法读取诊前提示版本。";
    } finally {
      state.working = false;
      if (current()) state.paint();
    }
  }
  async function change() {
    if (!current() || state.working || !state.pending) return;
    state.working = true;
    state.paint();
    try {
      const receipt = await request(path, state.pending, {}, 12000);
      if (!Number.isInteger(receipt.revision)) throw errorMessage(0);
      state.pending = undefined;
      state.data = undefined;
      state.message = "已记录本次操作。";
    } catch (problem) {
      if (current() && problem.status === 401) await handleConflict(problem);
      if (problem.status >= 400 && problem.status < 500 && problem.status !== 408) {
        state.pending = undefined;
        state.data = undefined;
        state.message = problem.message;
      } else {
        state.message = "尚未收到回执，可以核对上次操作。";
      }
    }
    if (current() && !state.pending) {
      try {
        state.data = await readVersion();
      } catch (problem) {
        if (problem.status === 401) await handleConflict(problem);
        else state.message += " 请重新读取提示版本。";
      }
    }
    state.working = false;
    if (current()) state.paint();
  }
  panel.addEventListener("toggle", () => {
    if (!panel.isConnected || !current()) return;
    state.open = panel.open;
    if (state.open && !state.data && !state.message) void refresh();
  });
  paint();
  return panel;
}


function previsitTransferEvidence({ fields, rules, evidence }) {
  const labels = new Map(fields.map(field => [field.name, field.label]));
  return h("ul", {}, rules.map(rule => {
    const present = rule.present.map(name => labels.get(name));
    const ask = labels.get(rule.ask);
    const exceptions = rule.absent.filter(name => name !== rule.ask).map(name => labels.get(name));
    const sources = evidence.find(item => item.ask === rule.ask)?.sources ?? [];
    const condition = present.length > 1 ? "同时填写「" + present.join("」和「") : "已填「" + present[0];
    return h("li", {}, h("p", {}, condition + "」、缺少「" + ask
      + "」时，可邀请患者补充「" + ask + "」。"
      + (exceptions.length ? "已填写「" + exceptions.join("」或「") + "」时不再补问。" : "")),
    h("ul", {}, sources.map(row => h("li", {}, row.label + " · 建议补问 " + row.missing
      + " 次 · 已填齐 " + row.complete + " 次 · 对照无需补问 " + row.contrast + " 次"
      + (row.exceptions ? " · 已有其他记录，无需再问 " + row.exceptions + " 次" : ""),
    row.singleton_contrasts && h("ul", {}, rule.present.map(name =>
      h("li", {}, "只填「" + labels.get(name) + "」无需补问 " + row.singleton_contrasts[name] + " 次")))))));
  }));
}

function terminalPrevisitTransfer() {
  const path = "/api/terminal/previsit-transfer";
  const actor = overview.actor.id;
  if (previsitTransferDesk?.actor !== actor) previsitTransferDesk = { actor, open: false, message: "" };
  const state = previsitTransferDesk;
  const current = () => previsitTransferDesk === state && overview?.actor.id === actor;
  const labels = { insufficient: "证据不足", pending: "待审核", enabled: "已启用", paused: "已暂停", needs_review: "需重新审核" };
  const output = h("div");
  const panel = h("details", { class: "panel pilot-form-sheet", id: "terminal-previsit-transfer", open: state.open },
    h("summary", {}, "专科诊前补问审核"),
    h("p", { class: "helper" }, "反馈来自医生签署诊前记录时主动标记的结果。每项提示须有至少两个其他专科的反馈支持。每个来源都要有建议补问、已填齐和对照无需补问的记录。"),
    h("p", { class: "helper" }, "医院终端逐个专科审核。启用后，患者仍可跳过补问，直接提交。"), output);

  state.paint = focus => {
    const active = document.activeElement;
    const keepFocus = active === document.body || panel.contains(active);
    const profiles = state.profiles ?? [];
    const selected = profiles.find(item => item.specialty === state.specialty) ?? profiles[0];
    const picker = h("select", { id: "previsit-transfer-specialty", disabled: state.working || !!state.pending },
      profiles.map(item => h("option", { value: item.specialty }, item.label)));
    if (selected) picker.value = selected.specialty;
    picker.addEventListener("change", () => {
      state.specialty = picker.value;
      state.message = "";
      state.paint("specialty");
    });
    const status = h("p", { role: "status", tabindex: "-1", class: "helper" },
      state.working ? "正在核对审核状态。" : state.message);
    const action = selected?.state === "enabled" ? "pause" : "enable";
    output.replaceChildren(...[
      selected && h("div", { class: "pilot-field" },
        h("label", { for: picker.id, class: "field-label" }, "审核专科"), picker),
      selected && h("p", {}, h("strong", {}, labels[selected.state])),
      selected?.state === "insufficient" && h("p", { class: "helper" }, "当前专科暂无满足条件的补问提示。"),
      selected?.state === "needs_review" && h("p", { class: "helper" },
        "补问提示目前关闭。现有依据与上次审核不同。" + (selected.rules.length ? "" : "当前暂无可审核的提示。")),
      selected?.rules.length > 0 && previsitTransferEvidence(selected),
      status,
      h("div", { class: "care-actions" }, state.pending
        ? button("核对上次操作", "secondary", () => update(), { disabled: state.working })
        : [button("重新读取审核状态", "subtle", () => update(), { disabled: state.working }),
          selected?.rules.length > 0 && button((action === "pause" ? "暂停" : "启用") + selected.label + "补问提示",
            "secondary", () => update({ specialty: selected.specialty, operation: action, basis: selected.basis,
              attempt: crypto.randomUUID() }), { disabled: state.working })]),
      selected?.history.length > 0 && h("details", { class: "pilot-later" }, h("summary", {}, "最近审核记录"),
        h("ol", {}, selected.history.map(row => h("li", {}, h("details", {},
          h("summary", {}, "第 " + row.revision + " 次 · " + (row.operation === "enable" ? "启用" : "暂停")
            + " · " + row.author + " · " + when.format(new Date(row.at))),
          row.suspended_at && h("p", { class: "helper" }, "反馈发生变化，系统于 " + when.format(new Date(row.suspended_at)) + " 停用了该次审核。"),
          previsitTransferEvidence(row.policy))))))].filter(Boolean));
    if (focus === "specialty") picker.focus({ preventScroll: true });
    if (focus === "status" && keepFocus && panel.open) status.focus({ preventScroll: true });
  };

  async function update(payload = state.pending, focus = true) {
    if (!current() || state.working) return;
    state.working = true;
    state.pending = payload;
    state.message = "";
    state.paint();
    try {
      if (payload) {
        const receipt = await request(path, payload, {}, followupRequestTimeoutMs);
        if (!Number.isInteger(receipt.revision)) throw errorMessage(0);
        state.pending = undefined;
        state.message = "已记录本次操作。";
      }
    } catch (problem) {
      if (current() && problem.status === 401) await handleConflict(problem);
      else if (problem.status >= 400 && problem.status < 500 && problem.status !== 408) {
        state.pending = undefined;
        state.message = problem.message;
      } else state.message = "尚未收到回执，可以核对上次操作。";
    }
    if (current() && !state.pending) {
      state.profiles = undefined;
      try {
        state.evidenceRead = request(path, undefined, {}, followupRequestTimeoutMs);
        const data = await state.evidenceRead;
        if (!Array.isArray(data.profiles)) throw errorMessage(0);
        state.profiles = data.profiles;
      } catch (problem) {
        if (problem.status === 401) await handleConflict(problem);
        else state.message += "暂时无法读取审核状态，请重试。";
      } finally {
        state.evidenceRead = undefined;
      }
    }
    state.working = false;
    if (current()) state.paint(focus ? "status" : undefined);
  }

  panel.addEventListener("toggle", () => {
    if (!panel.isConnected || !current() || state.open === panel.open) return;
    state.open = panel.open;
    if (state.open && !state.pending) void update(undefined, false);
  });
  state.refreshOpen = async () => {
    if (!panel.isConnected || !panel.open || state.pending) return;
    if (state.evidenceRead) await state.evidenceRead.catch(() => {});
    if (state.open && !state.pending) await update(undefined, false);
  };
  state.paint();
  return panel;
}


function terminalGuideImprovements() {
  const path = "/api/terminal/guide-improvements";
  const actor = overview.actor.id;
  if (guideImprovementDesk?.actor !== actor) guideImprovementDesk = { actor, open: false };
  const state = guideImprovementDesk;
  const output = h("div");
  const details = h("details", { class: "panel pilot-form-sheet terminal-guide-improvements",
    id: "terminal-guide-improvements", open: state.open },
    h("summary", {}, "患者资料检索改进"),
    h("p", { class: "helper" }, "将患者常用说法对应到已有的公开资料。发布后用于新的随访问答。"),
    output);
  const statusLabel = { pending: "待审核", active: "已发布", stale: "需要重新核对", rolled_back: "已停用" };
  const current = () => overview?.actor.id === actor && state === guideImprovementDesk;
  const status = message => h("p", { class: "care-outcome", role: "status", tabindex: "-1",
    id: "guide-improvement-outcome" }, message);

  function paint({ focus = false } = {}) {
    if (!current()) return;
    const pending = state.action;
    output.replaceChildren(h("div", {},
      state.message && status(state.message),
      state.reading && h("p", { class: "helper", role: "status" }, "正在读取可审核的说法。"),
      pending ? button(pending.receipt ? "重新读取发布状态" : "核对本次操作", "secondary",
        control => run(control, () => operate(pending))) :
        button("刷新可审核说法", "subtle", control => run(control, () => read()), { disabled: !!state.reading }),
      state.data && (state.data.items.length ? h("ul", { class: "checkin-list" }, state.data.items.map(item =>
        h("li", { class: "care-message guide-improvement-item" },
          h("h3", {}, item.label), statusTag(item.state === "active" ? "open" : "waiting", statusLabel[item.state]),
          h("p", {}, "匹配资料 ", safeLink(item.evidence.title, item.evidence.url)),
          h("p", { class: "helper" }, item.evidence.publisher + " · " + item.evidence.section),
          h("p", { class: "helper" }, "复核日期 " + item.evidence.review_by),
          item.threshold_met && h("p", { class: "helper" }, "过去 " + state.data.window_days
            + " 天至少有 " + state.data.threshold + " 份独立随访使用这类说法时未找到资料。"),
          Number.isInteger(item.grade.total) ? h("p", { class: "helper" },
            "合成评测 · 现用 " + item.grade.before + "/" + item.grade.total
            + " · 启用后 " + item.grade.after + "/" + item.grade.total
            + (item.grade.control_ok ? " · 对照用例已通过" : " · 对照用例需要核对"))
            : h("p", { class: "helper" }, "当前资料待复核。"),
          item.author && h("p", { class: "helper" }, item.author + " · " + when.format(new Date(item.at))),
          !pending && h("div", { class: "care-actions" },
            item.can_publish && button("核对后发布此说法", "secondary", control => run(control, () => begin(item, "publish"))),
            item.can_rollback && button("停用此说法", "subtle", control => run(control, () => begin(item, "rollback")))))))
        : h("p", { class: "helper" }, "暂无可审核的说法。"))));
    if (focus) output.querySelector("#guide-improvement-outcome")?.focus({ preventScroll: true });
  }

  async function read({ showFailure = true } = {}) {
    if (state.reading) return false;
    state.reading = true;
    paint();
    try {
      const data = await request(path);
      if (!current() || !Array.isArray(data.items)) return false;
      state.data = data;
      return true;
    } catch (problem) {
      if (problem.status === 401) await handleConflict(problem);
      else if (current() && showFailure) state.message = "暂时无法读取可审核的说法。";
      return false;
    } finally {
      state.reading = false;
      paint();
    }
  }

  function begin(item, operation) {
    const pending = { label: item.label, payload: { expression: item.id, operation,
      basis: item.basis, attempt: crypto.randomUUID() } };
    return operate(pending);
  }

  async function operate(pending) {
    if (!current()) return;
    state.action = pending;
    state.message = "正在核对本次操作。";
    paint({ focus: true });
    try {
      if (!pending.receipt) {
        const receipt = await request(path, pending.payload);
        if (!Number.isInteger(receipt.revision)) throw errorMessage(0);
        pending.receipt = receipt;
      }
      if (!current()) return;
      const changed = pending.payload.operation === "publish" ? "已发布这项说法。" : "已停用这项说法。";
      state.message = changed;
      const loaded = await read({ showFailure: false });
      if (!current()) return;
      if (loaded) state.action = undefined;
      else state.message = changed + " 最新状态暂未读到。";
    } catch (problem) {
      if (!current()) return;
      if (problem.status === 401) await handleConflict(problem);
      else if (problem.status >= 400 && problem.status < 500) {
        state.action = undefined;
        state.message = problem.message;
        await read({ showFailure: false });
      } else {
        state.message = "暂时无法确认结果，可以核对本次操作。";
      }
    }
    paint({ focus: true });
  }

  details.addEventListener("toggle", () => {
    if (!details.isConnected || !current()) return;
    state.open = details.open;
    if (details.open && !state.data && !state.reading && !state.message) void read();
  });
  paint();
  return details;
}


function terminalAppointmentText(status) {
  const signal = status.hospital_appointment_read;
  if (!status.hospital_configured) return "院内接口未配置，可继续处理已有随访。";
  if (!signal || signal.state === "not_observed") return "近 15 分钟暂无院内预约读取记录。";
  const text = {
    responded: "最近一次院内预约读取收到了响应",
    offline: "最近一次院内预约读取未完成",
    denied: "最近一次院内预约读取被院内接口拒绝",
    invalid: "最近一次院内预约读取返回的内容无法解析",
  }[signal.state];
  return text && Number.isFinite(Date.parse(signal.observed_at))
    ? text + " · 约 " + when.format(new Date(signal.observed_at)) : "最近的院内预约读取状态暂不可用。";
}

function terminalPushStatus(status) {
  const delivery = status.device_reminder_health;
  if (!delivery) return "";
  const messages = [];
  if (delivery.stalled) {
    messages.push(delivery.last_scan ? "设备提醒任务长时间未更新 · 上次 " + when.format(new Date(delivery.last_scan)) + "。"
      : "设备提醒任务尚未完成首次检查。");
  }
  if (delivery.unconfirmed_attempts > 0) {
    messages.push("近 " + delivery.observation_minutes + " 分钟有 " + delivery.unconfirmed_attempts + " 次设备提醒发送未确认。");
  }
  if (delivery.gone_attempts > 0) {
    messages.push("近 " + delivery.observation_minutes + " 分钟有 " + delivery.gone_attempts + " 次设备提醒因订阅失效未送出。");
  }
  if (messages.length && !status.cadence_health.stalled) messages.push("站内签到可继续使用。");
  return messages.join("");
}

function terminalScopePairForm(staff) {
  const actor = overview.actor.id;
  if (terminalScopePair?.actor !== actor) terminalScopePair = { actor, values: {}, open: false };
  const draft = terminalScopePair;
  const options = role => staff.filter(person => person.role === role).map(person => [person.id, person.label]);
  const doctors = options("doctor");
  const nurses = options("nurse");
  if ((!doctors.length || !nurses.length) && !draft.pending && !draft.message) return null;

  function selectedProof(values) {
    const doctor = staff.find(person => person.id === values.doctor && person.role === "doctor");
    const nurse = staff.find(person => person.id === values.nurse && person.role === "nurse");
    if (!doctor || !nurse || !values.subject?.trim() || !values.label?.trim()) return null;
    const proof = { basis: terminal.scope_basis, doctor_version: String(doctor.scope_version),
      nurse_version: String(nurse.scope_version) };
    return { proof, key: JSON.stringify([values.subject, values.label, doctor.id, nurse.id, proof]) };
  }
  if (draft.confirmed && draft.confirmed !== selectedProof(draft.values)?.key) {
    draft.confirmed = undefined;
    draft.message = "所选医护的名册已有变化。请重新核对患者和人员。";
  }
  const response = h("p", { id: "terminal-pair-result", class: "helper", role: "status", tabindex: "-1" }, draft.message);
  const confirm = h("input", { type: "checkbox", name: "confirmed", required: true, value: "1" });
  confirm.checked = !!draft.confirmed;
  const form = formNode([
    field("subject", "本次授权的院内患者标识", draft.values.subject ?? "", { id: "paired-subject", maxlength: 64 }),
    field("label", "本次授权的患者显示名", draft.values.label ?? "", { id: "paired-label", maxlength: 80 }),
    selector("doctor", "授权给哪位随访医生", doctors, { id: "paired-doctor", initial: draft.values.doctor }),
    selector("nurse", "授权给哪位随访护士", nurses, { id: "paired-nurse", initial: draft.values.nurse }),
    h("label", { class: "hospital-reference-confirm" }, confirm, "我已在院内核对患者与这两名医护"),
  ], "保存两人授权", async values => {
    if (draft.pending) return savePair();
    const confirmed = selectedProof(values);
    if (!confirmed || confirmed.key !== draft.confirmed) {
      confirm.checked = false;
      draft.confirmed = undefined;
      throw new Error("请重新核对患者标识与所选医护。");
    }
    draft.pending = { ...values, ...confirmed.proof, request_id: crypto.randomUUID() };
    await savePair();
  });
  const remember = event => {
    if (draft.pending) return;
    const source = event.target;
    if (source === confirm) {
      draft.confirmed = confirm.checked ? selectedProof(draft.values)?.key : undefined;
    }
    else if (["subject", "label", "doctor", "nurse"].includes(source.name) && draft.values[source.name] !== source.value) {
      draft.values[source.name] = source.value;
      confirm.checked = false;
      draft.confirmed = undefined;
    }
    draft.open = true;
  };
  form.addEventListener("input", remember);
  form.addEventListener("change", remember);

  async function savePair() {
    let saved;
    try {
      saved = await request("/api/terminal/scope-team", draft.pending);
      if (typeof saved?.recorded_at !== "string" || typeof saved.current !== "boolean") throw errorMessage(0);
    } catch (problem) {
      if (terminalScopePair !== draft || overview?.actor.id !== actor) return;
      if (problem.status === 401) throw problem;
      const definitive = problem.status >= 400 && problem.status < 500;
      if (definitive) draft.pending = undefined;
      draft.confirmed = undefined;
      draft.open = true;
      draft.message = definitive ? problem.message : "授权结果待确认。可以按原请求核对本次授权。";
      if (problem.code === "scope_team_changed") await refreshDesk().catch(() => render());
      else render();
      workspace.querySelector("#terminal-pair-result")?.focus();
      return;
    }
    if (terminalScopePair !== draft || overview?.actor.id !== actor) return;
    draft.pending = undefined;
    draft.confirmed = undefined;
    draft.values = {};
    draft.open = true;
    draft.message = saved.current ? "所选医生和护士的名册授权已保存。"
      : "原提交已保存。之后有授权变更，请核对当前名册。";
    try {
      await refreshDesk();
    } catch {
      draft.message += " 名册列表暂未更新。";
      render();
    }
    workspace.querySelector("#terminal-pair-result")?.focus();
  }

  const panel = h("details", { class: "pilot-later", id: "terminal-scope-pair", open: draft.open },
    h("summary", {}, "为同一位患者授权医生和护士"), response,
    draft.pending ? button("核对本次授权", "secondary", control => run(control, savePair)) : form);
  panel.addEventListener("toggle", () => { if (panel.isConnected) draft.open = panel.open; });
  return panel;
}

function terminalPage() {
  if (!terminal) return h("p", { class: "helper" }, "医院终端暂不可用。");
  const search = activeDeskSearch();
  const currentDesk = search ? { ...terminal, ...search.result } : terminal;
  const names = terminalStaffNames(currentDesk.staff);
  const roster = currentDesk.staff.map(person => ({ ...person, label: names.get(person.id) }));
  const staff = roster.filter(person => !person.revoked);
  const nurses = staff.filter(person => person.role === "nurse").map(person => [person.id, person.label]);
  const doctors = staff.filter(person => person.role === "doctor").map(person => [person.id, person.label]);
  const owned = currentDesk.visits.map(item => ({ ...item,
    nurse: names.get(item.nurse_id) || item.nurse, doctor: names.get(item.doctor_id) || item.doctor }));
  const current = owned.filter(item => !item.recovery);
  const due = dueCallbacks(current);
  const pending = pendingCallbackHandoffs(current);
  const responsible = new Set(owned.map(item => item.nurse_id));
  const nurseOptions = roster.filter(person => person.role === "nurse" &&
    (responsible.has(person.id) || person.id === terminalNurseFilter));
  const shiftOwner = !deskSearchQuery && nurseOptions.find(person => person.id === terminalNurseFilter);
  const assigned = shiftOwner ? owned.filter(item => item.nurse_id === shiftOwner.id) : [];
  const withWork = assigned.filter(nurseShiftWork);
  const withoutWork = assigned.filter(item => !nurseShiftWork(item));
  const leftShift = shiftOwner ? owned.filter(item => item.nurse_id !== shiftOwner.id &&
    terminalHandoffDrafts.get("nurse-" + item.id)?.from === shiftOwner.id) : [];
  const responsibleDoctors = new Set(owned.map(item => item.doctor_id));
  const doctorOptions = roster.filter(person => person.role === "doctor"
    && (responsibleDoctors.has(person.id) || person.id === terminalDoctorFilter));
  const doctorOwner = !deskSearchQuery && doctorOptions.find(person => person.id === terminalDoctorFilter);
  const forDoctor = doctorOwner ? owned.filter(item => item.doctor_id === doctorOwner.id) : owned;
  const canGroup = !deskSearchQuery && !shiftOwner && !onlyDueCallbacks && !onlyPendingHandoffs;
  const rows = deskSearchQuery ? search ? owned : matchingDeskVisits(owned, true)
    : shiftOwner ? [...withWork, ...withoutWork, ...leftShift] : onlyDueCallbacks ? due : onlyPendingHandoffs ? pending
      : deskLane === "all" ? forDoctor : forDoctor.filter(item => item.queue_lane === deskLane);
  const view = deskSearchQuery ? "search/" + deskSearchQuery : (shiftOwner ? "shift/" + shiftOwner.id : onlyDueCallbacks ? "callbacks"
    : onlyPendingHandoffs ? "handoffs" : (doctorOwner?.id || "site") + "/" + deskLane);
  const { visible, navigation } = deskSearchPage(rows, "terminal/" + view);
  const onlyMatch = search?.result.total === 1 && visible[0];
  const selected = onlyMatch && [caseRef(onlyMatch.id), onlyMatch.id.toUpperCase()].includes(deskSearchReference())
    ? onlyMatch.id : undefined;
  const listed = new Set(visible.map(item => item.id));
  const otherReceipts = [...terminalHandoffDrafts].filter(([key, draft]) =>
    draft.uncertain && draft.requestId && (!listed.has(draft.visit) || (shiftOwner && key.startsWith("doctor-"))));
  const focusedList = !canGroup || !!doctorOwner;
  const receiptNurse = shiftOwner && terminalShiftReceipt && owned.find(item => item.id === terminalShiftReceipt)?.nurse;
  const verified = verifiedTerminalHandoff;
  const verifiedRows = search?.window && verified?.visit !== search.raw ? terminal.visits : owned;
  const verifiedRow = verified?.currentRead && verifiedRows.find(item => item.id === verified.visit);
  const verifiedOwner = verifiedRow && (names.get(verifiedRow[verified.role + "_id"]) || verifiedRow[verified.role]);
  const scheduleHealth = currentDesk.cadence_health;
  const update = button("立即更新", "subtle", control => run(control, refreshTerminalDesk), { id: "terminal-refresh" });
  const records = h("div", { class: "desk-records" }, terminalHandoffRegister(selected),
    !deskSearchQuery && terminalWindowPanel(), planRegisterPanel());
  return h("div", { class: "staff-desk" }, deskHeading("院内运维", "医院随访终端", update, true),
  h("p", { id: "terminal-appointment-read", class: "terminal-appointment-read", role: "status" },
    terminalAppointmentText(currentDesk)),
  h("nav", { class: "desk-tools", "aria-label": "终端常用操作" },
    deskLink("terminal-handoff-register", "交班原件", "handoff"),
    !deskSearchQuery && deskLink("terminal-window", "时段查询", "clock"),
    deskLink("plan-register", "签发登记", "ledger"),
    !focusedList && deskLink("terminal-previsit-transfer", "分科审核", "check"),
    !focusedList && deskLink("terminal-provisioning", "医护账号", "staff")),
  !deskSearchQuery && h("div", { class: "terminal-work-filters" },
    callbackFilter(due.length, "查看全部随访", () => {
      terminalNurseFilter = terminalDoctorFilter = "";
      terminalShiftReceipt = undefined;
      onlyPendingHandoffs = false;
    }), terminalHandoffFilter(pending.length),
    nurseOptions.length > 0 && terminalOwnerPicker("nurse", nurseOptions),
    doctorOptions.length > 0 && terminalOwnerPicker("doctor", doctorOptions)),
  !focusedList && h("div", { class: "team-metrics" },
    metric("待生成邀请", current.filter(item => !item.stopped && !item.invitation_at).length, "staff"),
    metric(["待回复", h("span", { class: "metric-threshold" }, "超过 24 小时")], current.filter(item => item.overdue).length, "chat"),
    metric("未核对近况", current.reduce((total, item) => total + item.unread_checkins, 0), "heart"),
    metric("签到待回访", current.reduce((total, item) => total + item.contact_due - (item.callback_planned || 0), 0), "clock"),
    metric("责任人需处理", owned.filter(item => item.owner_unavailable).length, "check")),
  canGroup && staffQueueTabs(forDoctor),
  !focusedList && owned.some(item => item.recovery && item.recovery.decision !== "keep_stopped")
    && h("p", { class: "care-outcome", role: "status" }, "备份中的随访需要逐例核对后恢复。"),
  deskUpdateStrip(),
  scheduleHealth?.stalled && h("p", { class: "care-outcome", role: "status" }, scheduleHealth.last_tick
    ? "签到提醒暂未更新 · 上次 " + when.format(new Date(scheduleHealth.last_tick))
    : "签到提醒尚未开始。"),
  h("p", { class: "care-outcome", id: "terminal-push-health", role: "status" }, terminalPushStatus(currentDesk)),
  staffCredential && h("section", { class: "panel pilot-receipt", "aria-label": "新账号访问码" },
    h("strong", {}, "新医护账号访问码"), h("p", { class: "helper" }, "请通过院内核实过身份的渠道交给本人。"),
    h("input", { "aria-label": "新医护账号访问码", value: staffCredential, readonly: true }),
    button("关闭访问码", "subtle", () => { staffCredential = undefined; render(); })),
  h("div", { class: focusedList ? "team-single" : "pilot-overview terminal-grid" },
    h("div", { class: "terminal-column" },
      h("section", { class: "panel care-detail", "aria-label": "随访运营" },
        h("h2", { id: "desk-queue-title", tabindex: "-1" }, deskSearchQuery ? deskQueueTitle(rows)
          : shiftOwner ? shiftOwner.label + "的交班清单" : doctorOwner ? doctorOwner.label + "的随访"
            : onlyDueCallbacks ? "到时回拨 · " + due.length
            : onlyPendingHandoffs ? "接班后尚无回访记录 · " + pending.length : "随访交接"),
        shiftOwner && h("p", { class: "helper shift-summary" }, "当前负责 " + assigned.length + " 例 · " + withWork.length
          + " 例有护士待办。请逐例确认接手人，接手后将继续跟进这位患者的新近况和护士待回复留言。"),
        terminalHandoffStorageUnavailable && h("p", { class: "helper", role: "status" },
          "当前浏览器只在本页保留待核对的交接。"),
        otherReceipts.length > 0 && h("section", { "aria-label": "其他待核对交接" },
          otherReceipts.map(([key, draft]) => h("div", { class: "care-outcome" },
            h("p", { id: "review-" + key, role: "status", tabindex: "-1" },
              "随访 " + caseRef(draft.visit) + " 的交接结果待确认。",
              draft.receiptChecked && "暂未查到这次交接的保存记录。"),
            button("核对本次交接", "secondary", control => run(control, () => checkHandoffReceipt(key)))))),
        verified && h("p", { id: "verified-terminal-handoff", class: "care-outcome shift-receipt",
          role: "status", tabindex: "-1" }, "随访 " + caseRef(verified.visit) + " 的这次交接已保存。",
          "原请求接手人 " + verified.requestedName + "。", verifiedOwner
            ? "当前负责" + roleNames[verified.role] + "是 " + verifiedOwner + "。"
            : "当前责任人暂未核实，请读取最新清单。"),
        shiftOwner && terminalShiftReceipt && verified?.visit !== terminalShiftReceipt
          && h("p", { id: "terminal-shift-receipt", class: "care-outcome shift-receipt",
          role: "status", tabindex: "-1" }, "随访 " + caseRef(terminalShiftReceipt) + " 交接已保存。"
          + (receiptNurse ? "当前由" + receiptNurse + "负责。" : "该随访已离开交班清单。")),
        visible.length ? h("ol", { class: "checkin-list handoff-list" }, visible.map(item =>
          h("li", { class: "care-message" },
            h("strong", { id: "staffing-" + item.id, tabindex: "-1" }, item.doctor + " · " + item.nurse),
            h("p", { class: "handoff-meta" }, h("span", {}, "随访编号 " + caseRef(item.id)),
              h("span", {}, (item.stopped ? "原复诊 " : "复诊 ") + item.appointment)),
            !deskSearchQuery && onlyPendingHandoffs && h("p", { class: "helper" }, "接班于 ",
              h("time", { datetime: item.callback_handoff.assigned_at }, when.format(new Date(item.callback_handoff.assigned_at)))),
            h("div", { class: "team-tags" },
              item.recovery ? statusTag("waiting", item.recovery.decision === "keep_stopped" ? "保持停止"
                : item.recovery.decision === "resume" ? "待重新签发" : "恢复待核对")
                : !!item.stopped && statusTag("closed", item.withdrawn ? "已撤下" : "已结束"),
              shiftOwner && (item.nurse_id !== shiftOwner.id ? statusTag("closed", "已离开清单 · 待核对")
                : !item.stopped && !nurseShiftWork(item) && statusTag("open", "仍在随访 · 暂无护士待办")),
              !item.nurse_available && statusTag("waiting", "护士需交接"),
              !item.doctor_available && statusTag("waiting", "医生需交接"),
              item.rebooking_phase && statusTag("open", (item.recovery ? "备份时" : "")
                + (item.rebooking_phase === "doctor" ? "改约待医生核对" : "改约待护士核对")),
              !item.recovery && item.overdue && statusTag("waiting", "待回复超过 24 小时"),
              item.last_action === "ask" && statusTag("open", (item.recovery ? "备份时" : "") + (item.escalated ? "待医生回复" : "待护士回复")),
              item.unread_checkins > 0 && statusTag("open", (item.recovery ? "备份时 " : "") + item.unread_checkins + " 条近况未核对"),
              item.referred_checkins > 0 && statusTag("waiting", (item.recovery ? "备份时 " : "") + item.referred_checkins + " 条近况待医生回复"),
              item.report_reply_state && statusTag(item.report_reply_state === "opened" ? "done" : "open",
                item.report_reply_state === "opened" ? "患者已查看最近一份近况回复" : "最近一份近况回复待患者查看"),
              !item.recovery && callbackTag(item, "签到待回访"),
              callbackHandoffTag(item.callback_handoff),
              item.appointment_notice && statusTag("waiting", item.recovery ? "备份时复诊待补告知" : "复诊待补告知"),
              item.trend_due > 0 && statusTag("waiting", (item.recovery ? "备份时" : "") + "连续变化待复核"),
              !item.recovery && item.ortho_pending && statusTag("open", (item.previsit_specialty || "") + "待接诊"),
              !item.stopped && statusTag("open", item.patient_opened_at ? "已收到患者端打开请求" : item.invitation_at ? "已生成邀请" : "待生成邀请")),
            item.appointment_notice && h("p", { class: "helper" }, appointmentNoticeText(item.appointment_notice)),
            item.id === selected && callbackRegisterPanel(item.id, { caseEntry: true }),
            terminalHandoff(item, "nurse", nurses.filter(([id]) => item.eligible_owner_ids.includes(id))),
            !shiftOwner && terminalHandoff(item, "doctor", doctors.filter(([id]) => item.eligible_owner_ids.includes(id))),
            item.recovery && terminalRecoveryCase(item))))
          : h("p", { class: "helper team-inline" }, rows.length ? "本页待办已更新。" : deskSearchQuery ? "当前没有匹配的随访编号。"
            : shiftOwner ? "当前没有分配给这位护士的随访。"
            : onlyDueCallbacks ? "当前没有已到时的回拨。"
              : onlyPendingHandoffs ? "当前没有接班后尚未处理的回访。"
                : deskLane !== "all" ? emptyStaffLane() : "当前没有需要跟踪的随访计划。"), navigation)),
    focusedList ? records : h("div", { class: "terminal-column terminal-tools" },
      h("div", { class: "desk-section" }, h("h2", {}, "交班与登记"), deskLink("desk-queue-title", "回到随访交接", "up")),
      records,
      h("h2", {}, "审核与管理"),
      overview.guide_improvements && terminalGuideImprovements(),
      overview.previsit_skill_review && terminalPrevisitSkill(),
      terminalPrevisitTransfer(),
      toolLearningReview({ h, button, request }),
      terminalProvisioning(staff.length),
      terminal.hospital_configured && (staff.length > 0 || terminalScopePair?.pending || terminalScopePair?.message) &&
        h("section", { class: "panel pilot-form-sheet" }, h("h2", {}, "院内名册权限"),
          terminalScopePairForm(staff),
          staff.length > 0 && terminalScopeEditor(staff),
          staff.length > 0 && terminalScopeEditor(staff, true)),
      h("section", { class: "panel care-detail", "aria-label": "医护名册" }, h("h2", {}, "医护名册"),
        roster.length ? h("ul", { class: "checkin-list" }, roster.map(person =>
          h("li", { class: "terminal-person" },
            h("div", {}, h("strong", {}, person.label), h("p", { class: "helper" },
              roleNames[person.role] + " · " + (person.revoked ? "已停用" : person.scope_count + " 位院内患者"))),
            !person.revoked && button("停用", "subtle", control => run(control, () => revokeStaff(control, person)),
              { "aria-label": "停用 " + person.label })))) : h("p", { class: "helper team-inline" }, "还没有医护账号。")))));
}

async function revokeStaff(control, person) {
  const payload = { account: person.id };
  let message;
  try {
    const impact = await request("/api/terminal/revoke-impact", payload, {}, followupRequestTimeoutMs);
    if (!/^[a-f0-9]{64}$/.test(impact?.basis) || !Number.isInteger(impact.assigned) || !Number.isInteger(impact.uncovered)) {
      throw errorMessage(0);
    }
    payload.basis = impact.basis;
    message = impact.assigned ? "当前清单中仍负责 " + impact.assigned + " 份随访。"
      + (impact.uncovered ? "其中 " + impact.uncovered + " 份暂无可接手的" + roleNames[person.role] + "。" : "")
      + "停用不会自动交接。" : "当前清单中没有该账号负责的随访。";
  } catch (problem) {
    if (problem.status && problem.status < 500 && problem.status !== 408) throw problem;
    message = "暂时无法核对受影响的随访。请取消并重试。停用不会自动交接。";
  }
  if (!control.isConnected) return;
  const target = person.label + "（" + roleNames[person.role] + "）";
  if (payload.basis) {
    if (!window.confirm(message + "\n确认停用 " + target + " 的账号并结束现有会话？")) return;
  } else if (window.prompt(message + "\n如需立即停用 " + target + " 并结束现有会话，请输入「紧急停用」。") !== "紧急停用") return;
  await request("/api/terminal/revoke", payload);
  await refreshDesk();
}

function terminalScopeEditor(staff, revoke = false) {
  const draft = deskFormDraft(revoke ? "revoke-scope" : "grant-scope");
  const accountId = revoke ? "revoke-scope" : "scope-account";
  const notice = h("p", { class: "helper", role: "status", id: accountId + "-notice" });
  const form = formNode([
    selector("account", revoke ? "撤回哪位医护的权限" : "授权给",
      staff.map(person => [person.id, revoke ? person.label : person.label + " · " + roleNames[person.role]]), { id: accountId }),
    notice,
    field("subject", revoke ? "撤回的院内患者标识" : "院内患者标识", "", {
      id: revoke ? "revoke-subject" : "subject", maxlength: 64,
    }),
    !revoke && field("label", "患者显示名", "", { maxlength: 80 }),
  ], revoke ? "撤回权限" : "保存授权", async values => {
    await request("/api/terminal/scope", revoke ? { ...values, label: "" } : values);
    draft.fields = {};
    form.reset();
    await refreshDesk();
  });
  retainDeskForm(form, draft);
  const account = form.elements.account;
  account.setAttribute("aria-describedby", notice.id);
  const showNotice = () => {
    notice.hidden = !draft.recipientUnavailable;
    notice.textContent = draft.recipientUnavailable ? "原选择的医护账号已不可用，请重新选择。" : "";
  };
  account.addEventListener("change", () => {
    draft.recipientUnavailable = false;
    showNotice();
  });
  showNotice();
  if (!revoke) return form;
  const panel = h("details", { class: "pilot-later" }, h("summary", {}, "撤回患者授权"), form);
  retainDeskPanel(panel, draft);
  return panel;
}

function terminalProvisioning(staffCount) {
  const draft = deskFormDraft("provision-staff");
  const form = formNode([
    field("name", "医护姓名", "", { maxlength: 80 }),
    selector("role", "岗位", [["doctor", "医生"], ["nurse", "护士"]]),
  ], "创建账号", async values => {
    const result = await request("/api/terminal/staff", values);
    draft.open = true;
    draft.fields = {};
    staffCredential = result.access_code;
    form.reset();
    await refreshDesk();
    workspace.querySelector('input[aria-label="新医护账号访问码"]')?.focus();
  });
  const panel = h("details", { class: "panel pilot-form-sheet terminal-provisioning", id: "terminal-provisioning" },
    h("summary", {}, "创建医护账号"), form);
  retainDeskForm(form, draft);
  retainDeskPanel(panel, draft, staffCount === 0);
  return panel;
}

async function refreshTerminalDesk() {
  const epoch = accountReadSequence;
  const scope = deskRegisterScope();
  const review = previsitTransferDesk?.refreshOpen();
  const handoffRegister = () => terminalHandoffRegisterContext.get(workspace.querySelector("#terminal-handoff-register"));
  let register;
  await refreshDesk(() => { register = handoffRegister()?.read(); });
  if (epoch !== accountReadSequence) return;
  const control = workspace.querySelector("#terminal-refresh");
  if (control) control.disabled = true;
  try {
    await Promise.all([
      register && deskRegisterScope() === scope && handoffRegister()?.recheck(register),
      review,
    ]);
  } finally {
    if (control) control.disabled = false;
  }
}

function staffQueueFiltered(isTerminal) {
  return !deskSearchQuery && (onlyDueCallbacks || deskLane !== "all" || (isTerminal
    ? onlyPendingHandoffs || !!terminalNurseFilter || !!terminalDoctorFilter
    : onlyUnopenedInvitations || onlyAppointmentNotices || onlyCallbackSuggestions));
}

function outsideWorkKeys(desk, isTerminal) {
  const invites = !isTerminal && onlyUnopenedInvitations;
  const paper = !isTerminal && onlyAppointmentNotices;
  const keys = new Set();
  for (const row of desk?.visits || []) {
    const inGroup = paper ? row.appointment_notice : invites ? row.invitation_unopened_since
      : !isTerminal && onlyCallbackSuggestions ? row.callback_suggestion : isTerminal && onlyPendingHandoffs
      ? row.callback_handoff?.state === "pending"
      : onlyDueCallbacks ? row.contact_due && row.callback_at && !row.callback_planned && !callbackSubmissions.has(row.contact_task)
        : deskLane === "all" || row.queue_lane === deskLane;
    const inOwner = !isTerminal || ((!terminalNurseFilter || row.nurse_id === terminalNurseFilter)
      && (!terminalDoctorFilter || row.doctor_id === terminalDoctorFilter));
    if (row.recovery_history || row.recovery || (inGroup && inOwner)) continue;
    const prefix = row.id + "/";
    for (const version of row.unread_checkin_versions || []) keys.add(prefix + "unread/" + version);
    for (const version of row.referred_checkin_versions || []) keys.add(prefix + "referred/" + version);
    if (!isTerminal && row.callback_suggestion) keys.add(prefix + "callback-suggestion/" + row.callback_suggestion);
    if (row.appointment_notice) keys.add(prefix + "appointment-notice/" + row.appointment_notice.cycle);
    if (row.contact_due && !row.callback_planned) {
      const step = row.callback_needs_booking ? "book" : "contact";
      keys.add(prefix + step + "/" + (row.contact_task || ""));
    }
    if ((isTerminal || row.rebooking_phase === "nurse") && row.rebooking_phase && !row.withdrawn) {
      keys.add(prefix + "rebooking/" + (row.rebooking_task || row.rebooking_phase));
    }
    if (row.callback_handoff?.state === "pending") keys.add(prefix + "handoff/" + row.callback_handoff.assigned_at);
    if ((row.last_action === "ask" || row.last_request === "ask") && (isTerminal || !row.escalated)) {
      keys.add(prefix + "question/" + row.escalated + "/" + (row.last_question_at || ""));
    }
    if (isTerminal) {
      for (let index = 0; index < row.trend_due; index += 1) keys.add(prefix + "trend/" + index);
      if (row.owner_unavailable) keys.add(prefix + "owner");
    } else if (row.doctor_work) {
      for (const [kind, value] of Object.entries(row.doctor_work)) {
        keys.add(prefix + kind + "/" + (typeof value === "object" ? value.id : value));
      }
    }
    if (row.ortho_pending) keys.add(prefix + "ortho");
    if (row.queue_lane === "priority") keys.add(prefix + "priority");
  }
  return keys;
}

function trackOutsideWork(previous, next, isTerminal) {
  if (!staffQueueFiltered(isTerminal)) return false;
  if (isTerminal && outsideDeskState && outsideDeskState.snapshot === next) return outsideDeskState.pending.size > 0;
  const observed = outsideDeskState?.observed ?? outsideWorkKeys(previous, isTerminal);
  const latest = outsideWorkKeys(next, isTerminal);
  const pending = new Set([...latest].filter(key => !observed.has(key) || outsideDeskState?.pending.has(key)));
  outsideDeskState = { snapshot: next, observed: latest, pending };
  return pending.size > 0;
}

async function refreshDesk(beforeRender, timeoutMs, returnToQueue = false) {
  if (!overview) return;
  lastDeskPoll = deskPollSequence;
  const actor = overview.actor;
  const isTerminal = actor.role === "terminal";
  const previous = isTerminal ? terminal : overview;
  const editing = isTerminal
    ? [...workspace.querySelectorAll("details[data-desk-visit][open]")].map(node => node.dataset.deskVisit) : [];
  const search = !returnToQueue && activeDeskSearch();
  if (search) {
    const result = await readDeskSearch(search.raw, search.result.page);
    deskSearchResults = { ...search, result };
    if (isTerminal && verifiedTerminalHandoff && (!search.window || search.raw === verifiedTerminalHandoff.visit)) {
      verifiedTerminalHandoff.currentRead = true;
    }
  } else if (isTerminal) {
    terminal = await readDesk(true, returnToQueue ? terminal : undefined, undefined, timeoutMs);
    if (!previous) restoreTerminalHandoffMarkers();
    if (verifiedTerminalHandoff) verifiedTerminalHandoff.currentRead = true;
  }
  else await reloadOverview(timeoutMs, returnToQueue ? overview : undefined);
  staffPolledAt = new Date();
  if (actor.id !== overview.actor.id) {
    render();
    return;
  }
  const next = search ? deskSearchResults.result : isTerminal ? terminal : overview;
  const outside = isTerminal ? trackOutsideWork(previous, next, true) : deskNotice === "outside";
  if (editing.length && onlyDueCallbacks && !deskSearchQuery) {
    const visible = new Set(dueCallbacks(next.visits).map(row => row.id));
    if (next.visits.some(row => editing.includes(row.id) && !visible.has(row.id))) onlyDueCallbacks = false;
  }
  deskNotice = staffQueueFiltered(isTerminal) && outside ? "outside" : undefined;
  let recoveredShiftReceipt = false;
  if (isTerminal) {
    for (const [key, draft] of terminalHandoffDrafts) {
      if (!draft.confirmed) continue;
      if (terminalNurseFilter && draft.from === terminalNurseFilter && key.startsWith("nurse-")) {
        terminalShiftReceipt = draft.visit;
        recoveredShiftReceipt = true;
      }
      terminalHandoffDrafts.delete(key);
    }
  }
  beforeRender?.();
  if (isTerminal) saveTerminalHandoffMarkers();
  if (!staffQueueFiltered(isTerminal)) {
    outsideDeskState = undefined;
    if (deskNotice === "outside") deskNotice = undefined;
  }
  const paint = () => {
    const active = document.activeElement;
    const paperField = active?.closest("#new-paper-plan") && active.matches("input, textarea, select") ? active.id : "";
    const selection = paperField && typeof active.selectionStart === "number"
      ? [active.selectionStart, active.selectionEnd, active.selectionDirection] : null;
    const paperOptionsOpen = workspace.querySelector("#new-paper-plan-options")?.open;
    deskPageIds = undefined;
    deskPageAnchor = active?.closest("[data-desk-visit]")?.dataset.deskVisit || editing[0];
    if (deskPageAnchor && deskLane !== "all"
      && next.visits.some(row => row.id === deskPageAnchor && row.queue_lane !== deskLane)) {
      deskLane = "all";
    }
    render();
    if (paperOptionsOpen) workspace.querySelector("#new-paper-plan-options")?.setAttribute("open", "");
    if (paperField) {
      const editor = workspace.querySelector("#new-paper-plan #" + paperField);
      editor?.focus({ preventScroll: true });
      if (editor && selection) editor.setSelectionRange(...selection);
    }
    if (recoveredShiftReceipt) workspace.querySelector("#verified-terminal-handoff, #terminal-shift-receipt")?.focus();
  };
  const composing = workspace.querySelector("#new-paper-plan[data-composing]:focus-within");
  if (composing) {
    const later = () => {
      composing.removeEventListener("compositionend", later);
      composing.removeEventListener("focusout", later);
      window.setTimeout(() => {
        if (!composing.isConnected || overview?.actor.id !== actor.id || busy) return;
        if (composing.matches("[data-composing]:focus-within")) waitForInput();
        else if (document.activeElement !== composing.querySelector('[type="submit"]')) paint();
      }, 0);
    };
    const waitForInput = () => {
      composing.addEventListener("compositionend", later, { once: true });
      composing.addEventListener("focusout", later, { once: true });
    };
    waitForInput();
    return;
  }
  paint();
}

async function pollDeskSearch(active) {
  const epoch = accountReadSequence;
  const sequence = ++deskPollSequence;
  const current = () => sequence > lastDeskPoll && epoch === accountReadSequence
    && active === activeDeskSearch() && !busy && !document.hidden && !visit;
  try {
    const result = await readDeskSearch(active.raw, active.result.page, active.result);
    if (!current()) return;
    lastDeskPoll = sequence;
    staffPolledAt = new Date();
    const stamp = workspace.querySelector("#staff-freshness");
    if (result === active.result) {
      if (stamp) stamp.textContent = "更新于 " + when.format(staffPolledAt);
      return;
    }
    const focus = document.activeElement;
    const callbackRegister = workspace.querySelector(".case-callback-register[open]");
    const editing = callbackRegister || workspace.querySelector("#terminal-handoff-register[open]")
      || workspace.querySelector("details[data-desk-visit][open], details[data-plan-register-visit][open]")
      || focus?.closest("#desk-search-query");
    const visible = new Set(result.visits.map(row => row.id));
    const lost = active.result.visits.some(row => !visible.has(row.id));
    if (editing && (!lost || (overview.actor.role === "terminal" && !callbackRegister))) {
      updateDeskNotice("changed");
      return;
    }
    updateDeskNotice(undefined);
    deskSearchResults = { ...active, result };
    if (lost && focus?.id === "desk-search-query" && overview.actor.role !== "terminal") {
      // Remove transferred cases immediately without detaching the search input during composition.
      const list = workspace.querySelector("#desk-team-search-results");
      const nextList = teamOverview().querySelector("#desk-team-search-results");
      if (list && nextList) {
        list.replaceWith(nextList);
        if (stamp) stamp.textContent = "更新于 " + when.format(staffPolledAt);
        return;
      }
    }
    render();
    if (focus?.dataset.case) focusDeskCase(focus.dataset.case);
    else if (focus?.closest("#desk-team-search-results, .case-callback-register") || focus?.id === "desk-queue-title") {
      workspace.querySelector("#desk-queue-title")?.focus({ preventScroll: true });
    }
  } catch (problem) {
    if (!current()) return;
    lastDeskPoll = sequence;
    if (problem.status === 401) await handleConflict(problem);
    else {
      const stamp = workspace.querySelector("#staff-freshness");
      if (stamp) stamp.textContent = "更新失败，请稍后重试。";
    }
  }
}

async function pollDesk() {
  if (busy || document.hidden || visit || !overview || (!teamRole() && overview.actor.role !== "terminal")) return;
  const search = activeDeskSearch();
  const registerOpen = overview.actor.role !== "terminal" && workspace.querySelector("details[data-plan-register-visit]");
  if (search && !registerOpen) return pollDeskSearch(search);
  const before = overview;
  const previousTerminal = terminal;
  const sequence = ++deskPollSequence;
  const epoch = accountReadSequence;
  const current = () => sequence > lastDeskPoll && epoch === accountReadSequence && before === overview
    && previousTerminal === terminal && !busy && !document.hidden && !visit;
  try {
    const isTerminal = before.actor.role === "terminal";
    const desk = await readDesk(isTerminal, isTerminal ? previousTerminal : before);
    if (!current()) return;
    lastDeskPoll = sequence;
    if (!isTerminal && desk.actor.id !== before.actor.id) {
      await start();
      return;
    }
    if (!isTerminal && hospitalDraft?.subject && !desk.patients.some(row => row.subject === hospitalDraft.subject)) {
      const section = workspace.querySelector(".pilot-his-form");
      const focusInPreview = section?.contains(document.activeElement);
      hospitalDraft = undefined;
      publishAttempt = undefined;
      if (section) {
        overview = { ...overview, patients: desk.patients };
        section.replaceWith(hospitalForm(false, true));
        if (focusInPreview) workspace.querySelector("#hospital-patient")?.focus({ preventScroll: true });
      }
    }
    const projection = data => isTerminal
      ? [data?.staff, data?.visits, data?.hospital_configured, data?.cadence_health.stalled,
        data?.cadence_health.stalled ? data.cadence_health.last_tick : null]
      : [data.visits, data.nurses, data.patients, data.hospital];
    const previous = isTerminal ? previousTerminal : overview;
    const changed = previous !== desk && JSON.stringify(projection(previous)) !== JSON.stringify(projection(desk));
    const register = !isTerminal && before !== desk && workspace.querySelector("details[data-plan-register-visit]");
    if (register) {
      const number = register.dataset.planRegisterVisit;
      const moved = number && before.visits.some(row => row.id.startsWith(number))
        && !desk.visits.some(row => row.id.startsWith(number));
      if (moved || JSON.stringify(before.patients) !== JSON.stringify(desk.patients)) {
        register.dispatchEvent(new CustomEvent("register-scope-changed", { detail: deskValidators.get(desk) }));
      }
    }
    if (isTerminal) {
      const signal = workspace.querySelector("#terminal-appointment-read");
      const status = terminalAppointmentText(desk);
      if (signal && signal.textContent !== status) signal.textContent = status;
      const delivery = workspace.querySelector("#terminal-push-health");
      const reminder = terminalPushStatus(desk);
      if (delivery && delivery.textContent !== reminder) delivery.textContent = reminder;
    }
    const outside = trackOutsideWork(previous, desk, isTerminal);
    const focus = document.activeElement;
    const filterFocused = ["due-callback-filter", "terminal-handoff-filter",
      "terminal-nurse-filter", "terminal-doctor-filter"].includes(focus?.id)
      || focus?.id?.startsWith("desk-lane-");
    const nurseFilter = !isTerminal && before.actor.role === "nurse" && !deskSearchQuery && [
      [onlyUnopenedInvitations, "nurse-invitation-filter", "nurse-invite-"],
      [onlyAppointmentNotices, "nurse-appointment-notice-filter", "nurse-paper-"],
      [onlyCallbackSuggestions, "nurse-suggestion-filter", "nurse-suggestion-"],
    ].find(([selected]) => selected);
    const nurseFilterFocus = nurseFilter && focus?.id &&
      (focus.id === "desk-queue-title" || focus.id === nurseFilter[1] || focus.id.startsWith(nurseFilter[2]));
    const editing = staffCredential || hospitalDraft || workspace.querySelector("details[open]")
      || (workspace.contains(focus) && !filterFocused && !focus.dataset.case
        && focus.matches("button, a, input, textarea, select, summary"));
    updateDeskNotice(outside ? "outside" : changed && editing && !nurseFilterFocus ? "changed" : undefined);
    const stamp = workspace.querySelector("#staff-freshness");
    if (changed && editing && !nurseFilterFocus) {
      if (!isTerminal && deskSearchQuery) discardTransferredSearchResults(desk, focus);
      return;
    }
    staffPolledAt = new Date();
    if (isTerminal) terminal = desk;
    const restoredHandoff = isTerminal && !previousTerminal && restoreTerminalHandoffMarkers();
    if (changed || restoredHandoff) {
      if (!isTerminal) useOverview(desk);
      render();
      if (focus?.tagName === "H1") headingFocus();
      else if (focus?.dataset.case) focusDeskCase(focus.dataset.case);
      else if (nurseFilterFocus) {
        (document.getElementById(focus.id) || workspace.querySelector("#desk-queue-title"))?.focus({ preventScroll: true });
      }
      else if (filterFocused || ["desk-queue-title", "terminal-shift-receipt", "verified-terminal-handoff"].includes(focus?.id)) {
        document.getElementById(focus.id)?.focus({ preventScroll: true });
      }
    } else if (stamp) stamp.textContent = "更新于 " + when.format(staffPolledAt);
  } catch (problem) {
    if (!current()) return;
    lastDeskPoll = sequence;
    if (problem.status === 401) await handleConflict(problem);
    else {
      const stamp = workspace.querySelector("#staff-freshness");
      if (stamp) stamp.textContent = "更新失败，请稍后重试。";
    }
  }
}

function retireOpenCallback(panel, next, active) {
  if (overview.actor.role !== "nurse") return;
  const tasks = updates.cadence.tasks;
  const previous = tasks.find(task => task.kind === "contact" && !task.closed_at);
  const closed = previous && next.tasks.find(task => task.id === previous.id && task.closed_at);
  if (!closed) return;
  const card = panel.querySelector("#cadence-work-" + closed.id);
  if (!card) return;
  const submission = callbackSubmissions.get(closed.id);
  const cancelledDraft = submission?.operation !== "booking" && callbackDrafts.delete(closed.id);
  const replacement = cadenceTask(closed, "nurse", cancelledDraft);
  if (card.querySelector(".cadence-history[open]")) replacement.querySelector(".cadence-history")?.setAttribute("open", "");
  const moveFocus = card.contains(active);
  updates.cadence = { ...updates.cadence, tasks: tasks.map(task => task.id === closed.id ? closed : task) };
  card.replaceWith(replacement);
  reconcileVoiceInput();
  if (moveFocus) (replacement.querySelector(".callback-receipt") || replacement).focus({ preventScroll: true });
  return true;
}

function refreshFocusedCallback(panel, next, active) {
  if (overview.actor.role !== "nurse") return;
  const state = updates.cadence;
  const previous = state.tasks.find(task => task.kind === "contact" && !task.closed_at);
  const task = previous && next.tasks.find(item => item.id === previous.id && !item.closed_at);
  if (!task) return;
  const changed = task.basis !== previous.basis;
  const suggestionChanged = task.patient_suggestion?.id !== previous.patient_suggestion?.id;
  if (!changed && !suggestionChanged && task.callback_planned === previous.callback_planned) return;
  const card = panel.querySelector("#cadence-work-" + task.id);
  if (!card) return;
  let editor = card.querySelector(".cadence-editor");
  const note = card.querySelector(".callback-note-editor");
  if (!editor?.open && !note?.open && !card.contains(active)) return;

  const actions = card.querySelector(".cadence-contact-actions");
  const actionFocus = actions.contains(active);
  const gateFocus = editor?.querySelector(".cadence-editor-gate").contains(active);
  const saveFocus = editor?.querySelector('button[type="submit"]') === active;
  const draft = callbackDrafts.get(task.id);
  if (changed && callbackCanSchedule(task) && (draft || editor?.open || actionFocus)) {
    callbackDrafts.set(task.id, {
      time: draft?.time ?? editor?.querySelector("input").value ?? "", basis: draft?.basis ?? previous.basis,
      suggestion: draft?.suggestion,
      newAttempt: draft?.newAttempt || task.attempt_count > previous.attempt_count,
    });
  }
  updates.cadence = { ...state, tasks: state.tasks.map(item => item.id === task.id ? task : item) };

  if (!editor && !note?.open) {
    const replacement = cadenceTask(task, "nurse");
    card.replaceWith(replacement);
    reconcileVoiceInput();
    (replacement.querySelector(".cadence-editor-gate button") || replacement).focus({ preventScroll: true });
    return true;
  }

  if (!editor && callbackCanSchedule(task)) {
    editor = callbackEditor(task);
    note.before(editor);
  }
  if (note) {
    updateCallbackNoteEditor(note, task);
    reconcileVoiceInput();
  }
  card.querySelector(".cadence-contact-summary").replaceWith(callbackSnapshot(task));
  if (active.id === "apply-patient-suggestion-" + task.id) {
    (card.querySelector("#" + active.id) || card).focus({ preventScroll: true });
  }
  card.querySelector(".cadence-contact-reason").textContent = callbackReason(task);
  if (!changed) {
    if (editor && suggestionChanged) updateCallbackEditor(editor, task);
    const nextActions = callbackActions(task);
    actions.replaceWith(nextActions);
    if (actionFocus) {
      (nextActions.querySelector(`[data-callback-action="${active.dataset.callbackAction}"]`) || card)
        .focus({ preventScroll: true });
    }
    return true;
  }
  const phone = card.querySelector("[data-callback-number]");
  if (phone) {
    const focused = phone.contains(active);
    const replacement = nurseCallbackNumber(task);
    phone.replaceWith(replacement);
    if (focused) replacement.querySelector("summary").focus({ preventScroll: true });
  }
  const history = card.querySelector(".cadence-history");
  if (history) {
    const replacement = callbackHistory(task);
    replacement.open = history.open;
    history.replaceWith(replacement);
    if (history.contains(active)) replacement.querySelector("summary").focus({ preventScroll: true });
  } else if (task.attempts.length || task.bookings.length) {
    actions.before(callbackHistory(task));
  }
  actions.replaceWith(callbackActions(task));
  if (editor) updateCallbackEditor(editor, task);
  if (editor && callbackNeedsReview(task) && (actionFocus || gateFocus || saveFocus)) {
    editor.open = true;
    editor.querySelector(".cadence-editor-gate button").focus({ preventScroll: true });
  }
  return true;
}

function refreshFocusedTrend(panel, next, active) {
  if (overview.actor.role !== "doctor") return false;
  const card = active.closest(".cadence-trend") || panel.querySelector(".case-evidence[open]")?.closest(".cadence-trend");
  if (!card || !panel.contains(card)) return false;
  const editor = card.querySelector(".cadence-review-editor");
  if (!editor) return false;
  const previous = currentTrend(card.id.slice("cadence-work-".length));
  if (!previous) return false;
  const task = next.tasks.find(item => item.id === previous.id) || { ...previous, unavailable: true };
  const changed = previous.basis !== task.basis || previous.closed_at !== task.closed_at
    || !!previous.unavailable !== !!task.unavailable;
  const state = updates.cadence;
  const added = next.tasks.filter(item => item.kind === "trend" && !item.closed_at && !state.tasks.some(old => old.id === item.id));
  if (!changed && !added.length) return false;
  updates.cadence = { ...state, tasks: [...added, ...state.tasks.map(item => item.id === task.id ? task : item)] };
  if (added.length) panel.querySelector(".cadence-trend").before(...added.map(item => trendCard(item, "doctor")));
  if (!changed) return true;

  const draft = cadenceReviewDrafts.get(task.id);
  const input = editor.querySelector("textarea");
  if (!draft && !previous.closed_at) {
    cadenceReviewDrafts.set(task.id, { basis: previous.basis, text: input.value, plan: replyPlanStamp() });
  }
  const gate = editor.querySelector(".cadence-review-gate");
  const relocate = gate.contains(active) || active === input.form.querySelector('button[type="submit"]');
  card.querySelector(".care-message-meta").replaceWith(trendHeader(task));
  card.querySelector(".cadence-review-completed").replaceWith(trendCompletion(task));
  const evidence = card.querySelector(".evidence-details");
  evidence.querySelector("summary").textContent = trendEvidenceTitle(task);
  evidence.querySelector("ol").replaceWith(trendEvidence(task));
  if (!task.closed_at && !task.unavailable) evidence.open = true;
  paintTrendEditor(editor, task);
  if (relocate) (gate.querySelector("button") || gate.querySelector("[role=status]")).focus({ preventScroll: true });
  return true;
}

function checkinReadStatus() {
  const message = updates.reportRead?.message;
  return h("div", { id: "checkin-read-status", hidden: !message },
    message && h("p", { class: "helper", role: "status" }, message),
    message && button("重新读取近况", "secondary", control => {
      control.focus({ preventScroll: true });
      return run(control, () => refreshReportedCheckins({ control }));
    }));
}

function checkinReadNotice(message) {
  if (updates.reportRead.message === message) return;
  updates.reportRead.message = message;
  const region = workspace.querySelector("#checkin-read-status");
  const focus = region?.contains(document.activeElement);
  const refreshed = checkinReadStatus();
  region?.replaceWith(refreshed);
  if (focus) refreshed.querySelector("button").focus({ preventScroll: true });
}

function activeDoctorReport(list) {
  if (overview.actor.role !== "doctor" || !list) return null;
  const focused = document.activeElement.closest('[id^="report-reply-work-"]');
  const reading = list.querySelector(".case-evidence[open]")?.closest('[id^="report-reply-work-"]');
  const section = focused && list.contains(focused) ? focused : reading;
  if (!section) return null;
  const id = section.id.slice("report-reply-work-".length);
  const input = document.getElementById("report-" + id);
  return input && section.contains(input) ? { id, section, input } : null;
}

function flagUpdatedDoctorReport(work, next) {
  if (!work || next.revision !== visit.revision || next.reply_draft_scope !== visit.reply_draft_scope) return false;
  const previous = updates.entries.find(item => item.id === work.id);
  const current = next.entries.find(item => item.id === work.id);
  if (!previous || !current || (previous.amendment_id === current.amendment_id && current.doctor_pending)) return false;
  if (work.section.querySelector("[data-report-inline-review]")) return true;

  const caseId = visit.id;
  const report = work.id;
  const draft = reportReplyDrafts.get(report) || { basis: previous.amendment_id || "", plan: replyPlanStamp() };
  reportReplyDrafts.set(report, { ...draft, text: work.input.value, reviewRequired: true });
  work.input.form.querySelector('button[type="submit"]').disabled = true;
  const message = h("p", { class: "helper", role: "status" }, current.doctor_pending
    ? "患者已更正这条近况。回复草稿已保留，请先查看更新。" : "这条近况的处理状态已更新。请核对当前记录。");
  const review = button("查看最新近况", "secondary", control => run(control, async () => {
    const selection = [work.input.selectionStart, work.input.selectionEnd, work.input.selectionDirection];
    try {
      await refreshCheckinRecord(caseId, report);
    } catch (problem) {
      if ([401, 403, 404].includes(problem.status)) throw problem;
      if (message.isConnected) message.textContent = "最新近况暂时读不到，回复草稿仍在。可以再试。";
      return;
    }
    if (visit?.id !== caseId) return;
    const item = document.getElementById("checkin-" + report);
    item?.querySelector("#report-" + report)?.setSelectionRange(...selection);
    item?.querySelector("[data-report-review-continue]")?.focus({ preventScroll: true });
  }));
  work.input.form.before(h("div", { class: "care-outcome", "data-report-inline-review": "" },
    message, h("div", { class: "care-actions" }, review)));
  return true;
}

async function refreshReportedCheckins({ control, version } = {}) {
  const before = updates;
  if (!before || !["nurse", "doctor"].includes(overview?.actor.role)) return;
  const read = before.reportRead ??= {};
  if (version !== undefined) read.wanted = version;
  if (read.inFlight) return;
  const target = read.wanted;
  const receipts = before.nurseCheckinReceipts;
  const current = () => before === updates && receipts === before.nurseCheckinReceipts;
  const list = () => workspace.querySelector("#checkin-entries");
  const inNotice = () => document.activeElement.closest("#checkin-read-status");
  const mayReplace = node => !voiceInputActiveIn(node) && (inNotice()
    || (control && document.activeElement === document.body)
    || (!node?.contains(document.activeElement) && !node?.querySelector(".case-evidence[open]")));
  const defer = () => {
    read.deferred = true;
    checkinReadNotice("近况有更新。准备好后可重新读取。");
  };
  const nodeBefore = list();
  if (!mayReplace(nodeBefore)) {
    const work = activeDoctorReport(nodeBefore);
    if (!work) {
      defer();
      return;
    }
    if (read.snapshot?.cadence.checkin_version === target) {
      flagUpdatedDoctorReport(work, read.snapshot);
      return;
    }
  }
  read.deferred = false;
  read.inFlight = true;
  try {
    const next = await request(endpoint("checkins"), undefined, {}, followupRequestTimeoutMs);
    if (!current() || read.wanted !== target) return;
    if (!Array.isArray(next?.entries) || !Number.isInteger(next.cadence?.checkin_version)
      || next.cadence.checkin_version < target) throw errorMessage(0);
    const node = list();
    if (!mayReplace(node)) {
      read.snapshot = next;
      if (flagUpdatedDoctorReport(activeDoctorReport(node), next)) read.deferred = true;
      else defer();
      return;
    }
    const focus = node?.querySelector("#checkin-read-status")?.contains(document.activeElement);
    const reportDisclosures = 'details:is([id^="amendment-history-"], [id^="checkin-reply-source-"])';
    const expanded = new Set(Array.from(node?.querySelectorAll(reportDisclosures + "[open]") || [],
      history => history.id));
    updates.entries = next.entries;
    updates.counts = next.counts;
    updates.nurseCheckinReceipts = undefined;
    read.shown = next.cadence.checkin_version;
    read.snapshot = read.message = undefined;
    const refreshed = checkinEntries(false);
    for (const history of refreshed.querySelectorAll(reportDisclosures)) {
      history.open = expanded.has(history.id);
    }
    node?.replaceWith(refreshed);
    if (focus) (refreshed.querySelector("#checkin-history") || workspace.querySelector("#checkin-title"))
      ?.focus({ preventScroll: true });
  } catch (problem) {
    if (!current()) return;
    if ([401, 404].includes(problem.status)) {
      if (control) throw problem;
      if (!busy) await handleConflict(problem);
    } else {
      if (activeDoctorReport(list())) read.deferred = true;
      checkinReadNotice("最新近况暂时无法读取。以下仍是上次读到的记录。");
    }
  } finally {
    read.inFlight = false;
    if (current() && read.wanted !== target) void refreshReportedCheckins();
  }
}

function refreshInvitationStatus(invitation) {
  if (!invitation || invitation.revision !== visit.revision) return;
  const oldReceipt = workspace.querySelector("#invite-receipt");
  const receiptFocused = oldReceipt?.contains(document.activeElement);
  const superseded = discardOldInvitationReceipt(invitation.version);
  const changed = invitation.issued_at !== visit.invitation_at || invitation.opened_at !== visit.patient_opened_at
    || invitation.version !== visit.invitation_version;
  if (!superseded && !changed) return;
  visit.invitation_at = invitation.issued_at;
  visit.patient_opened_at = invitation.opened_at;
  visit.invitation_version = invitation.version;
  const contact = updates.cadence?.tasks.find(task => task.kind === "contact" && !task.closed_at);
  const reason = contact && document.getElementById("cadence-work-" + contact.id)?.querySelector(".cadence-contact-reason");
  if (reason) reason.textContent = callbackReason(contact);
  if (superseded) oldReceipt?.remove();
  const card = workspace.querySelector("#team-invitation-status");
  if (!card) return;
  const focus = card.contains(document.activeElement) ? document.activeElement.id : "";
  const refreshed = teamStatus();
  card.replaceWith(refreshed);
  if (focus || (superseded && receiptFocused)) (document.getElementById(focus) || refreshed).focus({ preventScroll: true });
}

function discardOldInvitationReceipt(version) {
  if (bedsideReceipt?.visit !== visit.id || bedsideReceipt.invitation === version) return false;
  closeOpenBedside?.();
  receipt = null;
  bedsideReceipt = undefined;
  invitationReceiptSuperseded = true;
  return true;
}

async function pollCadence() {
  const panel = workspace.querySelector("#cadence-status");
  if (busy || activeVisitRead || document.hidden || !visit || !panel || !updates?.cadence) return;
  const before = updates;
  const previousCadence = before.cadence;
  const read = visitReadSequence;
  const sequence = ++cadencePollSequence;
  const current = () => !busy && !activeVisitRead && !document.hidden && sequence > lastCadencePoll
    && read === visitReadSequence && before === updates && previousCadence === before.cadence && panel.isConnected;
  let restoreEditor;
  try {
    const headers = visit.inbox ? { "X-Continu-Inbox": visit.revision + ":" + visit.inbox.marker } : {};
    const patientView = overview.actor.role === "patient";
    if (patientView && before.entries.length && Number.isInteger(previousCadence.checkin_version)) {
      headers["X-Continu-Checkins"] = previousCadence.checkin_version + ":" + before.entries.map(item => item.id).join(",");
    }
    const { inbox, rebooking, invitation, response_window: responseWindow, checkin_updates: checkinUpdates,
      ortho_cursor: orthoCursor, ...next }
      = await request(endpoint("cadence"), undefined, headers);
    if (!current()) return;
    if (!Array.isArray(next.replies) || typeof next.date !== "string") throw errorMessage(0);
    lastCadencePoll = sequence;
    workspace.querySelector('.case-evidence[open]')
      ?.dispatchEvent(new Event("check-evidence-scope"));
    if (reportSubmission?.saved) reportSubmission.callbackRead = true;
    const initialFocus = document.activeElement;
    if (workspace.hasAttribute("data-compact-viewport")) restoreEditor = anchorPatientEditor();
    const interacting = panel.contains(initialFocus) && initialFocus.matches("button, a, input, textarea, select, summary");
    const received = next.reception && applyPatientReception(next.reception);
    const questionChanged = applyQuestionInbox(inbox);
    if (patientView) refreshPatientResponseHours(responseWindow, next.reception?.revision);
    if (orthoCursor) {
      if (patientView && personalAnswer?.preparation) {
        const record = personalAnswer.preparation.items.find(item => item.kind === "previsit");
        if (record?.source_round !== orthoCursor.round || record.version !== orthoCursor.version ||
            record.chart !== orthoCursor.chart) clearPreparationReview();
      }
      const previsit = workspace.querySelector("#orthopedic-previsit");
      if (previsit) previsit.dispatchEvent(new CustomEvent("orthopedic-progress", { detail: orthoCursor }));
      if (!previsit && patientView && !visit.recovery) {
        visit.previsit_specialty = orthoCursor.specialty_label;
        workspace.querySelector("#followup-appointment-header")?.after(orthopedicPrevisitPanel(true));
      }
    }
    if (overview.actor.role === "nurse") refreshInvitationStatus(invitation);
    if (!updates.planNeedsRefresh && (!rebooking || rebooking.revision === visit.revision)
        && JSON.stringify(rebooking) !== JSON.stringify(visit.rebooking)) {
      visit.rebooking = rebooking || undefined;
      refreshRebookingPanel({ preserveFocus: true });
    }
    if (patientView) retryPatientHistoryReceipts();
    for (const [id, opening] of pendingReportOpens) void saveReportOpening(id, opening);
    const newReplies = JSON.stringify(next.replies) !== JSON.stringify(previousCadence.replies);
    if (newReplies || received) {
      updates.cadence = { ...previousCadence, replies: next.replies, ...(next.reception && { reception: next.reception }) };
    }
    if (newReplies || received || questionChanged) updateCadenceReplies(newReplies);
    refreshPatientCallback(panel, next.callback, false, next.callback_availability ?? null);
    if (overview.actor.role === "patient" && "next_action" in next && !updates.planNeedsRefresh) {
      refreshTodayAction(next.next_action);
      refreshReplyActions(next.after_reply_action);
    }
    if (Array.isArray(next.direct_replies) && JSON.stringify(next.direct_replies) !== JSON.stringify(previousCadence.direct_replies)) {
      updates.cadence = { ...updates.cadence, direct_replies: next.direct_replies };
      refreshPatientReportReplyNotice();
    }
    const active = document.activeElement;
    const version = next.checkin_version;
    if (patientView) updatePatientCheckinStages(version, checkinUpdates);
    else if (Number.isInteger(version) && version !== (before.reportRead?.shown ?? previousCadence.checkin_version)) {
      const checkins = before.reportRead ??= { shown: previousCadence.checkin_version };
      if (checkins.wanted !== version || checkins.deferred) void refreshReportedCheckins({ version });
    }
    const recent = panel.querySelector("#cadence-latest-review");
    if (recent && JSON.stringify(next.latest_review) !== JSON.stringify(updates.cadence.latest_review)) {
      const review = next.latest_review;
      if (!recent.contains(active)) {
        updates.cadence = { ...updates.cadence, latest_review: review };
        if (review) recent.replaceChildren(latestTrendReview(review));
        else recent.replaceChildren();
      } else if (review && review.id === updates.cadence.latest_review?.id) {
        updates.cadence = { ...updates.cadence, latest_review: review };
        recent.querySelector(".latest-trend-reply-status").textContent = latestTrendReplyStatus(review);
        recent.querySelector("#latest-trend-evidence-notice").replaceWith(latestTrendEvidenceNotice(review));
        if (active.id === "latest-trend-evidence-reload") recent.querySelector("#" + active.id)?.focus({ preventScroll: true });
      }
    }
    const pendingSkip = panel.querySelector("#scheduled-skip[open]");
    const occurrenceChanged = overview.actor.role === "patient" && (cadenceCheckinChanged(previousCadence, next, {
      awaitingReceipt: panel.hasAttribute("data-awaiting-cadence"),
    }) || (pendingSkip && !["due", "reminded"].includes(next.today?.stage)));
    if (refreshFocusedTrend(panel, next, active) || updates.planNeedsRefresh
        || retireOpenCallback(panel, next, active) || refreshFocusedCallback(panel, next, active)
        || recent?.contains(active)
        || (!occurrenceChanged && (interacting || panel.querySelector(".cadence-editor[open], .case-evidence[open]")))) return;
    if (panel.hasAttribute("data-awaiting-cadence") || JSON.stringify(next) !== JSON.stringify(updates.cadence)) {
      const reminderFocus = panel.contains(active) && active.id === "reminder-checkin-title";
      const switchedControl = occurrenceChanged && interacting;
      const keepPauseOpen = occurrenceChanged && !!panel.querySelector(".cadence-editor[open]");
      const receptionFocus = panel.contains(active) && active.closest("#cadence-reception") ? active.id : "";
      const activeCard = panel.contains(active) && active.matches(".cadence-task") ? active.id : "";
      const openHistories = [...panel.querySelectorAll(".cadence-history[open]")].map(history => history.id);
      updates.cadence = next;
      if (reportSubmission?.saved) reportSubmission.cadenceRead = true;
      const refreshed = cadencePanel();
      for (const id of openHistories) refreshed.querySelector("#" + id)?.setAttribute("open", "");
      if (pendingSkip && !occurrenceChanged) refreshed.querySelector("#scheduled-skip")?.setAttribute("open", "");
      if (keepPauseOpen) refreshed.querySelector(".cadence-editor")?.setAttribute("open", "");
      panel.replaceWith(refreshed);
      if (active === panel) refreshed.focus({ preventScroll: true });
      else if (reminderFocus) (refreshed.querySelector("#reminder-checkin-title") || refreshed).focus({ preventScroll: true });
      else if (receptionFocus) (refreshed.querySelector("#" + receptionFocus) || refreshed).focus({ preventScroll: true });
      else if (activeCard) (refreshed.querySelector("#" + activeCard) || refreshed).focus({ preventScroll: true });
      else if (switchedControl) {
        const preserved = active.id && active.id !== "scheduled-trend" ? document.getElementById(active.id) : null;
        const target = preserved?.getClientRects().length ? preserved : refreshed.querySelector("#reminder-checkin-title") || refreshed;
        target.focus({ preventScroll: !!preserved });
      }
      if (overview.actor.role === "patient" && (selectedOccurrence || checkinDraftDay)) refreshScheduledDraftGate();
    }
  } catch (problem) {
    if (current()) {
      if ([401, 404].includes(problem.status)) await handleConflict(problem);
      else {
        lastCadencePoll = sequence;
        if (overview.actor.role === "patient") {
          refreshTodayAction(undefined);
          refreshReplyActions(undefined);
        }
        if (updates.cadence.callback || workspace.querySelector("[data-callback-reply]")) {
          refreshPatientCallback(panel, updates.cadence.callback, true);
        }
      }
    }
  } finally {
    reconcileVoiceInput();
    restoreEditor?.();
  }
}

function hasUnsentPatientChanges() {
  if (overview?.actor.role !== "patient" || !visit) return false;
  const intake = orthopedicPrevisitPanel.retained;
  return guideDraft.trim() || draftQuestion.trim() || hasDetailedReportInput()
    || rebookingEditor?.availability.trim() || rebookingEditor?.reason.trim()
    || (paperCheck && !paperCheck.result && Object.values(paperCheck.fields).some(value => value.trim()))
    || (workspace.querySelector("#orthopedic-previsit") && (intake?.draft || intake?.oldDrafts?.size));
}

window.addEventListener("beforeunload", event => {
  if (!hasUnsentPatientChanges()) return;
  event.preventDefault();
  event.returnValue = true;
});

brand.addEventListener("click", event => {
  if (!overview || !account.childElementCount || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const back = document.getElementById("staff-visit-back");
  if (back) back.click();
  else {
    headingFocus();
    window.scrollTo(0, 0);
  }
});

function render() {
  closeOpenBedside?.();
  error = h("p", { class: "error-text pilot-error", role: "alert", tabindex: "-1" });
  const showAccount = overview && invitationMode !== "bedside" && !history.state?.followupArrival;
  workspace.dataset.role = showAccount ? overview.actor.role : "";
  if (showAccount) {
    account.replaceChildren(h("span", { class: "actor-name" },
      roleNames[overview.actor.role] && h("span", { class: "account-role" }, roleNames[overview.actor.role]),
      h("span", {}, overview.actor.label)),
      button("退出", "subtle", control => run(control, async () => {
        const patient = overview.actor.role === "patient";
        const operation = actionSequence;
        const current = () => operation === actionSequence;
        cancelVoiceInput();
        stopSignedReplyAudio();
        await withAccountWrite(() => request("/api/logout", {}));
        if (!current()) return;
        if (patient) {
          clearOwnedReportMarkers();
          saveGuideSourceMarker(undefined);
        }
        clearReportMarker();
        clearQuestionReceiptMarker();
        clearTerminalHandoffMarkers();
        saveReportOpenMarkers([]);
        saveDoctorReplyMarkers([]);
        if (patient && reminderSettings?.previous_device) await closeReminderNotifications(reminderWorker, current);
        if (!current()) return;
        reminderSubscription = reminderSubscriptionFingerprint = undefined;
        overview = undefined;
        terminal = staffCredential = undefined;
        reset();
        reminderLanding = false;
        history.replaceState(null, "", "/preparation");
        render();
        headingFocus();
      })));
    if (installing) account.append(button("安装", "subtle", async () => {
      const prompt = installing;
      installing = undefined;
      await prompt.prompt();
      render();
    }));
  } else {
    account.replaceChildren();
    orthopedicPrevisitPanel.retained = undefined;
  }
  workspace.replaceChildren(error, showAccount
    ? (overview.actor.role === "terminal" ? terminalPage() : visit ? visitPage() : overviewPage())
    : signIn());
  const access = workspace.querySelector("#access-form");
  if (access) {
    error.id = "access-error";
    access.prepend(error);
  }
  lockRebookingPlan();
  reconcileVoiceInput();
  observeDisplayedPlanDate();
}


// Mobile keyboards can shrink the visual viewport while leaving the page layout height unchanged.
const visualViewport = window.visualViewport;
function updateCompactViewport() {
  workspace.toggleAttribute("data-compact-viewport", (visualViewport?.height ?? window.innerHeight) < 480);
}
(visualViewport || window).addEventListener("resize", updateCompactViewport);
updateCompactViewport();

window.addEventListener("online", () => {
  observeDisplayedPlanDate();
  retryPatientHistoryReceipts();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    const revealed = workspace.querySelector('#access-form input[type="text"]');
    if (revealed) {
      revealed.type = "password";
      workspace.querySelector(".access-reveal").textContent = "显示";
    }
    cancelVoiceInput();
    hideRevealedCallbackNumbers();
    closeOpenBedside?.();
  } else observeDisplayedPlanDate();
  if (!document.hidden && !busy && !reportSubmission && visit?.hospital_bound && Date.now() - visitLoadedAt > 30_000) {
    if (visitEditorFocused()) {
      void pollCadence();
      return;
    }
    const id = visit.id;
    void loadVisit(id, { preserve: true, background: true }).catch(problem => {
      if ([401, 404].includes(problem.status) && !busy) void handleConflict(problem);
    });
  }
});
window.addEventListener("pagehide", () => {
  cancelVoiceInput();
  hideRevealedCallbackNumbers();
  closeOpenBedside?.();
  if (photo || browserPhotoReader) {
    discardPhoto();
    workspace.querySelector("#patient-photo-reader")?.remove();
  }
});
function hideRevealedCallbackNumbers() {
  for (const phone of workspace.querySelectorAll("[data-callback-number][open]")) {
    phone.open = false;
    phone.querySelector("[role=status]").replaceChildren();
  }
}
window.addEventListener("beforeinstallprompt", event => {
  event.preventDefault();
  installing = event;
  if (!busy) render();
});
workspace.addEventListener("click", event => {
  const link = event.target.closest("a[href^='#']");
  if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const id = link.hash.slice(1);
  const target = document.getElementById(id);
  if (link.hasAttribute("data-scheduled-record")) {
    event.preventDefault();
    void run(link, () => readScheduledCheckin(link, id));
    return;
  }
  if (!target) return;
  event.preventDefault();
  if (id === "orthopedic-previsit") {
    target.dispatchEvent(new Event("resume-previsit"));
    return;
  }
  if (target.matches("details") && link.classList.contains("desk-link")) {
    target.open = true;
    target.scrollIntoView({ block: "start" });
    target.querySelector("summary").focus({ preventScroll: true });
    return;
  }
  if (link.hash === "#checkin-title" && !reportSubmission) {
    const requested = link.dataset.checkinSchedule && {
      schedule: link.dataset.checkinSchedule, day: link.dataset.checkinDay, revision: String(visit.revision),
    };
    if (!separateReport && !hasDetailedReportInput()) {
      selectedOccurrence = requested || undefined;
      const trend = sameCheckinOccurrence(scheduledDraft, requested) ? scheduledDraft.trend : requested ? "" : "unsure";
      checkinDraft.trend = trend;
      checkinDraft.explicitTrend = !!requested && !!trend;
      const field = workspace.querySelector('#patient-checkin-form select[name="trend"]');
      if (field) field.value = trend;
    }
    if (requested && !selectedOccurrence && !separateReport && hasDetailedReportInput()) checkinDraft.requireIndependent = true;
    else if (!requested) checkinDraft.requireIndependent = false;
    refreshScheduledDraftGate();
  }
  target.scrollIntoView({ block: "start" });
  if (target.tabIndex >= 0 || target.hasAttribute("tabindex")) target.focus({ preventScroll: true });
});
window.addEventListener("popstate", () => { if (takeInvitationFragment() || !busy) void start({ preservePatient: true }); });
window.addEventListener("hashchange", () => { if (takeInvitationFragment()) void start(); });
window.addEventListener("pageshow", event => { if (event.persisted && !busy) void start({ preservePatient: true }); });
accountChanges?.addEventListener("message", event => {
  const next = event.data?.account;
  if (next === undefined) return;
  if (next === overview?.actor.id) {
    closePatientQuestionHistory();
    if (deskFormDrafts.size) {
      clearAccountWorkspace();
      void start();
    }
    return;
  }
  const sameNurseReturning = !overview && next && expiredCallbackMarkers.some(marker => marker.actor === next);
  const samePatientReturning = !overview && next && reportOpenMarkers().some(marker => marker.actor === next);
  if (!sameNurseReturning && !samePatientReturning) clearAccountWorkspace();
  void start();
});
window.setInterval(() => { void pollDesk(); void pollCadence(); }, 5000);
if ("serviceWorker" in navigator) {
  void navigator.serviceWorker.register("/followup-worker.js")
    .then(() => navigator.serviceWorker.ready)
    .then(registration => {
      reminderWorker = registration;
      void initializeReminderSubscription();
    }).catch(() => {});
}
void start();
