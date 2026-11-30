// "평가" tab: label event ranges on a local video (TASK-34A, ADR-0013).
// The video is played from the admin's own disk (blob: URL) and never uploaded; only the
// fingerprint, name, length and ranges go to the server or into the exported JSON.
// The <video> element is created once and kept, so a re-render never stops playback.
import {
  LabelEditor,
  MAX_VIDEO_BYTES,
  evalApi,
  evalMessage,
  exportName,
  formatTime,
  hashFile,
  pointToTime,
  timeToPercent,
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
  };

  const video = h("video", { class: "eval-video", controls: true, preload: "metadata", playsinline: true });
  const panel = h("section", { class: "eval" });
  const parts = {
    head: h("div", {}),
    videoBox: h("div", { class: "eval-video-box" }, video),
    timeline: h("div", { class: "eval-timeline" }),
    controls: h("div", { class: "row eval-controls" }),
    segments: h("div", {}),
    saved: h("div", {}),
  };
  panel.append(parts.head, parts.videoBox, parts.timeline, parts.controls, parts.segments, parts.saved);

  const say = (code) => controller.set({ error: evalMessage(code), notice: null });
  const ok = (text) => controller.set({ error: null, notice: text });
  const ready = () => s.editor !== null;

  // --- opening a video ---

  async function open(file) {
    if (!file) return;
    s.token += 1;
    const token = s.token;
    if (s.url) URL.revokeObjectURL(s.url);
    Object.assign(s, { file, url: null, duration: null, hashing: null, editor: null, fromServer: false, confirmDelete: false });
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
    draw();
  }

  // --- actions ---

  const now = () => video.currentTime;
  function act(fn) {
    if (!ready()) return say("not_ready");
    const error = fn(s.editor);
    if (error) say(error);
    else controller.set({ error: null });
    draw();
  }
  const markIn = () => act((e) => e.markIn(now()));
  const markOut = () => act((e) => e.markOut(now()));
  function togglePlay() {
    if (!s.url) return;
    if (video.paused) video.play().catch(() => drawControls()); // blocked without a user gesture
    else video.pause();
  }
  function seek(t) {
    if (s.duration) video.currentTime = Math.min(Math.max(t, 0), s.duration);
  }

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
    fill(parts.head, 
      h("h2", {}, "평가: 정답 구간 표시"),
      h(
        "p",
        { class: "muted" },
        "내 PC의 영상을 열어 사건(예: 화재)이 보이는 구간을 표시합니다. 영상은 서버로 올라가지 않고, 지문과 구간만 저장됩니다. 같은 영상을 다시 열면 저장된 정답을 불러옵니다.",
      ),
      h("div", { class: "row" }, field("영상 열기", fileInput), h("div", { class: "eval-info" }, ...info)),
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
            class: index === editor.selected ? "eval-seg selected" : "eval-seg",
            "data-index": index,
            title: `${seg.label} ${formatTime(seg.start_s)} ~ ${formatTime(seg.end_s)}`,
          },
          h("span", { class: "eval-handle start", "data-edge": "start", "aria-label": "시작 핸들" }),
          h("span", { class: "eval-seg-label" }, seg.label),
          h("span", { class: "eval-handle end", "data-edge": "end", "aria-label": "끝 핸들" }),
        );
        place(block, seg, duration);
        track.append(block);
      });
      if (editor.pendingStart !== null) {
        const pending = h("div", { class: "eval-pending" });
        pending.style.left = `${timeToPercent(editor.pendingStart, duration)}%`; // CSSOM: CSP allows it
        track.append(pending);
      }
    }
    track.append(h("div", { class: "eval-playhead" }));
    track.addEventListener("pointerdown", (event) => pointerDown(event, track, duration));
    const ticks = h(
      "div",
      { class: "eval-ticks" },
      [0, 0.25, 0.5, 0.75, 1].map((f) => {
        const tick = h("span", {}, formatTime(f * duration));
        tick.style.left = `${f * 100}%`;
        return tick;
      }),
    );
    fill(parts.timeline, track, ticks);
    movePlayhead();
  }

  function place(block, seg, duration) {
    const left = timeToPercent(seg.start_s, duration);
    block.style.left = `${left}%`;
    block.style.width = `${Math.max(timeToPercent(seg.end_s, duration) - left, 0.3)}%`;
  }

  // drag a handle, or press the track to seek (and drag to scrub)
  function pointerDown(event, track, duration) {
    if (!duration) return;
    const rect = track.getBoundingClientRect();
    const timeAt = (e) => pointToTime(e.clientX, rect.left, rect.width, duration);
    const handle = event.target.closest(".eval-handle");
    const block = event.target.closest(".eval-seg");
    event.preventDefault();
    if (handle && block && s.editor) {
      const index = Number(block.dataset.index);
      const edge = handle.dataset.edge;
      const move = (e) => {
        s.editor.moveEdge(index, edge, timeAt(e));
        place(block, s.editor.segments[index], duration);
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

  function movePlayhead() {
    const head = parts.timeline.querySelector(".eval-playhead");
    const duration = s.editor?.video.duration_s ?? s.duration;
    if (head && duration) head.style.left = `${timeToPercent(video.currentTime, duration)}%`;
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
      h("button", { class: "primary", onclick: markIn, disabled, title: "I" }, "시작 표시 (I)"),
      h("button", { class: "primary", onclick: markOut, disabled, title: "O" }, "끝 표시 (O)"),
      s.editor?.pendingStart != null ? h("span", { class: "badge draft" }, `시작 ${formatTime(s.editor.pendingStart)} 표시됨`) : null,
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
        h("td", {}, h("input", { class: "short", value: seg.label, onchange: (e) => act((ed) => ed.setLabel(index, e.target.value.trim())) })),
        h(
          "td",
          { class: "actions" },
          h("button", { onclick: () => { editor.selected = index; seek(seg.start_s); draw(); } }, "이동"),
          h("button", { class: "danger", onclick: () => act((ed) => ed.remove(index)) }, "삭제"),
        ),
      ),
    );
    fill(parts.segments, 
      h("h3", {}, `정답 구간 ${editor.segments.length}개 (사건 ${editor.eventSeconds.toFixed(1)}초 / 전체 ${editor.video.duration_s.toFixed(1)}초)`),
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
      h("p", { class: "muted" }, "단축키: Space 재생/정지, I 시작, O 끝, ← → 1초 이동(Shift 5초), Delete 선택 구간 삭제. 타임라인을 눌러 이동하고, 구간 양 끝 핸들을 끌어 조정합니다."),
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
                  h("td", { class: "muted" }, row.updated_at_utc),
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
    drawTimeline();
    drawControls();
    drawSegments();
    drawSaved();
  }

  // --- playback and keys ---

  let frame = null;
  const tick = () => {
    movePlayhead();
    frame = video.paused ? null : requestAnimationFrame(tick);
  };
  video.addEventListener("play", () => { drawControls(); if (frame === null) frame = requestAnimationFrame(tick); });
  video.addEventListener("pause", drawControls);
  video.addEventListener("seeked", () => { movePlayhead(); drawControls(); });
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
      i: markIn,
      o: markOut,
      arrowleft: () => seek(now() - (event.shiftKey ? 5 : 1)),
      arrowright: () => seek(now() + (event.shiftKey ? 5 : 1)),
      delete: () => { if (s.editor?.selected != null) act((e) => e.remove(e.selected)); },
      backspace: () => { if (s.editor?.selected != null) act((e) => e.remove(e.selected)); },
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
    show: () => loadSaved(),
    draw,
  };
}
