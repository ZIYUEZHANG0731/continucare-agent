class ContinuCareCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Int16Array(2048);
    this.used = 0;
    this.ended = false;
    this.port.onmessage = () => {
      this.ended = true;
      if (this.used) this.flush();
      this.port.postMessage(null);
    };
  }

  flush() {
    const batch = this.samples.slice(0, this.used);
    this.port.postMessage(batch, [batch.buffer]);
    this.used = 0;
  }

  process(inputs) {
    if (this.ended) return false;
    for (const sample of inputs[0]?.[0] || []) {
      this.samples[this.used++] = Math.round(Math.max(-1, Math.min(1, sample)) * 32767);
      if (this.used === this.samples.length) this.flush();
    }
    return true;
  }
}

registerProcessor("continu-care-capture", ContinuCareCapture);
