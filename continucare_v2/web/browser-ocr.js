const assetBase = location.origin + "/browser-ocr";
const maxImageSide = 2300;

function nearUniformColor(data) {
  const low = [255, 255, 255], high = [0, 0, 0];
  for (let offset = 0; offset < data.length; offset += 4) {
    for (let channel = 0; channel < 3; channel++) {
      const value = data[offset + channel];
      if (value < low[channel]) low[channel] = value;
      if (value > high[channel]) high[channel] = value;
      // Color conversion can give a flat background a few different 8-bit values.
      if (high[channel] - low[channel] > 3) return false;
    }
  }
  return true;
}

function imageSample(image, side) {
  const canvas = document.createElement("canvas");
  const scale = Math.min(1, side / Math.max(image.width, image.height));
  canvas.width = Math.max(1, Math.round(image.width * scale));
  canvas.height = Math.max(1, Math.round(image.height * scale));
  const context = canvas.getContext("2d", { willReadFrequently: true });
  context.fillStyle = "#fff";
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  return context.getImageData(0, 0, canvas.width, canvas.height);
}

function pageAngle(image) {
  const { data, width, height } = imageSample(image, 360);
  const ink = [];
  for (let y = 3; y < height - 3; y++) {
    for (let x = 3; x < width - 3; x += 2) {
      const pixel = (y * width + x) * 4;
      if (data[pixel] + data[pixel + 1] + data[pixel + 2] < 468) ink.push([x, y]);
    }
  }
  if (ink.length < 60) return 0;
  const rows = new Uint32Array(width * 2 + height);
  function concentration(angle) {
    const slope = Math.tan(angle * Math.PI / 180);
    rows.fill(0);
    for (const [x, y] of ink) rows[Math.round(y + x * slope) + width]++;
    return rows.reduce((sum, count) => sum + count * count, 0);
  }
  const straight = concentration(0);
  let best = 0;
  let highest = straight;
  // Printed lines concentrate dark pixels along horizontal rows after a small tilt correction.
  for (let angle = -12; angle <= 12; angle++) {
    const score = concentration(angle);
    if (score > highest) {
      highest = score;
      best = angle;
    }
  }
  return highest >= straight * 1.1 ? best : 0;
}

function transformPhoto(source, angle, maxSide) {
  const scale = Math.min(1, maxSide / Math.max(source.width, source.height));
  const sine = Math.abs(Math.sin(angle)), cosine = Math.abs(Math.cos(angle));
  const width = source.width * scale, height = source.height * scale;
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.ceil(width * cosine + height * sine - 1e-7));
  canvas.height = Math.max(1, Math.ceil(height * cosine + width * sine - 1e-7));
  const context = canvas.getContext("2d");
  context.fillStyle = "#fff";
  context.fillRect(0, 0, canvas.width, canvas.height);
  context.translate(canvas.width / 2, canvas.height / 2);
  context.rotate(angle);
  context.drawImage(source, -width / 2, -height / 2, width, height);
  return canvas;
}

async function preparePhoto(file, quarterTurns, deskew) {
  let photo;
  try {
    photo = await createImageBitmap(file);
    // Confirm apparent blankness at OCR resolution as the thumbnail can lose small marks.
    if (deskew && nearUniformColor(imageSample(photo, 360).data)
        && nearUniformColor(imageSample(photo, maxImageSide).data)) return null;
    const upright = transformPhoto(photo, (quarterTurns % 4) * Math.PI / 2, maxImageSide);
    const correction = deskew ? pageAngle(upright) * Math.PI / 180 : 0;
    const canvas = correction ? transformPhoto(upright, correction, maxImageSide) : upright;
    const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
    if (!blob) throw new Error("Unable to prepare photo");
    return blob;
  } finally {
    photo?.close();
  }
}

export function rotatedPreview(file, quarterTurns) {
  return preparePhoto(file, quarterTurns, false);
}

export function browserScanner() {
  const lifetime = new AbortController();
  let worker, opening;
  let pending;
  let serial = 0;

  function close() {
    if (lifetime.signal.aborted) return;
    lifetime.abort();
    worker?.terminate();
    pending?.reject(new Error("Photo reading interrupted"));
    pending = undefined;
  }

  function call(action, payload, transfer = []) {
    lifetime.signal.throwIfAborted();
    return new Promise((resolve, reject) => {
      const jobId = String(++serial);
      pending = { jobId, resolve, reject };
      worker.postMessage({ workerId: "photo", jobId, action, payload }, transfer);
    });
  }

  // Match the pinned Tesseract.js 7 worker protocol without loading vendor code in the page.
  async function startWorker() {
    const langs = ["chi_sim"];
    try {
      worker = new Worker(assetBase + "/worker.min.js");
      worker.onmessage = ({ data }) => {
        if (data.jobId !== pending?.jobId) return;
        if (data.status === "resolve") {
          const done = pending;
          pending = undefined;
          done.resolve(data.data);
        } else if (data.status === "reject") close();
      };
      worker.onerror = close;
      await call("load", { options: { corePath: assetBase, lstmOnly: true, logging: false } });
      await call("loadLanguage", { langs, options: { langPath: assetBase, cacheMethod: "none", gzip: true, lstmOnly: true } });
      await call("initialize", { langs, oem: 1, config: {} });
    } catch (problem) {
      close();
      throw problem;
    }
  }
  return {
    async read(file, quarterTurns = 0) {
      let timer;
      let cancel;
      const interrupted = new Promise((_, reject) => {
        cancel = () => reject(new Error("Photo reading interrupted"));
        timer = setTimeout(close, 24000);
        lifetime.signal.addEventListener("abort", cancel, { once: true });
      });
      try {
        return await Promise.race([interrupted, (async () => {
          const prepared = await preparePhoto(file, quarterTurns, true);
          lifetime.signal.throwIfAborted();
          if (!prepared) return { text: "", uncertain: false };
          await (opening ??= startWorker());
          const image = new Uint8Array(await prepared.arrayBuffer());
          const data = await call("recognize", { image, options: {}, output: { text: true } }, [image.buffer]);
          const text = data.text.replace(/(\p{Script=Han})[ \t]+(?=\p{Script=Han})/gu, "$1").trim().slice(0, 4000);
          return { text, uncertain: data.confidence < 75 };
        })()]);
      } finally {
        clearTimeout(timer);
        lifetime.signal.removeEventListener("abort", cancel);
      }
    },
    close,
  };
}
