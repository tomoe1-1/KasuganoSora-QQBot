/* QQ 群机器人可视化设置面板主入口（原生 ES Module，零构建依赖） */

import {
  state,
  $,
  setDisconnectBanner,
  updateLogViewer,
  withBtnBusy,
  toast,
  setDirty,
  splitList,
  joinList,
  escapeHtml,
  apiGet,
  apiPost,
} from "./js/core.js";
import { loadAdminOverview, loadMemberSummary, initAdminTab } from "./js/admin.js";
import { loadMuseOverview, renderMcpServers, initMuseTab } from "./js/muse.js";

const TAB_META = {
  protocol: {
    title: "QQ 接入协议与群配置",
    desc: "支持 OneBot v11（NapCat / LLOneBot）与 QQ 官方开放平台双协议一键切换",
  },
  llm: {
    title: "AI 大模型接口设置",
    desc: "兼容 DeepSeek、OpenAI、硅基流动、Gemini 兼容端点与本地 Ollama",
  },
  features: {
    title: "功能开关与自动任务",
    desc: "自由控制主动插话、B 站分享、晚安、节日祝福、提醒权限与静默热开关",
  },
  persona: {
    title: "角色人设与台词模板",
    desc: "直接在线编辑春日野穹或空白通用模板，无需修改任何 Python 代码",
  },
  admin: {
    title: "群管与自动化中心",
    desc: "可视化管理入群门槛审批、周期群管任务、掉线告警、专属表情包库与 Token 统计",
  },
  muse: {
    title: "Muse 自主智能体工作台",
    desc: "统一管理后台长任务、持续盯梢哨兵、计划审批双轨、深度人物档案、语音交互与 MCP 工具生态",
  },
  console: {
    title: "运行控制与实时日志",
    desc: "一键启动或停止机器人，实时观察协议连接、消息路由与定时任务输出",
  },
  donate: {
    title: "捐赠支持作者",
    desc: "如果这个项目帮到了你，欢迎请作者喝杯奶茶。捐赠完全自愿，不影响任何功能使用",
  },
};

const DEFAULT_DONATE_CONFIG = {
  intro: "如果春日野穹给你和群友带来了帮助或快乐，欢迎请作者喝杯奶茶。捐赠完全自愿，不影响任何功能使用与后续更新。",
  items: [
    {
      type: "qrcode",
      label: "支付宝",
      image: "/assets/donate/alipay.jpg",
      note: "打开支付宝「扫一扫」，或保存图片后从相册识别",
      accent: "alipay",
    },
  ],
};

const LLM_PRESETS = {
  deepseek: {
    apiUrl: "https://api.deepseek.com/chat/completions",
    apiKeyEnv: "DEEPSEEK_API_KEY",
    model: "deepseek-chat",
    fastModel: "deepseek-chat",
    visionModel: "deepseek-chat",
  },
  openai: {
    apiUrl: "https://api.openai.com/v1/chat/completions",
    apiKeyEnv: "OPENAI_API_KEY",
    model: "gpt-4o-mini",
    fastModel: "gpt-4o-mini",
    visionModel: "gpt-4o-mini",
  },
  siliconflow: {
    apiUrl: "https://api.siliconflow.cn/v1/chat/completions",
    apiKeyEnv: "LLM_API_KEY",
    model: "deepseek-ai/DeepSeek-V3",
    fastModel: "Qwen/Qwen2.5-7B-Instruct",
    visionModel: "Qwen/Qwen2.5-VL-72B-Instruct",
  },
  gemini: {
    apiUrl: "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    apiKeyEnv: "LLM_API_KEY",
    model: "gemini-2.5-flash",
    fastModel: "gemini-2.5-flash",
    visionModel: "gemini-2.5-flash",
  },
  ollama: {
    apiUrl: "http://127.0.0.1:11434/v1/chat/completions",
    apiKeyEnv: "LLM_API_KEY",
    model: "qwen2.5:7b",
    fastModel: "qwen2.5:7b",
    visionModel: "qwen2.5vl:7b",
  },
};

function switchTab(tabId) {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabId}`);
  });
  const meta = TAB_META[tabId];
  if (meta) {
    $("pageTitle").textContent = meta.title;
    $("pageDesc").textContent = meta.desc;
  }
  if (tabId === "console") {
    refreshLogs();
  } else if (tabId === "admin") {
    loadAdminOverview();
    loadMemberSummary();
  } else if (tabId === "muse") {
    loadMuseOverview();
  } else if (tabId === "donate") {
    renderDonateTab();
  }
}

let donateLoaded = false;

async function renderDonateTab() {
  const grid = $("donateGrid");
  if (!grid || donateLoaded) return;
  donateLoaded = true;
  let cfg = DEFAULT_DONATE_CONFIG;
  try {
    const resp = await fetch("/assets/donate/donate.json", { cache: "no-store" });
    if (resp.ok) {
      const data = await resp.json();
      if (data && Array.isArray(data.items)) cfg = data;
    }
  } catch (_) {
    /* 读取配置失败时使用内置默认配置 */
  }
  if (cfg.intro && $("donateIntro")) {
    $("donateIntro").textContent = cfg.intro;
  }
  const items = [];
  for (const item of cfg.items) {
    if (!item || !item.label) continue;
    if (item.type === "link") {
      if (!item.url) continue;
      items.push(
        `<div class="donate-item">` +
          `<div class="donate-badge ${escapeHtml(item.accent || "link")}">${escapeHtml(item.label)}</div>` +
          `<a class="btn btn-primary" href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer">前往${escapeHtml(item.label)}</a>` +
          (item.note ? `<div class="donate-note">${escapeHtml(item.note)}</div>` : "") +
          `</div>`
      );
    } else if (item.type === "qrcode" && item.image) {
      items.push(
        `<div class="donate-item">` +
          `<div class="donate-badge ${escapeHtml(item.accent || "link")}">${escapeHtml(item.label)}</div>` +
          `<img class="donate-qr" src="${escapeHtml(item.image)}" alt="${escapeHtml(item.label)}收款码" loading="lazy" onerror="this.closest('.donate-item').remove()" />` +
          (item.note ? `<div class="donate-note">${escapeHtml(item.note)}</div>` : "") +
          `<a class="btn btn-outline btn-sm" href="${escapeHtml(item.image)}" download="${escapeHtml(item.accent || "donate")}-donate.jpg">保存收款码</a>` +
          `</div>`
      );
    }
  }
  if (items.length) grid.innerHTML = items.join("");
}

function updateProtocolUI() {
  const proto = document.querySelector('input[name="protocol"]:checked')?.value || "onebot";
  $("cardOnebot").classList.toggle("selected", proto === "onebot");
  $("cardOfficial").classList.toggle("selected", proto === "official");
  if ($("sectionBuiltinProto")) {
    $("sectionBuiltinProto").classList.toggle("hidden", proto !== "onebot");
  }
  $("sectionOnebot").classList.toggle("hidden", proto !== "onebot");
  $("sectionOfficial").classList.toggle("hidden", proto !== "official");
  if ($("officialDiagCard")) {
    $("officialDiagCard").classList.toggle("hidden", proto !== "official");
  }
  $("botStatusMeta").textContent = `协议：${proto === "official" ? "QQ 官方 API" : "OneBot v11"}`;
}

function updateBotStatusUI(st) {
  const running = Boolean(st && st.running);
  $("botStatusDot").classList.toggle("running", running);
  $("botStatusText").textContent = running ? `运行中 (PID ${st.pid})` : "未启动";
  $("btnStartBot").disabled = running;
  $("btnStopBot").disabled = !running;
  $("btnConsoleStart").disabled = running;
  $("btnConsoleStop").disabled = !running;
  const badge = $("musePendingBadge");
  if (badge && st && typeof st.musePendingApprovals === "number") {
    badge.textContent = String(st.musePendingApprovals);
    badge.classList.toggle("hidden", st.musePendingApprovals <= 0);
  }
}

function syncSearchProviderUI() {
  const prov = $("searchProvider")?.value || "auto";
  const hint = $("searchProviderHint");
  if (!hint) return;
  const hints = {
    auto: "自动模式：留空 API Key 走内置免费多源；填入 tvly- 开头自动走 Tavily，填入其他 Key 自动走博查 AI Search。",
    builtin: "纯免费免配置模式：自动融合 B 站官方号 + 近 N 天高播一手实测 + 360 网页，并按发布日期硬过滤陈年旧文。",
    bocha: "博查 AI Search：国内中文实时新闻、公告、攻略覆盖极强，原生按一周/一月精准过滤。",
    tavily: "Tavily Search：AI 专用实时搜索引擎，原生返回新闻日期与速览摘要（Key 通常以 tvly- 开头）。",
    serper: "Serper (Google)：调用 Google 搜索索引并支持 qdr:w / qdr:m 时间范围过滤。",
    searxng: "自建 SearXNG：请在右侧填写你自己的 SearXNG 实例 /search 地址（需开启 JSON 格式输出）。",
  };
  hint.textContent = hints[prov] || hints.auto;
}

function populateConfigForm(data) {
  const cfg = data.config || {};
  state.config = cfg;
  state.pause = Boolean(data.pause);

  const proto = cfg.protocol === "official" ? "official" : "onebot";
  document.querySelectorAll('input[name="protocol"]').forEach((r) => {
    r.checked = r.value === proto;
  });
  updateProtocolUI();

  const ob = cfg.onebot || {};
  $("obWsUrl").value = ob.wsUrl || "ws://127.0.0.1:3001";
  $("obHttpUrl").value = ob.httpUrl !== undefined && ob.httpUrl !== null ? ob.httpUrl : "http://127.0.0.1:3000";
  $("obToken").value = ob.accessToken || "";
  $("obSelfId").value = ob.selfId || "";

  const off = cfg.official || {};
  $("offAppId").value = off.appId && !String(off.appId).startsWith("YOUR_") ? off.appId : "";
  $("offSecret").value = off.clientSecret && !String(off.clientSecret).startsWith("YOUR_") ? off.clientSecret : "";
  $("forumGuildId").value = cfg.forumGuildId || "";
  $("forumImageChannelId").value = cfg.forumImageChannelId || "";
  $("forumMemeChannelId").value = cfg.forumMemeChannelId || "";
  $("forumCommentChannelIds").value = joinList(cfg.forumCommentChannelIds);
  $("cloudbaseEnv").value = cfg.cloudbaseEnv || "";
  $("cloudbaseDomain").value = cfg.cloudbaseDomain || "";

  $("groupId").value = cfg.groupId && !String(cfg.groupId).startsWith("YOUR_") ? cfg.groupId : "";
  $("ownerUserId").value = cfg.ownerUserId && !String(cfg.ownerUserId).startsWith("YOUR_") ? cfg.ownerUserId : "";
  $("extraGroupIds").value = joinList(cfg.extraGroupIds || cfg.extraGroupOpenids);
  $("testGroupIds").value = joinList(cfg.testGroupIds || cfg.testGroupOpenids);

  // 已自动发现的群
  const discovered = data.discoveredGroups || {};
  const entries = Object.entries(discovered);
  const dBox = $("discoveredGroupsBox");
  const dList = $("discoveredGroupsList");
  dList.innerHTML = "";
  if (entries.length > 0) {
    dBox.classList.remove("hidden");
    entries.forEach(([gid, info]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip-btn";
      const label = info && info.name ? `${info.name} (${gid})` : gid;
      btn.textContent = label;
      btn.addEventListener("click", () => {
        $("groupId").value = gid;
        setDirty(true);
        toast(`已填入主群 ID：${gid}`);
      });
      dList.appendChild(btn);
    });
  } else {
    dBox.classList.add("hidden");
  }

  // 已自动发现的成员
  const discoveredUsers = data.discoveredUsers || {};
  const userEntries = Object.entries(discoveredUsers);
  const uBox = $("discoveredUsersBox");
  const uList = $("discoveredUsersList");
  if (uBox && uList) {
    uList.innerHTML = "";
    if (userEntries.length > 0) {
      uBox.classList.remove("hidden");
      userEntries.forEach(([uid, uname]) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip-btn";
        btn.textContent = uname ? `${uname} (${uid})` : uid;
        btn.addEventListener("click", () => {
          $("ownerUserId").value = uid;
          setDirty(true);
          toast(`已填入「哥哥」ID：${uname || uid}`);
        });
        uList.appendChild(btn);
      });
    } else {
      uBox.classList.add("hidden");
    }
  }

  // LLM
  const llm = cfg.llm || {};
  $("llmApiUrl").value = llm.apiUrl || "https://api.deepseek.com/chat/completions";
  $("llmApiKey").value = llm.apiKey || "";
  $("llmApiKeyEnv").value = llm.apiKeyEnv || "DEEPSEEK_API_KEY";
  $("llmModel").value = llm.model || "deepseek-chat";
  $("llmFastModel").value = llm.fastModel || llm.model || "deepseek-chat";
  $("llmVisionModel").value = llm.visionModel || llm.model || "deepseek-chat";
  $("llmTimeout").value = llm.timeout || 30;

  // 实时搜索引擎
  const sc = cfg.search || {};
  if ($("searchProvider")) {
    $("searchProvider").value = sc.provider || "auto";
    $("searchApiKey").value = sc.apiKey || "";
    $("searchApiKeyEnv").value = sc.apiKeyEnv || "";
    $("searchEndpoint").value = sc.endpoint || "";
    $("searchFreshnessDays").value = sc.freshnessDays || 14;
    syncSearchProviderUI();
  }

  // Muse 智能体 / 语音 / MCP 配置
  const muse = cfg.muse || {};
  if ($("swMuseEnabled")) {
    $("swMuseEnabled").checked = muse.enabled !== false;
    $("swMuseAutoMemory").checked = muse.autoExtractMemory !== false;
    $("swMusePlanApproval").checked = muse.planApprovalForAiHighRisk !== false;
    $("musePrivateMode").value = muse.privateChatMode || "owner";
    $("swMuseMorningBrief").checked = Boolean(muse.morningBriefEnabled);
    $("museMorningTime").value = muse.morningBriefTime || "08:30";
    $("museQuietStart").value = muse.watcherQuietStart || "23:00";
    $("museQuietEnd").value = muse.watcherQuietEnd || "08:00";
  }
  const vc = cfg.voice || {};
  if ($("voiceReplyMode")) {
    $("voiceReplyMode").value = vc.replyMode || "smart";
    $("voiceTtsProvider").value = vc.ttsProvider || "auto";
    $("voiceEdgeVoice").value = vc.edgeVoice || "zh-CN-XiaoyiNeural";
    $("voiceTtsUrl").value = vc.ttsUrl || "";
    $("voiceTtsApiKey").value = vc.ttsApiKey || "";
    $("voiceTtsModel").value = vc.ttsModel || "FunAudioLLM/CosyVoice2-0.5B";
    $("voiceTtsVoice").value = vc.ttsVoice || "FunAudioLLM/CosyVoice2-0.5B:anna";
    $("voiceAsrUrl").value = vc.asrUrl || "";
    $("voiceAsrApiKey").value = vc.asrApiKey || "";
    $("voiceAsrModel").value = vc.asrModel || "FunAudioLLM/SenseVoiceSmall";
    $("swVoiceTts").checked = vc.ttsEnabled !== false;
    $("swVoiceAsr").checked = vc.asrEnabled !== false;
  }
  const mc = cfg.mcp || {};
  if ($("swMcpEnabled")) {
    $("swMcpEnabled").checked = mc.enabled !== false;
    state.mcpServers = Array.isArray(mc.servers) ? JSON.parse(JSON.stringify(mc.servers)) : [];
    renderMcpServers();
  }

  // 功能开关
  $("swProactive").checked = Boolean(cfg.proactive);
  $("swBili").checked = Boolean(cfg.bili);
  $("swGoodnight").checked = cfg.goodnight !== false;
  $("swHoliday").checked = cfg.holiday !== false;
  $("swWelcome").checked = cfg.welcome !== false;
  $("swReminderAll").checked = cfg.reminderAllowAll !== false;
  $("swPause").checked = Boolean(data.pause);

  const win = Array.isArray(cfg.chatWindow) && cfg.chatWindow.length === 2 ? cfg.chatWindow : ["08:00", "22:30"];
  $("winStart").value = win[0];
  $("winEnd").value = win[1];
  $("helpUrl").value = cfg.helpUrl || "";
  $("maxChars").value = cfg.maxChars || 1500;
  $("proactiveExclude").value = joinList(cfg.proactiveGroupsExclude);
  $("biliGroups").value = joinList(cfg.biliGroups);

  // 人设目录选择
  const select = $("personaDirSelect");
  select.innerHTML = "";
  const dirs = data.personaDirs || [];
  const curDir = cfg.personaDir || "persona";
  dirs.forEach((item) => {
    const opt = document.createElement("option");
    opt.value = item.dir;
    opt.textContent = item.label;
    select.appendChild(opt);
  });
  if (![...select.options].some((o) => o.value === curDir)) {
    const opt = document.createElement("option");
    opt.value = curDir;
    opt.textContent = curDir;
    select.appendChild(opt);
  }
  select.value = curDir;
  state.personaDir = curDir;

  $("cfgPathHint").textContent = data.configExists
    ? `已加载：${data.configPath}`
    : `保存后将创建：${data.configPath}`;

  updateBotStatusUI(data.botStatus);
  setDirty(false);
}

async function loadPersona(dir) {
  try {
    const data = await apiGet(`/api/persona?dir=${encodeURIComponent(dir)}`);
    state.personaDir = data.dir;
    state.personaProfile = data.profile || {};
    const p = state.personaProfile;
    const cw = p.copywriting || {};

    if (!$("brandAvatarImg")) {
      $("brandAvatar").textContent = (p.botName || "穹").slice(0, 1);
    }
    $("brandTitle").textContent = p.fullName || p.botName || "春日野穹";

    $("pBotName").value = p.botName || "";
    $("pFullName").value = p.fullName || "";
    $("pBrandName").value = p.brandName || "";
    $("pAliases").value = joinList(p.aliases);
    $("pChatCmd").value = p.chatCommand || "";
    $("pMemeCmd").value = p.memeCommand || "";
    $("pSpecialLabel").value = p.specialRoleLabel || "";

    $("pPersonaTxt").value = data.personaTxt || "";
    $("pLoreTxt").value = data.loreTxt || "";

    $("pGoodnightLines").value = Array.isArray(cw.goodnightLines) ? cw.goodnightLines.join("\n") : "";
    $("pGoodnightTail").value = cw.goodnightSpecialTail || "";
    $("pImpersonationReply").value = cw.impersonationReply || "";
    $("pProbeReply").value = cw.probeReply || "";
  } catch (err) {
    toast(`加载人设失败：${err.message}`, "err");
  }
}

function collectConfig() {
  const proto = document.querySelector('input[name="protocol"]:checked')?.value || "onebot";
  const next = { ...state.config };
  next.protocol = proto;
  next.personaDir = $("personaDirSelect").value || "persona";
  next.onebot = {
    wsUrl: $("obWsUrl").value.trim(),
    httpUrl: $("obHttpUrl").value.trim(),
    accessToken: $("obToken").value.trim(),
    selfId: $("obSelfId").value.trim(),
  };
  next.official = {
    appId: $("offAppId").value.trim(),
    clientSecret: $("offSecret").value.trim(),
  };
  next.llm = {
    apiUrl: $("llmApiUrl").value.trim(),
    apiKey: $("llmApiKey").value.trim(),
    apiKeyEnv: $("llmApiKeyEnv").value.trim() || "DEEPSEEK_API_KEY",
    model: $("llmModel").value.trim() || "deepseek-chat",
    fastModel: $("llmFastModel").value.trim() || $("llmModel").value.trim() || "deepseek-chat",
    visionModel: $("llmVisionModel").value.trim() || $("llmModel").value.trim() || "deepseek-chat",
    timeout: Math.max(5, parseInt($("llmTimeout").value, 10) || 30),
  };
  if ($("searchProvider")) {
    next.search = {
      provider: $("searchProvider").value || "auto",
      apiKey: $("searchApiKey").value.trim(),
      apiKeyEnv: $("searchApiKeyEnv").value.trim(),
      endpoint: $("searchEndpoint").value.trim(),
      freshnessDays: Math.max(3, Math.min(60, parseInt($("searchFreshnessDays").value, 10) || 14)),
    };
  }
  if ($("swMuseEnabled")) {
    next.muse = {
      enabled: $("swMuseEnabled").checked,
      autoExtractMemory: $("swMuseAutoMemory").checked,
      planApprovalForAiHighRisk: $("swMusePlanApproval").checked,
      privateChatMode: $("musePrivateMode").value || "owner",
      morningBriefEnabled: $("swMuseMorningBrief").checked,
      morningBriefTime: $("museMorningTime").value || "08:30",
      watcherQuietStart: $("museQuietStart").value || "23:00",
      watcherQuietEnd: $("museQuietEnd").value || "08:00",
    };
  }
  if ($("voiceReplyMode")) {
    next.voice = {
      ttsEnabled: $("swVoiceTts").checked,
      replyMode: $("voiceReplyMode").value || "smart",
      ttsProvider: $("voiceTtsProvider").value || "auto",
      edgeVoice: $("voiceEdgeVoice").value.trim() || "zh-CN-XiaoyiNeural",
      ttsUrl: $("voiceTtsUrl").value.trim(),
      ttsApiKey: $("voiceTtsApiKey").value.trim(),
      ttsApiKeyEnv: (state.config.voice && state.config.voice.ttsApiKeyEnv) || "",
      ttsModel: $("voiceTtsModel").value.trim() || "FunAudioLLM/CosyVoice2-0.5B",
      ttsVoice: $("voiceTtsVoice").value.trim() || "FunAudioLLM/CosyVoice2-0.5B:anna",
      asrEnabled: $("swVoiceAsr").checked,
      asrUrl: $("voiceAsrUrl").value.trim(),
      asrApiKey: $("voiceAsrApiKey").value.trim(),
      asrApiKeyEnv: (state.config.voice && state.config.voice.asrApiKeyEnv) || "",
      asrModel: $("voiceAsrModel").value.trim() || "FunAudioLLM/SenseVoiceSmall",
    };
  }
  if ($("swMcpEnabled")) {
    next.mcp = {
      enabled: $("swMcpEnabled").checked,
      servers: Array.isArray(state.mcpServers) ? state.mcpServers : [],
    };
  }
  next.groupId = $("groupId").value.trim();
  next.ownerUserId = $("ownerUserId").value.trim();
  next.extraGroupIds = splitList($("extraGroupIds").value);
  next.testGroupIds = splitList($("testGroupIds").value);
  next.dailyGroupIds = Array.isArray(next.dailyGroupIds) ? next.dailyGroupIds : [];

  next.proactive = $("swProactive").checked;
  next.bili = $("swBili").checked;
  next.goodnight = $("swGoodnight").checked;
  next.holiday = $("swHoliday").checked;
  next.welcome = $("swWelcome").checked;
  next.reminderAllowAll = $("swReminderAll").checked;
  next.chatWindow = [$("winStart").value || "08:00", $("winEnd").value || "22:30"];
  next.helpUrl = $("helpUrl").value.trim();
  next.maxChars = Math.max(100, parseInt($("maxChars").value, 10) || 1500);
  next.proactiveGroupsExclude = splitList($("proactiveExclude").value);
  next.biliGroups = splitList($("biliGroups").value);

  next.forumGuildId = $("forumGuildId").value.trim();
  next.forumImageChannelId = $("forumImageChannelId").value.trim();
  next.forumMemeChannelId = $("forumMemeChannelId").value.trim();
  next.forumCommentChannelIds = splitList($("forumCommentChannelIds").value);
  next.cloudbaseEnv = $("cloudbaseEnv").value.trim();
  next.cloudbaseDomain = $("cloudbaseDomain").value.trim();

  return next;
}

function collectPersonaPayload() {
  const prof = JSON.parse(JSON.stringify(state.personaProfile || {}));
  const bname = $("pBotName").value.trim() || "穹";
  const chatCmd = $("pChatCmd").value.trim() || `/${bname}`;
  const memeCmd = $("pMemeCmd").value.trim() || `/对着${bname}发电`;
  const specialLabel = $("pSpecialLabel").value.trim() || "哥哥";

  prof.botName = bname;
  prof.fullName = $("pFullName").value.trim() || bname;
  prof.brandName = $("pBrandName").value.trim() || `${bname}的小窝`;
  prof.aliases = splitList($("pAliases").value);
  if (!prof.aliases.includes(bname)) prof.aliases.unshift(bname);
  prof.chatCommand = chatCmd.startsWith("/") ? chatCmd : `/${chatCmd}`;
  prof.chatCommands = [prof.chatCommand];
  prof.memeCommand = memeCmd.startsWith("/") ? memeCmd : `/${memeCmd}`;
  prof.memeCommands = [prof.memeCommand];
  prof.specialRoleLabel = specialLabel;
  prof.specialAddress = specialLabel;
  prof.tierLabels = { ...(prof.tierLabels || {}), special: specialLabel };

  prof.copywriting = prof.copywriting || {};
  const gnLines = $("pGoodnightLines").value
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
  if (gnLines.length) prof.copywriting.goodnightLines = gnLines;
  prof.copywriting.goodnightSpecialTail = $("pGoodnightTail").value.trim();
  prof.copywriting.impersonationReply = $("pImpersonationReply").value.trim();
  prof.copywriting.probeReply = $("pProbeReply").value.trim();

  return {
    dir: $("personaDirSelect").value || state.personaDir || "persona",
    profile: prof,
    personaTxt: $("pPersonaTxt").value,
    loreTxt: $("pLoreTxt").value,
  };
}

async function saveConfig() {
  const cfg = collectConfig();
  const pause = $("swPause").checked;
  const res = await apiPost("/api/config", { config: cfg, pause });
  state.config = cfg;
  $("cfgPathHint").textContent = `已保存：${res.configPath}`;
  return res;
}

async function savePersonaOnly() {
  const payload = collectPersonaPayload();
  const res = await apiPost("/api/persona", payload);
  state.personaProfile = payload.profile;
  if (!$("brandAvatarImg")) {
    $("brandAvatar").textContent = (payload.profile.botName || "穹").slice(0, 1);
  }
  $("brandTitle").textContent = payload.profile.fullName || payload.profile.botName;
  return res;
}

async function saveAll() {
  return withBtnBusy($("btnSaveAll"), async () => {
    try {
      await saveConfig();
      await savePersonaOnly();
      setDirty(false);
      toast("全部配置与角色模板已保存！");
      return true;
    } catch (err) {
      toast(`保存失败：${err.message}`, "err");
      return false;
    }
  });
}

async function refreshLogs() {
  const data = await apiGet("/api/bot/logs");
  updateBotStatusUI(data.status);
  const viewer = $("logViewer");
  const lines = data.logs || [];
  if (lines.length) {
    updateLogViewer(viewer, lines.join("\n"));
  }
}

async function startBot() {
  try {
    if (state.dirty) {
      await saveConfig();
      await savePersonaOnly();
      setDirty(false);
    }
    const proto = document.querySelector('input[name="protocol"]:checked')?.value || "onebot";
    const st = await apiPost("/api/bot/start", { protocol: proto });
    updateBotStatusUI(st);
    toast("机器人已启动！可在「运行控制与日志」查看实时输出。");
    refreshLogs();
  } catch (err) {
    toast(`启动失败：${err.message}`, "err");
  }
}

async function stopBot() {
  try {
    const st = await apiPost("/api/bot/stop", {});
    updateBotStatusUI(st);
    toast("机器人已停止。");
    refreshLogs();
  } catch (err) {
    toast(`停止失败：${err.message}`, "err");
  }
}

function showProtoMsg(text, ok = true) {
  const box = $("protoMsgBox");
  if (!box) return;
  box.className = `test-result ${ok ? "ok" : "err"}`;
  box.textContent = text;
  box.classList.remove("hidden");
}

async function fetchProtoQr(refresh = true) {
  if (refresh) showProtoMsg("正在获取最新 QQ 登录二维码...", true);
  try {
    const res = await apiGet(`/api/protocol-engine/qrcode?refresh=${refresh ? "1" : "0"}`);
    if (!res.ok || !res.data) {
      if (refresh) showProtoMsg(res.message || "二维码尚未生成，请稍等 3 秒再试", false);
      return;
    }
    const d = res.data;
    let imgSrc = d.qrcode || d.pngBase64QRLast || d.qrcodeBase64Image || d.base64 || "";
    if (imgSrc && !imgSrc.startsWith("data:") && !imgSrc.startsWith("http")) {
      imgSrc = `data:image/png;base64,${imgSrc}`;
    }
    if (imgSrc) {
      $("protoQrImg").src = imgSrc;
      $("protoQrImg").classList.remove("hidden");
      $("protoQrPlaceholder").classList.add("hidden");
      showProtoMsg("请用手机 QQ 小号扫描左侧二维码完成登录", true);
    }
  } catch (err) {
    if (refresh) showProtoMsg(`获取二维码失败：${err.message}`, false);
  }
}

async function refreshProtocolEngineStatus() {
  if (!$("protoStatusText")) return;
  try {
    const st = await apiGet("/api/protocol-engine/status");
    const running = Boolean(st.running);
    const li = st.loginInfo || {};
    const online = Boolean(li.online);

    $("protoStatusDot").classList.toggle("running", running);
    $("btnProtoStart").disabled = running || !st.installed;
    $("btnProtoStop").disabled = !running;
    if ($("linkNapcatWeb")) {
      if (st.napcatWebUrl && running) {
        $("linkNapcatWeb").href = st.napcatWebUrl;
        $("linkNapcatWeb").classList.remove("hidden");
      } else {
        $("linkNapcatWeb").classList.add("hidden");
      }
    }

    if (!st.installed) {
      $("protoStatusText").textContent = "内置 NapCat 引擎未安装";
    } else if (!running) {
      $("protoStatusText").textContent = "内置 NapCat 未启动（点击右上角「启动内置 NapCat」）";
    } else if (online) {
      $("protoStatusText").textContent = "运行中 · QQ 小号已在线（OneBot 11 端口已就绪）";
    } else if (st.qrReady) {
      $("protoStatusText").textContent = "等待扫码 · QQ 小号当前未在线，请扫描左侧最新二维码重连";
      const nowMs = Date.now();
      if ($("protoQrImg").classList.contains("hidden") || nowMs - (state.lastQrFetchMs || 0) > 35000) {
        state.lastQrFetchMs = nowMs;
        fetchProtoQr(false);
      }
    } else {
      $("protoStatusText").textContent = `启动初始化中${st.pid ? ` (PID ${st.pid})` : ""}，正在生成二维码...`;
    }

    if (online) {
      $("protoAccountMeta").textContent = `已登录账号：${li.nick || "QQ机器人"} (${li.uin || ""})`;
      $("protoQrImg").classList.add("hidden");
      $("protoQrPlaceholder").classList.remove("hidden");
      $("protoQrPlaceholder").innerHTML = `✅ 已登录<br />${escapeHtml(li.nick || "")} (${escapeHtml(li.uin || "")})`;
    } else {
      $("protoAccountMeta").textContent = "模式：NapCatQQ 纯本地免注册（无需 Auth Token） · 预设端口 WS 3001 / HTTP 3000";
    }

    if (st.logs && st.logs.length && $("protoLogViewer")) {
      updateLogViewer($("protoLogViewer"), st.logs.join("\n"));
    }
  } catch (_) {}
}

async function init() {
  try {
    const data = await apiGet("/api/config");
    populateConfigForm(data);
    await loadPersona(state.personaDir);
    await refreshProtocolEngineStatus();
  } catch (err) {
    toast(`初始化失败：${err.message}`, "err");
  }
}

// ==========================================
// 主框架与配置页事件绑定
// ==========================================
document.querySelectorAll(".nav-item").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});

document.querySelectorAll('input[name="protocol"]').forEach((r) => {
  r.addEventListener("change", () => {
    updateProtocolUI();
    setDirty(true);
  });
});

document.querySelectorAll(".eye-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const input = $(btn.dataset.target);
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    btn.textContent = show ? "隐藏" : "显示";
  });
});

document.querySelectorAll(".chip-btn[data-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const p = LLM_PRESETS[btn.dataset.preset];
    if (!p) return;
    $("llmApiUrl").value = p.apiUrl;
    $("llmApiKeyEnv").value = p.apiKeyEnv;
    $("llmModel").value = p.model;
    $("llmFastModel").value = p.fastModel;
    $("llmVisionModel").value = p.visionModel;
    setDirty(true);
    toast(`已填充 ${btn.textContent} 预设，请填入你的 API Key`);
  });
});

$("personaDirSelect").addEventListener("change", async (e) => {
  setDirty(true);
  await loadPersona(e.target.value);
});

const _NON_CONFIG_IDS = new Set([
  "searchTestQuery",
  "museTaskGoal",
  "museWatchTarget",
  "museWatchInterval",
  "museMemUserId",
  "museMemUserName",
  "museMemCategory",
  "museMemContent",
  "mcpName",
  "mcpTransport",
  "mcpUrl",
  "mcpAuthHeader",
  "mcpCommand",
  "mcpArgs",
  "mcpApproval",
]);

document.querySelector(".content").addEventListener("input", (e) => {
  if (e.target && (_NON_CONFIG_IDS.has(e.target.id) || (e.target.closest && e.target.closest("#tab-admin")))) return;
  setDirty(true);
});
document.querySelector(".content").addEventListener("change", (e) => {
  if (e.target && (_NON_CONFIG_IDS.has(e.target.id) || (e.target.closest && e.target.closest("#tab-admin")))) return;
  setDirty(true);
});

$("btnSaveAll").addEventListener("click", saveAll);
$("btnReload").addEventListener("click", async () => {
  if (state.dirty && !confirm("当前有尚未保存的修改，确定放弃修改并重新读取磁盘配置吗？")) {
    return;
  }
  await init();
  toast("已重新加载磁盘配置");
});
$("btnSavePersona").addEventListener("click", () =>
  withBtnBusy($("btnSavePersona"), async () => {
    try {
      const res = await savePersonaOnly();
      setDirty(false);
      toast(res.message || "角色模板已保存");
    } catch (err) {
      toast(`保存失败：${err.message}`, "err");
    }
  })
);

window.addEventListener("beforeunload", (e) => {
  if (state.dirty) {
    e.preventDefault();
    e.returnValue = "";
  }
});

if ($("searchProvider")) {
  $("searchProvider").addEventListener("change", syncSearchProviderUI);
}

if ($("btnTestSearch")) {
  $("btnTestSearch").addEventListener("click", () =>
    withBtnBusy($("btnTestSearch"), async () => {
      const box = $("searchTestResult");
      box.className = "test-result";
      box.textContent = "正在测试实时联网搜索与时效排序，请稍候...";
      box.classList.remove("hidden");
      try {
        const cfg = collectConfig();
        const q = ($("searchTestQuery")?.value || "阴阳师 最新式神").trim() || "阴阳师 最新式神";
        const res = await apiPost("/api/test/search", { search: cfg.search, query: q });
        box.className = `test-result ${res.ok ? "ok" : "err"}`;
        box.textContent = res.message;
      } catch (err) {
        box.className = "test-result err";
        box.textContent = `搜索测试异常：${err.message}`;
      }
    })
  );
}

$("btnTestLlm").addEventListener("click", () =>
  withBtnBusy($("btnTestLlm"), async () => {
    const box = $("llmTestResult");
    box.className = "test-result";
    box.textContent = "正在测试模型连接，请稍候...";
    box.classList.remove("hidden");
    try {
      const cfg = collectConfig();
      const res = await apiPost("/api/test/llm", { llm: cfg.llm });
      box.className = `test-result ${res.ok ? "ok" : "err"}`;
      box.textContent = res.message;
    } catch (err) {
      box.className = "test-result err";
      box.textContent = `测试异常：${err.message}`;
    }
  })
);

$("btnTestOnebot").addEventListener("click", () =>
  withBtnBusy($("btnTestOnebot"), async () => {
    const box = $("onebotTestResult");
    box.className = "test-result";
    box.textContent = "正在检测 OneBot v11 连接...";
    box.classList.remove("hidden");
    try {
      const cfg = collectConfig();
      const res = await apiPost("/api/test/onebot", { onebot: cfg.onebot });
      box.className = `test-result ${res.ok ? "ok" : "err"}`;
      box.textContent = res.message;
    } catch (err) {
      box.className = "test-result err";
      box.textContent = `检测异常：${err.message}`;
    }
  })
);

if ($("btnDiagnoseOfficial")) {
  $("btnDiagnoseOfficial").addEventListener("click", async () => {
    const box = $("officialDiagResult");
    box.className = "test-result";
    box.textContent = "正在查询 QQ 官方群权限状态...";
    box.classList.remove("hidden");
    try {
      const cfg = collectConfig();
      const res = await apiPost("/api/official/diagnose", { config: cfg });
      box.className = `test-result ${res.ok ? "ok" : "err"}`;
      box.textContent = res.message;
    } catch (err) {
      box.className = "test-result err";
      box.textContent = `检测异常：${err.message}`;
    }
  });
}

$("btnStartBot").addEventListener("click", startBot);
$("btnStopBot").addEventListener("click", stopBot);
$("btnConsoleStart").addEventListener("click", startBot);
$("btnConsoleStop").addEventListener("click", stopBot);
$("btnRefreshLogs").addEventListener("click", refreshLogs);

if ($("btnProtoStart")) {
  $("btnProtoStart").addEventListener("click", async () => {
    try {
      if (state.dirty) {
        const savedOk = await saveAll();
        if (!savedOk) return;
      }
      const res = await apiPost("/api/protocol-engine/start", {});
      if (res.ok) {
        toast("内置 NapCatQQ 引擎已启动！");
        showProtoMsg("引擎启动中，约 2~3 秒后自动显示登录二维码", true);
        setTimeout(refreshProtocolEngineStatus, 2500);
      } else {
        showProtoMsg(res.message || "启动失败", false);
      }
    } catch (err) {
      showProtoMsg(`启动失败：${err.message}`, false);
    }
  });
}

if ($("btnProtoStop")) {
  $("btnProtoStop").addEventListener("click", async () => {
    try {
      const res = await apiPost("/api/protocol-engine/stop", {});
      toast(res.message || "已停止内置协议引擎", res.ok === false ? "err" : "ok");
      refreshProtocolEngineStatus();
    } catch (err) {
      toast(`停止失败：${err.message}`, "err");
    }
  });
}

if ($("btnFetchQr")) {
  $("btnFetchQr").addEventListener("click", () => fetchProtoQr(true));
}

if ($("btnRefreshProto")) {
  $("btnRefreshProto").addEventListener("click", refreshProtocolEngineStatus);
}

// 初始化子模块事件绑定
initAdminTab();
initMuseTab({ collectConfig });

// 定时同步机器人状态与日志（带防重入锁、后台标签页休眠与断连提示）
async function pollPanelTick() {
  if (document.hidden || state.pollBusy) return;
  state.pollBusy = true;
  try {
    const consoleActive = $("tab-console").classList.contains("active");
    const protoActive = $("tab-protocol").classList.contains("active");
    if (consoleActive) {
      await refreshLogs();
    } else {
      const st = await apiGet("/api/bot/status");
      updateBotStatusUI(st);
    }
    if (protoActive) {
      await refreshProtocolEngineStatus();
    }
    const museActive = $("tab-muse") && $("tab-muse").classList.contains("active");
    if (museActive) {
      state.museTick = (state.museTick || 0) + 1;
      if (state.hasRunningMuseTask || state.museTick % 3 === 0) {
        await loadMuseOverview(false);
      }
    }
    state.pollFailCount = 0;
    setDisconnectBanner(false);
  } catch (_) {
    state.pollFailCount = (state.pollFailCount || 0) + 1;
    if (state.pollFailCount >= 2) {
      setDisconnectBanner(true);
    }
  } finally {
    state.pollBusy = false;
  }
}

state.logTimer = setInterval(pollPanelTick, 2500);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    pollPanelTick();
  }
});

init();
