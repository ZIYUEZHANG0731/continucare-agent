import { stopSignedReplyAudio } from "./signed-reply-audio.js";

const MAX_SECONDS = 30;
const VALIDATION_TIMEOUT_MS = 8_000;
let active;

window.addEventListener("blur", () => active?.stopReplay());

function temporaryFailure(problem) {
  return !problem.status || problem.status >= 500 || [408, 429].includes(problem.status);
}

function stopTracks(stream) {
  stream?.getTracks().forEach(track => track.stop());
}

function closeRecording(session) {
  clearTimeout(session.startTimer);
  clearTimeout(session.timer);
  clearTimeout(session.flushTimer);
  stopTracks(session.stream);
  if (session.audio && session.audio.state !== "closed") void session.audio.close().catch(() => {});
}

export function cancelVoiceInput() {
  active?.cancel();
}

export function reconcileVoiceInput() {
  if (active && !active.current()) active.cancel("原记录或依据已更新。请核对后重新录音。");
}

export function voiceInputActiveIn(root) {
  return !!active && !!root?.contains(active.form);
}

export function voiceBlocksSubmit(form) {
  if (!active || active.form !== form) return false;
  if (!active.current()) {
    reconcileVoiceInput();
    return true;
  }
  active.waitForReview();
  return true;
}

function waveBlob(chunks, frames, rate) {
  const buffer = new ArrayBuffer(44 + frames * 2);
  const header = new DataView(buffer);
  const label = (at, value) => [...value].forEach((letter, index) => header.setUint8(at + index, letter.charCodeAt(0)));
  label(0, "RIFF");
  header.setUint32(4, buffer.byteLength - 8, true);
  label(8, "WAVEfmt ");
  header.setUint32(16, 16, true);
  header.setUint16(20, 1, true);
  header.setUint16(22, 1, true);
  header.setUint32(24, rate, true);
  header.setUint32(28, rate * 2, true);
  header.setUint16(32, 2, true);
  header.setUint16(34, 16, true);
  label(36, "data");
  header.setUint32(40, frames * 2, true);
  let offset = 44;
  for (const chunk of chunks) {
    for (const sample of chunk) {
      header.setInt16(offset, sample, true);
      offset += 2;
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

export function voiceInput({ h, button, input, target, transcribe, validate, labels = {} }) {
  if (!navigator.mediaDevices?.getUserMedia || !window.AudioContext || !window.AudioWorkletNode) return null;
  let session;
  const status = h("p", { class: "helper", role: "status" });
  const description = h("small", { class: "helper", id: input.id + "-voice-description" }, "录音由当前随访服务转写。");
  const preview = h("textarea", { id: input.id + "-transcript", rows: 2, maxlength: input.maxLength });
  const start = button(labels.start || "语音输入", "subtle", () => {
    start.focus({ preventScroll: true });
    void record();
  }, { "aria-describedby": description.id });
  const stop = button("停止并转写", "secondary", () => {
    stop.focus({ preventScroll: true });
    stopRecording();
  }, { hidden: true });
  const cancel = button("取消语音", "subtle", () => session?.cancel(), { hidden: true });
  const retry = button("重试转写", "secondary", () => {
    const item = session;
    if (item?.phase !== "retry") return;
    retry.focus({ preventScroll: true });
    void transcribeClip(item);
  }, { hidden: true });
  const replay = button("重听本次录音", "subtle", () => replayClip());
  const insert = button(labels.insert || "插入草稿", "secondary", () => void addText());
  const review = h("div", { hidden: true, class: "voice-review" },
    h("div", { class: "care-actions" },
      h("label", { for: preview.id, class: "field-label" }, "核对转写文字"), replay),
    preview, h("div", { class: "care-actions" }, insert));
  const root = h("div", { class: "voice-input" }, h("div", { class: "care-actions" }, start, stop, retry, cancel),
    description, status, review);

  function paint(message = "", focus) {
    const focused = root.contains(document.activeElement);
    start.hidden = !!session;
    description.hidden = !!session;
    stop.hidden = session?.phase !== "recording";
    retry.hidden = session?.phase !== "retry";
    cancel.hidden = !session;
    const validating = session?.phase === "validating";
    review.hidden = session?.phase !== "reviewing" && !validating;
    preview.readOnly = validating;
    insert.disabled = replay.disabled = validating;
    insert.textContent = session?.retryInsert ? "重新核对并插入" : labels.insert || "插入草稿";
    status.textContent = message;
    if (focus && focused) focus.focus({ preventScroll: true });
  }

  function replayClip() {
    const item = session;
    if (!item?.current()) return reconcileVoiceInput();
    if (item.phase !== "reviewing" || !item.clip) return;
    if (item.playback) {
      item.stopReplay();
      return;
    }
    stopSignedReplyAudio();
    const audio = new Audio();
    const url = URL.createObjectURL(item.clip);
    item.playback = { audio, url };
    const fail = () => {
      if (item.playback?.audio !== audio) return;
      item.stopReplay();
      status.textContent = "暂时无法回听，可以继续核对文字。";
    };
    audio.addEventListener("ended", () => {
      if (item.playback?.audio === audio) item.stopReplay();
    }, { once: true });
    audio.addEventListener("error", fail, { once: true });
    replay.textContent = "停止回听";
    audio.src = url;
    void audio.play().catch(fail);
  }

  async function verifyRecording(item, basis) {
    const signal = item.controller.signal;
    const check = new AbortController();
    const stop = () => check.abort();
    signal.addEventListener("abort", stop, { once: true });
    const timer = window.setTimeout(stop, VALIDATION_TIMEOUT_MS);
    try {
      await validate(item.origin, basis, check.signal);
      if (check.signal.aborted) throw new DOMException("Voice verification stopped", "AbortError");
    } finally {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", stop);
    }
  }

  async function addText() {
    const item = session;
    if (item?.phase === "validating") return;
    if (!item?.current() || item.phase !== "reviewing") {
      item?.cancel("原记录或依据已更新。请核对后重新录音。");
      return;
    }
    const text = preview.value.trim();
    if (!text || input.value.length + text.length > input.maxLength) {
      status.textContent = text ? "文字超过草稿长度，请先精简。" : "请填入要插入的内容。";
      return;
    }
    item.stopReplay();
    if (validate) {
      insert.focus({ preventScroll: true });
      item.phase = "validating";
      paint("正在核对原记录。", cancel);
      try {
        await verifyRecording(item, item.replyBasis);
      } catch (problem) {
        if (!item.current()) reconcileVoiceInput();
        else if (temporaryFailure(problem)) {
          item.phase = "reviewing";
          item.retryInsert = true;
          paint("暂时无法核对原记录。转写已保留，可以重试。", insert);
        } else item.cancel(problem.message);
        return;
      }
      if (!item.current()) return reconcileVoiceInput();
      if (input.value.length + text.length > input.maxLength) {
        item.phase = "reviewing";
        paint("文字超过草稿长度，请先精简。", preview);
        return;
      }
    }
    const restoreFocus = !validate || document.activeElement === input || root.contains(document.activeElement);
    const offset = input.selectionStart ?? input.value.length;
    input.setRangeText(text, offset, offset, "end");
    input.dispatchEvent(new Event("input", { bubbles: true }));
    item.cancel(labels.inserted);
    if (restoreFocus) input.focus();
  }

  async function transcribeClip(item) {
    if (!item.current()) return reconcileVoiceInput();
    item.phase = "transcribing";
    paint(item.pending ? "正在核对原记录。" : "正在转写。", cancel);
    try {
      if (!item.pending) {
        const result = await transcribe(item.origin, item.clip, item.controller.signal);
        if (!item.current()) return reconcileVoiceInput();
        item.pending = result;
      }
      const { text, basis } = item.pending;
      if (validate) {
        await verifyRecording(item, basis);
        if (!item.current()) return reconcileVoiceInput();
        item.replyBasis = basis;
      }
      item.pending = undefined;
      preview.value = text;
      item.phase = "reviewing";
      paint("核对时间、数字、单位和「没」「不」等词，再插入草稿。", replay);
    } catch (problem) {
      if (!item.current()) return reconcileVoiceInput();
      if (!temporaryFailure(problem)) {
        item.cancel(problem.message || "暂时无法转写，可以继续打字。");
        return;
      }
      item.phase = "retry";
      retry.textContent = item.pending ? "重新核对转写" : "重试转写";
      paint(item.pending ? "暂时无法核对原记录。可重新核对这次转写。"
        : "暂时无法转写。录音仍在本页，可重试或取消。", retry);
    }
  }

  function finish(item) {
    if (item.phase !== "finishing" || !item.current()) return;
    closeRecording(item);
    if (item.frames < item.rate / 10) {
      item.cancel("没有录到足够的声音，可以重新录音。");
      return;
    }
    item.clip = waveBlob(item.chunks, item.frames, item.rate);
    item.chunks = [];
    void transcribeClip(item);
  }

  function stopRecording() {
    const item = session;
    if (!item?.current() || item.phase !== "recording") return reconcileVoiceInput();
    item.phase = "finishing";
    stopTracks(item.stream);
    clearTimeout(item.timer);
    paint("正在停止录音。", cancel);
    item.node.port.postMessage("stop");
    item.flushTimer = setTimeout(() => void finish(item), 300);
  }

  async function record() {
    stopSignedReplyAudio();
    const origin = target();
    if (!origin || input.disabled || input.readOnly) {
      status.textContent = "请先核对当前记录。";
      return;
    }
    cancelVoiceInput();
    const key = JSON.stringify(origin);
    const item = { origin, phase: "starting", frames: 0, chunks: [], controller: new AbortController(),
      form: input.form };
    session = active = item;
    item.current = () => active === item && input.isConnected && !input.disabled && !input.readOnly
      && JSON.stringify(target()) === key && !document.hidden;
    item.stopReplay = () => {
      if (!item.playback) return;
      const { audio, url } = item.playback;
      item.playback = undefined;
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
      URL.revokeObjectURL(url);
      replay.textContent = "重听本次录音";
    };
    const surface = new MutationObserver(() => {
      if (!root.isConnected || root.closest("details:not([open]), [hidden]")) item.cancel();
    });
    surface.observe(document.body, {
      childList: true, subtree: true, attributes: true, attributeFilter: ["open", "hidden"],
    });
    item.cancel = (message = "") => {
      if (active !== item) return;
      surface.disconnect();
      closeRecording(item);
      item.stopReplay();
      item.controller.abort();
      submit?.removeAttribute("aria-disabled");
      item.chunks = [];
      item.clip = item.pending = undefined;
      preview.value = "";
      active = session = undefined;
      paint(message, start);
    };
    const submit = item.form?.querySelector('button[type="submit"]');
    submit?.setAttribute("aria-disabled", "true");
    item.waitForReview = () => {
      status.textContent = item.phase === "validating" ? "正在核对原记录，可以等待或取消语音。"
        : item.phase === "retry" ? "请先重试这段语音或取消语音，再提交。"
          : "请先插入转写文字或取消语音，再提交。";
    };
    paint("等待麦克风授权。", cancel);
    item.startTimer = setTimeout(() => item.cancel("麦克风启动超时，可以重试或继续打字。"), 15000);
    try {
      try {
        item.audio = new AudioContext({ sampleRate: 16000 });
      } catch {
        item.audio = new AudioContext();
      }
      const microphone = navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1 }, video: false })
        .then(stream => {
          if (!item.current()) stopTracks(stream);
          else item.stream = stream;
          return stream;
        });
      const [stream] = await Promise.all([microphone, item.audio.resume()]);
      if (!item.current()) return reconcileVoiceInput();
      item.rate = item.audio.sampleRate;
      if (item.rate > 48000) throw new Error("Unsupported rate");
      await item.audio.audioWorklet.addModule("/voice-capture.js");
      if (!item.current()) return reconcileVoiceInput();
      item.node = new AudioWorkletNode(item.audio, "continu-care-capture");
      const muted = item.audio.createGain();
      muted.gain.value = 0;
      item.audio.createMediaStreamSource(stream).connect(item.node).connect(muted).connect(item.audio.destination);
      item.node.port.onmessage = event => {
        if (!item.current()) return reconcileVoiceInput();
        if (event.data === null) {
          void finish(item);
          return;
        }
        const remaining = item.rate * MAX_SECONDS - item.frames;
        const chunk = event.data.subarray(0, remaining);
        item.frames += chunk.length;
        item.chunks.push(chunk);
        if (item.frames >= item.rate * MAX_SECONDS) stopRecording();
      };
      item.phase = "recording";
      clearTimeout(item.startTimer);
      item.timer = setTimeout(stopRecording, MAX_SECONDS * 1000);
      paint("正在录音，最长 30 秒。", stop);
    } catch {
      if (item.current()) item.cancel("麦克风暂不可用，可以继续打字。");
      else reconcileVoiceInput();
    }
  }

  return root;
}
