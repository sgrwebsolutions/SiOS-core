/* SiOS microphone capture processor (Upgrade 117, ADR 0191).
 * Served locally from /web; copies each input block to the page, which resamples
 * it to 16 kHz and streams it to the local SiOS server. Audio stays on this PC.
 */
class SiosPcmCaptureProcessor extends AudioWorkletProcessor {
  process(inputs) {
    const input = inputs[0];
    const channel = input && input[0];
    if (channel && channel.length) {
      const copy = new Float32Array(channel.length);
      copy.set(channel);
      this.port.postMessage(copy, [copy.buffer]);
    }
    return true;
  }
}
registerProcessor("sios-pcm-capture", SiosPcmCaptureProcessor);
