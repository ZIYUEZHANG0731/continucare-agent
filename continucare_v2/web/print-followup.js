const sheet = document.querySelector("[data-preview-actor]");
const print = document.getElementById("print-followup");
let closed = false;
let printPermissionTimeout;

function hideSummary() {
  if (closed) return;
  closed = true;
  clearPrintPermission();
  const heading = document.createElement("h1");
  heading.textContent = "请从当前随访工作台重新打开小结";
  sheet.replaceChildren(heading);
}

function clearPrintPermission() {
  window.clearTimeout(printPermissionTimeout);
  delete document.body.dataset.printAuthorized;
}

async function verifyCurrentSummary() {
  if (closed) return false;
  try {
    const response = await fetch(location.pathname, {
      method: "HEAD", headers: { "X-Continu-Actor": sheet.dataset.previewActor }, cache: "no-store",
    });
    if (response.status === 204 && !closed) return true;
  } catch {
    // The copy can be reopened from the current workbench.
  }
  hideSummary();
  return false;
}

if (typeof BroadcastChannel === "function") {
  const changes = new BroadcastChannel("continu-care-account");
  changes.addEventListener("message", event => {
    if (event.data?.account !== undefined && event.data.account !== sheet.dataset.previewActor) hideSummary();
  });
}

print?.addEventListener("click", async () => {
  print.disabled = true;
  try {
    if (await verifyCurrentSummary()) {
      window.clearTimeout(printPermissionTimeout);
      document.body.dataset.printAuthorized = "";
      printPermissionTimeout = window.setTimeout(clearPrintPermission, 15_000);
      window.print();
    }
  } finally {
    print.disabled = false;
  }
});

window.addEventListener("afterprint", clearPrintPermission);
window.addEventListener("focus", () => { void verifyCurrentSummary(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) void verifyCurrentSummary(); });
window.addEventListener("pageshow", event => { if (event.persisted) hideSummary(); });
