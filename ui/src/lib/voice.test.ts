import { afterEach, describe, expect, it, vi } from "vitest";
import { blobToBase64, startRecording } from "./voice";

describe("voice", () => {
  const origMedia = navigator.mediaDevices;
  const origRecorder = globalThis.MediaRecorder;

  afterEach(() => {
    Object.defineProperty(navigator, "mediaDevices", { value: origMedia, configurable: true });
    (globalThis as unknown as { MediaRecorder: unknown }).MediaRecorder = origRecorder;
  });

  it("encodes blobs to base64", async () => {
    const b = new Blob(["hello"], { type: "audio/webm" });
    expect(await blobToBase64(b)).toBe(btoa("hello"));
  });

  it("stops media tracks if MediaRecorder constructor throws", async () => {
    const stop = vi.fn();
    Object.defineProperty(navigator, "mediaDevices", {
      value: { getUserMedia: async () => ({ getTracks: () => [{ stop }] }) },
      configurable: true,
    });
    class BrokenRecorder {
      static isTypeSupported = () => true;
      constructor() {
        throw new Error("unsupported codec");
      }
    }
    (globalThis as unknown as { MediaRecorder: unknown }).MediaRecorder = BrokenRecorder;
    await expect(startRecording()).rejects.toThrow("unsupported codec");
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it("stops media tracks on cancel", async () => {
    const stop = vi.fn();
    Object.defineProperty(navigator, "mediaDevices", {
      value: { getUserMedia: async () => ({ getTracks: () => [{ stop }] }) },
      configurable: true,
    });
    class GoodRecorder {
      static isTypeSupported = () => true;
      state = "inactive";
      mimeType = "audio/webm";
      start() {
        this.state = "recording";
      }
      stop() {
        this.state = "inactive";
      }
    }
    (globalThis as unknown as { MediaRecorder: unknown }).MediaRecorder = GoodRecorder;
    const rec = await startRecording();
    rec.cancel();
    expect(stop).toHaveBeenCalledTimes(1);
  });
});
