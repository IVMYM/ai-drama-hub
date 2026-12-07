(() => {
  "use strict";

  const STORAGE_KEY = "adh_api_key";

  const state = {
    apiKey: localStorage.getItem(STORAGE_KEY) || "",
    activeTab: "studio",
    characters: [],
    episodes: [],
    currentEpisode: null,
    selectedCharId: null,
    colabStatus: null,
    modelsCatalog: null,
    modalAlias: null,
    pollTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, kind = "info") {
    const rack = $("toastRack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    rack.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(path, opts = {}) {
    const headers = new Headers(opts.headers || {});
    if (state.apiKey) {
      headers.set("Authorization", `Bearer ${state.apiKey}`);
    }
    if (opts.json !== undefined) {
      headers.set("Content-Type", "application/json");
      opts.body = JSON.stringify(opts.json);
    }
    const resp = await fetch(path, { ...opts, headers });
    if (resp.status === 401) {
      showAuthOverlay("API Key 无效或已失效，请重新输入");
      throw new Error("Unauthorized");
    }
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data?.detail || `HTTP ${resp.status}`);
    }
    return data;
  }

  function showAuthOverlay(errMsg = "") {
    $("authOverlay").classList.remove("hidden");
    const errEl = $("authError");
    if (errMsg) {
      errEl.textContent = errMsg;
      errEl.classList.remove("hidden");
    } else {
      errEl.classList.add("hidden");
    }
  }

  function hideAuthOverlay() {
    $("authOverlay").classList.add("hidden");
    $("authError").classList.add("hidden");
  }

  async function verifyAndInit() {
    if (!state.apiKey) {
      showAuthOverlay();
      return;
    }
    try {
      await api("/api/studio/auth/verify");
      hideAuthOverlay();
      await loadAll();
    } catch (err) {
      if (err.message !== "Unauthorized") {
        toast(`连接网关失败: ${err.message}`, "err");
      }
    }
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tab);
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("hidden", panel.id !== `tab-${tab}`);
    });
    if (tab === "compute") {
      loadCompute();
    } else if (tab === "models") {
      loadModels();
    } else if (tab === "settings") {
      loadSettingsTab();
    } else if (tab === "characters") {
      loadCharacters();
    } else if (tab === "studio") {
      loadEpisodes();
    }
  }

  async function refreshHealthAndSummary() {
    try {
      const [h, w, t] = await Promise.all([
        fetch("/health").then((r) => r.json()),
        api("/api/studio/workers"),
        api("/api/studio/tasks?limit=30"),
      ]);
      const dot = $("topHealthDot");
      const online = (w.workers || []).filter((x) => x.online).length;
      const qTotal = Object.values(t.queues || {}).reduce((a, b) => a + b, 0);
      if (h.status === "ok" && h.ffmpeg) {
        dot.className = "dot ok";
      } else {
        dot.className = "dot warn";
      }
      $("topStatusText").textContent = `Worker:${online} · 队列:${qTotal}`;
    } catch {
      $("topHealthDot").className = "dot err";
      $("topStatusText").textContent = "离线";
    }
  }

  async function loadAll() {
    await Promise.all([loadCharacters(), loadEpisodes(), refreshHealthAndSummary()]);
    if (state.activeTab === "compute") await loadCompute();
    if (state.activeTab === "models") await loadModels();
    if (state.activeTab === "settings") await loadSettingsTab();
  }

  // ==================== Drama Studio ====================

  async function loadEpisodes() {
    const data = await api("/api/studio/episodes");
    state.episodes = data.episodes || [];
    $("episodeCountBadge").textContent = String(state.episodes.length);
    const box = $("episodeList");
    if (!state.episodes.length) {
      box.innerHTML = `<div style="color:var(--text-muted);font-size:12px;">暂无分集，请点击上方按钮创建。</div>`;
      return;
    }
    box.innerHTML = state.episodes
      .map((ep) => {
        const active = state.currentEpisode && state.currentEpisode.episode_id === ep.episode_id ? "active" : "";
        const badgeCls = ep.status === "completed" ? "ok" : ep.status === "failed" ? "err" : ep.status === "assembling" ? "warn" : "";
        return `
          <div class="list-item ${active}" data-ep-id="${esc(ep.episode_id)}">
            <div style="min-width:0;">
              <div class="list-item-title">${esc(ep.title || ep.episode_id)}</div>
              <div class="list-item-sub">${esc(ep.episode_id)} · ${ep.shot_count} 镜 · ${esc(ep.aspect_ratio)}</div>
            </div>
            <span class="badge ${badgeCls}">${esc(ep.status)}</span>
          </div>
        `;
      })
      .join("");
    box.querySelectorAll("[data-ep-id]").forEach((el) => {
      el.addEventListener("click", () => openEpisode(el.dataset.epId));
    });

    if (!state.currentEpisode && state.episodes.length) {
      await openEpisode(state.episodes[0].episode_id);
    }
  }

  async function openEpisode(episodeId) {
    const ep = await api(`/api/studio/episodes/${encodeURIComponent(episodeId)}`);
    state.currentEpisode = ep;
    $("emptyEpisodeHint").classList.add("hidden");
    $("episodeEditor").classList.remove("hidden");

    $("epIdInput").value = ep.episode_id;
    $("epTitleInput").value = ep.title || ep.episode_id;
    $("epAspectInput").value = ep.aspect_ratio || "9:16";
    $("epBgmVolInput").value = ep.bgm_volume ?? 0.15;
    $("epStyleInput").value = ep.style || "";
    $("epBgmUrlInput").value = ep.bgm_url || "";
    $("epAutoChainInput").checked = ep.auto_chain_i2v !== false;

    const status = ep.assembly_status || "registered";
    const badge = $("assemblyBadge");
    badge.textContent = status;
    badge.className = `badge ${status === "completed" ? "ok" : status === "failed" ? "err" : status === "assembling" ? "warn" : ""}`;
    $("assemblyErrorText").textContent = ep.error ? `失败: ${ep.error}` : "";

    const player = $("finalVideoPlayer");
    const dlLink = $("finalDownloadLink");
    if (ep.result_url) {
      player.src = ep.result_url;
      player.classList.remove("hidden");
      dlLink.href = ep.result_url;
      dlLink.classList.remove("hidden");
    } else {
      player.classList.add("hidden");
      dlLink.classList.add("hidden");
    }

    renderShots();
    document.querySelectorAll("#episodeList .list-item").forEach((el) => {
      el.classList.toggle("active", el.dataset.epId === episodeId);
    });
  }

  function renderShots() {
    const container = $("shotsContainer");
    const ep = state.currentEpisode;
    if (!ep) return;
    const shots = ep.shots || [];
    if (!shots.length) {
      container.innerHTML = `<div class="panel" style="color:var(--text-secondary);">本集还没有分镜，点击下方「+ 手动添加分镜」或使用上方「AI 剧本拆解分镜」。</div>`;
      return;
    }

    const charOptions = [`<option value="">（无绑定角色）</option>`]
      .concat(
        state.characters.map(
          (c) => `<option value="${esc(c.character_id)}">${esc(c.name)} (${esc(c.character_id)})</option>`
        )
      )
      .join("");

    container.innerHTML = shots
      .map((s, idx) => {
        const hasVid = Boolean(s.video_url);
        const hasImg = Boolean(s.keyframe_url);
        const hasAud = Boolean(s.audio_url);
        const vBadge =
          s.visual_type === "video"
            ? hasVid
              ? `<span class="badge ok">I2V成片就绪</span>`
              : s.auto_i2v_pending
              ? `<span class="badge warn">等待首帧后自动I2V</span>`
              : `<span class="badge accent">Wan I2V</span>`
            : hasImg
            ? `<span class="badge ok">首帧就绪</span>`
            : `<span class="badge">待出图</span>`;

        const mediaHtml = hasVid
          ? `<video class="media-preview" src="${esc(s.video_url)}" controls playsinline></video>`
          : hasImg
          ? `<img class="media-preview" src="${esc(s.keyframe_url)}" alt="${esc(s.shot_id)}" />`
          : `<div class="media-placeholder">尚未生成画面</div>`;

        const audHtml = hasAud
          ? `<audio controls src="${esc(s.audio_url)}"></audio>`
          : s.dialogue && s.dialogue.trim()
          ? `<div class="mono" style="color:var(--text-muted);">配音待生成</div>`
          : `<div class="mono" style="color:var(--text-muted);">无台词（按 ${esc(s.fallback_duration || 3)}s 空镜合片）</div>`;

        return `
          <div class="shot-card" data-shot-idx="${idx}">
            <div class="shot-head">
              <div class="btn-row">
                <span class="badge accent">#${idx + 1}</span>
                <span class="mono" style="font-weight:600;">${esc(s.shot_id)}</span>
                ${vBadge}
              </div>
              <div class="btn-row">
                <button class="btn btn-sm" data-act="regen-img" data-idx="${idx}">重绘首帧(新Seed)</button>
                <button class="btn btn-sm" data-act="regen-vid" data-idx="${idx}">生成视频(I2V)</button>
                <button class="btn btn-sm" data-act="regen-aud" data-idx="${idx}">重配台词</button>
                <label class="btn btn-sm" style="margin:0;cursor:pointer;">
                  传图替换
                  <input type="file" accept=".png,.jpg,.jpeg,.webp" class="hidden" data-act="upload-img" data-idx="${idx}" />
                </label>
                <button class="btn btn-sm btn-danger" data-act="del-shot" data-idx="${idx}">删除</button>
              </div>
            </div>
            <div class="shot-body">
              <div>
                <div class="form-grid">
                  <div class="field">
                    <label>场次说明</label>
                    <input type="text" data-field="scene_title" data-idx="${idx}" value="${esc(s.scene_title || "")}" />
                  </div>
                  <div class="field">
                    <label>绑定角色</label>
                    <select data-field="character_id" data-idx="${idx}">${charOptions}</select>
                  </div>
                  <div class="field">
                    <label>画面模式</label>
                    <select data-field="visual_type" data-idx="${idx}">
                      <option value="image" ${s.visual_type === "image" ? "selected" : ""}>静态图 + FFmpeg运镜 (省算力)</option>
                      <option value="video" ${s.visual_type === "video" ? "selected" : ""}>Wan2.2 图生视频 (I2V)</option>
                    </select>
                  </div>
                  <div class="field">
                    <label>运镜 / 时长(s) / Seed</label>
                    <div style="display:flex;gap:6px;">
                      <select data-field="motion" data-idx="${idx}">
                        <option value="zoom_in" ${s.motion === "zoom_in" ? "selected" : ""}>zoom_in</option>
                        <option value="zoom_out" ${s.motion === "zoom_out" ? "selected" : ""}>zoom_out</option>
                        <option value="pan_left" ${s.motion === "pan_left" ? "selected" : ""}>pan_left</option>
                        <option value="pan_right" ${s.motion === "pan_right" ? "selected" : ""}>pan_right</option>
                      </select>
                      <input type="number" style="width:70px;" data-field="duration_sec" data-idx="${idx}" value="${esc(s.duration_sec || 5)}" min="1" max="30" title="I2V时长(秒)" />
                      <input type="number" style="width:90px;" data-field="seed" data-idx="${idx}" value="${esc(s.seed || 42)}" title="随机种子" />
                    </div>
                  </div>
                </div>
                <div class="field">
                  <label>台词（留空则不生成配音）</label>
                  <input type="text" data-field="dialogue" data-idx="${idx}" value="${esc(s.dialogue || "")}" />
                </div>
                <div class="field">
                  <label>首帧生图提示词 (Flux + PuLID)</label>
                  <textarea rows="2" data-field="image_prompt" data-idx="${idx}">${esc(s.image_prompt || "")}</textarea>
                </div>
                <div class="field" style="margin-bottom:0;">
                  <label>动态视频提示词 (Wan2.2 I2V)</label>
                  <textarea rows="2" data-field="video_prompt" data-idx="${idx}">${esc(s.video_prompt || "")}</textarea>
                </div>
              </div>
              <div class="media-box">
                ${mediaHtml}
                ${audHtml}
              </div>
            </div>
          </div>
        `;
      })
      .join("");

    // Bind selected character dropdown values & field listeners
    shots.forEach((s, idx) => {
      const sel = container.querySelector(`select[data-field="character_id"][data-idx="${idx}"]`);
      if (sel) sel.value = s.character_id || "";
    });

    container.querySelectorAll("[data-field]").forEach((el) => {
      el.addEventListener("change", () => {
        const idx = Number(el.dataset.idx);
        const field = el.dataset.field;
        const shot = state.currentEpisode.shots[idx];
        if (!shot) return;
        if (field === "duration_sec" || field === "seed") {
          shot[field] = Number(el.value || 0);
        } else if (field === "character_id") {
          shot.character_id = el.value || null;
          const found = state.characters.find((c) => c.character_id === shot.character_id);
          shot.character = found ? found.name : "";
        } else {
          shot[field] = el.value;
        }
      });
    });

    container.querySelectorAll("[data-act]").forEach((el) => {
      const idx = Number(el.dataset.idx);
      const act = el.dataset.act;
      if (act === "upload-img") {
        el.addEventListener("change", async () => {
          const file = el.files?.[0];
          if (!file) return;
          await uploadShotKeyframe(idx, file);
        });
        return;
      }
      el.addEventListener("click", async () => {
        if (act === "del-shot") {
          state.currentEpisode.shots.splice(idx, 1);
          renderShots();
          return;
        }
        if (act === "regen-img") await regenerateShot(idx, "image", true);
        if (act === "regen-vid") await regenerateShot(idx, "video", false);
        if (act === "regen-aud") await regenerateShot(idx, "audio", false);
      });
    });
  }

  function collectEpisodeForm() {
    const ep = state.currentEpisode;
    return {
      episode_id: $("epIdInput").value.trim(),
      title: $("epTitleInput").value.trim(),
      aspect_ratio: $("epAspectInput").value,
      style: $("epStyleInput").value.trim(),
      bgm_url: $("epBgmUrlInput").value.trim() || null,
      bgm_volume: Number($("epBgmVolInput").value || 0.15),
      auto_chain_i2v: $("epAutoChainInput").checked,
      shots: (ep.shots || []).map((s) => ({
        shot_id: s.shot_id,
        scene_title: s.scene_title || "",
        visual_type: s.visual_type || "image",
        motion: s.motion || "zoom_in",
        camera: s.camera || "",
        character_id: s.character_id || null,
        character: s.character || "",
        dialogue: s.dialogue || "",
        image_prompt: s.image_prompt || "",
        video_prompt: s.video_prompt || "",
        seed: Number(s.seed || 42),
        duration_sec: Number(s.duration_sec || 5),
        fallback_duration: Number(s.fallback_duration || 3.0),
        visual_model: s.visual_model || "flux-dev-pulid",
        video_model: s.video_model || "wan2.2-i2v",
      })),
    };
  }

  async function saveCurrentEpisode(silent = false) {
    if (!state.currentEpisode) return;
    const payload = collectEpisodeForm();
    await api("/api/studio/episodes", { method: "POST", json: payload });
    if (!silent) toast("分集草稿已保存", "ok");
    await loadEpisodes();
  }

  async function dispatchCurrentEpisode(mode) {
    if (!state.currentEpisode) return;
    await saveCurrentEpisode(true);
    const epId = state.currentEpisode.episode_id;
    const res = await api(`/api/studio/episodes/${encodeURIComponent(epId)}/dispatch`, {
      method: "POST",
      json: { mode, force_regenerate: false },
    });
    toast(
      `派单成功：入队 ${res.queued.length} 个任务，命中缓存 ${res.cached.length} 项` +
        (res.auto_i2v_chained.length ? `，等待自动接续 I2V: ${res.auto_i2v_chained.length}` : ""),
      "ok"
    );
    await refreshHealthAndSummary();
    await openEpisode(epId);
  }

  async function regenerateShot(idx, target, randomizeSeed) {
    await saveCurrentEpisode(true);
    const epId = state.currentEpisode.episode_id;
    const shot = state.currentEpisode.shots[idx];
    const res = await api(
      `/api/studio/episodes/${encodeURIComponent(epId)}/shots/${encodeURIComponent(shot.shot_id)}/regenerate`,
      {
        method: "POST",
        json: { target, randomize_seed: randomizeSeed, force_regenerate: true },
      }
    );
    toast(`已提交 ${shot.shot_id} 的 ${target} 重绘任务 (${res.task_id})`, "ok");
    await refreshHealthAndSummary();
  }

  async function uploadAsset(kind, itemId, file) {
    const fd = new FormData();
    fd.append("kind", kind);
    fd.append("item_id", itemId);
    fd.append("file", file);
    return api("/api/studio/upload", { method: "POST", body: fd });
  }

  async function uploadShotKeyframe(idx, file) {
    const shot = state.currentEpisode.shots[idx];
    const res = await uploadAsset("shot_image", shot.shot_id, file);
    toast(`已替换 ${shot.shot_id} 首帧`, "ok");
    await openEpisode(state.currentEpisode.episode_id);
    return res;
  }

  // ==================== Characters ====================

  async function loadCharacters() {
    const data = await api("/api/studio/characters");
    state.characters = data.characters || [];
    $("charCountBadge").textContent = String(state.characters.length);
    const box = $("charList");
    if (!state.characters.length) {
      box.innerHTML = `<div style="color:var(--text-muted);font-size:12px;">暂无角色，请新建角色并上传定妆照与参考干声。</div>`;
    } else {
      box.innerHTML = state.characters
        .map((c) => {
          const active = state.selectedCharId === c.character_id ? "active" : "";
          return `
            <div class="list-item ${active}" data-cid="${esc(c.character_id)}">
              <div style="min-width:0;">
                <div class="list-item-title">${esc(c.name)}</div>
                <div class="list-item-sub">${esc(c.character_id)} · ${esc(c.voice_engine || "fish-speech")}</div>
              </div>
              ${c.portrait_url ? `<span class="badge ok">图</span>` : ""}
              ${c.ref_audio_url ? `<span class="badge ok">声</span>` : ""}
            </div>
          `;
        })
        .join("");
      box.querySelectorAll("[data-cid]").forEach((el) => {
        el.addEventListener("click", () => fillCharForm(el.dataset.cid));
      });
    }
    if (state.currentEpisode) renderShots();
  }

  function clearCharForm() {
    state.selectedCharId = null;
    $("charFormTitle").textContent = "新建角色";
    $("deleteCharBtn").classList.add("hidden");
    $("charIdInput").readOnly = false;
    $("charIdInput").value = "";
    $("charNameInput").value = "";
    $("charEngineInput").value = "fish-speech";
    $("charDescInput").value = "";
    $("charAppearanceInput").value = "";
    $("charPortraitUrl").value = "";
    $("charAudioUrl").value = "";
    $("charRefText").value = "";
    $("charPortraitPreview").classList.add("hidden");
    $("charAudioPreview").classList.add("hidden");
    document.querySelectorAll("#charList .list-item").forEach((el) => el.classList.remove("active"));
  }

  function fillCharForm(cid) {
    const c = state.characters.find((x) => x.character_id === cid);
    if (!c) return;
    state.selectedCharId = cid;
    $("charFormTitle").textContent = `编辑角色：${c.name}`;
    $("deleteCharBtn").classList.remove("hidden");
    $("charIdInput").readOnly = true;
    $("charIdInput").value = c.character_id;
    $("charNameInput").value = c.name || "";
    $("charEngineInput").value = c.voice_engine || "fish-speech";
    $("charDescInput").value = c.description || "";
    $("charAppearanceInput").value = c.appearance_prompt || "";
    $("charPortraitUrl").value = c.portrait_url || "";
    $("charAudioUrl").value = c.ref_audio_url || "";
    $("charRefText").value = c.ref_text || "";

    if (c.portrait_url) {
      $("charPortraitPreview").src = c.portrait_url;
      $("charPortraitPreview").classList.remove("hidden");
    } else {
      $("charPortraitPreview").classList.add("hidden");
    }
    if (c.ref_audio_url) {
      $("charAudioPreview").src = c.ref_audio_url;
      $("charAudioPreview").classList.remove("hidden");
    } else {
      $("charAudioPreview").classList.add("hidden");
    }
    document.querySelectorAll("#charList .list-item").forEach((el) => {
      el.classList.toggle("active", el.dataset.cid === cid);
    });
  }

  async function saveCharacter() {
    const payload = {
      character_id: $("charIdInput").value.trim(),
      name: $("charNameInput").value.trim(),
      description: $("charDescInput").value.trim(),
      appearance_prompt: $("charAppearanceInput").value.trim(),
      portrait_url: $("charPortraitUrl").value.trim() || null,
      voice_engine: $("charEngineInput").value,
      ref_audio_url: $("charAudioUrl").value.trim() || null,
      ref_text: $("charRefText").value.trim(),
    };
    await api("/api/studio/characters", { method: "POST", json: payload });
    toast(`角色 ${payload.name} 已保存`, "ok");
    await loadCharacters();
    fillCharForm(payload.character_id);
  }

  async function testCharacterVoice() {
    const cid = $("charIdInput").value.trim();
    if (!cid) return toast("请先保存角色", "err");
    await saveCharacter();
    const text = $("testVoiceTextInput").value.trim();
    const res = await api(`/api/studio/characters/${encodeURIComponent(cid)}/test-voice`, {
      method: "POST",
      json: { text },
    });
    $("testVoiceResult").classList.remove("hidden");
    $("testVoicePlayer").classList.add("hidden");
    $("testVoiceStatus").textContent = `配音任务已入队 (${res.task_id})，等待 TTS Worker 处理...`;

    for (let i = 0; i < 45; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      const t = await api(`/v1/tasks/${encodeURIComponent(res.task_id)}`);
      if (t.status === "completed") {
        $("testVoiceStatus").textContent = `生成完成（时长 ${t.duration ?? "?"}s）`;
        $("testVoicePlayer").src = t.result_url;
        $("testVoicePlayer").classList.remove("hidden");
        return;
      }
      if (t.status === "failed") {
        $("testVoiceStatus").textContent = `失败: ${t.error || "未知错误"}`;
        return;
      }
    }
    $("testVoiceStatus").textContent = "等待超时，请去「Colab 算力池」查看 TTS Worker 是否在线。";
  }

  // ==================== Drive Model Hub ====================

  async function loadModels() {
    const data = await api("/api/models/catalog");
    state.modelsCatalog = data;

    $("tampermonkeyHint").textContent =
      `VPS_URL = ${window.location.origin}\n` +
      `API_KEY = <你的网关 .env 中的 API_KEY>\n` +
      `接收接口 = ${window.location.origin}/api/queue_download`;

    const grid = $("presetBundlesGrid");
    grid.innerHTML = (data.presets || [])
      .map(
        (b) => `
        <div class="panel">
          <div class="panel-title">
            <span>${esc(b.name)}</span>
            <span class="badge accent">${esc(b.vram)}</span>
          </div>
          <ul style="margin:0 0 12px;padding-left:18px;font-size:12px;color:var(--text-secondary);">
            ${(b.files || [])
              .map((f) => `<li class="mono">${esc(f.subdir)}/${esc(f.filename)} (${esc(f.size_hint)})</li>`)
              .join("")}
          </ul>
          <button class="btn btn-sm btn-primary" data-bundle-id="${esc(b.id)}">推送整套到 Drive 离线下载</button>
        </div>
      `
      )
      .join("");

    grid.querySelectorAll("[data-bundle-id]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const bundle = (data.presets || []).find((x) => x.id === btn.dataset.bundleId);
        if (!bundle) return;
        for (const f of bundle.files || []) {
          await api("/api/models/download", {
            method: "POST",
            json: { url: f.url, subdir: f.subdir, filename: f.filename, source: "preset" },
          });
        }
        toast(`已将 ${bundle.name} 推入 Drive 下载队列`, "ok");
        await loadModels();
      });
    });

    const inv = data.inventory || {};
    $("driveSnapshotBadge").textContent = inv.has_snapshot ? "Snapshot 已就绪" : "未检测到快照";
    $("driveSnapshotBadge").className = `badge ${inv.has_snapshot ? "ok" : "warn"}`;
    const fileEntries = Object.entries(inv.files || {});
    $("driveInventoryBox").textContent = fileEntries.length
      ? fileEntries
          .map(([dir, files]) => `[${dir}] (${files.length})\n  ${files.join("\n  ") || "(空)"}`)
          .join("\n\n")
      : `Drive 根路径: ${inv.drive_root || "/content/drive/MyDrive/AI_Studio"}\n尚未收到 Colab Worker 上报的模型清单。`;

    const tbody = $("downloadTasksBody");
    const dls = data.downloads || [];
    tbody.innerHTML = dls.length
      ? dls
          .map((t) => {
            const p = t.params || {};
            const stCls = t.status === "completed" ? "ok" : t.status === "failed" ? "err" : "warn";
            return `
              <tr>
                <td class="mono">${esc(t.task_id)}</td>
                <td class="mono">${esc(p.filename || "")}</td>
                <td class="mono">${esc(p.target_relpath || t.object_key)}</td>
                <td><span class="badge ${stCls}">${esc(t.status)}</span></td>
                <td class="mono">${esc(t.error || t.result_url || "")}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="5" style="color:var(--text-muted);">暂无离线下载记录</td></tr>`;
  }

  // ==================== Compute & Colab Pool ====================

  async function loadCompute() {
    const [colabData, workersData, tasksData] = await Promise.all([
      api("/api/colab/status"),
      api("/api/studio/workers"),
      api("/api/studio/tasks?limit=80"),
    ]);

    state.colabStatus = colabData;
    const cliBadge = $("colabCliBadge");
    cliBadge.textContent = colabData.cli_installed ? "CLI 已安装" : "未安装 CLI (可用 Notebook 模式)";
    cliBadge.className = `badge ${colabData.cli_installed ? "ok" : "warn"}`;

    const accGrid = $("colabAccountsGrid");
    const accounts = colabData.accounts || [];
    accGrid.innerHTML = accounts.length
      ? accounts
          .map((a) => {
            const tierCls = a.tier === "pro" ? "accent" : a.tier === "free" ? "ok" : "";
            return `
              <div class="panel" style="background:var(--bg-root);">
                <div class="panel-title">
                  <span>${esc(a.alias)} ${a.email ? `<small style="color:var(--text-secondary);">(${esc(a.email)})</small>` : ""}</span>
                  <span class="badge ${tierCls}">${esc(a.tier)}</span>
                </div>
                <div class="mono" style="color:var(--text-secondary);margin-bottom:8px;">
                  认证: ${esc(a.auth_mode)} · ADC: ${a.has_adc ? "已导入" : "未导入"}<br/>
                  Drive: ${esc(a.drive_root || "")}
                </div>
                ${a.last_usage ? `<div class="code-block" style="margin-bottom:8px;max-height:90px;overflow:auto;">${esc(a.last_usage)}</div>` : ""}
                <div class="btn-row">
                  <button class="btn btn-sm" data-acc-act="check" data-alias="${esc(a.alias)}">查额度/会话</button>
                  <button class="btn btn-sm" data-acc-act="creds" data-alias="${esc(a.alias)}">ADC/授权</button>
                  <button class="btn btn-sm btn-primary" data-acc-act="start" data-alias="${esc(a.alias)}">启动 GPU</button>
                  <button class="btn btn-sm btn-danger" data-acc-act="del" data-alias="${esc(a.alias)}">删除</button>
                </div>
              </div>
            `;
          })
          .join("")
      : `<div style="color:var(--text-muted);font-size:12px;">尚未添加 Google 账号。可点击上方「添加 / 更新账号」，或直接运行仓库里的 Colab Notebook。</div>`;

    accGrid.querySelectorAll("[data-acc-act]").forEach((btn) => {
      const alias = btn.dataset.alias;
      const act = btn.dataset.accAct;
      btn.addEventListener("click", async () => {
        if (act === "del") {
          await api(`/api/colab/accounts/${encodeURIComponent(alias)}`, { method: "DELETE" });
          toast(`已删除账号 ${alias}`, "ok");
          await loadCompute();
        } else if (act === "check") {
          const res = await api(`/api/colab/accounts/${encodeURIComponent(alias)}/check`, { method: "POST" });
          toast(res.usage.ok ? `${alias} 查询成功` : `查询返回: ${res.usage.stderr || res.whoami.stderr}`, res.usage.ok ? "ok" : "err");
          await loadCompute();
        } else if (act === "creds") {
          await openCliModal(alias);
        } else if (act === "start") {
          state.modalAlias = alias;
          $("sessAliasLabel").textContent = alias;
          $("sessionModal").classList.remove("hidden");
        }
      });
    });

    const queues = tasksData.queues || {};
    $("qImageCount").textContent = String(queues.image || 0);
    $("qVideoCount").textContent = String(queues.video || 0);
    $("qAudioCount").textContent = String(queues.audio || 0);
    $("qDownloadCount").textContent = String(queues.download || 0);

    const workers = workersData.workers || [];
    $("onlineWorkersCount").textContent = String(workers.filter((w) => w.online).length);
    $("workersTableBody").innerHTML = workers.length
      ? workers
          .map((w) => {
            const stCls = w.online ? (w.status === "busy" ? "warn" : "ok") : "err";
            return `
              <tr>
                <td class="mono">${esc(w.worker_id)}</td>
                <td class="mono">${esc((w.capabilities || []).join(", "))}</td>
                <td><span class="badge ${stCls}">${w.online ? esc(w.status || "online") : "offline"}</span></td>
                <td class="mono">${esc(w.current_task_id || "-")}</td>
                <td class="mono">${esc(w.age_sec)}s 前</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="5" style="color:var(--text-muted);">当前没有上报心跳的 Worker</td></tr>`;

    const tasks = tasksData.tasks || [];
    $("tasksTableBody").innerHTML = tasks.length
      ? tasks
          .map((t) => {
            const stCls = t.status === "completed" ? "ok" : t.status === "failed" ? "err" : t.status === "processing" ? "warn" : "";
            return `
              <tr>
                <td class="mono">${esc(t.task_id)}</td>
                <td class="mono">${esc(t.task_type)}</td>
                <td class="mono">${esc(t.episode_id || "-")} / ${esc(t.shot_id || "-")}</td>
                <td><span class="badge ${stCls}">${esc(t.status)}</span></td>
                <td class="mono">${esc(t.worker_id || "-")}</td>
                <td class="mono" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(t.error || t.result_url || "")}">${esc(t.error || t.result_url || "-")}</td>
                <td>${t.status === "failed" || t.status === "queued" ? `<button class="btn btn-sm" data-retry-task="${esc(t.task_id)}">重跑</button>` : ""}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="7" style="color:var(--text-muted);">暂无任务记录</td></tr>`;

    $("tasksTableBody").querySelectorAll("[data-retry-task]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/studio/tasks/${encodeURIComponent(btn.dataset.retryTask)}/retry`, { method: "POST" });
        toast(`任务 ${btn.dataset.retryTask} 已重新入队`, "ok");
        await loadCompute();
      });
    });
  }

  async function openCliModal(alias) {
    state.modalAlias = alias;
    const cmds = await api(`/api/colab/accounts/${encodeURIComponent(alias)}/oauth-command`);
    $("cliModalTitle").textContent = `账号 ${alias} 凭据与授权命令`;
    $("cliModalDesc").textContent = "在无头 VPS 上推荐使用 ADC 凭据；若需交互登录 OAuth2，可在 VPS SSH 终端运行下方第二条命令。";
    $("cliModalCommandBox").textContent = `# 方式 A（推荐）：生成 ADC JSON\n${cmds.adc_command}\n\n# 方式 B：交互 OAuth2 登录\n${cmds.oauth2_command}`;
    $("cliAdcJsonInput").value = "";
    $("cliModal").classList.remove("hidden");
  }

  // ==================== Settings ====================

  async function loadSettingsTab() {
    const [cfg, health] = await Promise.all([
      api("/api/studio/llm/config"),
      fetch("/health").then((r) => r.json()),
    ]);
    $("llmBaseUrlInput").value = cfg.base_url || "";
    $("llmModelInput").value = cfg.model || "";
    $("llmApiKeyInput").value = "";
    $("llmKeySavedBadge").textContent = cfg.has_api_key
      ? `当前已保存密钥: ${cfg.api_key_masked}`
      : "尚未配置 LLM API Key";
    $("healthDetailsBox").textContent = JSON.stringify(health, null, 2);
  }

  // ==================== Event Bindings ====================

  function bindEvents() {
    $("authSubmitBtn").addEventListener("click", async () => {
      state.apiKey = $("apiKeyInput").value.trim();
      if (!state.apiKey) return;
      localStorage.setItem(STORAGE_KEY, state.apiKey);
      await verifyAndInit();
    });

    $("apiKeyInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") $("authSubmitBtn").click();
    });

    $("logoutBtn").addEventListener("click", () => {
      localStorage.removeItem(STORAGE_KEY);
      state.apiKey = "";
      showAuthOverlay();
    });

    $("refreshAllBtn").addEventListener("click", () => loadAll());

    document.querySelectorAll(".nav-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    // LLM Drawer
    $("toggleLlmDrawerBtn").addEventListener("click", () => $("llmDrawer").classList.toggle("hidden"));
    $("closeLlmDrawerBtn").addEventListener("click", () => $("llmDrawer").classList.add("hidden"));

    $("runLlmStoryboardBtn").addEventListener("click", async () => {
      const btn = $("runLlmStoryboardBtn");
      btn.disabled = true;
      $("llmStatusHint").textContent = "正在调用 LLM 拆解分镜...";
      try {
        const res = await api("/api/studio/llm/storyboard", {
          method: "POST",
          json: {
            script_text: $("llmScriptText").value,
            episode_id: $("llmEpId").value.trim(),
            title: $("llmEpTitle").value.trim(),
            style: $("llmStyle").value.trim(),
            aspect_ratio: $("llmAspect").value,
            shot_count: Number($("llmShotCount").value || 6),
            save_draft: true,
          },
        });
        toast(`已生成 ${res.shots.length} 个分镜并保存`, "ok");
        $("llmDrawer").classList.add("hidden");
        $("llmStatusHint").textContent = "";
        await loadEpisodes();
        await openEpisode(res.episode_id);
      } catch (err) {
        $("llmStatusHint").textContent = err.message;
        toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    $("newEpisodeBtn").addEventListener("click", async () => {
      const id = prompt("请输入新分集 ID（只支持字母、数字、-_，例如 ep02）:", `ep${String(state.episodes.length + 1).padStart(2, "0")}`);
      if (!id) return;
      const clean = id.trim();
      await api("/api/studio/episodes", {
        method: "POST",
        json: {
          episode_id: clean,
          title: clean,
          aspect_ratio: "9:16",
          style: "电影质感写实短剧",
          auto_chain_i2v: true,
          shots: [
            {
              shot_id: `${clean}_s01`,
              scene_title: "开场镜头",
              visual_type: "image",
              motion: "zoom_in",
              dialogue: "",
              image_prompt: "cinematic establishing shot of a neon-lit city street in rain, 35mm film grain",
              video_prompt: "slow camera push forward through falling rain",
              seed: 42,
              duration_sec: 5,
            },
          ],
        },
      });
      await loadEpisodes();
      await openEpisode(clean);
    });

    $("saveEpisodeBtn").addEventListener("click", () => saveCurrentEpisode(false));
    $("dispatchKeyframesBtn").addEventListener("click", () => dispatchCurrentEpisode("keyframes_and_audio"));
    $("dispatchAllBtn").addEventListener("click", () => dispatchCurrentEpisode("all"));
    $("dispatchVideosBtn").addEventListener("click", () => dispatchCurrentEpisode("videos"));

    $("triggerAssembleBtn").addEventListener("click", async () => {
      if (!state.currentEpisode) return;
      await saveCurrentEpisode(true);
      await api(`/api/studio/episodes/${encodeURIComponent(state.currentEpisode.episode_id)}/assemble?force=true`, {
        method: "POST",
      });
      toast("已触发合片就绪检查（如全集素材齐备将立即合片）", "ok");
      await openEpisode(state.currentEpisode.episode_id);
    });

    $("deleteEpisodeBtn").addEventListener("click", async () => {
      if (!state.currentEpisode) return;
      if (!confirm(`确定删除分集 ${state.currentEpisode.episode_id}？`)) return;
      await api(`/api/studio/episodes/${encodeURIComponent(state.currentEpisode.episode_id)}`, { method: "DELETE" });
      state.currentEpisode = null;
      $("episodeEditor").classList.add("hidden");
      $("emptyEpisodeHint").classList.remove("hidden");
      toast("已删除分集", "ok");
      await loadEpisodes();
    });

    $("bgmFileInput").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file || !state.currentEpisode) return;
      const res = await uploadAsset("bgm", `${state.currentEpisode.episode_id}_bgm`, file);
      $("epBgmUrlInput").value = res.url;
      toast("BGM 已上传并回填 URL", "ok");
    });

    $("addShotBtn").addEventListener("click", () => {
      if (!state.currentEpisode) return;
      const epId = state.currentEpisode.episode_id;
      const idx = (state.currentEpisode.shots || []).length + 1;
      state.currentEpisode.shots.push({
        shot_id: `${epId}_s${String(idx).padStart(2, "0")}_${Math.random().toString(36).slice(2, 5)}`,
        scene_title: `镜头 ${idx}`,
        visual_type: "image",
        motion: "zoom_in",
        dialogue: "",
        image_prompt: "",
        video_prompt: "",
        seed: 42 + idx * 7,
        duration_sec: 5,
        fallback_duration: 3.0,
      });
      renderShots();
    });

    // Characters
    $("newCharBtn").addEventListener("click", clearCharForm);
    $("saveCharBtn").addEventListener("click", saveCharacter);
    $("testVoiceBtn").addEventListener("click", testCharacterVoice);
    $("deleteCharBtn").addEventListener("click", async () => {
      const cid = $("charIdInput").value.trim();
      if (!cid || !confirm(`删除角色 ${cid}？`)) return;
      await api(`/api/studio/characters/${encodeURIComponent(cid)}`, { method: "DELETE" });
      clearCharForm();
      await loadCharacters();
      toast("角色已删除", "ok");
    });

    $("charPortraitFile").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const cid = $("charIdInput").value.trim() || `char_${Date.now()}`;
      const res = await uploadAsset("portrait", cid, file);
      $("charPortraitUrl").value = res.url;
      $("charPortraitPreview").src = res.url;
      $("charPortraitPreview").classList.remove("hidden");
      toast("定妆照已上传", "ok");
    });

    $("charAudioFile").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const cid = $("charIdInput").value.trim() || `voice_${Date.now()}`;
      const res = await uploadAsset("voice", cid, file);
      $("charAudioUrl").value = res.url;
      $("charAudioPreview").src = res.url;
      $("charAudioPreview").classList.remove("hidden");
      toast("参考音频已上传", "ok");
    });

    // Models Download
    $("enqueueDownloadBtn").addEventListener("click", async () => {
      const url = $("dlUrlInput").value.trim();
      const subdir = $("dlSubdirSelect").value;
      const filename = $("dlFilenameInput").value.trim();
      if (!url || !filename) return toast("请填写直链 URL 和保存文件名", "err");
      await api("/api/models/download", {
        method: "POST",
        json: { url, subdir, filename, source: "webui" },
      });
      toast(`已加入 Drive 离线下载队列: ${subdir}/${filename}`, "ok");
      $("dlUrlInput").value = "";
      $("dlFilenameInput").value = "";
      await loadModels();
    });

    // Colab Account Pool
    $("saveColabAccountBtn").addEventListener("click", async () => {
      await api("/api/colab/accounts", {
        method: "POST",
        json: {
          alias: $("accAliasInput").value.trim(),
          email: $("accEmailInput").value.trim(),
          tier: $("accTierInput").value,
          auth_mode: $("accAuthInput").value,
          drive_root: $("accDriveRootInput").value.trim() || "/content/drive/MyDrive/AI_Studio",
        },
      });
      toast("账号已保存", "ok");
      await loadCompute();
    });

    $("cliModalCloseBtn").addEventListener("click", () => $("cliModal").classList.add("hidden"));
    $("cliAdcSaveBtn").addEventListener("click", async () => {
      const raw = $("cliAdcJsonInput").value.trim();
      if (!raw || !state.modalAlias) return toast("请粘贴 ADC JSON", "err");
      await api(`/api/colab/accounts/${encodeURIComponent(state.modalAlias)}/credentials`, {
        method: "POST",
        json: { credentials_json: raw },
      });
      toast(`已为 ${state.modalAlias} 保存 ADC 凭据`, "ok");
      $("cliModal").classList.add("hidden");
      await loadCompute();
    });

    function showSessionOutput(text) {
      const box = $("sessResultBox");
      box.textContent = text;
      box.classList.remove("hidden");
    }

    $("sessModalCloseBtn").addEventListener("click", () => {
      $("sessionModal").classList.add("hidden");
      $("sessResultBox").classList.add("hidden");
    });

    $("sessStartSubmitBtn").addEventListener("click", async () => {
      const btn = $("sessStartSubmitBtn");
      btn.disabled = true;
      try {
        const res = await api("/api/colab/sessions/start", {
          method: "POST",
          json: {
            alias: state.modalAlias,
            session_name: $("sessNameInput").value.trim(),
            gpu: $("sessGpuInput").value,
            high_mem: $("sessHighMemInput").checked,
          },
        });
        showSessionOutput(
          (res.colab_url ? `URL: ${res.colab_url}\n` : "") +
            (res.result.stdout || res.result.stderr || "已执行")
        );
        if (!res.ok) {
          toast(`启动失败: ${res.result.stderr || res.result.stdout}`, "err");
        } else {
          toast(`Colab 实例 ${res.session_name} (${res.gpu}) 已分配`, "ok");
        }
        await loadCompute();
      } finally {
        btn.disabled = false;
      }
    });

    $("sessBootstrapBtn").addEventListener("click", async () => {
      const btn = $("sessBootstrapBtn");
      btn.disabled = true;
      try {
        const res = await api("/api/colab/sessions/bootstrap", {
          method: "POST",
          json: {
            alias: state.modalAlias,
            session_name: $("sessNameInput").value.trim(),
            vps_url: window.location.origin,
            capabilities: $("sessCapsInput").value,
            workflow_mode: "builtin-auto",
            wan_variant: $("sessWanInput").value,
          },
        });
        showSessionOutput(res.result.stdout || res.result.stderr || "已发送启动脚本");
        toast(res.ok ? "远端 Worker 已后台拉起" : `拉起失败: ${res.result.stderr}`, res.ok ? "ok" : "err");
        await loadCompute();
      } finally {
        btn.disabled = false;
      }
    });

    $("sessUrlBtn").addEventListener("click", async () => {
      const res = await api("/api/colab/sessions/url", {
        method: "POST",
        json: {
          alias: state.modalAlias,
          session_name: $("sessNameInput").value.trim(),
        },
      });
      showSessionOutput(res.url || res.result.stderr || "无可用 URL");
      if (!res.ok) toast("获取 URL 失败", "err");
    });

    $("sessStopBtn").addEventListener("click", async () => {
      const res = await api("/api/colab/sessions/stop", {
        method: "POST",
        json: {
          alias: state.modalAlias,
          session_name: $("sessNameInput").value.trim(),
        },
      });
      showSessionOutput(res.result.stdout || res.result.stderr || "已停止");
      toast(res.ok ? "已停止 Colab 实例并释放 CCUs" : `停止失败: ${res.result.stderr}`, res.ok ? "ok" : "err");
      await loadCompute();
    });

    // Settings
    $("saveLlmConfigBtn").addEventListener("click", async () => {
      await api("/api/studio/llm/config", {
        method: "PUT",
        json: {
          base_url: $("llmBaseUrlInput").value.trim(),
          model: $("llmModelInput").value.trim(),
          api_key: $("llmApiKeyInput").value.trim() || null,
        },
      });
      toast("LLM 配置已保存", "ok");
      await loadSettingsTab();
    });

    // Light auto-refresh every 8s when unlocked
    state.pollTimer = setInterval(async () => {
      if (!$("authOverlay").classList.contains("hidden")) return;
      await refreshHealthAndSummary();
      if (state.activeTab === "compute") {
        await loadCompute();
      } else if (state.activeTab === "studio" && state.currentEpisode) {
        if (state.currentEpisode.assembly_status === "assembling") {
          await openEpisode(state.currentEpisode.episode_id);
        }
      }
    }, 8000);
  }

  bindEvents();
  verifyAndInit();
})();
