/* 音乐库单页管理界面（原生 JS，无构建） */
const $ = (id) => document.getElementById(id);

const state = {
  q: "", category: "", showAll: false,
  tracks: [], categories: [],
  queue: [], queueIndex: -1,
  editId: null, moveId: null, deleteId: null,
  jobTimer: null, searchTimer: null,
  uploadFiles: [],
};

const audio = $("player");
audio.volume = 0.8;

function fmtTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3500);
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  let data = {};
  try { data = await res.json(); } catch (_) {}
  if (!res.ok) {
    throw new Error(data.detail || `${res.status} ${res.statusText}`);
  }
  return data;
}

function jsonOpts(method, body) {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

async function loadCategories() {
  const { items } = await api("/api/categories");
  state.categories = items;
  const chips = $("chips");
  chips.innerHTML = "";
  const all = [{ name: "", count: items.reduce((s, c) => s + c.count, 0) }];
  for (const c of [...all, ...items]) {
    const b = document.createElement("button");
    b.className = "chip" + (state.category === c.name ? " active" : "");
    b.textContent = c.name ? `${c.name} (${c.count})` : `全部 (${c.count})`;
    b.onclick = () => { state.category = c.name; loadCategories(); loadTracks(); };
    chips.appendChild(b);
  }
  const sel = $("upload-category");
  sel.innerHTML = `<option value="auto">自动识别（推荐）</option>`;
  for (const c of items) {
    const o = document.createElement("option");
    o.value = c.name;
    o.textContent = `${c.name} (${c.count})`;
    sel.appendChild(o);
  }
  sel.value = "auto";
  const move = $("move-options");
  move.innerHTML = "";
  for (const c of items) {
    const l = document.createElement("label");
    l.innerHTML = `<input type="radio" name="move-cat" value="${c.name}"> ${c.name}`;
    move.appendChild(l);
  }
}

async function loadTracks() {
  const params = new URLSearchParams({
    q: state.q,
    status: state.showAll ? "all" : "ready",
    limit: "500",
  });
  if (state.category) params.set("category", state.category);
  const data = await api(`/api/tracks?${params}`);
  state.tracks = data.items;
  $("total-label").textContent = `共 ${data.total} 首`;
  renderTracks();
}

function renderTracks() {
  const box = $("track-list");
  if (!state.tracks.length) {
    box.innerHTML = `<div class="empty">${state.q || state.category ? "没有匹配的曲目" : "曲库还是空的，点右上角上传音乐"}</div>`;
    return;
  }
  box.innerHTML = "";
  const jobMap = Object.fromEntries((state.jobs || []).map((j) => [j.track_id, j]));
  for (const t of state.tracks) {
    const row = document.createElement("div");
    const isCur = state.queue[state.queueIndex]?.id === t.id;
    row.className = "track" + (isCur ? " playing" : "");
    const job = jobMap[t.id];
    let statusHtml = "";
    if (t.status === "ready") statusHtml = `<span class="status-ready">就绪</span>`;
    else if (t.status === "failed") statusHtml =
      `<span class="status-failed" title="${esc(t.error || "")}">失败</span>`;
    else {
      const p = Math.round((job?.progress || 0) * 100);
      statusHtml = `<span class="status-${t.status}">${t.status === "converting" ? `转码 ${p}%` : "排队中"}</span>
        <div class="progress-mini"><i style="width:${p}%"></i></div>`;
    }
    row.innerHTML = `
      <button class="icon-btn" data-act="play" title="播放">${isCur && !audio.paused ? "⏸" : "▶"}</button>
      <div class="name" title="${esc(t.title)}">${esc(t.title || t.filename)}</div>
      <div class="artist">${esc(t.artist || "—")}</div>
      <div><span class="badge">${esc(t.category)}</span></div>
      <div class="dur">${fmtTime(t.duration)}</div>
      <div class="status-wrap">${statusHtml}
        <div class="actions">
          <button data-act="edit">编辑</button>
          <button data-act="move">移动</button>
          <button data-act="convert">重转</button>
          <button data-act="delete">删除</button>
        </div>
      </div>`;
    row.querySelectorAll("button[data-act]").forEach((b) => {
      b.onclick = () => rowAction(b.dataset.act, t);
    });
    box.appendChild(row);
  }
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

async function rowAction(act, t) {
  try {
    if (act === "play") {
      const ready = state.tracks.filter((x) => x.status === "ready");
      const idx = ready.findIndex((x) => x.id === t.id);
      if (idx < 0) return toast("该曲目尚未就绪");
      if (state.queue[state.queueIndex]?.id === t.id) playPause();
      else startQueue(ready, idx);
    } else if (act === "edit") {
      state.editId = t.id;
      $("edit-title").value = t.title || "";
      $("edit-artist").value = t.artist || "";
      $("edit-album").value = t.album || "";
      show("modal-edit");
    } else if (act === "move") {
      state.moveId = t.id;
      const r = document.querySelector(`#move-options input[value="${t.category}"]`);
      if (r) r.checked = true;
      show("modal-move");
    } else if (act === "convert") {
      await api(`/api/tracks/${t.id}/convert`, jsonOpts("POST", {}));
      toast("已加入转码队列");
      await loadTracks(); startJobPoll();
    } else if (act === "delete") {
      state.deleteId = t.id;
      $("delete-text").textContent = `确定删除「${t.title || t.filename}」？文件将移入回收站。`;
      show("modal-delete");
    }
  } catch (e) { toast(e.message); }
}

function show(id) { $(id).hidden = false; }
function hide(id) { $(id).hidden = true; }
document.querySelectorAll("[data-close]").forEach((b) => {
  b.onclick = () => b.closest(".modal").hidden = true;
});

/* ---- 播放队列 ---- */
function startQueue(list, idx) {
  state.queue = list;
  state.queueIndex = idx;
  playCurrent();
}
function playCurrent() {
  const t = state.queue[state.queueIndex];
  if (!t) return;
  audio.src = t.stream_url;
  audio.play().catch((e) => toast("播放失败: " + e.message));
  $("player-title").textContent = t.title || t.filename;
  $("player-sub").textContent = t.artist || "—";
  $("btn-play").textContent = "⏸";
  renderTracks();
}
function playPause() {
  if (!state.queue.length) {
    const ready = state.tracks.filter((x) => x.status === "ready");
    if (ready.length) startQueue(ready, 0);
    return;
  }
  if (audio.paused) audio.play(); else audio.pause();
}
function step(delta) {
  if (!state.queue.length) return;
  const next = state.queueIndex + delta;
  if (next < 0 || next >= state.queue.length) { audio.pause(); return; }
  state.queueIndex = next;
  playCurrent();
}
audio.addEventListener("play", () => { $("btn-play").textContent = "⏸"; renderTracks(); });
audio.addEventListener("pause", () => { $("btn-play").textContent = "▶"; renderTracks(); });
audio.addEventListener("ended", () => step(1));
audio.addEventListener("timeupdate", () => {
  $("time-cur").textContent = fmtTime(audio.currentTime);
  $("seek").value = audio.duration ? (audio.currentTime / audio.duration * 100) : 0;
});
audio.addEventListener("loadedmetadata", () => {
  $("time-dur").textContent = fmtTime(audio.duration);
});
$("btn-play").onclick = playPause;
$("btn-prev").onclick = () => step(-1);
$("btn-next").onclick = () => step(1);
$("seek").oninput = (e) => {
  if (audio.duration) audio.currentTime = Number(e.target.value) / 100 * audio.duration;
};
$("volume").oninput = (e) => { audio.volume = Number(e.target.value) / 100; };

/* ---- 搜索与筛选 ---- */
$("search").oninput = (e) => {
  clearTimeout(state.searchTimer);
  const v = e.target.value.trim();
  state.searchTimer = setTimeout(() => { state.q = v; loadTracks(); }, 300);
};
$("show-all").onchange = (e) => { state.showAll = e.target.checked; loadTracks(); };

/* ---- 弹窗动作 ---- */
let uploadPollTimer = null;
function resetUploadDialog() {
  clearTimeout(uploadPollTimer);
  uploadPollTimer = null;
  state.uploadFiles = [];
  $("file-input").value = "";
  $("file-names").textContent = "";
  $("upload-title").value = "";
  $("upload-artist").value = "";
  $("upload-album").value = "";
  $("upload-progress").textContent = "";
  $("btn-upload-submit").disabled = false;
}
$("btn-upload").onclick = () => { resetUploadDialog(); show("modal-upload"); };
$("btn-edit-submit").onclick = async () => {
  try {
    const body = {
      title: $("edit-title").value,
      artist: $("edit-artist").value,
      album: $("edit-album").value,
    };
    const t = await api(`/api/tracks/${state.editId}`, jsonOpts("PATCH", body));
    hide("modal-edit");
    toast(`已保存，文件名：${t.filename}`);
    await loadTracks();
  } catch (e) { toast(e.message); }
};
$("btn-move-submit").onclick = async () => {
  const r = document.querySelector('#move-options input[name="move-cat"]:checked');
  if (!r) return toast("请选择分类");
  try {
    await api(`/api/tracks/${state.moveId}/move`, jsonOpts("POST", { category: r.value }));
    hide("modal-move");
    toast("已移动分类");
    await loadCategories(); await loadTracks();
  } catch (e) { toast(e.message); }
};
$("btn-delete-submit").onclick = async () => {
  try {
    await api(`/api/tracks/${state.deleteId}`, { method: "DELETE" });
    hide("modal-delete");
    toast("已移入回收站");
    await loadCategories(); await loadTracks();
  } catch (e) { toast(e.message); }
};

/* ---- 上传 ---- */
function pickFiles(files) {
  state.uploadFiles = Array.from(files || []);
  $("file-names").textContent = state.uploadFiles.map((f) => f.name).join("\n");
}
$("btn-pick").onclick = () => $("file-input").click();
$("file-input").onchange = (e) => pickFiles(e.target.files);
const dz = $("dropzone");
dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
dz.addEventListener("drop", (e) => {
  e.preventDefault(); dz.classList.remove("dragover"); pickFiles(e.dataTransfer.files);
});

$("btn-upload-submit").onclick = () => {
  if (!state.uploadFiles.length) return toast("请先选择文件");
  const fd = new FormData();
  for (const f of state.uploadFiles) fd.append("file", f);
  fd.append("category", $("upload-category").value || "auto");
  if (state.uploadFiles.length === 1) {
    if ($("upload-title").value) fd.append("title", $("upload-title").value);
    if ($("upload-artist").value) fd.append("artist", $("upload-artist").value);
    if ($("upload-album").value) fd.append("album", $("upload-album").value);
  }
  const box = $("upload-progress");
  const setProgress = (text) => {
    const line = document.createElement("div");
    line.className = "upload-item";
    line.textContent = text;
    box.replaceChildren(line);
  };
  setProgress("上传中…");
  $("btn-upload-submit").disabled = true;
  const progressLine = box.firstElementChild;
  let lastPct = -1;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/tracks");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) {
      const pct = Math.round(e.loaded / e.total * 100);
      if (pct !== lastPct) {
        lastPct = pct;
        progressLine.textContent = `上传中 ${pct}%`;
      }
    }
  };
  xhr.onload = async () => {
    let data = {};
    try { data = JSON.parse(xhr.responseText); } catch (_) {}
    if (xhr.status < 200 || xhr.status >= 300) {
      $("btn-upload-submit").disabled = false;
      setProgress(`失败：${data.detail || xhr.statusText}`);
      toast(data.detail || "上传失败");
      return;
    }
    const items = data.items || [];
    const skipped = data.skipped || [];
    // 固定行节点，只更新文本，避免反复清空重建导致弹窗高度抖动
    const makeLine = () => {
      const line = document.createElement("div");
      line.className = "upload-item";
      return line;
    };
    const lines = items.map(makeLine);
    const skipLines = skipped.map(makeLine);
    box.replaceChildren(...lines, ...skipLines);
    const poll = async () => {
      uploadPollTimer = null;
      const jobs = await api("/api/jobs").catch(() => ({ items: [] }));
      const map = Object.fromEntries(jobs.items.map((j) => [j.track_id, j]));
      const fulls = await Promise.all(items.map((t) =>
        api(`/api/tracks/${t.id}`).catch(() => t)
      ));
      let active = false;
      items.forEach((t, idx) => {
        const j = map[t.id];
        const full = fulls[idx];
        let text = "完成";
        if (full.status === "failed") {
          text = `失败：${full.error || "转码失败"}`;
        } else if (full.status !== "ready" || (j && j.state === "running")) {
          text = j && j.state === "running" ? `转码 ${Math.round(j.progress * 100)}%` : "排队中";
          active = true;
        }
        const cat = t.needs_review ? `待确认 → ${t.category}` : t.category;
        lines[idx].textContent = `${t.source_name || t.filename}：${text}｜${cat}（${t.category_reason || "手动指定"}）`;
      });
      if (active) {
        uploadPollTimer = setTimeout(poll, 1000);
      } else {
        skipped.forEach((s, idx) => {
          skipLines[idx].textContent = `已跳过：${s.source_name}（与「${s.duplicate_title || s.duplicate_of}」重复）`;
        });
        await loadCategories();
        await loadTracks();
        hide("modal-upload");
        toast(`上传处理完成（${items.length} 首${skipped.length ? `，跳过 ${skipped.length} 首重复` : ""}）`);
        startJobPoll();
      }
    };
    await poll();
  };
  xhr.onerror = () => {
    $("btn-upload-submit").disabled = false;
    setProgress("网络错误");
    toast("上传失败");
  };
  xhr.send(fd);
};

/* ---- 转码任务轮询 ---- */
async function pollJobs() {
  try {
    const { items } = await api("/api/jobs");
    const active = items.some((j) => j.state === "queued" || j.state === "running");
    state.jobs = items;
    renderTracks();
    if (active) {
      state.jobTimer = setTimeout(pollJobs, 1000);
    } else {
      state.jobTimer = null;
      await loadTracks();
    }
  } catch (_) { state.jobTimer = setTimeout(pollJobs, 3000); }
}
function startJobPoll() {
  if (!state.jobTimer) pollJobs();
}

(async function init() {
  try {
    await loadCategories();
    await loadTracks();
    const { items } = await api("/api/jobs");
    if (items.some((j) => j.state === "queued" || j.state === "running")) startJobPoll();
  } catch (e) { toast("加载失败: " + e.message); }
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/static/sw.js").catch(() => {});
  }
})();
