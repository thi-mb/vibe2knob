// Browser microphone capture for `voice.transcribe`. Stops media tracks on both stop
// and cancel so the OS microphone indicator never lingers.

export interface RecordingResult {
  audio: string;
  mime: string;
}

export interface VoiceRecorder {
  stop(): Promise<RecordingResult>;
  cancel(): void;
}

const PREFERRED_MIMES = [
  "audio/webm;codecs=opus",
  "audio/webm",
  "audio/mp4",
  "audio/ogg;codecs=opus",
  "audio/ogg",
];

export function canRecordAudio(): boolean {
  return (
    typeof navigator !== "undefined" &&
    typeof navigator.mediaDevices?.getUserMedia === "function" &&
    typeof MediaRecorder !== "undefined"
  );
}

export function pickAudioMime(): string {
  if (typeof MediaRecorder === "undefined" || typeof MediaRecorder.isTypeSupported !== "function") {
    return "audio/webm";
  }
  for (const mime of PREFERRED_MIMES) {
    if (MediaRecorder.isTypeSupported(mime)) return mime;
  }
  return "audio/webm";
}

export async function blobToBase64(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const chunks: string[] = [];
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + step)));
  }
  return btoa(chunks.join(""));
}

export async function startRecording(): Promise<VoiceRecorder> {
  if (!canRecordAudio()) {
    throw new Error("This browser can't record audio.");
  }
  let stream: MediaStream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    const name = err instanceof DOMException ? err.name : "";
    if (name === "NotAllowedError" || name === "PermissionDeniedError") {
      throw new Error("Microphone access was denied.");
    }
    throw new Error("Couldn't open the microphone.");
  }

  const mime = pickAudioMime();
  const release = () => {
    for (const track of stream.getTracks()) track.stop();
  };
  let recorder: MediaRecorder;
  const chunks: BlobPart[] = [];
  try {
    const options = mime && MediaRecorder.isTypeSupported?.(mime) ? { mimeType: mime } : undefined;
    recorder = new MediaRecorder(stream, options);
    recorder.ondataavailable = (e) => {
      if (e.data && e.data.size > 0) chunks.push(e.data);
    };
    recorder.onerror = () => {
      release();
    };
    recorder.start();
  } catch (err) {
    release();
    throw err instanceof Error ? err : new Error("Couldn't start recording.");
  }

  return {
    stop() {
      return new Promise<RecordingResult>((resolve, reject) => {
        if (recorder.state === "inactive") {
          release();
          reject(new Error("Recording already stopped."));
          return;
        }
        recorder.onerror = () => {
          release();
          reject(new Error("Recording failed."));
        };
        recorder.onstop = async () => {
          release();
          try {
            const actualMime = recorder.mimeType || mime || "audio/webm";
            const blob = new Blob(chunks, { type: actualMime });
            const audio = await blobToBase64(blob);
            resolve({ audio, mime: actualMime });
          } catch (e) {
            reject(e instanceof Error ? e : new Error("Couldn't read the recording."));
          }
        };
        recorder.stop();
      });
    },
    cancel() {
      recorder.onstop = null;
      recorder.onerror = null;
      if (recorder.state !== "inactive") {
        try {
          recorder.stop();
        } catch {
          // ignore
        }
      }
      release();
    },
  };
}
