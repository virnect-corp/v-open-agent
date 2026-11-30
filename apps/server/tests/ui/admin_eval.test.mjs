// TASK-34A ground truth editing logic (ADR-0013): fingerprint, rules, editor, import.
// Run: scripts/ui-test.sh
import assert from "node:assert/strict";
import { createHash, randomBytes } from "node:crypto";
import { test } from "node:test";

import { AdminController, createApi } from "../../src/voa/server/ui/admin/core.js";
import {
  LabelEditor,
  MIN_SEGMENT_S,
  Sha256,
  evalApi,
  exportName,
  formatTime,
  hashFile,
  pointToTime,
  timeToPercent,
  validateLabels,
} from "../../src/voa/server/ui/admin/evalcore.js";

const SHA = "a".repeat(64);
const VIDEO = { sha256: SHA, name: "fire.mp4", duration_s: 60 };
const nodeSha = (bytes) => createHash("sha256").update(bytes).digest("hex");

// --- fingerprint ---

test("SHA-256 matches node's for sizes around the block and padding edges", () => {
  for (const size of [0, 1, 55, 56, 63, 64, 65, 119, 120, 1000, 4096 + 17]) {
    const bytes = randomBytes(size);
    assert.equal(new Sha256().update(bytes).hex(), nodeSha(bytes), `size ${size}`);
  }
  assert.equal(new Sha256().update(new TextEncoder().encode("abc")).hex(), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});

test("hashing a file in odd-sized chunks gives the same fingerprint", async () => {
  const bytes = randomBytes(300_001);
  const progress = [];
  const hex = await hashFile(new Blob([bytes]), { chunkSize: 65_537, onProgress: (f) => progress.push(f) });
  assert.equal(hex, nodeSha(bytes));
  assert.equal(progress.at(-1), 1);
  assert.ok(progress.every((f, i) => i === 0 || f >= progress[i - 1]));
});

test("hashing can be cancelled (another video was opened)", async () => {
  assert.equal(await hashFile(new Blob([randomBytes(10)]), { isCancelled: () => true }), null);
});

test("fingerprint speed is recorded for the size limit (measurement only)", async () => {
  const bytes = randomBytes(64 * 1024 * 1024);
  const started = performance.now();
  const hex = await hashFile(new Blob([bytes]));
  const mbPerS = 64 / ((performance.now() - started) / 1000);
  assert.equal(hex, nodeSha(bytes));
  console.log(`# sha256 ${mbPerS.toFixed(0)} MB/s (2 GB ~ ${(2048 / mbPerS).toFixed(0)} s)`);
});

// --- voa.labels/1 rules (same as the server) ---

const labels = (segments, video = VIDEO) => ({
  format: "voa.labels/1",
  video,
  segments: segments.map(([start_s, end_s]) => ({ start_s, end_s, label: "fire" })),
});

test("valid label files pass and broken ones are refused", () => {
  assert.equal(validateLabels(labels([[1, 2], [3, 4]])), null);
  assert.equal(validateLabels(labels([])), null);
  assert.equal(validateLabels(labels([[2, 1]])), "labels_invalid");
  assert.equal(validateLabels(labels([[1, 3], [2, 4]])), "labels_invalid");
  assert.equal(validateLabels(labels([[3, 4], [1, 2]])), "labels_invalid");
  assert.equal(validateLabels(labels([[50, 61]])), "labels_invalid");
  assert.equal(validateLabels({ ...labels([]), format: "voa.labels/2" }), "format");
  assert.equal(validateLabels({ ...labels([]), extra: 1 }), "labels_invalid");
  assert.equal(validateLabels(labels([], { ...VIDEO, sha256: "ABC" })), "labels_invalid");
  assert.equal(validateLabels([]), "json_invalid");
});

// --- editor ---

test("I then O makes a range, and O before I swaps them", () => {
  const editor = new LabelEditor(VIDEO);
  assert.equal(editor.markOut(5), "no_start");
  editor.markIn(10.2345);
  assert.equal(editor.markOut(12), null);
  editor.markIn(30);
  assert.equal(editor.markOut(25), null);
  assert.deepEqual(editor.segments.map((s) => [s.start_s, s.end_s]), [[10.235, 12], [25, 30]]);
  assert.equal(editor.pendingStart, null);
  assert.equal(editor.dirty, true);
});

test("overlapping, too short and outside ranges are refused", () => {
  const editor = new LabelEditor(VIDEO, [{ start_s: 10, end_s: 20, label: "fire" }]);
  assert.equal(editor.add(15, 25), "overlap");
  assert.equal(editor.add(5, 10), null); // touching is allowed
  assert.equal(editor.add(30, 30 + MIN_SEGMENT_S / 2), "too_short");
  assert.equal(editor.add(55, 61), "out_of_range");
  assert.equal(editor.add(40, 41, "불"), "bad_label");
  assert.deepEqual(editor.segments.map((s) => s.start_s), [5, 10]);
});

test("dragging a handle stops at the neighbour and keeps the minimum length", () => {
  const editor = new LabelEditor(VIDEO, [
    { start_s: 10, end_s: 20, label: "fire" },
    { start_s: 30, end_s: 40, label: "fire" },
  ]);
  editor.moveEdge(0, "end", 35);
  assert.equal(editor.segments[0].end_s, 30);
  editor.moveEdge(1, "start", 5);
  assert.equal(editor.segments[1].start_s, 30);
  editor.moveEdge(0, "start", 50);
  assert.equal(editor.segments[0].start_s, 30 - MIN_SEGMENT_S);
  editor.moveEdge(1, "end", 99);
  assert.equal(editor.segments[1].end_s, 60);
  assert.equal(validateLabels(editor.toLabels()), null);
});

test("typed times, labels and removal", () => {
  const editor = new LabelEditor(VIDEO, [
    { start_s: 10, end_s: 20, label: "fire" },
    { start_s: 30, end_s: 40, label: "fire" },
  ]);
  assert.equal(editor.setTime(0, "end", 31), "overlap");
  assert.equal(editor.setTime(0, "end", 25.5), null);
  assert.equal(editor.setTime(1, "start", 41), "too_short");
  assert.equal(editor.setLabel(1, "smoke"), null);
  assert.equal(editor.setLabel(1, "a b"), "bad_label");
  assert.equal(editor.eventSeconds, 25.5);
  assert.equal(editor.segmentAt(35), 1);
  editor.remove(0);
  assert.deepEqual(editor.toLabels().segments, [{ start_s: 30, end_s: 40, label: "smoke" }]);
});

test("import accepts only the same video", () => {
  const editor = new LabelEditor(VIDEO);
  assert.equal(editor.importJson("{"), "json_invalid");
  assert.equal(editor.importJson(JSON.stringify(labels([[1, 2]], { ...VIDEO, sha256: "b".repeat(64) }))), "other_video");
  assert.equal(editor.importJson(JSON.stringify(labels([[2, 1]]))), "labels_invalid");
  assert.equal(editor.segments.length, 0);
  assert.equal(editor.importJson(JSON.stringify(labels([[1, 2], [5, 9]]))), null);
  assert.deepEqual(editor.toLabels(), labels([[1, 2], [5, 9]]));
});

test("timeline geometry, time text and export names", () => {
  assert.equal(timeToPercent(15, 60), 25);
  assert.equal(timeToPercent(90, 60), 100);
  assert.equal(pointToTime(150, 100, 200, 60), 15);
  assert.equal(pointToTime(0, 100, 200, 60), 0);
  assert.equal(formatTime(75.25), "01:15.3");
  assert.equal(exportName("창고 화재.mp4"), "창고_화재.labels.json");
});

// --- server calls ---

function controllerWith(responses) {
  const calls = [];
  const fetch = async (path, init) => {
    calls.push([init.method, path, init.body ? JSON.parse(init.body) : undefined]);
    const [status, body] = responses.shift();
    return { ok: status < 400, status, json: async () => body };
  };
  const controller = new AdminController(createApi(fetch));
  controller.api.setToken("t");
  controller.state.screen = "main";
  return { controller, calls };
}

test("a fingerprint with no saved labels is normal, not an error", async () => {
  const { controller, calls } = controllerWith([[404, { code: "labels_not_found" }]]);
  assert.equal(await evalApi(controller).get(SHA), null);
  assert.equal(controller.state.error, null);
  assert.deepEqual(calls, [["GET", `/v1/admin/eval/labels/${SHA}`, undefined]]);
});

test("saving sends the labels to the fingerprint's address; a refusal shows a message", async () => {
  const { controller, calls } = controllerWith([[200, { segments: 1 }], [400, { code: "labels_invalid" }]]);
  const api = evalApi(controller);
  const body = labels([[1, 2]]);
  assert.deepEqual(await api.save(body), { segments: 1 });
  assert.deepEqual(calls[0], ["PUT", `/v1/admin/eval/labels/${SHA}`, body]);
  assert.equal(await api.save(body), null);
  assert.match(controller.state.error, /겹침/);
});

test("an expired login during lookup logs out", async () => {
  const { controller } = controllerWith([[401, { code: "unauthorized" }]]);
  assert.equal(await evalApi(controller).get(SHA), undefined);
  assert.equal(controller.state.screen, "login");
});

// --- web evaluation runs (TASK-34B) ---

import { EvalRunner, alertMarks, frameCount, frameSize, metricText } from "../../src/voa/server/ui/admin/evalcore.js";

test("frame count and size follow the server's rules", () => {
  assert.equal(frameCount(6, 2), 12);
  assert.equal(frameCount(6.2, 2), 13);
  assert.equal(frameCount(95.2, 3), 286);
  assert.equal(frameCount(0.1, 2), 1);
  assert.deepEqual(frameSize(1920, 1080), [640, 360]);
  assert.deepEqual(frameSize(1080, 1920), [360, 640]);
  assert.deepEqual(frameSize(320, 180), [320, 180]);
});

function runController(handler) {
  const calls = [];
  const fetch = async (path, init) => {
    calls.push([init.method, path]);
    const [status, body] = handler(init.method, path, calls.length);
    return { ok: status < 400, status, json: async () => body };
  };
  const controller = new AdminController(createApi(fetch));
  controller.api.setToken("t");
  controller.state.screen = "main";
  return { controller, calls };
}

test("a run sends every frame in order once and finishes", async () => {
  const { controller, calls } = runController((method, path) => {
    if (path === "/v1/admin/eval/runs") return [200, { run_id: "eval_1", total_frames: 3 }];
    if (path.includes("/frames")) {
      const index = Number(path.split("index=")[1]);
      return [200, { states: {}, new_alerts: index === 2 ? [{ t_s: 1, scenario_id: "s" }] : [], provider_ms: 5 }];
    }
    return [200, { run_id: "eval_1", alerts: [{ t_s: 1, scenario_id: "s" }] }];
  });
  const grabbed = [];
  const progress = [];
  const runner = new EvalRunner(controller, {
    grab: async (k) => { grabbed.push(k); return new Blob([new Uint8Array([0xff, 0xd8])]); },
    onProgress: (p) => progress.push(p.frame),
  });
  const done = await runner.run({ video_sha256: SHA });
  assert.equal(done.ok, true);
  assert.deepEqual(grabbed, [0, 1, 2]);
  assert.deepEqual(progress, [1, 2, 3]);
  assert.deepEqual(calls.map(([m, p]) => `${m} ${p}`), [
    "POST /v1/admin/eval/runs",
    "POST /v1/admin/eval/runs/eval_1/frames?index=0",
    "POST /v1/admin/eval/runs/eval_1/frames?index=1",
    "POST /v1/admin/eval/runs/eval_1/frames?index=2",
    "POST /v1/admin/eval/runs/eval_1/finish",
  ]);
});

test("cancelling or a failed frame drops the run on the server", async () => {
  const { controller, calls } = runController((method, path) => {
    if (method === "POST" && path === "/v1/admin/eval/runs") return [200, { run_id: "eval_2", total_frames: 5 }];
    if (path.includes("index=1")) return [503, { code: "no_model_deployed" }];
    if (method === "DELETE") return [200, { cancelled: "eval_2" }];
    return [200, { states: {}, new_alerts: [], provider_ms: 1 }];
  });
  const runner = new EvalRunner(controller, { grab: async () => new Blob([]) });
  assert.deepEqual(await runner.run({}), { ok: false, code: "no_model_deployed" });
  assert.equal(calls.at(-1)[0], "DELETE");

  const second = runController((method, path) =>
    path === "/v1/admin/eval/runs" ? [200, { run_id: "eval_3", total_frames: 5 }] : method === "DELETE" ? [200, {}] : [200, { states: {}, new_alerts: [], provider_ms: 1 }],
  );
  const cancelling = new EvalRunner(second.controller, {
    grab: async (k) => { if (k === 1) cancelling.cancel(); return new Blob([]); },
  });
  assert.deepEqual(await cancelling.run({}), { ok: false, code: "cancelled" });
  assert.deepEqual(second.calls.map(([m]) => m), ["POST", "POST", "DELETE"]);
});

test("a refused start reports its code and sends nothing else", async () => {
  const { controller, calls } = runController(() => [409, { code: "eval_busy" }]);
  const runner = new EvalRunner(controller, { grab: async () => new Blob([]) });
  assert.deepEqual(await runner.run({}), { ok: false, code: "eval_busy" });
  assert.equal(calls.length, 1);
});

test("alert marks are hit, false or unscored", () => {
  const scored = {
    targets: "all",
    alerts: [{ t_s: 2, scenario_id: "a" }, { t_s: 9, scenario_id: "a" }],
    score: { false_alerts: [{ t_s: 9, scenario_id: "a" }] },
  };
  assert.deepEqual(alertMarks(scored).map((m) => m.kind), ["hit", "false"]);
  assert.deepEqual(alertMarks({ ...scored, score: null }).map((m) => m.kind), ["unscored", "unscored"]);
  assert.deepEqual(alertMarks({ ...scored, targets: ["b"] }), []);
  assert.equal(metricText("TBD"), "TBD");
  assert.equal(metricText(0.5, "/시간"), "0.5/시간");
});

// --- TASK-34C: names, ignore, zoom ---

import {
  IGNORE_LABEL,
  followView,
  frameMarks,
  fullView,
  panView,
  viewPercent,
  viewTime,
  zoomLevel,
  zoomView,
} from "../../src/voa/server/ui/admin/evalcore.js";

test("O uses the chosen name; ignore ranges are not event time", () => {
  const editor = new LabelEditor(VIDEO);
  editor.markIn(1); editor.markOut(4, "fire_far");
  editor.markIn(10); editor.markOut(12, IGNORE_LABEL);
  editor.markIn(20); assert.equal(editor.markOut(21, "불"), "bad_label");
  assert.deepEqual(editor.segments.map((s) => s.label), ["fire_far", "ignore"]);
  assert.equal(editor.eventSeconds, 3);
  assert.equal(editor.ignoreSeconds, 2);
});

test("zooming keeps the point under the cursor and stays inside the video", () => {
  const full = fullView(60);
  const zoomed = zoomView(full, 4, 30, 60);
  assert.deepEqual(zoomed, { start: 22.5, end: 37.5 });
  assert.equal(viewPercent(30, zoomed), 50);
  assert.equal(zoomLevel(zoomed, 60), 4);
  assert.deepEqual(zoomView(full, 4, 0, 60), { start: 0, end: 15 });
  assert.deepEqual(zoomView(full, 4, 60, 60), { start: 45, end: 60 });
  assert.deepEqual(zoomView(full, 1000, 10, 60).end - zoomView(full, 1000, 10, 60).start, 1); // at least 1 s
  assert.deepEqual(zoomView(zoomed, 0.01, 30, 60), full); // zooming out stops at the whole video
  assert.equal(viewTime(150, 100, 200, zoomed), 26.25);
});

test("panning and following the playhead", () => {
  const view = { start: 10, end: 20 };
  assert.deepEqual(panView(view, 55, 60), { start: 50, end: 60 });
  assert.deepEqual(panView(view, -5, 60), { start: 0, end: 10 });
  assert.equal(followView(view, 15, 60), view);
  assert.deepEqual(followView(view, 21, 60), { start: 20, end: 30 });
  assert.deepEqual(followView(view, 2, 60), { start: 1, end: 11 });
});

test("evaluation frame marks show where frames are taken, only when readable", () => {
  assert.deepEqual(frameMarks({ start: 1, end: 2 }, 3, 60), [1, 1.333, 1.667, 2]);
  assert.deepEqual(frameMarks({ start: 59, end: 60 }, 2, 60), [59, 59.5]); // never past the last frame
  assert.deepEqual(frameMarks(fullView(3600), 5, 3600), []); // too many to draw
});

import { localTime } from "../../src/voa/server/ui/admin/evalcore.js";

test("run times are shown in the viewer's local time", () => {
  const iso = "2026-11-30T03:29:10Z";
  const d = new Date(iso);
  const pad = (n) => String(n).padStart(2, "0");
  assert.equal(localTime(iso), `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`);
  assert.equal(localTime(iso, false), `${pad(d.getHours())}:${pad(d.getMinutes())}`);
  assert.equal(localTime("not a time"), "not a time");
});
