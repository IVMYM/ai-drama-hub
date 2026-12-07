// ==UserScript==
// @name         Civitai -> AI Drama Hub (Google Drive 离线入库)
// @namespace    https://github.com/IVMYM/ai-drama-hub
// @version      1.0.0
// @description  在 Civitai 模型详情页一键推送模型直链与触发词到 AI Drama Hub VPS 队列，由 Colab 离线拉取至 Google Drive (MyDrive/AI_Studio)。
// @match        https://civitai.com/*
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_xmlhttpRequest
// @connect      *
// ==/UserScript==

(function () {
  "use strict";

  const TYPE_MAP = {
    Checkpoint: "checkpoints",
    LORA: "loras",
    LoCon: "loras",
    DoRA: "loras",
    Controlnet: "controlnet",
    VAE: "vae",
    Upscaler: "upscale_models",
    Workflows: "workflows",
    TextualInversion: "loras",
  };

  function getCfg() {
    return {
      vpsUrl: (GM_getValue("adh_vps_url", "") || "").replace(/\/+$/, ""),
      apiKey: GM_getValue("adh_api_key", "") || "",
      civitaiToken: GM_getValue("civitai_api_token", "") || "",
    };
  }

  function configureDialog() {
    const cur = getCfg();
    const vpsUrl = prompt("请输入你的 AI Drama Hub VPS 地址（例如 https://drama.example.com）:", cur.vpsUrl);
    if (vpsUrl !== null) GM_setValue("adh_vps_url", vpsUrl.trim().replace(/\/+$/, ""));
    const apiKey = prompt("请输入网关 .env 中的 API_KEY:", cur.apiKey);
    if (apiKey !== null) GM_setValue("adh_api_key", apiKey.trim());
    const civitaiToken = prompt("可选：输入 Civitai API Token（用于需要登录下载的模型）:", cur.civitaiToken);
    if (civitaiToken !== null) GM_setValue("civitai_api_token", civitaiToken.trim());
    alert("AI Drama Hub 配置已保存！");
  }

  GM_registerMenuCommand("配置 AI Drama Hub 网关与密钥", configureDialog);

  function extractModelId() {
    const m = location.pathname.match(/^\/models\/(\d+)/);
    return m ? m[1] : null;
  }

  function extractVersionId() {
    const params = new URLSearchParams(location.search);
    return params.get("modelVersionId");
  }

  function safeFilename(name) {
    return (name || "model.safetensors").replace(/[^A-Za-z0-9._-]/g, "_");
  }

  function showBanner(msg, isErr) {
    let el = document.getElementById("adh-toast-banner");
    if (!el) {
      el = document.createElement("div");
      el.id = "adh-toast-banner";
      el.style.cssText =
        "position:fixed;right:18px;bottom:18px;z-index:99999;padding:10px 14px;border-radius:8px;font-size:13px;font-family:system-ui,sans-serif;color:#fff;box-shadow:0 8px 24px rgba(0,0,0,.4);";
      document.body.appendChild(el);
    }
    el.style.background = isErr ? "#991b1b" : "#1f2937";
    el.style.borderLeft = `4px solid ${isErr ? "#f87171" : "#e0a43b"}`;
    el.textContent = msg;
    setTimeout(() => el.remove(), 4500);
  }

  async function pushCurrentModelToDrive() {
    const cfg = getCfg();
    if (!cfg.vpsUrl || !cfg.apiKey) {
      configureDialog();
      return;
    }
    const modelId = extractModelId();
    if (!modelId) return;

    try {
      const resp = await fetch(`https://civitai.com/api/v1/models/${modelId}`);
      if (!resp.ok) throw new Error(`Civitai API HTTP ${resp.status}`);
      const model = await resp.json();
      const targetVerId = extractVersionId();
      const versions = model.modelVersions || [];
      const version =
        (targetVerId && versions.find((v) => String(v.id) === String(targetVerId))) || versions[0];
      if (!version) throw new Error("未找到模型版本");

      const file = (version.files || []).find((f) => f.primary) || (version.files || [])[0];
      if (!file || !file.downloadUrl) throw new Error("未找到模型下载直链");

      let dlUrl = file.downloadUrl;
      if (cfg.civitaiToken) {
        const sep = dlUrl.includes("?") ? "&" : "?";
        dlUrl = `${dlUrl}${sep}token=${encodeURIComponent(cfg.civitaiToken)}`;
      }
      const subdir = TYPE_MAP[model.type] || "checkpoints";
      const filename = safeFilename(file.name);
      const previewUrl = ((version.images || [])[0] || {}).url || null;

      GM_xmlhttpRequest({
        method: "POST",
        url: `${cfg.vpsUrl}/api/queue_download`,
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${cfg.apiKey}`,
        },
        data: JSON.stringify({
          url: dlUrl,
          filename,
          subdir,
          model_type: model.type,
          source: "civitai",
          trigger_words: version.trainedWords || [],
          preview_url: previewUrl,
        }),
        onload(r) {
          if (r.status >= 200 && r.status < 300) {
            const data = JSON.parse(r.responseText || "{}");
            showBanner(`已推入 Drive 队列: ${subdir}/${filename} (${data.task_id || "ok"})`, false);
          } else {
            showBanner(`入库失败 HTTP ${r.status}: ${r.responseText}`, true);
          }
        },
        onerror() {
          showBanner("无法连接到 AI Drama Hub 网关，请检查 VPS_URL", true);
        },
      });
    } catch (err) {
      showBanner(`拉取模型元数据失败: ${err.message}`, true);
    }
  }

  function injectButton() {
    if (!extractModelId()) {
      const old = document.getElementById("adh-send-drive-btn");
      if (old) old.remove();
      return;
    }
    if (document.getElementById("adh-send-drive-btn")) return;

    const btn = document.createElement("button");
    btn.id = "adh-send-drive-btn";
    btn.textContent = "发送到 AI Drama Drive";
    btn.style.cssText =
      "position:fixed;right:18px;bottom:70px;z-index:99998;padding:9px 14px;border-radius:8px;border:1px solid #e0a43b;background:#14171c;color:#e0a43b;font-weight:600;font-size:13px;cursor:pointer;box-shadow:0 6px 18px rgba(0,0,0,.4);";
    btn.addEventListener("click", pushCurrentModelToDrive);
    document.body.appendChild(btn);
  }

  const origPushState = history.pushState;
  history.pushState = function () {
    origPushState.apply(this, arguments);
    setTimeout(injectButton, 400);
  };
  window.addEventListener("popstate", () => setTimeout(injectButton, 400));

  const obs = new MutationObserver(() => injectButton());
  obs.observe(document.documentElement, { childList: true, subtree: true });
  setTimeout(injectButton, 800);
})();
