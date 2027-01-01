/* Muse 自主智能体工作台（任务 / 盯梢 / 审批 / 记忆 / 专题 / 语音 / MCP） */

import {
  state,
  $,
  toast,
  escapeHtml,
  fmtTimeShort,
  setDirty,
  withBtnBusy,
  apiGet,
  apiPost,
} from "./core.js";

function parseShellArgs(raw) {
  const out = [];
  const re = /"([^"]*)"|'([^']*)'|(\S+)/g;
  let m;
  while ((m = re.exec(String(raw || ""))) !== null) {
    out.push(m[1] ?? m[2] ?? m[3]);
  }
  return out;
}

function buildDraftMcpServer() {
  const name = ($("mcpName")?.value || "").trim();
  const transport = $("mcpTransport")?.value || "http";
  const url = ($("mcpUrl")?.value || "").trim();
  const auth = ($("mcpAuthHeader")?.value || "").trim();
  const command = ($("mcpCommand")?.value || "").trim();
  const args = parseShellArgs($("mcpArgs")?.value || "");
  const approvalMode = $("mcpApproval")?.value || "auto";
  const headers = auth ? { Authorization: auth } : {};
  return { name, enabled: true, transport, url, headers, command, args, env: {}, approvalMode };
}

export function renderMcpServers() {
  const box = $("mcpServerList");
  if (!box) return;
  const list = Array.isArray(state.mcpServers) ? state.mcpServers : [];
  if (!list.length) {
    box.innerHTML = '<div class="empty-hint">暂未添加外部 MCP 服务</div>';
    return;
  }
  box.innerHTML = "";
  list.forEach((srv, idx) => {
    const row = document.createElement("div");
    row.className = "admin-item";
    const ep = srv.transport === "stdio" ? `${srv.command} ${(srv.args || []).join(" ")}` : srv.url;
    const risk = srv.approvalMode === "confirm" ? "需计划审批" : "自动执行";
    row.innerHTML = `
      <div class="admin-item-main">
        <div class="admin-item-title">${escapeHtml(srv.name)} <span class="pill">${escapeHtml(srv.transport)} · ${escapeHtml(risk)}</span></div>
        <div class="admin-item-sub">${escapeHtml(ep || "-")}</div>
      </div>
      <div class="btn-group">
        <button type="button" class="btn btn-outline btn-sm" data-mcp-act="toggle">${srv.enabled === false ? "启用" : "禁用"}</button>
        <button type="button" class="btn btn-outline btn-sm" data-mcp-act="test">测试</button>
        <button type="button" class="btn btn-danger btn-sm" data-mcp-act="del">删除</button>
      </div>
    `;
    row.querySelector('[data-mcp-act="toggle"]').addEventListener("click", () => {
      state.mcpServers[idx].enabled = state.mcpServers[idx].enabled === false;
      setDirty(true);
      renderMcpServers();
    });
    row.querySelector('[data-mcp-act="test"]').addEventListener("click", async () => {
      const boxRes = $("mcpTestResult");
      boxRes.className = "test-result";
      boxRes.textContent = `正在测试 MCP 服务 ${srv.name}...`;
      boxRes.classList.remove("hidden");
      try {
        const res = await apiPost("/api/test/mcp", { server: srv });
        boxRes.className = `test-result ${res.ok ? "ok" : "err"}`;
        boxRes.textContent = res.message;
      } catch (err) {
        boxRes.className = "test-result err";
        boxRes.textContent = `测试失败：${err.message}`;
      }
    });
    row.querySelector('[data-mcp-act="del"]').addEventListener("click", () => {
      state.mcpServers.splice(idx, 1);
      setDirty(true);
      renderMcpServers();
    });
    box.appendChild(row);
  });
}

export async function loadMuseOverview(forceRender = false) {
  if (!$("museStatsBar")) return;
  try {
    const data = await apiGet("/api/muse/overview");
    const c = data.counts || {};
    $("museStatsBar").textContent =
      `待审批 ${c.pendingApprovals || 0} ｜ 后台任务 ${c.activeTasks || 0} ｜ 活跃盯梢 ${c.activeWatchers || 0} ｜ 人物记忆 ${c.memoryFacts || 0} ｜ 专题 ${c.activeThreads || 0}`;
    if ($("musePendingBadge")) {
      const pc = Number(c.pendingApprovals || 0);
      $("musePendingBadge").textContent = String(pc);
      $("musePendingBadge").classList.toggle("hidden", pc <= 0);
    }
    const sig = JSON.stringify({
      a: data.approvals || [],
      t: data.tasks || [],
      w: data.watchers || [],
      m: data.memoryFacts || [],
      th: data.threads || [],
    });
    if (!forceRender && sig === state.lastMuseSig) {
      state.hasRunningMuseTask = (data.tasks || []).some((t) => t.status === "queued" || t.status === "running");
      return;
    }
    state.lastMuseSig = sig;

    // 1. 计划审批收件箱
    const appBox = $("museApprovalsList");
    const apps = data.approvals || [];
    if (!apps.length) {
      appBox.innerHTML = '<div class="empty-hint">暂无待审批或近期计划单</div>';
    } else {
      appBox.innerHTML = "";
      apps.slice(0, 15).forEach((p) => {
        const div = document.createElement("div");
        div.className = "admin-item";
        const isPending = p.status === "pending";
        div.innerHTML = `
          <div class="admin-item-main">
            <div class="admin-item-title">#${escapeHtml(p.code)} ${escapeHtml(p.title)} <span class="pill">${escapeHtml(p.status)}</span></div>
            <div class="admin-item-sub">${escapeHtml(p.summary)}</div>
            ${p.result_text ? `<div class="admin-item-sub">结果：${escapeHtml(p.result_text.slice(0, 160))}</div>` : ""}
          </div>
          <div class="btn-group">
            ${isPending ? '<button type="button" class="btn btn-primary btn-sm" data-act="ok">批准执行</button><button type="button" class="btn btn-danger btn-sm" data-act="no">驳回</button>' : ""}
          </div>
        `;
        if (isPending) {
          div.querySelector('[data-act="ok"]').addEventListener("click", async (ev) => {
            if (!confirm(`确定批准并立即执行计划单 #${p.code}「${p.title}」吗？`)) return;
            await withBtnBusy(ev.currentTarget, async () => {
              try {
                const res = await apiPost("/api/muse/approvals/decide", { code: p.code, approve: true });
                toast(res.message || "已执行", res.ok ? "ok" : "err");
                loadMuseOverview(true);
              } catch (err) {
                toast(`审批失败：${err.message}`, "err");
              }
            });
          });
          div.querySelector('[data-act="no"]').addEventListener("click", async (ev) => {
            await withBtnBusy(ev.currentTarget, async () => {
              try {
                const res = await apiPost("/api/muse/approvals/decide", { code: p.code, approve: false, reason: "面板手动驳回" });
                toast(res.message || "已驳回");
                loadMuseOverview(true);
              } catch (err) {
                toast(`操作失败：${err.message}`, "err");
              }
            });
          });
        }
        appBox.appendChild(div);
      });
    }

    // 2. 后台任务列表
    const tBox = $("museTasksList");
    const tasks = data.tasks || [];
    state.hasRunningMuseTask = tasks.some((t) => t.status === "queued" || t.status === "running");
    if (!tasks.length) {
      tBox.innerHTML = '<div class="empty-hint">暂无后台任务记录</div>';
    } else {
      tBox.innerHTML = "";
      tasks.slice(0, 15).forEach((t) => {
        const div = document.createElement("div");
        div.className = "admin-item";
        const active = t.status === "queued" || t.status === "running";
        const lastStep = t.steps && t.steps.length ? t.steps[t.steps.length - 1].text : "";
        const artLinks = (t.artifacts || [])
          .filter((a) => a && a.name)
          .map(
            (a) =>
              `<a class="btn btn-outline btn-sm" href="/api/muse/artifacts/${encodeURIComponent(t.code)}/${encodeURIComponent(a.name)}" download>📎 ${escapeHtml(a.name)}</a>`
          )
          .join("");
        div.innerHTML = `
          <div class="admin-item-main">
            <div class="admin-item-title">#${escapeHtml(t.code)} ${escapeHtml(t.goal)} <span class="pill">${escapeHtml(t.status)}</span></div>
            <div class="admin-item-sub">进度（${(t.steps || []).length}步 · ${fmtTimeShort(t.updated_ts)}）：${escapeHtml(lastStep)}</div>
            ${t.result_text ? `<div class="admin-item-sub">交付预览：${escapeHtml(t.result_text.slice(0, 180))}</div>` : ""}
          </div>
          <div class="btn-group">
            ${artLinks}
            ${active ? '<button type="button" class="btn btn-danger btn-sm" data-act="cancel">取消</button>' : ""}
          </div>
        `;
        if (active) {
          div.querySelector('[data-act="cancel"]').addEventListener("click", async (ev) => {
            if (!confirm(`确定中止后台任务 #${t.code} 吗？`)) return;
            await withBtnBusy(ev.currentTarget, async () => {
              try {
                const res = await apiPost("/api/muse/tasks/cancel", { code: t.code });
                toast(res.message || "已取消", res.ok ? "ok" : "err");
                loadMuseOverview(true);
              } catch (err) {
                toast(`取消失败：${err.message}`, "err");
              }
            });
          });
        }
        tBox.appendChild(div);
      });
    }

    // 3. 持续盯梢哨兵
    const wBox = $("museWatchersList");
    const watchers = data.watchers || [];
    if (!watchers.length) {
      wBox.innerHTML = '<div class="empty-hint">暂无持续盯梢哨兵</div>';
    } else {
      wBox.innerHTML = "";
      watchers.forEach((w) => {
        const div = document.createElement("div");
        div.className = "admin-item";
        div.innerHTML = `
          <div class="admin-item-main">
            <div class="admin-item-title">#${escapeHtml(w.code)} ${escapeHtml(w.label)} <span class="pill">${w.enabled ? "巡检中" : "已暂停"} · 每${w.interval_min}分 · 命中${w.hit_count || 0}次</span></div>
            <div class="admin-item-sub">目标：${escapeHtml(w.target)} ｜ 上次巡检：${fmtTimeShort(w.last_check_ts)}</div>
            ${w.last_snapshot ? `<div class="admin-item-sub">最新快照：${escapeHtml(w.last_snapshot.slice(0, 160))}</div>` : ""}
          </div>
          <div class="btn-group">
            <button type="button" class="btn btn-outline btn-sm" data-act="check">巡检</button>
            <button type="button" class="btn btn-outline btn-sm" data-act="toggle">${w.enabled ? "暂停" : "恢复"}</button>
            <button type="button" class="btn btn-danger btn-sm" data-act="del">删除</button>
          </div>
        `;
        div.querySelector('[data-act="check"]').addEventListener("click", async () => {
          try {
            toast(`正在巡检 #${w.code}...`);
            const res = await apiPost("/api/muse/watchers/check", { code: w.code });
            toast(res.changed ? `#${w.code} 发现新动态！` : `#${w.code} 巡检完成`, res.ok ? "ok" : "err");
            loadMuseOverview(true);
          } catch (err) {
            toast(`巡检失败：${err.message}`, "err");
          }
        });
        div.querySelector('[data-act="toggle"]').addEventListener("click", async () => {
          try {
            const res = await apiPost("/api/muse/watchers/toggle", { code: w.code, enabled: !w.enabled });
            toast(res.message || "已更新");
            loadMuseOverview(true);
          } catch (err) {
            toast(`切换失败：${err.message}`, "err");
          }
        });
        div.querySelector('[data-act="del"]').addEventListener("click", async () => {
          if (!confirm(`确定删除盯梢哨兵 #${w.code}「${w.label}」吗？`)) return;
          try {
            const res = await apiPost("/api/muse/watchers/delete", { code: w.code });
            toast(res.message || "已删除");
            loadMuseOverview(true);
          } catch (err) {
            toast(`删除失败：${err.message}`, "err");
          }
        });
        wBox.appendChild(div);
      });
    }

    // 4. 深度人物记忆档案
    const mBox = $("museMemList");
    const facts = data.memoryFacts || [];
    if (!facts.length) {
      mBox.innerHTML = '<div class="empty-hint">暂无结构化人物记忆</div>';
    } else {
      mBox.innerHTML = "";
      facts.slice(0, 30).forEach((f) => {
        const div = document.createElement("div");
        div.className = "admin-item";
        div.innerHTML = `
          <div class="admin-item-main">
            <div class="admin-item-title">${escapeHtml(f.user_name || f.user_id)} <span class="pill">${escapeHtml(f.category)} · ${escapeHtml(f.source)}</span></div>
            <div class="admin-item-sub">${escapeHtml(f.content)}</div>
          </div>
          <button type="button" class="btn btn-danger btn-sm" data-act="del">删除</button>
        `;
        div.querySelector('[data-act="del"]').addEventListener("click", async () => {
          if (!confirm(`确定删除这条人物记忆吗？\n${f.content}`)) return;
          try {
            await apiPost("/api/muse/memory/delete", { id: f.id });
            toast("已删除记忆条目");
            loadMuseOverview(true);
          } catch (err) {
            toast(`删除失败：${err.message}`, "err");
          }
        });
        mBox.appendChild(div);
      });
    }

    // 5. 多线程专题子会话
    const thBox = $("museThreadsList");
    const threads = data.threads || [];
    if (!threads.length) {
      thBox.innerHTML = '<div class="empty-hint">暂无专题子会话</div>';
    } else {
      thBox.innerHTML = "";
      threads.forEach((th) => {
        const div = document.createElement("div");
        div.className = "admin-item";
        const msgs = Array.isArray(th.messages) ? th.messages : [];
        const lastMsg = msgs.length ? String(msgs[msgs.length - 1].content || "").slice(0, 100) : "";
        div.innerHTML = `
          <div class="admin-item-main">
            <div class="admin-item-title">#${escapeHtml(th.topic)} <span class="pill">${th.active ? "进行中" : "已归档"} · ${Math.floor(msgs.length / 2)} 轮</span></div>
            <div class="admin-item-sub">最近活跃：${fmtTimeShort(th.updated_ts)}${lastMsg ? ` ｜ 最近一条：${escapeHtml(lastMsg)}` : ""}</div>
          </div>
          <button type="button" class="btn btn-danger btn-sm" data-act="del">删除</button>
        `;
        div.querySelector('[data-act="del"]').addEventListener("click", async () => {
          if (!confirm(`确定删除专题子会话 #${th.topic} 及其历史记录吗？`)) return;
          try {
            await apiPost("/api/muse/threads/delete", { id: th.id });
            toast("已删除专题子会话");
            loadMuseOverview(true);
          } catch (err) {
            toast(`删除失败：${err.message}`, "err");
          }
        });
        thBox.appendChild(div);
      });
    }
  } catch (err) {
    toast(`加载 Muse 工作台失败：${err.message}`, "err");
  }
}

function syncMcpTransportUI() {
  const mode = $("mcpTransport")?.value || "http";
  const isStdio = mode === "stdio";
  if ($("wrapMcpUrl")) $("wrapMcpUrl").classList.toggle("hidden", isStdio);
  if ($("wrapMcpAuth")) $("wrapMcpAuth").classList.toggle("hidden", isStdio);
  if ($("wrapMcpCmd")) $("wrapMcpCmd").classList.toggle("hidden", !isStdio);
}

export function initMuseTab({ collectConfig }) {
  if ($("btnRefreshMuse")) {
    $("btnRefreshMuse").addEventListener("click", () => loadMuseOverview(true));
  }

  if ($("btnPreviewBrief")) {
    $("btnPreviewBrief").addEventListener("click", async () => {
      const box = $("museBriefPreview");
      box.className = "test-result";
      box.textContent = "正在生成今日 Muse 个人简报...";
      box.classList.remove("hidden");
      try {
        const res = await apiGet("/api/muse/brief");
        box.className = `test-result ${res.ok ? "ok" : "err"}`;
        box.textContent = res.brief || "无内容";
      } catch (err) {
        box.className = "test-result err";
        box.textContent = `生成失败：${err.message}`;
      }
    });
  }

  if ($("btnSubmitMuseTask")) {
    $("btnSubmitMuseTask").addEventListener("click", () =>
      withBtnBusy($("btnSubmitMuseTask"), async () => {
        const goal = $("museTaskGoal").value.trim();
        if (!goal) {
          toast("请先填写后台任务目标", "err");
          return;
        }
        try {
          const res = await apiPost("/api/muse/tasks/submit", { goal });
          $("museTaskGoal").value = "";
          toast(res.message || "已提交后台任务");
          loadMuseOverview(true);
        } catch (err) {
          toast(`提交失败：${err.message}`, "err");
        }
      })
    );
  }

  if ($("btnCreateMuseWatcher")) {
    $("btnCreateMuseWatcher").addEventListener("click", () =>
      withBtnBusy($("btnCreateMuseWatcher"), async () => {
        const target = $("museWatchTarget").value.trim();
        const intervalMin = parseInt($("museWatchInterval").value, 10) || 120;
        if (!target) {
          toast("请填写要持续盯梢的关键词或网址", "err");
          return;
        }
        try {
          const res = await apiPost("/api/muse/watchers/create", { target, intervalMin });
          $("museWatchTarget").value = "";
          toast(res.message || "已创建盯梢哨兵");
          loadMuseOverview(true);
        } catch (err) {
          toast(`创建失败：${err.message}`, "err");
        }
      })
    );
  }

  if ($("btnSaveMuseMem")) {
    $("btnSaveMuseMem").addEventListener("click", () =>
      withBtnBusy($("btnSaveMuseMem"), async () => {
        const content = $("museMemContent").value.trim();
        if (content.length < 2) {
          toast("请填写至少 2 个字的记忆内容", "err");
          return;
        }
        try {
          const res = await apiPost("/api/muse/memory/save", {
            userId: $("museMemUserId").value.trim(),
            userName: $("museMemUserName").value.trim(),
            category: $("museMemCategory").value,
            content,
          });
          $("museMemContent").value = "";
          toast(res.message || "记忆已保存");
          loadMuseOverview(true);
        } catch (err) {
          toast(`保存失败：${err.message}`, "err");
        }
      })
    );
  }

  if ($("btnTestVoice")) {
    $("btnTestVoice").addEventListener("click", () =>
      withBtnBusy($("btnTestVoice"), async () => {
        const box = $("voiceTestResult");
        const player = $("voicePreviewAudio");
        box.className = "test-result";
        box.textContent = "正在合成测试语音，请稍候...";
        box.classList.remove("hidden");
        player.classList.add("hidden");
        try {
          const cfg = collectConfig();
          const res = await apiPost("/api/test/voice", { voice: cfg.voice });
          box.className = `test-result ${res.ok ? "ok" : "err"}`;
          box.textContent = res.message || "";
          if (res.ok && res.audioFile) {
            player.src = `/api/voice/${encodeURIComponent(res.audioFile)}`;
            player.classList.remove("hidden");
          }
        } catch (err) {
          box.className = "test-result err";
          box.textContent = `测试失败：${err.message}`;
        }
      })
    );
  }

  if ($("mcpTransport")) {
    $("mcpTransport").addEventListener("change", syncMcpTransportUI);
    syncMcpTransportUI();
  }

  if ($("btnTestMcpServer")) {
    $("btnTestMcpServer").addEventListener("click", () =>
      withBtnBusy($("btnTestMcpServer"), async () => {
        const srv = buildDraftMcpServer();
        const box = $("mcpTestResult");
        box.className = "test-result";
        box.textContent = "正在握手 MCP 并发现工具列表...";
        box.classList.remove("hidden");
        try {
          const res = await apiPost("/api/test/mcp", { server: srv });
          box.className = `test-result ${res.ok ? "ok" : "err"}`;
          box.textContent = res.message || "";
        } catch (err) {
          box.className = "test-result err";
          box.textContent = `MCP 测试失败：${err.message}`;
        }
      })
    );
  }

  if ($("btnAddMcpServer")) {
    $("btnAddMcpServer").addEventListener("click", () => {
      const srv = buildDraftMcpServer();
      if (!srv.name) {
        toast("请填写 MCP 服务简称", "err");
        return;
      }
      if (srv.transport === "http" && !srv.url) {
        toast("HTTP 模式请填写 Endpoint URL", "err");
        return;
      }
      if (srv.transport === "stdio" && !srv.command) {
        toast("stdio 模式请填写本地启动命令", "err");
        return;
      }
      const idx = state.mcpServers.findIndex((x) => x.name === srv.name);
      if (idx >= 0) {
        state.mcpServers[idx] = srv;
      } else {
        state.mcpServers.push(srv);
      }
      $("mcpName").value = "";
      $("mcpUrl").value = "";
      $("mcpAuthHeader").value = "";
      $("mcpCommand").value = "";
      $("mcpArgs").value = "";
      setDirty(true);
      renderMcpServers();
      toast(`已加入 MCP 服务「${srv.name}」，请点右上角「保存配置」生效`);
    });
  }
}
