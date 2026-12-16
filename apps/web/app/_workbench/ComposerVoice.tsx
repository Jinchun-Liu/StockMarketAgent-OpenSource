import { randomId } from "@/lib/random-id";
import { useEffect, useRef, useState } from "react";
import { base64, message, version, type Schema } from "./ComposerModel";
import { api } from "./shared";

type Recording = {
  recorder?: MediaRecorder;
  chunks: Blob[];
  started: number;
  elapsed: number;
  sample: boolean;
  idempotencyKey: string;
  audio?: Blob;
};

function stopTracks(recording?: Recording | null) {
  recording?.recorder?.stream.getTracks().forEach(track => track.stop());
}

function duration(recording: Recording) {
  return recording.elapsed + (recording.started ? Date.now() - recording.started : 0);
}

function audioBlob(recorder: MediaRecorder, chunks: Blob[]) {
  return new Promise<Blob>((resolve, reject) => {
    recorder.onstop = () => resolve(new Blob(chunks, { type: recorder.mimeType }));
    recorder.onerror = () => reject(new Error("录音中断，请重新录制。"));
    recorder.stop();
  });
}

type Props = {
  mode: Schema["WorkbenchBootstrapV3"]["mode"];
  canExport: boolean;
  insert: (result: Schema["TranscriptionResultV3"]) => void;
  setBusy: (busy: boolean) => void;
};

export function ComposerVoice({ insert, setBusy, canExport, mode }: Props) {
  const current = useRef<Recording | null>(null);
  const [status, setStatus] = useState<"idle" | "request" | "recording" | "paused" | "sending" | "failed">("idle");
  const [seconds, setSeconds] = useState(0);
  const [sampleMode, setSampleMode] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => () => {
    stopTracks(current.current);
    current.current = null;
  }, []);

  function reset() {
    setError("");
    stopTracks(current.current);
    current.current = null;
    setBusy(false);
    setStatus("idle");
    setSeconds(0);
  }

  async function begin(sample: boolean) {
    if (current.current) return;
    setSampleMode(sample);
    setError("");
    setBusy(true);
    setStatus("request");
    const recording: Recording = { started: 0, elapsed: 0, chunks: [], sample, idempotencyKey: randomId() };
    current.current = recording;
    let stream: MediaStream | undefined;
    try {
      if (!sample) {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (current.current !== recording) {
          stream.getTracks().forEach(track => track.stop());
          return;
        }
        const recorder = new MediaRecorder(stream);
        recording.recorder = recorder;
        recorder.ondataavailable = event => recording.chunks.push(event.data);
        recorder.onerror = () => {
          if (current.current === recording) {
            reset();
            setError("录音中断，请重新录制。");
          }
        };
        recorder.start();
      }
      recording.started = Date.now();
      setStatus("recording");
    } catch {
      stream?.getTracks().forEach(track => track.stop());
      if (current.current !== recording) return;
      reset();
      setError("无法使用麦克风，请检查权限。已保留文字，也可使用示例录音。");
    }
  }

  function pauseOrResume() {
    const recording = current.current;
    if (!recording) return;
    if (status === "paused") {
      recording.recorder?.resume();
      recording.started = Date.now();
      setStatus("recording");
    } else {
      recording.recorder?.pause();
      recording.elapsed = duration(recording);
      recording.started = 0;
      setStatus("paused");
    }
  }

  useEffect(() => {
    if (status !== "recording") return;
    const timer = window.setInterval(() => {
      const recording = current.current;
      if (!recording) return;
      const sec = Math.min(300, Math.floor(duration(recording) / 1000));
      setSeconds(sec);
      if (sec >= 300) {
        recording.recorder?.pause();
        recording.elapsed = 300000;
        recording.started = 0;
        setStatus("paused");
      }
    }, 200);
    return () => window.clearInterval(timer);
  }, [status]);

  async function transcribe() {
    const recording = current.current;
    if (!recording) return;
    setError("");
    setStatus("sending");
    recording.elapsed = duration(recording);
    recording.started = 0;
    try {
      const body: Schema["TranscriptionRequestV3"] = {
        ...version, duration_seconds: String(Math.min(300, Math.max(1, Math.ceil(duration(recording) / 1000)))),
      };
      if (recording.recorder) {
        if (!recording.audio) {
          recording.audio = await audioBlob(recording.recorder, recording.chunks);
          recording.chunks = [];
          stopTracks(recording);
        }
        body.audio_base64 = await base64(recording.audio);
      } else {
        body.test_frame = "远川制造今年前三季度净利润增长，经营现金净流量为什么减少了 38 亿元？";
      }
      if (current.current !== recording) return;
      const result = await api<Schema["TranscriptionResultV3"]>("/transcriptions", "POST", body, recording.idempotencyKey);
      if (current.current === recording) {
        insert(result);
        reset();
      }
    } catch (err) {
      if (current.current !== recording) return;
      stopTracks(recording);
      if (recording.audio || recording.sample) {
        setStatus("failed");
        setError("转写失败，已在本页保留录音和原文字。" + message(err));
      } else {
        reset();
        setError("录音无法读取，请重新录制。");
      }
    }
  }

  return <>
    {status === "idle" ? <>
      <small>{!canExport ? "仅示例转写 · 未授权音频外发" : mode === "offline_deterministic" ?
        "离线示例 · 实录需付费转写配置" : "麦克风转写需授权外发并计费"}</small>
      <button type="button" disabled={!canExport} aria-label="麦克风录音" title="麦克风录音" onClick={() => begin(false)}>
        <svg width="20" height="20" fill="none" stroke="currentColor" strokeWidth="1.7" viewBox="0 0 24 24" aria-hidden="true">
          <rect x="9" y="2" width="6" height="13" rx="3" /><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3" />
        </svg>
      </button>
      <button type="button" onClick={() => begin(true)}>示例录音</button>
    </> : <div className="row">
      <small>{sampleMode ? "示例转写" : "麦克风实录转写"}</small>
      <span role="status">{status === "request" ? "等待麦克风授权" : status === "sending" ? "转写中…" :
        status === "failed" ? "转写未完成" : seconds === 300 ? "已达录音上限" : status === "paused" ? "已暂停" : "录音中"}</span>
      <span>{Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, "0")} / 5:00</span>
      {(status === "recording" || status === "paused") && <>
        {seconds < 300 && <button type="button" onClick={pauseOrResume}>{status === "paused" ? "继续录音" : "暂停"}</button>}
        <button type="button" onClick={transcribe}>结束并转写</button>
      </>}
      {status === "failed" && <button type="button" onClick={transcribe}>重试转写</button>}
      {status !== "sending" && <button type="button" onClick={reset}>丢弃</button>}
    </div>}
    {error && <span role="alert">{error}</span>}
  </>;
}
