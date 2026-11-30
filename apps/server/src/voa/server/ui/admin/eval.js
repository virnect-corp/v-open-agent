// "평가" tab: label event ranges on a local video (TASK-34A, ADR-0013).
// The video is played from the admin's own disk (blob: URL) and never uploaded; only the
// fingerprint, name, length and ranges go to the server or into the exported JSON.
// The <video> element is created once and kept, so a re-render never stops playback.
import {
  EvalRunner,
  LabelEditor,
  MAX_VIDEO_BYTES,
  RUN_FPS,
  alertMarks,
  frameCount,
  frameSize,
  localTime,
  metricText,
  evalApi,
  evalMessage,
  exportName,
  formatTime,
  hashFile,
  IGNORE_LABEL,
  LABEL_SUGGESTIONS,
  followView,
  frameMarks,
  fullView,
  isLabel,
  panView,
  viewPercent,
  viewTime,
  zoomLevel,
  zoomView,
} from "./evalcore.js";

const SPEEDS = [0.25, 0.5, 1, 1.5, 2];

export function createEvalPanel(controller, h) {
  const api = evalApi(controller);
  const s = {
    file: null,
    url: null,
    duration: null,
    hashing: null, // 0..1 while the fingerprint is computed
    token: 0, // bumps when another video is opened, to cancel the old hash
    editor: null,
    fromServer: false,
    saved: [],
    confirmDelete: false,
    // TASK-34B
    missions: [],
    options: { mission: "", fps: 3, grace: 0 },
    runner: null, // the EvalRunner while a run is going
    progress: null, // { frame, total, alerts }
    runs: [], // finished runs for this video, newest first
    compare: new Set(), // run_ids drawn as result rows under the timeline (step 3)
    // TASK-34C
    view: null, // the visible part of the timeline, null = the whole video
    label: "fire", // the name a new range gets
    step: 1, // TASK-45A: 1 = ranges, 2 = run, 3 = results; any step can be opened any time
  };

  const video = h("video", { class: "eval-video", controls: true, preload: "metadata", playsinline: true });
  const panel = h("section", { class: "eval" });
  const parts = {
    head: h("div", {}),
    steps: h("nav", { class: "eval-steps", "aria-label": "평가 단계" }),
    videoBox: h("div", { class: "eval-video-box" }, video),
    timeline: h("div", { class: "eval-timeline" }),
    zoom: h("div", { class: "row eval-zoom" }),
    controls: h("div", { class: "row eval-controls" }),
    segments: h("div", {}),
    run: h("div", {}),
    results: h("div", {}),
    saved: h("div", {}),
  };
  // which parts each step shows; the <video> stays in the page so playback is kept
  const STEP_PARTS = {
    head: [1, 2, 3],
    steps: [1, 2, 3],
    videoBox: [1, 3],
    timeline: [1, 3],
    zoom: [1, 3],
    controls: [1, 3],
    segments: [1],
    saved: [1],
    run: [2],
    results: [3],
  };
  panel.append(
    parts.head,
    parts.steps,
    parts.videoBox,
    parts.timeline,
    parts.zoom,
    parts.controls,
    parts.segments,
    parts.saved,
    parts.run,
    parts.results,
  );

  const say = (code) => controller.set({ error: evalMessage(code), notice: null });
  const ok = (text) => controller.set({ error: null, notice: text });
  const ready = () => s.editor !== null;

  // --- opening a video ---

  async function open(file) {
    if (!file) return;
    s.token += 1;
    const token = s.token;
    if (s.url) URL.revokeObjectURL(s.url);
    if (s.runner) s.runner.cancel();
    Object.assign(s, { file, url: null, duration: null, hashing: null, editor: null, fromServer: false, confirmDelete: false, runs: [], compare: new Set(), progress: null, view: null });
    controller.set({ error: null, notice: null });
    if (file.size > MAX_VIDEO_BYTES) return say("too_large");
    s.url = URL.createObjectURL(file);
    video.src = s.url;
    const duration = await new Promise((resolve) => {
      video.addEventListener("loadedmetadata", () => resolve(video.duration), { once: true });
      video.addEventListener("error", () => resolve(NaN), { once: true });
    });
    if (token !== s.token) return;
    if (!Number.isFinite(duration) || duration <= 0) return say("no_duration");
    s.duration = duration;
    s.hashing = 0;
    draw();
    let lastDraw = 0;
    const sha256 = await hashFile(file, {
      isCancelled: () => token !== s.token,
      onProgress: (fraction) => {
        s.hashing = fraction;
        if (performance.now() - lastDraw > 150) {
          lastDraw = performance.now();
          drawHead();
        }
      },
    });
    if (sha256 === null || token !== s.token) return;
    s.hashing = null;
    const saved = await api.get(sha256);
    if (token !== s.token || saved === undefined) return draw();
    if (saved) {
      s.editor = new LabelEditor({ sha256, name: file.name, duration_s: saved.video.duration_s }, saved.segments);
      s.fromServer = true;
      ok(`저장된 정답을 불러왔습니다(구간 ${saved.segments.length}개).`);
    } else {
      s.editor = new LabelEditor({ sha256, name: file.name, duration_s: duration });
      ok("이 영상의 저장된 정답이 없습니다. 새로 표시하세요.");
    }
    await loadRuns();
  }

  // --- actions ---

  const now = () => video.currentTime;
  function act(fn) {
    if (!ready()) return say("not_ready");
    if (s.runner) return; // frames are being taken from the video
    const error = fn(s.editor);
    if (error) say(error);
    else controller.set({ error: null });
    draw();
  }
  const markIn = () => act((e) => e.markIn(now()));
  const markOut = () => act((e) => e.markOut(now(), s.label));
  function togglePlay() {
    if (!s.url || s.runner) return; // frames are being taken from the video
    if (video.paused) video.play().catch(() => drawControls()); // blocked without a user gesture
    else video.pause();
  }
  function seek(t) {
    if (s.duration && !s.runner) video.currentTime = Math.min(Math.max(t, 0), s.duration);
  }

  // --- timeline view (TASK-34C) ---

  const durationNow = () => s.editor?.video.duration_s ?? s.duration ?? 0;
  const currentView = () => s.view ?? fullView(durationNow());
  const pct = (t) => viewPercent(t, currentView());
  function setView(view) {
    const duration = durationNow();
    s.view = view.end - view.start >= duration - 1e-6 ? null : view;
    drawTimeline();
    drawZoom();
  }
  const zoomBy = (factor) => {
    if (durationNow()) setView(zoomView(currentView(), factor, now(), durationNow()));
  };

  async function save() {
    if (!ready()) return say("not_ready");
    const done = await api.save(s.editor.toLabels());
    if (done === null) return draw();
    s.editor.dirty = false;
    s.fromServer = true;
    ok(`서버에 저장했습니다(구간 ${done.segments}개).`);
    await loadSaved();
  }

  async function removeOnServer() {
    if (!ready()) return;
    if (!s.confirmDelete) {
      s.confirmDelete = true;
      draw();
      setTimeout(() => {
        s.confirmDelete = false;
        draw();
      }, 4000);
      return;
    }
    s.confirmDelete = false;
    const done = await api.remove(s.editor.video.sha256);
    if (done === null) return draw();
    s.fromServer = false;
    s.editor.dirty = true; // what is on screen is no longer saved anywhere
    ok("서버의 정답을 지웠습니다. 화면의 구간은 남아 있습니다.");
    await loadSaved();
  }

  function exportJson() {
    if (!ready()) return say("not_ready");
    const blob = new Blob([JSON.stringify(s.editor.toLabels(), null, 2) + "\n"], { type: "application/json" });
    const link = h("a", { href: URL.createObjectURL(blob), download: exportName(s.editor.video.name) });
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    ok("정답 파일을 내려받았습니다.");
  }

  const importInput = h("input", {
    type: "file",
    accept: ".json,application/json",
    class: "hidden",
    onchange: async (event) => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (!file || !ready()) return;
      const error = s.editor.importJson(await file.text());
      if (error) say(error);
      else ok("정답 파일을 가져왔습니다. 서버에 저장하려면 \"서버에 저장\"을 누르세요.");
      draw();
    },
  });

  async function loadSaved() {
    const data = await api.list();
    if (data) s.saved = data.labels;
    draw();
  }

  // --- evaluation runs (TASK-34B) ---

  async function loadMissions() {
    const data = await controller.request("GET", "/v1/admin/missions");
    if (!data) return;
    s.missions = data.missions.filter((m) => m.status !== "archived" && m.latest_version > 0);
    if (!s.missions.some((m) => m.mission_id === s.options.mission)) s.options.mission = s.missions[0]?.mission_id ?? "";
  }

  async function loadRuns() {
    if (!s.editor) return draw();
    const data = await controller.request("GET", `/v1/admin/eval/runs?sha256=${s.editor.video.sha256}`);
    if (data) {
      s.runs = data.runs;
      for (const id of [...s.compare]) if (!s.runs.some((r) => r.run_id === id)) s.compare.delete(id);
      if (s.compare.size === 0 && s.runs.length) s.compare.add(s.runs[0].run_id);
    }
    draw();
  }

  const canvas = h("canvas", { class: "hidden" });
  /** Frame k at k / fps from the local video, as a JPEG no larger than 640 px. */
  async function grab(k) {
    const t = Math.min(k / s.options.fps, Math.max(0, s.duration - 0.001));
    if (Math.abs(video.currentTime - t) > 1e-4) {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("seek timeout")), 10000);
        video.addEventListener("seeked", () => { clearTimeout(timer); resolve(); }, { once: true });
        video.currentTime = t;
      });
    }
    const [width, height] = frameSize(video.videoWidth, video.videoHeight);
    canvas.width = width;
    canvas.height = height;
    canvas.getContext("2d").drawImage(video, 0, 0, width, height);
    return await new Promise((resolve, reject) =>
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("jpeg"))), "image/jpeg", 0.85),
    );
  }

  async function startRun() {
    if (!ready() || s.runner) return;
    if (s.editor.dirty) return say("save_first");
    if (!s.options.mission) return say("no_mission");
    video.pause();
    const total = frameCount(s.editor.video.duration_s, s.options.fps);
    s.progress = { frame: 0, total, alerts: [] };
    s.runner = new EvalRunner(controller, {
      grab,
      onProgress: (p) => {
        s.progress = p;
        drawRun();
        drawSteps();
      },
    });
    controller.set({ error: null, notice: null });
    draw();
    const done = await s.runner.run({
      video_sha256: s.editor.video.sha256,
      video_name: s.editor.video.name,
      duration_s: s.editor.video.duration_s,
      mission_id: s.options.mission,
      fps: s.options.fps,
      grace_s: s.options.grace,
    });
    s.runner = null;
    s.progress = null;
    if (done.ok) {
      s.compare = new Set([done.result.run_id]);
      s.step = 3;
      ok(`평가를 마쳤습니다: 경고 ${done.result.alerts.length}건.`);
    } else {
      if (done.code !== "unauthorized") say(done.code);
    }
    await loadRuns();
  }

  async function deleteRun(runId) {
    const done = await controller.request("DELETE", `/v1/admin/eval/runs/${runId}`);
    if (done === null) return draw();
    s.compare.delete(runId);
    ok("평가 기록을 지웠습니다.");
    await loadRuns();
  }

  // the page is closing during a run: tell the server now instead of after 1 minute
  window.addEventListener("pagehide", () => {
    const runId = s.runner?.runId;
    const token = controller.api.handoffToken();
    if (!runId || !token) return;
    s.runner.cancel();
    fetch(`/v1/admin/eval/runs/${runId}`, { method: "DELETE", keepalive: true, headers: { Authorization: `Bearer ${token}` } }).catch(() => {});
  });

  // --- drawing ---

  function drawHead() {
    const fileInput = h("input", {
      type: "file",
      accept: "video/*",
      onchange: (event) => open(event.target.files?.[0]),
    });
    const info = [];
    if (s.file) {
      info.push(h("strong", {}, s.file.name));
      if (s.duration) info.push(h("span", { class: "muted" }, ` 길이 ${formatTime(s.duration)}`));
      info.push(h("span", { class: "muted" }, ` ${(s.file.size / 1024 ** 2).toFixed(1)} MB`));
      if (s.hashing !== null) info.push(h("span", { class: "badge draft" }, `지문 계산 ${Math.round(s.hashing * 100)}%`));
      if (s.editor) {
        info.push(h("span", { class: "mono muted", title: s.editor.video.sha256 }, ` 지문 ${s.editor.video.sha256.slice(0, 12)}`));
        info.push(
          s.editor.dirty
            ? h("span", { class: "badge draft" }, "저장 안 됨")
            : h("span", { class: "badge published" }, s.fromServer ? "서버에 저장됨" : "변경 없음"),
        );
      }
    }
    fill(
      parts.head,
      h("div", { class: "row" }, field("영상 열기 (서버로 올라가지 않습니다)", fileInput), h("div", { class: "eval-info" }, ...info)),
    );
  }

  function drawTimeline() {
    const editor = s.editor;
    const duration = editor?.video.duration_s ?? s.duration ?? 0;
    const track = h("div", { class: "eval-track", role: "group", "aria-label": "타임라인" });
    if (editor) {
      editor.segments.forEach((seg, index) => {
        const block = h(
          "div",
          {
            class: `eval-seg${index === editor.selected ? " selected" : ""}${seg.label === IGNORE_LABEL ? " ignore" : ""}`,
            "data-index": index,
            title: `${seg.label} ${formatTime(seg.start_s)} ~ ${formatTime(seg.end_s)}`,
          },
          h("span", { class: "eval-handle start", "data-edge": "start", "aria-label": "시작 핸들" }),
          h("span", { class: "eval-seg-label" }, seg.label),
          h("span", { class: "eval-handle end", "data-edge": "end", "aria-label": "끝 핸들" }),
        );
        place(block, seg);
        track.append(block);
      });
      if (editor.pendingStart !== null) {
        const pending = h("div", { class: "eval-pending" });
        pending.style.left = `${pct(editor.pendingStart)}%`; // CSSOM: CSP allows it
        track.append(pending);
      }
    }
    // where an evaluation at the chosen fps takes its frames (shown once zoomed in enough)
    for (const t of duration ? frameMarks(currentView(), s.options.fps, duration) : []) {
      const mark = h("div", { class: "eval-frame-mark", title: `평가 프레임 ${formatTime(t)}` });
      mark.style.left = `${pct(t)}%`;
      track.append(mark);
    }
    track.append(h("div", { class: "eval-playhead" }));
    track.addEventListener("pointerdown", (event) => pointerDown(event, track, duration));
    const view = currentView();
    const ticks = h(
      "div",
      { class: "eval-ticks" },
      [0, 0.25, 0.5, 0.75, 1].map((f) => {
        const tick = h("span", {}, formatTime(view.start + f * (view.end - view.start)));
        tick.style.left = `${f * 100}%`;
        return tick;
      }),
    );
    fill(parts.timeline, track, ticks, resultLanes());
    movePlayhead();
  }

  /** Step 3: one row per chosen run under the track, newest first, each with its caption. */
  function resultLanes() {
    if (s.step !== 3) return null;
    const runs = s.runs.filter((r) => s.compare.has(r.run_id));
    if (!runs.length) return h("p", { class: "muted eval-lane-empty" }, "아래 표에서 비교할 평가 기록을 체크하세요.");
    return h("div", { class: "eval-lanes" }, runs.map(resultLane));
  }

  function resultLane(result) {
    const lane = h("div", { class: "eval-lane", "aria-label": `평가 결과 ${runCaption(result)}` });
    const missed = new Set((result.score?.missed_segments ?? []).map((m) => `${m.start_s}|${m.end_s}`));
    for (const seg of result.labels?.segments ?? []) {
      const kind = seg.label === IGNORE_LABEL ? "ignore" : missed.has(`${seg.start_s}|${seg.end_s}`) ? "missed" : "caught";
      const block = h("div", { class: `eval-lane-seg ${kind}`, title: `${seg.label} ${kind === "missed" ? "놓침" : kind === "ignore" ? "판정 제외" : "경고 있음"}` });
      place(block, seg);
      lane.append(block);
    }
    for (const mark of alertMarks(result)) {
      const symbol = mark.kind === "hit" ? "✔" : mark.kind === "false" ? "✘" : "•";
      const name = mark.kind === "hit" ? "적중" : mark.kind === "false" ? "오경고" : "경고";
      const el = h("div", { class: `eval-mark ${mark.kind}`, title: `${name} ${formatTime(mark.t_s)} ${mark.scenario_id}` }, symbol);
      el.style.left = `${pct(mark.t_s)}%`;
      lane.append(el);
    }
    const sc = result.score;
    const summary = sc
      ? `놓침 ${sc.segments - sc.hit_segments}/${sc.segments}, 오경고 ${sc.false_alerts.length}건`
      : "정답 없음(채점 안 함)";
    return h(
      "div",
      { class: "eval-lane-row" },
      h("div", { class: "eval-lane-caption" }, h("strong", {}, runCaption(result)), h("span", { class: "muted" }, ` ${summary}`)),
      lane,
    );
  }

  function runCaption(r) {
    const models = Object.keys(r.models).join(", ") || "-";
    return `${r.mission.mission_id} v${r.mission.version}, ${models}, ${r.fps} fps, ${localTime(r.finished_at_utc)}`;
  }

  function place(block, seg) {
    const left = pct(seg.start_s);
    block.style.left = `${left}%`;
    block.style.width = `${Math.max(pct(seg.end_s) - left, 0.3)}%`;
  }

  // drag a handle, or press the track to seek (and drag to scrub)
  function pointerDown(event, track, duration) {
    if (!duration) return;
    const rect = track.getBoundingClientRect();
    const view = currentView();
    const timeAt = (e) => viewTime(e.clientX, rect.left, rect.width, view);
    const handle = event.target.closest(".eval-handle");
    const block = event.target.closest(".eval-seg");
    event.preventDefault();
    if (handle && block && s.editor) {
      const index = Number(block.dataset.index);
      const edge = handle.dataset.edge;
      const move = (e) => {
        s.editor.moveEdge(index, edge, timeAt(e));
        place(block, s.editor.segments[index]);
        seek(edge === "start" ? s.editor.segments[index].start_s : s.editor.segments[index].end_s);
      };
      track.setPointerCapture(event.pointerId);
      track.addEventListener("pointermove", move);
      track.addEventListener("pointerup", () => { track.removeEventListener("pointermove", move); draw(); }, { once: true });
      return;
    }
    if (block && s.editor) s.editor.selected = Number(block.dataset.index);
    seek(timeAt(event));
    const scrub = (e) => seek(timeAt(e));
    track.setPointerCapture(event.pointerId);
    track.addEventListener("pointermove", scrub);
    track.addEventListener("pointerup", () => { track.removeEventListener("pointermove", scrub); draw(); }, { once: true });
  }

  /** `follow`: page the zoomed view with the playhead (playback, seeks), not when panning. */
  function movePlayhead(follow = false) {
    const head = parts.timeline.querySelector(".eval-playhead");
    const duration = s.editor?.video.duration_s ?? s.duration;
    if (!head || !duration) return;
    if (s.view && follow) {
      const followed = followView(s.view, video.currentTime, duration); // page with the playhead
      if (followed !== s.view) return setView(followed);
    }
    head.style.left = `${pct(video.currentTime)}%`;
  }

  function drawControls() {
    const disabled = !ready();
    const speed = h(
      "select",
      { onchange: (e) => (video.playbackRate = Number(e.target.value)), "aria-label": "재생 속도" },
      SPEEDS.map((v) => h("option", { value: v, selected: video.playbackRate === v }, `${v}x`)),
    );
    fill(parts.controls, 
      h("button", { onclick: togglePlay, disabled: !s.url, title: "Space" }, video.paused ? "▶ 재생 (Space)" : "❚❚ 정지 (Space)"),
      h("button", { onclick: () => seek(now() - 1), disabled: !s.url, title: "←" }, "-1초"),
      h("button", { onclick: () => seek(now() + 1), disabled: !s.url, title: "→" }, "+1초"),
      speed,
      h("span", { class: "mono" }, formatTime(video.currentTime)),
      s.step !== 1 ? null : h("button", { class: "primary", onclick: markIn, disabled, title: "I" }, "시작 표시 (I)"),
      s.step !== 1 ? null : h("button", { class: "primary", onclick: markOut, disabled, title: "O" }, "끝 표시 (O)"),
      s.step !== 1 ? null : h(
        "label",
        { class: "inline" },
        "새 구간 이름 ",
        h("input", {
          class: "short",
          list: "eval-label-names",
          value: s.label,
          "aria-label": "새 구간 이름",
          onchange: (e) => {
            const name = e.target.value.trim();
            if (isLabel(name)) s.label = name;
            else { say("bad_label"); e.target.value = s.label; }
          },
        }),
      ),
      s.step !== 1 ? null : labelList(),
      s.editor?.pendingStart != null ? h("span", { class: "badge draft" }, `시작 ${formatTime(s.editor.pendingStart)} 표시됨`) : null,
    );
  }

  function labelList() {
    return h("datalist", { id: "eval-label-names" }, LABEL_SUGGESTIONS.map((name) => h("option", { value: name })));
  }

  function drawZoom() {
    const duration = durationNow();
    if (!duration) return fill(parts.zoom);
    const view = currentView();
    const level = zoomLevel(view, duration);
    const pan = s.view
      ? h("input", {
          type: "range",
          class: "eval-pan",
          min: 0,
          max: Math.max(duration - (view.end - view.start), 0),
          step: 0.01,
          value: view.start,
          "aria-label": "보는 범위 이동",
          oninput: (e) => {
            s.view = panView(currentView(), Number(e.target.value), duration);
            drawTimeline();
            const text = parts.zoom.querySelector(".eval-zoom-range");
            if (text) text.textContent = rangeText();
          },
        })
      : null;
    const rangeText = () => `${formatTime(currentView().start)} ~ ${formatTime(currentView().end)}`;
    fill(
      parts.zoom,
      h("button", { onclick: () => zoomBy(0.5), disabled: !s.view, title: "-" }, "－ 축소"),
      h("button", { onclick: () => zoomBy(2), title: "+" }, "＋ 확대"),
      h("button", { onclick: () => setView(fullView(duration)), disabled: !s.view, title: "0" }, "전체 보기"),
      h("span", { class: "mono muted eval-zoom-range" }, rangeText()),
      h("span", { class: "muted" }, `x${level.toFixed(level < 10 ? 1 : 0)}`),
      pan,
      h("span", { class: "muted" }, s.view ? `세로 눈금 = ${s.options.fps} fps 평가 프레임 위치` : ""),
    );
  }

  function drawSegments() {
    const editor = s.editor;
    if (!editor) return fill(parts.segments, );
    const timeInput = (index, edge, value) =>
      h("input", {
        type: "number",
        step: "0.1",
        min: 0,
        max: editor.video.duration_s,
        class: "short",
        value,
        onchange: (e) => act((ed) => ed.setTime(index, edge, Number(e.target.value))),
      });
    const rows = editor.segments.map((seg, index) =>
      h(
        "tr",
        { class: index === editor.selected ? "selected" : null },
        h("td", {}, String(index + 1)),
        h("td", {}, timeInput(index, "start", seg.start_s), h("span", { class: "muted" }, ` ${formatTime(seg.start_s)}`)),
        h("td", {}, timeInput(index, "end", seg.end_s), h("span", { class: "muted" }, ` ${formatTime(seg.end_s)}`)),
        h("td", {}, `${(seg.end_s - seg.start_s).toFixed(1)}초`),
        h("td", {}, h("input", { class: "short", list: "eval-label-names", value: seg.label, onchange: (e) => act((ed) => ed.setLabel(index, e.target.value.trim())) })),
        h(
          "td",
          { class: "actions" },
          h("button", { onclick: () => { editor.selected = index; seek(seg.start_s); draw(); } }, "이동"),
          h("button", { class: "danger", onclick: () => act((ed) => ed.remove(index)) }, "삭제"),
        ),
      ),
    );
    fill(parts.segments, 
      h(
        "h3",
        {},
        `정답 구간 ${editor.segments.length}개 (사건 ${editor.eventSeconds.toFixed(1)}초${editor.ignoreSeconds ? `, 판정 제외 ${editor.ignoreSeconds.toFixed(1)}초` : ""} / 전체 ${editor.video.duration_s.toFixed(1)}초)`,
      ),
      editor.segments.length
        ? h("table", {}, h("thead", {}, h("tr", {}, ["#", "시작(초)", "끝(초)", "길이", "이름", ""].map((t) => h("th", {}, t)))), h("tbody", {}, rows))
        : h("p", { class: "muted" }, "구간이 없습니다. 사건이 없는 정상 영상이면 그대로 저장해 오경고만 잴 수 있습니다."),
      h(
        "div",
        { class: "row eval-actions" },
        h("button", { class: "primary", onclick: save }, "서버에 저장"),
        h("button", { onclick: exportJson }, "JSON 내보내기"),
        h("button", { onclick: () => importInput.click() }, "JSON 가져오기"),
        importInput,
        s.fromServer ? h("button", { class: "danger", onclick: removeOnServer }, s.confirmDelete ? "한 번 더 누르면 삭제" : "서버 정답 삭제") : null,
      ),
      h("p", { class: "muted" }, "단축키: Space 재생/정지, I 시작, O 끝, ← → 1초 이동(Shift 5초), , . 0.1초 이동, + - 확대/축소, 0 전체 보기, Delete 선택 구간 삭제. 타임라인을 눌러 이동하고, 구간 양 끝 핸들을 끌어 조정합니다."),
      h(
        "p",
        { class: "muted" },
        "이름: 사람이 불로 알아볼 수 있는 구간을 표시합니다. 멀리서 작게 보이면 fire_far, 가까이서 크게 보이면 fire_near처럼 이름을 나누면 결과를 이름별로 봅니다. 사람도 판단하기 어려운 구간은 ignore로 표시하면 놓침과 오경고 모두에서 빠집니다.",
      ),
    );
  }

  function goStep(step) {
    s.step = step;
    draw();
  }

  function drawSteps() {
    const editor = s.editor;
    const status = {
      1: !editor ? "영상을 여세요" : `구간 ${editor.segments.length}개, ${editor.dirty ? "저장 안 됨" : s.fromServer ? "저장됨" : "변경 없음"}`,
      2: s.progress ? `진행 ${Math.round((s.progress.frame / s.progress.total) * 100)}%` : "모델로 판정",
      3: editor ? `기록 ${s.runs.length}건` : "",
    };
    const names = { 1: "평가 구간 지정", 2: "평가 시작", 3: "결과 보기" };
    fill(
      parts.steps,
      [1, 2, 3].map((step) =>
        h(
          "button",
          {
            class: step === s.step ? "eval-step active" : "eval-step",
            "aria-current": step === s.step ? "step" : null,
            onclick: () => goStep(step),
          },
          h("span", { class: "eval-step-no" }, String(step)),
          h("span", { class: "eval-step-text" }, h("strong", {}, names[step]), h("small", { class: "muted" }, status[step])),
        ),
      ),
    );
    for (const [name, steps] of Object.entries(STEP_PARTS)) parts[name].hidden = !steps.includes(s.step);
  }

  function drawRun() {
    if (!s.editor) return fill(parts.run);
    const running = s.runner !== null;
    const mission = h(
      "select",
      { disabled: running, onchange: (e) => (s.options.mission = e.target.value), "aria-label": "미션" },
      s.missions.map((m) => h("option", { value: m.mission_id, selected: m.mission_id === s.options.mission }, `${m.name} (v${m.latest_version})`)),
    );
    const fps = h(
      "select",
      { disabled: running, onchange: (e) => { s.options.fps = Number(e.target.value); drawRun(); drawTimeline(); drawZoom(); }, "aria-label": "fps" },
      RUN_FPS.map((v) => h("option", { value: v, selected: v === s.options.fps }, `${v} fps`)),
    );
    const grace = h("input", {
      type: "number", min: 0, max: 60, step: 0.5, class: "short", value: s.options.grace, disabled: running,
      onchange: (e) => (s.options.grace = Math.max(0, Number(e.target.value) || 0)),
    });
    const frames = frameCount(s.editor.video.duration_s, s.options.fps);
    const progress = s.progress
      ? [
          h("progress", { max: s.progress.total, value: s.progress.frame }),
          h("span", { class: "mono" }, ` ${s.progress.frame}/${s.progress.total} 프레임, 경고 ${s.progress.alerts.length}건`),
          h("button", { class: "danger", onclick: () => s.runner?.cancel() }, "취소"),
        ]
      : [];
    fill(
      parts.run,
      h("h3", {}, "평가 설정"),
      h(
        "p",
        { class: "muted" },
        `영상에서 프레임을 뽑아 서버 모델로 판정하고, 저장된 정답으로 채점합니다. 프레임은 판정 뒤 버려집니다. 평가는 장치 세션 한 자리를 쓰고 한 번에 하나만 돕니다. 이 설정이면 ${frames}프레임입니다.`,
      ),
      h(
        "div",
        { class: "row" },
        field("미션(게시본)", mission),
        field("fps", fps),
        field("끝난 뒤 적중 인정(초)", grace),
        h("button", { class: "primary", onclick: startRun, disabled: running || !s.missions.length }, running ? "평가 중" : "평가 실행"),
        ...progress,
      ),
      s.editor.dirty
        ? h("p", { class: "banner error" }, "정답 구간이 저장되지 않았습니다. 평가는 서버에 저장된 정답으로 채점합니다. ", h("button", { class: "link", onclick: () => goStep(1) }, "① 평가 구간 지정으로 가기"))
        : null,
      s.progress ? h("p", { class: "muted" }, "평가 중에는 영상 재생과 구간 편집을 막습니다. 끝나면 결과 보기로 넘어갑니다.") : null,
    );
  }

  function drawResults() {
    if (!s.editor) return fill(parts.results, h("p", { class: "muted" }, "먼저 영상을 여세요."));
    const rows = s.runs.map((r) => {
      const sc = r.score;
      return h(
        "tr",
        { class: s.compare.has(r.run_id) ? "selected" : null },
        h(
          "td",
          {},
          h("input", {
            type: "checkbox",
            checked: s.compare.has(r.run_id),
            "aria-label": "타임라인에 표시",
            onchange: (e) => {
              if (e.target.checked) s.compare.add(r.run_id);
              else s.compare.delete(r.run_id);
              draw();
            },
          }),
        ),
        h("td", { class: "muted" }, localTime(r.finished_at_utc)),
        h("td", {}, `${r.mission.mission_id} v${r.mission.version}`),
        h("td", { class: "mono" }, Object.entries(r.models).map(([id, rev]) => `${id}@${rev}`).join(", ")),
        h("td", {}, `${r.fps}`),
        h("td", {}, sc ? metricText(sc.event_recall) : "TBD"),
        h("td", {}, sc ? metricText(sc.false_alerts_per_hour) : "TBD"),
        h("td", {}, sc ? metricText(sc.first_alert_latency_s.p50, "초") : "TBD"),
        h(
          "td",
          { class: "mono" },
          sc?.by_label ? Object.entries(sc.by_label).map(([name, v]) => `${name} ${v.hit_segments}/${v.segments}`).join(", ") : "-",
        ),
        h("td", {}, `${r.alerts.length}${sc ? ` (오경고 ${sc.false_alerts.length})` : ""}`),
        h(
          "td",
          { class: "actions" },
          h("button", { class: "danger", onclick: () => deleteRun(r.run_id) }, "삭제"),
        ),
      );
    });
    const legend = h(
      "div",
      { class: "eval-legend" },
      h("span", {}, h("i", { class: "sw caught" }), "정답 구간(경고 있음)"),
      h("span", {}, h("i", { class: "sw missed" }), "놓친 구간(경고 없음)"),
      h("span", {}, h("i", { class: "sw ignore" }), "판정 제외(ignore)"),
      h("span", {}, h("b", { class: "eval-mark-sample hit" }, "✔"), "적중 경고"),
      h("span", {}, h("b", { class: "eval-mark-sample false" }, "✘"), "오경고"),
    );
    fill(
      parts.results,
      h("h3", {}, "평가 기록 (서버에 저장됨)"),
      legend,
      h("p", { class: "muted" }, "표에서 체크한 기록이 타임라인 아래에 한 줄씩 쌓입니다. 여러 개를 체크하면 같은 영상의 결과를 위아래로 비교할 수 있습니다."),
      s.runs.length
        ? h(
            "table",
            {},
            h("thead", {}, h("tr", {}, ["표시", "완료 시각", "미션", "모델", "fps", "놓침 없음 비율", "시간당 오경고", "첫 경고 지연", "이름별 적중", "경고", ""].map((x) => h("th", {}, x)))),
            h("tbody", {}, rows),
          )
        : h("p", { class: "muted" }, "이 영상의 평가 기록이 없습니다. ② 평가 시작에서 실행하세요."),
    );
  }

  function drawSaved() {
    fill(parts.saved, 
      h("h3", {}, "저장된 정답"),
      s.saved.length
        ? h(
            "table",
            {},
            h("thead", {}, h("tr", {}, ["영상", "길이", "구간", "지문", "저장 시각"].map((t) => h("th", {}, t)))),
            h(
              "tbody",
              {},
              s.saved.map((row) =>
                h(
                  "tr",
                  { class: s.editor?.video.sha256 === row.sha256 ? "selected" : null },
                  h("td", {}, row.name),
                  h("td", {}, formatTime(row.duration_s)),
                  h("td", {}, String(row.segments)),
                  h("td", { class: "mono", title: row.sha256 }, row.sha256.slice(0, 12)),
                  h("td", { class: "muted" }, localTime(row.updated_at_utc)),
                ),
              ),
            ),
          )
        : h("p", { class: "muted" }, "아직 없습니다."),
      h("p", { class: "muted" }, "영상 자체는 서버에 없습니다. 이어서 편집하려면 같은 영상 파일을 다시 여세요."),
    );
  }

  // replaceChildren would print null as text; skip empty slots
  function fill(target, ...children) {
    target.replaceChildren(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  }

  function field(label, input) {
    return h("label", { class: "field" }, h("span", {}, label), input);
  }

  function draw() {
    drawHead();
    drawSteps();
    drawTimeline();
    drawZoom();
    drawControls();
    drawSegments();
    drawRun();
    drawResults();
    drawSaved();
  }

  // --- playback and keys ---

  let frame = null;
  const tick = () => {
    movePlayhead(true);
    frame = video.paused ? null : requestAnimationFrame(tick);
  };
  video.addEventListener("play", () => { drawControls(); if (frame === null) frame = requestAnimationFrame(tick); });
  video.addEventListener("pause", drawControls);
  video.addEventListener("seeked", () => { if (!s.runner) movePlayhead(true); drawControls(); });
  video.addEventListener("timeupdate", () => {
    const clock = parts.controls.querySelector(".mono");
    if (clock) clock.textContent = formatTime(video.currentTime);
  });

  document.addEventListener("keydown", (event) => {
    if (!panel.isConnected || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target instanceof Element && event.target.closest("input, select, textarea")) return;
    const key = event.key.toLowerCase();
    const handled = {
      " ": togglePlay,
      i: () => s.step === 1 && markIn(),
      o: () => s.step === 1 && markOut(),
      arrowleft: () => seek(now() - (event.shiftKey ? 5 : 1)),
      arrowright: () => seek(now() + (event.shiftKey ? 5 : 1)),
      ",": () => seek(now() - 0.1),
      ".": () => seek(now() + 0.1),
      "+": () => zoomBy(2),
      "=": () => zoomBy(2),
      "-": () => zoomBy(0.5),
      "0": () => setView(fullView(durationNow())),
      delete: () => { if (s.step === 1 && s.editor?.selected != null) act((e) => e.remove(e.selected)); },
      backspace: () => { if (s.step === 1 && s.editor?.selected != null) act((e) => e.remove(e.selected)); },
    }[key];
    if (!handled) return;
    event.preventDefault();
    handled();
  });

  window.addEventListener("beforeunload", (event) => {
    if (s.editor?.dirty) event.preventDefault();
  });

  draw();
  return {
    element: panel,
    /** Called when the tab opens: refresh the saved list. */
    show: async () => {
      await loadMissions();
      await loadSaved();
      if (s.editor) await loadRuns();
    },
    draw,
  };
}
