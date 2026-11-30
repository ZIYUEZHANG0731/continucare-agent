const engine = window.speechSynthesis;
const canSpeak = engine && typeof window.SpeechSynthesisUtterance === "function";
let active;
let observer;

function localMandarin() {
  if (!canSpeak) return undefined;
  try {
    return engine.getVoices().find(voice => voice.localService === true
      && /^(?:zh-(?:cn|hans)(?:-|$)|cmn(?:-|$))/i.test(voice.lang));
  } catch {
    return undefined;
  }
}

function release(item, message = "") {
  if (active !== item) return;
  active = undefined;
  observer?.disconnect();
  item.start.textContent = "本机朗读";
  item.status.textContent = message;
}

export function stopSignedReplyAudio() {
  if (!active) return;
  release(active);
  engine.cancel();
}

function stopIfHidden() {
  if (active && (!active.start.isConnected || !active.start.getClientRects().length)) stopSignedReplyAudio();
}

if (canSpeak) {
  engine.addEventListener("voiceschanged", () => {
    const voice = localMandarin();
    if (!voice) stopSignedReplyAudio();
    for (const row of document.querySelectorAll("[data-signed-reply-audio]")) row.hidden = !voice;
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopSignedReplyAudio();
  });
  document.addEventListener("toggle", stopIfHidden, true);
  window.addEventListener("blur", stopSignedReplyAudio);
  window.addEventListener("pagehide", stopSignedReplyAudio);
}

export function signedReplyAudio(h, button, text, micBusy) {
  if (!canSpeak) return null;
  const status = h("span", { class: "helper signed-reply-audio-status", role: "status" });
  const play = button("本机朗读", "subtle", start => {
    if (active?.start === start) {
      stopSignedReplyAudio();
      return;
    }
    if (micBusy()) {
      status.textContent = "请先结束当前录音。";
      return;
    }
    // Check the current voice on each user action. A remote voice is never a fallback.
    const voice = localMandarin();
    if (!voice || !text?.trim()) {
      status.textContent = "本机朗读暂不可用，仍可查看原文。";
      return;
    }
    stopSignedReplyAudio();
    const speech = new SpeechSynthesisUtterance(text);
    speech.voice = voice;
    speech.lang = voice.lang;
    speech.rate = 0.89;
    const item = { speech, start, status };
    active = item;
    observer ??= new MutationObserver(stopIfHidden);
    observer.observe(document.documentElement, { childList: true, subtree: true });
    start.textContent = "停止朗读";
    status.textContent = "";
    speech.onend = () => release(item);
    speech.onerror = () => release(item, "本机朗读暂不可用，仍可查看原文。");
    try {
      engine.speak(speech);
    } catch {
      release(item, "本机朗读暂不可用，仍可查看原文。");
    }
  });
  return h("div", { class: "signed-reply-audio", "data-signed-reply-audio": "", hidden: !localMandarin() }, play, status);
}
