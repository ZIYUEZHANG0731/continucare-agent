const reminderEntry = "/preparation?entry=check-in";

self.addEventListener("install", event => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

self.addEventListener("fetch", event => {
  const url = new URL(event.request.url);
  if (event.request.mode !== "navigate" || url.origin !== self.location.origin || url.pathname !== "/preparation") return;
  const visit = url.searchParams.get("visit");
  const casePath = /^[a-f0-9]{32}$/.test(visit) ? "/preparation?visit=" + visit : "/preparation";
  const retryPath = url.searchParams.get("entry") === "check-in" ? reminderEntry : casePath;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">' +
    '<title>ContinuCare 暂时离线</title><body><main><h1>随访暂时无法打开</h1>' +
    '<p>恢复网络后，请重新打开随访页。需紧急帮助时，请拨打 <a href="tel:120">120</a>。</p>' +
    '<p><a href="' + retryPath + '">重新打开随访页</a></p></main></body></html>',
    { status: 503, headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" } },
  )));
});

self.addEventListener("push", event => {
  event.waitUntil(self.registration.showNotification("ContinuCare", {
    body: "您有一条提醒。打开应用查看。",
    tag: "continucare-reminder",
    icon: "/followup-192.png",
    lang: "zh-CN",
  }));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow(reminderEntry));
});
