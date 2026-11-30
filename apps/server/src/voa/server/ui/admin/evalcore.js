// Evaluation ground truth editing without the DOM (TASK-34A, ADR-0013).
// The video never leaves the browser: only its SHA-256 fingerprint, name, length and
// the labelled time ranges are sent to the server or exported as voa.labels/1 JSON.

import { message } from "./core.js";

export const LABELS_FORMAT = "voa.labels/1";
export const MAX_VIDEO_BYTES = 2 * 1024 ** 3; // ADR-0013 draft limit, checked in TASK-34A
export const MIN_SEGMENT_S = 0.1;
export const DEFAULT_LABEL = "fire";
export const IGNORE_LABEL = "ignore"; // unclear to a person: left out of scoring (TASK-34C)
export const LABEL_SUGGESTIONS = ["fire", "fire_far", "fire_near", "smoke", IGNORE_LABEL];

export function isLabel(name) {
  return typeof name === "string" && LABEL_RE.test(name);
}
const LABEL_RE = /^[A-Za-z0-9_-]+$/;
const SHA_RE = /^[0-9a-f]{64}$/;

export const EVAL_MESSAGES = {
  too_large: "영상이 너무 큽니다(2 GB 이하).",
  no_duration: "영상 길이를 알 수 없습니다. 다른 형식(mp4)으로 바꿔 보세요.",
  not_ready: "영상 지문을 계산하는 중입니다. 끝나면 편집할 수 있습니다.",
  no_start: "먼저 시작 지점을 표시하세요(I).",
  too_short: `구간은 ${MIN_SEGMENT_S}초 이상이어야 합니다.`,
  overlap: "다른 구간과 겹칩니다.",
  out_of_range: "영상 길이를 벗어났습니다.",
  bad_label: "이름은 영문, 숫자, _ - 만 쓸 수 있습니다.",
  json_invalid: "JSON 형식이 맞지 않습니다.",
  format: `정답 파일 형식(${LABELS_FORMAT})이 아닙니다.`,
  other_video: "다른 영상의 정답입니다(지문이 다릅니다).",
  labels_invalid: "정답 구간 형식이 맞지 않습니다(겹침, 역순, 범위).",
  sha256_mismatch: "영상 지문이 맞지 않습니다.",
  labels_not_found: "저장된 정답이 없습니다.",
  save_first: "정답을 먼저 서버에 저장하세요. 평가는 서버에 저장된 정답으로 채점합니다.",
  no_mission: "평가할 미션을 고르세요(게시된 미션만).",
  cancelled: "평가를 취소했습니다. 기록은 남지 않습니다.",
};

export function evalMessage(code) {
  return EVAL_MESSAGES[code] ?? RUN_MESSAGES[code] ?? message(code);
}

// --- SHA-256, streamed so a large file is never held in memory at once ---

const K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export class Sha256 {
  constructor() {
    this.h = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
    this.w = new Uint32Array(64);
    this.buffer = new Uint8Array(64);
    this.buffered = 0;
    this.length = 0; // bytes
  }

  _block(bytes, offset) {
    const w = this.w;
    for (let i = 0; i < 16; i++) {
      const j = offset + i * 4;
      w[i] = (bytes[j] << 24) | (bytes[j + 1] << 16) | (bytes[j + 2] << 8) | bytes[j + 3];
    }
    for (let i = 16; i < 64; i++) {
      const a = w[i - 15], b = w[i - 2];
      const s0 = ((a >>> 7) | (a << 25)) ^ ((a >>> 18) | (a << 14)) ^ (a >>> 3);
      const s1 = ((b >>> 17) | (b << 15)) ^ ((b >>> 19) | (b << 13)) ^ (b >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
    }
    const h = this.h;
    let a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
    for (let i = 0; i < 64; i++) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const t1 = (k + S1 + ((e & f) ^ (~e & g)) + K[i] + w[i]) | 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const t2 = (S0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      k = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += k;
  }

  update(bytes) {
    let i = 0;
    this.length += bytes.length;
    if (this.buffered > 0) {
      while (i < bytes.length && this.buffered < 64) this.buffer[this.buffered++] = bytes[i++];
      if (this.buffered < 64) return this;
      this._block(this.buffer, 0);
      this.buffered = 0;
    }
    for (; i + 64 <= bytes.length; i += 64) this._block(bytes, i);
    while (i < bytes.length) this.buffer[this.buffered++] = bytes[i++];
    return this;
  }

  hex() {
    const bits = this.length * 8;
    const tail = new Uint8Array(((this.buffered + 9 + 63) >> 6) << 6);
    tail.set(this.buffer.subarray(0, this.buffered));
    tail[this.buffered] = 0x80;
    const view = new DataView(tail.buffer);
    view.setUint32(tail.length - 8, Math.floor(bits / 2 ** 32));
    view.setUint32(tail.length - 4, bits >>> 0);
    for (let i = 0; i < tail.length; i += 64) this._block(tail, i);
    return Array.from(this.h, (x) => x.toString(16).padStart(8, "0")).join("");
  }
}

/** Fingerprint a File/Blob in chunks; `onProgress(fraction)` after each chunk. */
export async function hashFile(file, { onProgress = () => {}, chunkSize = 8 * 1024 * 1024, isCancelled = () => false } = {}) {
  const hash = new Sha256();
  for (let offset = 0; offset < file.size; offset += chunkSize) {
    if (isCancelled()) return null;
    const chunk = new Uint8Array(await file.slice(offset, offset + chunkSize).arrayBuffer());
    hash.update(chunk);
    onProgress(Math.min(1, (offset + chunk.length) / file.size));
  }
  return hash.hex();
}

// --- voa.labels/1 validation: the same rules as the server (ADR-0013 §3) ---

const round3 = (t) => Math.round(t * 1000) / 1000;

/** null when valid, else an EVAL_MESSAGES code. */
export function validateLabels(data) {
  if (data === null || typeof data !== "object" || Array.isArray(data)) return "json_invalid";
  if (data.format !== LABELS_FORMAT) return "format";
  const keys = Object.keys(data).sort().join(",");
  if (keys !== "format,segments,video") return "labels_invalid";
  const video = data.video;
  if (
    video === null || typeof video !== "object" ||
    Object.keys(video).sort().join(",") !== "duration_s,name,sha256" ||
    typeof video.sha256 !== "string" || !SHA_RE.test(video.sha256) ||
    typeof video.name !== "string" || video.name.length < 1 || video.name.length > 255 ||
    typeof video.duration_s !== "number" || !(video.duration_s > 0)
  ) return "labels_invalid";
  if (!Array.isArray(data.segments)) return "labels_invalid";
  let previousEnd = null;
  for (const s of data.segments) {
    if (s === null || typeof s !== "object" || Object.keys(s).sort().join(",") !== "end_s,label,start_s") return "labels_invalid";
    if (typeof s.start_s !== "number" || typeof s.end_s !== "number" || typeof s.label !== "string") return "labels_invalid";
    if (!LABEL_RE.test(s.label)) return "labels_invalid";
    if (s.start_s < 0 || s.end_s <= s.start_s || s.end_s > video.duration_s) return "labels_invalid";
    if (previousEnd !== null && s.start_s < previousEnd) return "labels_invalid";
    previousEnd = s.end_s;
  }
  return null;
}

// --- the editor: segments are kept sorted and never overlap ---

export class LabelEditor {
  /** @param video {sha256, name, duration_s} */
  constructor(video, segments = []) {
    this.video = { ...video, duration_s: round3(video.duration_s) };
    this.segments = segments.map((s) => ({ ...s }));
    this.pendingStart = null;
    this.selected = null;
    this.dirty = false;
  }

  static fromLabels(labels) {
    return new LabelEditor(labels.video, labels.segments);
  }

  _clamp(t) {
    return round3(Math.min(Math.max(t, 0), this.video.duration_s));
  }

  /** I: remember a start point. */
  markIn(t) {
    this.pendingStart = this._clamp(t);
    return null;
  }

  /** O: close the range opened by markIn; a mark before the start swaps the two. */
  markOut(t, label = DEFAULT_LABEL) {
    if (this.pendingStart === null) return "no_start";
    const end = this._clamp(t);
    const [a, b] = end < this.pendingStart ? [end, this.pendingStart] : [this.pendingStart, end];
    const error = this.add(a, b, label);
    if (error === null) this.pendingStart = null;
    return error;
  }

  /** Insert one range; an error code when it is too short, outside or overlapping. */
  add(start, end, label = DEFAULT_LABEL) {
    const a = round3(start), b = round3(end);
    if (a < 0 || b > this.video.duration_s) return "out_of_range";
    if (b - a < MIN_SEGMENT_S - 1e-9) return "too_short";
    if (!LABEL_RE.test(label)) return "bad_label";
    if (this.segments.some((s) => a < s.end_s && s.start_s < b)) return "overlap";
    this.segments.push({ start_s: a, end_s: b, label });
    this.segments.sort((x, y) => x.start_s - y.start_s);
    this.selected = this.segments.findIndex((s) => s.start_s === a);
    this.dirty = true;
    return null;
  }

  /** Drag a handle: the edge stops at its neighbour and keeps MIN_SEGMENT_S. */
  moveEdge(index, edge, t) {
    const s = this.segments[index];
    if (!s) return;
    const previous = this.segments[index - 1];
    const next = this.segments[index + 1];
    if (edge === "start") {
      const low = previous ? previous.end_s : 0;
      s.start_s = round3(Math.min(Math.max(t, low), s.end_s - MIN_SEGMENT_S));
    } else {
      const high = next ? next.start_s : this.video.duration_s;
      s.end_s = round3(Math.max(Math.min(t, high), s.start_s + MIN_SEGMENT_S));
    }
    this.selected = index;
    this.dirty = true;
  }

  /** Type an exact time; refused when it breaks a rule. */
  setTime(index, edge, t) {
    const s = this.segments[index];
    if (!s || !Number.isFinite(t)) return "out_of_range";
    const start = edge === "start" ? round3(t) : s.start_s;
    const end = edge === "end" ? round3(t) : s.end_s;
    if (start < 0 || end > this.video.duration_s) return "out_of_range";
    if (end - start < MIN_SEGMENT_S - 1e-9) return "too_short";
    if (this.segments.some((o, i) => i !== index && start < o.end_s && o.start_s < end)) return "overlap";
    s.start_s = start;
    s.end_s = end;
    this.dirty = true;
    return null;
  }

  setLabel(index, label) {
    if (!this.segments[index]) return "out_of_range";
    if (!LABEL_RE.test(label)) return "bad_label";
    this.segments[index].label = label;
    this.dirty = true;
    return null;
  }

  remove(index) {
    if (!this.segments[index]) return;
    this.segments.splice(index, 1);
    this.selected = null;
    this.dirty = true;
  }

  /** The segment under time t, for clicks on the timeline. */
  segmentAt(t) {
    return this.segments.findIndex((s) => s.start_s <= t && t <= s.end_s);
  }

  toLabels() {
    return {
      format: LABELS_FORMAT,
      video: { sha256: this.video.sha256, name: this.video.name, duration_s: this.video.duration_s },
      segments: this.segments.map((s) => ({ start_s: s.start_s, end_s: s.end_s, label: s.label })),
    };
  }

  /** Imported JSON: same rules as the server and the same video fingerprint. */
  importJson(text) {
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      return "json_invalid";
    }
    const error = validateLabels(data);
    if (error !== null) return error;
    if (data.video.sha256 !== this.video.sha256) return "other_video";
    if (data.segments.some((s) => s.end_s > this.video.duration_s + 1e-6)) return "out_of_range";
    this.segments = data.segments.map((s) => ({ ...s }));
    this.pendingStart = null;
    this.selected = null;
    this.dirty = true;
    return null;
  }

  /** Seconds of event ranges; `ignore` ranges are not events (TASK-34C). */
  get eventSeconds() {
    return round3(this.segments.filter((s) => s.label !== IGNORE_LABEL).reduce((sum, s) => sum + (s.end_s - s.start_s), 0));
  }

  get ignoreSeconds() {
    return round3(this.segments.filter((s) => s.label === IGNORE_LABEL).reduce((sum, s) => sum + (s.end_s - s.start_s), 0));
  }
}

// --- timeline geometry and text ---

export function timeToPercent(t, duration) {
  return duration > 0 ? Math.min(100, Math.max(0, (t / duration) * 100)) : 0;
}

export function pointToTime(x, left, width, duration) {
  if (!(width > 0)) return 0;
  return round3(Math.min(Math.max((x - left) / width, 0), 1) * duration);
}

export function formatTime(t) {
  if (!Number.isFinite(t)) return "-";
  const minutes = Math.floor(t / 60);
  const seconds = t - minutes * 60;
  return `${String(minutes).padStart(2, "0")}:${seconds.toFixed(1).padStart(4, "0")}`;
}

export function exportName(videoName) {
  const base = videoName.replace(/\.[^.]+$/, "").replace(/[^A-Za-z0-9_\-가-힣]+/g, "_") || "video";
  return `${base}.labels.json`;
}

// --- server calls through the admin controller (401 logs out, errors become a banner) ---

export function evalApi(controller) {
  return {
    list: () => controller.request("GET", "/v1/admin/eval/labels"),
    /** Saved labels for a fingerprint, or null when there are none yet (404 is normal). */
    async get(sha256) {
      const result = await controller.api.call("GET", `/v1/admin/eval/labels/${sha256}`);
      if (result.status === 404) return null;
      if (!result.ok) {
        if (result.status === 401) controller.logout(message("unauthorized"));
        else controller.fail(result.data?.code ?? `http_${result.status}`);
        return undefined; // an error is shown
      }
      return result.data.labels;
    },
    save: (labels) => controller.request("PUT", `/v1/admin/eval/labels/${labels.video.sha256}`, { json: labels }),
    remove: (sha256) => controller.request("DELETE", `/v1/admin/eval/labels/${sha256}`),
  };
}

// --- web evaluation runs (TASK-34B, ADR-0013 §6) ---

export const RUN_FPS = [1, 2, 3, 5];
export const RUN_MESSAGES = {
  eval_busy: "다른 평가가 진행 중입니다. 끝나거나 1분 동안 멈추면 다시 시도하세요.",
  capacity_exceeded: "장치 세션이 가득 차서 평가를 시작할 수 없습니다(평가도 한 자리를 씁니다).",
  no_model_deployed: "미션의 모델이 배치되지 않았습니다. 모델 배치 메뉴에서 먼저 배치하세요.",
  eval_not_found: "평가가 취소되었습니다(1분 넘게 프레임이 없었거나 다른 곳에서 취소).",
  target_invalid: "채점 대상 ID가 미션에 없습니다.",
  frame_rejected: "프레임을 만들지 못했습니다(JPEG 변환 실패).",
  no_frames: "보낸 프레임이 없습니다.",
};

/** Frame k is taken at k / fps while it is before the end (same count as the server). */
export function frameCount(duration, fps) {
  return Math.max(1, Math.ceil(Math.round(duration * fps * 1e6) / 1e6));
}

/** Fit the long side into 640 px (SPEC 7.6), keeping the aspect ratio. */
export function frameSize(width, height, maxSide = 640) {
  const scale = Math.min(1, maxSide / Math.max(width, height));
  return [Math.max(1, Math.round(width * scale)), Math.max(1, Math.round(height * scale))];
}

/**
 * Runs one evaluation: start, frames 0..n-1 in order, finish. `grab(k)` gives frame k as
 * a JPEG Blob. One frame is in flight at a time. Cancelling (or an error) tells the server
 * to drop the run, which then leaves no record.
 */
export class EvalRunner {
  constructor(controller, { grab, onProgress = () => {} }) {
    this.controller = controller;
    this.grab = grab;
    this.onProgress = onProgress;
    this.runId = null;
    this.cancelled = false;
  }

  async call(method, path, options) {
    const result = await this.controller.api.call(method, path, options);
    if (result.status === 401) {
      this.controller.logout(message("unauthorized"));
      return { ok: false, code: "unauthorized" };
    }
    return result.ok ? { ok: true, data: result.data } : { ok: false, code: result.data?.code ?? `http_${result.status}` };
  }

  async run(body) {
    const started = await this.call("POST", "/v1/admin/eval/runs", { json: body });
    if (!started.ok) return started;
    this.runId = started.data.run_id;
    const total = started.data.total_frames;
    const alerts = [];
    for (let k = 0; k < total; k++) {
      if (this.cancelled) return this.abort("cancelled");
      let blob;
      try {
        blob = await this.grab(k);
      } catch {
        return this.abort("frame_rejected");
      }
      if (this.cancelled) return this.abort("cancelled");
      const sent = await this.call("POST", `/v1/admin/eval/runs/${this.runId}/frames?index=${k}`, {
        bytes: blob,
        contentType: "image/jpeg",
      });
      if (!sent.ok) return this.abort(sent.code);
      alerts.push(...sent.data.new_alerts);
      this.onProgress({ frame: k + 1, total, states: sent.data.states, alerts, providerMs: sent.data.provider_ms });
    }
    const finished = await this.call("POST", `/v1/admin/eval/runs/${this.runId}/finish`);
    this.runId = null;
    return finished.ok ? { ok: true, result: finished.data } : finished;
  }

  cancel() {
    this.cancelled = true;
  }

  async abort(code) {
    if (this.runId !== null && code !== "eval_not_found" && code !== "unauthorized") {
      await this.controller.api.call("DELETE", `/v1/admin/eval/runs/${this.runId}`);
    }
    this.runId = null;
    return { ok: false, code };
  }
}

/** Alert marks for the timeline: hit (inside a range) or false, from a stored result. */
export function alertMarks(result) {
  const falseTimes = new Set((result.score?.false_alerts ?? []).map((a) => `${a.t_s}|${a.scenario_id}`));
  const targets = result.targets === "all" ? null : new Set(result.targets);
  return result.alerts
    .filter((a) => targets === null || targets.has(a.scenario_id))
    .map((a) => ({
      t_s: a.t_s,
      scenario_id: a.scenario_id,
      kind: result.score === null ? "unscored" : falseTimes.has(`${a.t_s}|${a.scenario_id}`) ? "false" : "hit",
    }));
}

/** Short text for a metric that may be TBD. */
export function metricText(value, unit = "") {
  if (value === null || value === undefined || value === "TBD") return "TBD";
  return `${value}${unit}`;
}

// --- timeline zoom (TASK-34C): the visible part of the video, [start, end] seconds ---

export const MIN_VIEW_S = 1;

export function fullView(duration) {
  return { start: 0, end: Math.max(duration, 0) };
}

function fit(start, span, duration) {
  const width = Math.min(Math.max(span, Math.min(MIN_VIEW_S, duration)), duration);
  const left = Math.min(Math.max(start, 0), Math.max(duration - width, 0));
  return { start: round3(left), end: round3(left + width) };
}

/** Zoom by `factor` (> 1 zooms in) keeping time `center` at the same place on screen. */
export function zoomView(view, factor, center, duration) {
  const span = view.end - view.start;
  const next = span / factor;
  const ratio = span > 0 ? (center - view.start) / span : 0.5;
  return fit(center - ratio * next, next, duration);
}

export function panView(view, start, duration) {
  return fit(start, view.end - view.start, duration);
}

/** Keep time t on screen: page forward or back when it leaves the view. */
export function followView(view, t, duration) {
  const span = view.end - view.start;
  if (t >= view.start && t <= view.end) return view;
  return fit(t - span * 0.1, span, duration);
}

export function viewPercent(t, view) {
  const span = view.end - view.start;
  return span > 0 ? ((t - view.start) / span) * 100 : 0;
}

export function viewTime(x, left, width, view) {
  if (!(width > 0)) return view.start;
  const ratio = Math.min(Math.max((x - left) / width, 0), 1);
  return round3(view.start + ratio * (view.end - view.start));
}

export function zoomLevel(view, duration) {
  const span = view.end - view.start;
  return span > 0 ? duration / span : 1;
}

/** Times of the frames an evaluation at `fps` takes inside the view; none when too dense. */
export function frameMarks(view, fps, duration, maxMarks = 300) {
  const first = Math.ceil(view.start * fps - 1e-9);
  const last = Math.min(Math.floor(view.end * fps + 1e-9), frameCount(duration, fps) - 1);
  if (last - first + 1 > maxMarks || last < first) return [];
  const marks = [];
  for (let k = first; k <= last; k++) marks.push(round3(k / fps));
  return marks;
}

/** "2026-11-30T03:29:10Z" -> local "11-30 12:29" (the page shows the viewer's time). */
export function localTime(iso, withDate = true) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = (n) => String(n).padStart(2, "0");
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  return withDate ? `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${time}` : time;
}
