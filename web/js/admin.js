/* 群管与自动化中心（审批 / 周期任务 / 防广告风控 / 群知识库 / 告警 / 表情包 / 备份恢复） */

import {
  state,
  $,
  toast,
  escapeHtml,
  fmtNum,
  splitList,
  splitKeywordList,
  apiGet,
  apiPost,
} from "./core.js";

function syncNewTaskFormUI() {
  const action = $("newTaskAction")?.value || "cleanup";
  const freq = $("newTaskFreq")?.value || "weekly";
  const wrapWeek = $("wrapTaskWeekday");
  const wrapAnn = $("wrapTaskAnnounce");
  $("wrapTaskMonthday")?.classList.toggle("hidden", freq !== "monthly");
  if (wrapWeek) wrapWeek.classList.toggle("hidden", freq !== "weekly");
  if (wrapAnn) wrapAnn.classList.toggle("hidden", action !== "announce");
  document.querySelectorAll(".task-cleanup-only").forEach((el) => {
    el.classList.toggle("hidden", action !== "cleanup");
  });
}

async function decideJoinRequestFromPanel(flag, subType, approve) {
  let reason = "";
  if (!approve) {
    const prompted = window.prompt("可选：填写拒绝理由（留空则直接拒绝；点取消可中止操作）", "未满足入群条件");
    if (prompted === null) return;
    reason = prompted.trim();
  }
  try {
    const res = await apiPost("/api/admin/join-requests/decide", {
      flag,
      sub_type: subType || "add",
      approve,
      reason,
    });
    if (res.ok) {
      toast(res.message || (approve ? "已同意入群" : "已拒绝入群"));
      await loadAdminOverview();
    } else {
      toast(res.message || "审批失败", "err");
    }
  } catch (err) {
    toast(`审批异常：${err.message}`, "err");
  }
}

async function deleteScheduledTask(id) {
  if (!window.confirm(`确认删除周期任务 #${id} 吗？`)) return;
  try {
    const res = await apiPost("/api/admin/tasks/delete", { id });
    toast(res.message || `已删除任务 #${id}`);
    await loadAdminOverview();
  } catch (err) {
    toast(`删除失败：${err.message}`, "err");
  }
}

async function deleteStickerItem(name) {
  if (!window.confirm(`确认删除表情包「${name}」吗？`)) return;
  try {
    const res = await apiPost("/api/stickers/delete", { name });
    toast(res.message || `已删除 ${name}`);
    state.stickerCacheBust = Date.now();
    await loadAdminOverview();
  } catch (err) {
    toast(`删除失败：${err.message}`, "err");
  }
}

export async function loadAdminOverview() {
  if (!$("tab-admin")) return;
  try {
    const data = await apiGet("/api/admin/overview");
    if (!data.ok) return;

    // 1. 顶部统计卡片
    const tu = data.tokenUsage || {};
    $("statTodayCalls").textContent = fmtNum(tu.todayCalls);
    $("statTodayTokens").textContent = fmtNum(tu.todayTotalTokens);
    $("statWeekTokens").textContent = fmtNum(tu.weekTotalTokens);
    const tasks = Array.isArray(data.tasks) ? data.tasks : [];
    $("statTaskCount").textContent = String(tasks.length);

    // 2. 入群审批 & 面板联启告警规则
    const jr = data.joinRules || {};
    $("admMinQQLevel").value = jr.minQQLevel ?? 0;
    if ($("admHideQQPolicy")) $("admHideQQPolicy").value = jr.hideQQLevelPolicy || "ask_owner";
    $("admKeywords").value = Array.isArray(jr.keywords) ? jr.keywords.join(", ") : "";
    $("admAutoApprove").checked = Boolean(jr.enabled);

    const ps = data.panelSettings || {};
    $("admAutoStartAll").checked = ps.autoStartAll !== false;
    $("admDesktopAlert").checked = ps.offlineDesktopAlert !== false;
    $("admWebhookUrl").value = ps.offlineWebhookUrl || "";

    // 2.5 群内防广告风控配置
    const gc = data.guardConfig || {};
    if ($("guardEnabled")) {
      $("guardEnabled").checked = gc.enabled !== false;
      $("guardAutoRecall").checked = gc.autoRecall !== false;
      $("guardBlockQr").checked = gc.blockQrCodeImage !== false;
      $("guardNotifyOwner").checked = gc.notifyOwner !== false;
      $("guardMuteMinutes").value = gc.muteMinutes ?? 10;
      $("guardLinkMaxLv").value = gc.blockLinksMaxLevel ?? 2;
      $("guardBannedKeywords").value = Array.isArray(gc.bannedKeywords) ? gc.bannedKeywords.join(", ") : "";
      $("guardSafeDomains").value = Array.isArray(gc.safeDomains) ? gc.safeDomains.join(", ") : "";
    }

    // 2.6 群知识库 & 阴阳师 FAQ 列表
    const faqList = $("admFaqList");
    const faqs = Array.isArray(data.faqEntries) ? data.faqEntries : [];
    state.faqEntries = faqs;
    if (faqList) {
      if (!faqs.length) {
        faqList.innerHTML = '<div class="empty-hint">暂无知识库条目，可在下方新增</div>';
      } else {
        faqList.innerHTML = faqs
          .map(
            (f) => `
            <div class="faq-card">
              <div class="faq-head">
                <div class="admin-row-title">
                  <span class="faq-tag">${escapeHtml(f.category || "群知识")}</span>
                  #${escapeHtml(f.id)} ${escapeHtml(f.title || "")}
                </div>
                <div class="btn-group">
                  <button type="button" class="btn btn-outline btn-sm" data-edit-faq="${escapeHtml(f.id)}">编辑</button>
                  <button type="button" class="btn btn-danger btn-sm" data-del-faq="${escapeHtml(f.id)}">删除</button>
                </div>
              </div>
              <div class="faq-kws">关键词：${escapeHtml((f.keywords || []).join(" / ") || "（无）")}</div>
              <div class="faq-ans">${escapeHtml(f.answer || "")}</div>
            </div>
          `
          )
          .join("");
        faqList.querySelectorAll("button[data-edit-faq]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const item = (state.faqEntries || []).find((x) => Number(x.id) === Number(btn.dataset.editFaq));
            if (!item) return;
            $("faqEditId").value = String(item.id);
            $("faqCategory").value = item.category || "阴阳师FAQ";
            $("faqTitle").value = item.title || "";
            $("faqKeywords").value = (item.keywords || []).join(", ");
            $("faqAnswer").value = item.answer || "";
            $("faqFormTitle").textContent = `正在编辑条目 #${item.id}`;
            $("faqTitle").focus();
          });
        });
        faqList.querySelectorAll("button[data-del-faq]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const id = Number(btn.dataset.delFaq);
            if (!window.confirm(`确认删除知识库条目 #${id} 吗？`)) return;
            try {
              const res = await apiPost("/api/admin/faq/delete", { id });
              toast(res.message || `已删除条目 #${id}`);
              await loadAdminOverview();
            } catch (err) {
              toast(`删除失败：${err.message}`, "err");
            }
          });
        });
      }
    }

    // 3. 待审批入群申请
    const pendingEl = $("admPendingList");
    const pending = Array.isArray(data.pendingRequests) ? data.pendingRequests : [];
    if (!pending.length) {
      pendingEl.innerHTML = '<div class="empty-hint">当前没有待处理的入群申请</div>';
    } else {
      pendingEl.innerHTML = pending
        .map((p) => {
          const lvText = p.isHideQQLevel
            ? "QQ等级隐藏"
            : p.qqLevel != null
              ? `QQ ${p.qqLevel} 级`
              : "等级未知";
          return `
            <div class="admin-row">
              <div class="admin-row-main">
                <div class="admin-row-title">${escapeHtml(p.nick || "新朋友")} <span class="muted">(${escapeHtml(p.user_id)}) · ${escapeHtml(lvText)}</span></div>
                <div class="admin-row-sub">验证消息：${escapeHtml(p.comment || "（无）")}</div>
              </div>
              <div class="btn-group">
                <button type="button" class="btn btn-primary btn-sm" data-decide-flag="${escapeHtml(p.flag)}" data-decide-sub="${escapeHtml(p.sub_type || "add")}" data-decide-ok="1">同意</button>
                <button type="button" class="btn btn-danger btn-sm" data-decide-flag="${escapeHtml(p.flag)}" data-decide-sub="${escapeHtml(p.sub_type || "add")}" data-decide-ok="0">拒绝</button>
              </div>
            </div>
          `;
        })
        .join("");
      pendingEl.querySelectorAll("button[data-decide-flag]").forEach((btn) => {
        btn.addEventListener("click", () =>
          decideJoinRequestFromPanel(
            btn.dataset.decideFlag,
            btn.dataset.decideSub,
            btn.dataset.decideOk === "1"
          )
        );
      });
    }

    // 4. 周期群管任务列表
    const taskEl = $("admTaskList");
    if (!tasks.length) {
      taskEl.innerHTML = '<div class="empty-hint">暂无周期任务，可在下方添加</div>';
    } else {
      taskEl.innerHTML = tasks
        .map(
          (t) => `
          <div class="admin-row">
            <div class="admin-row-main">
              <div class="admin-row-title">#${escapeHtml(t.id)} · ${escapeHtml(t.scheduleLabel || "")}</div>
              <div class="admin-row-sub">${escapeHtml(t.desc || "")}${t.last_run_date ? ` · 上次执行：${escapeHtml(t.last_run_date)}` : ""}</div>
            </div>
            <button type="button" class="btn btn-danger btn-sm" data-del-task="${escapeHtml(t.id)}">删除</button>
          </div>
        `
        )
        .join("");
      taskEl.querySelectorAll("button[data-del-task]").forEach((btn) => {
        btn.addEventListener("click", () => deleteScheduledTask(Number(btn.dataset.delTask)));
      });
    }

    // 5. 专属表情包网格
    const stGrid = $("admStickerGrid");
    const stickers = Array.isArray(data.stickers) ? data.stickers : [];
    if (!stickers.length) {
      stGrid.innerHTML = '<div class="empty-hint">表情包库为空，点击右上角上传图片即可</div>';
    } else {
      stGrid.innerHTML = stickers
        .map(
          (s) => `
          <div class="sticker-card">
            <img src="${escapeHtml(s.url)}?v=${state.stickerCacheBust}" alt="${escapeHtml(s.name)}" loading="lazy" />
            <div class="sticker-name" title="${escapeHtml(s.name)}">${escapeHtml(s.name)}</div>
            <button type="button" class="sticker-del" title="删除表情包" data-del-sticker="${escapeHtml(s.name)}">×</button>
          </div>
        `
        )
        .join("");
      stGrid.querySelectorAll("button[data-del-sticker]").forEach((btn) => {
        btn.addEventListener("click", () => deleteStickerItem(btn.dataset.delSticker));
      });
    }

    // 6. 群管审计日志
    const auditEl = $("admAuditList");
    const audits = Array.isArray(data.auditLogs) ? data.auditLogs : [];
    if (!audits.length) {
      auditEl.innerHTML = '<div class="empty-hint">暂无群管操作记录</div>';
    } else {
      auditEl.innerHTML = audits
        .map((a) => {
          const tsStr = a.ts
            ? new Date(Number(a.ts) * 1000).toLocaleString("zh-CN", { hour12: false })
            : String(a.time || "");
          const okBadge = a.ok === false ? '<span class="badge-err">拒绝/失败</span>' : '<span class="badge-ok">成功</span>';
          const opText = a.operator ? `[${escapeHtml(a.operator)}] ` : "";
          return `
            <div class="audit-row">
              <span class="audit-time">${escapeHtml(tsStr)}</span>
              ${okBadge}
              <span class="audit-act">${escapeHtml(a.action || "")}</span>
              <span class="audit-detail">${opText}${escapeHtml(a.detail || "")}</span>
            </div>
          `;
        })
        .join("");
    }
  } catch (err) {
    toast(`加载群管中心失败：${err.message}`, "err");
  }
}

function collectNewTaskBody() {
  const timeVal = ($("newTaskTime")?.value || "23:59").split(":");
  return {
    action: $("newTaskAction")?.value || "cleanup",
    freq: $("newTaskFreq")?.value || "weekly",
    monthday: $("newTaskMonthday")?.valueAsNumber,
    weekday: Number($("newTaskWeekday")?.value ?? 6),
    hour: Number(timeVal[0] || 23),
    minute: Number(timeVal[1] || 59),
    exactLevel: $("newTaskExactLv")?.value ?? "",
    minDays: $("newTaskMinDays")?.value ?? "",
    text: $("newTaskText")?.value?.trim() || "",
  };
}

export async function loadMemberSummary() {
  const box = $("admMemberSummary");
  if (!box) return;
  try {
    const res = await apiGet("/api/admin/members/summary");
    if (!res.ok) {
      box.innerHTML = `<div class="empty-hint">${escapeHtml(res.message || "暂无法拉取实时成员分布")}</div>`;
      return;
    }
    const topStr =
      Array.isArray(res.top5) && res.top5.length
        ? res.top5.map((x, i) => `${i + 1}. ${x.name}(LV${x.level})`).join(" · ")
        : "暂无";
    box.innerHTML = `
      <div class="tier-chips">
        <span class="tier-chip">总人数：${escapeHtml(res.total)} 人（管理 ${escapeHtml(res.admins)}）</span>
        <span class="tier-chip warn">LV0：${escapeHtml(res.lv0)} 人</span>
        <span class="tier-chip">LV1：${escapeHtml(res.lv1)} 人</span>
        <span class="tier-chip">LV2：${escapeHtml(res.lv2)} 人</span>
        <span class="tier-chip">LV3~5：${escapeHtml(res.lv3_5)} 人</span>
        <span class="tier-chip">LV6~9：${escapeHtml(res.lv6_9)} 人</span>
        <span class="tier-chip">LV10+：${escapeHtml(res.lv10p)} 人</span>
        <span class="tier-chip warn">30天未发言：${escapeHtml(res.inactive30)} 人</span>
      </div>
      <div class="tier-top5">等级前 5：${escapeHtml(topStr)}</div>
    `;
  } catch (err) {
    box.innerHTML = `<div class="empty-hint">拉取成员分布异常：${escapeHtml(err.message)}</div>`;
  }
}

async function uploadStickerFiles(fileList) {
  const files = Array.from(fileList || []).filter((f) => f && f.type && f.type.startsWith("image/"));
  if (!files.length) {
    toast("请选择有效的图片或 GIF 文件", "err");
    return;
  }
  let okCount = 0;
  for (const file of files) {
    if (file.size > 5 * 1024 * 1024) {
      toast(`${file.name} 超过 5MB，已跳过`, "err");
      continue;
    }
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = reject;
      reader.readAsDataURL(file);
    });
    try {
      await apiPost("/api/stickers/upload", { filename: file.name, dataUrl });
      okCount += 1;
    } catch (err) {
      toast(`上传 ${file.name} 失败：${err.message}`, "err");
    }
  }
  if (okCount > 0) {
    toast(`已上传 ${okCount} 张穹表情包！`);
    state.stickerCacheBust = Date.now();
    await loadAdminOverview();
  }
}

function resetFaqForm() {
  if (!$("faqEditId")) return;
  $("faqEditId").value = "";
  $("faqCategory").value = "阴阳师FAQ";
  $("faqTitle").value = "";
  $("faqKeywords").value = "";
  $("faqAnswer").value = "";
  $("faqFormTitle").textContent = "新增 / 编辑知识库条目";
}

export function initAdminTab() {
  if ($("newTaskAction")) $("newTaskAction").addEventListener("change", syncNewTaskFormUI);
  if ($("newTaskFreq")) $("newTaskFreq").addEventListener("change", syncNewTaskFormUI);
  syncNewTaskFormUI();

  if ($("btnRefreshAdmin")) {
    $("btnRefreshAdmin").addEventListener("click", async () => {
      await loadAdminOverview();
      await loadMemberSummary();
      toast("已刷新群管中心数据");
    });
  }

  if ($("btnLoadMembers")) {
    $("btnLoadMembers").addEventListener("click", async () => {
      await loadMemberSummary();
      toast("已刷新实时成员分布");
    });
  }

  if ($("btnExportBackup")) {
    $("btnExportBackup").addEventListener("click", async () => {
      try {
        const res = await apiGet("/api/admin/backup");
        if (!res.ok || !res.backup) throw new Error(res.message || "导出失败");
        const blob = new Blob([JSON.stringify(res.backup, null, 2)], { type: "application/json;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        const day = new Date().toISOString().slice(0, 10).replace(/-/g, "");
        a.href = url;
        a.download = `sora-admin-backup-${day}.json`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        toast("已导出群管规则、周期任务与 FAQ 备份文件！");
      } catch (err) {
        toast(`导出失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnImportBackup") && $("admBackupFile")) {
    $("btnImportBackup").addEventListener("click", () => $("admBackupFile").click());
    $("admBackupFile").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        const text = await file.text();
        const parsed = JSON.parse(text);
        if (!window.confirm("确认用该备份文件恢复群管审批规则、防广告配置、周期任务与知识库吗？")) return;
        const res = await apiPost("/api/admin/restore", { backup: parsed });
        toast(res.message || "备份已恢复！");
        await loadAdminOverview();
      } catch (err) {
        toast(`导入恢复失败：${err.message}`, "err");
      } finally {
        e.target.value = "";
      }
    });
  }

  if ($("btnSaveAdminRules")) {
    $("btnSaveAdminRules").addEventListener("click", async () => {
      try {
        const payload = {
          minQQLevel: Math.max(0, Number($("admMinQQLevel").value || 0)),
          hideQQLevelPolicy: $("admHideQQPolicy")?.value || "ask_owner",
          autoApprove: $("admAutoApprove").checked,
          keywords: splitKeywordList($("admKeywords").value),
          panelSettings: {
            autoStartAll: $("admAutoStartAll").checked,
            offlineDesktopAlert: $("admDesktopAlert").checked,
            offlineWebhookUrl: $("admWebhookUrl").value.trim(),
          },
        };
        const res = await apiPost("/api/admin/rules", payload);
        toast(res.message || "群管规则已保存");
        await loadAdminOverview();
      } catch (err) {
        toast(`保存失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnTestAlert")) {
    $("btnTestAlert").addEventListener("click", async () => {
      try {
        const res = await apiPost("/api/admin/test-alert", {
          panelSettings: {
            offlineDesktopAlert: $("admDesktopAlert").checked,
            offlineWebhookUrl: $("admWebhookUrl").value.trim(),
          },
        });
        toast(res.message || "已触发掉线提醒测试", res.ok ? "ok" : "err");
      } catch (err) {
        toast(`测试失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnPreviewTask")) {
    $("btnPreviewTask").addEventListener("click", async () => {
      const box = $("taskPreviewResult");
      box.className = "test-result";
      box.textContent = "正在拉取群成员列表计算命中预览（不会踢出任何人）...";
      box.classList.remove("hidden");
      try {
        const res = await apiPost("/api/admin/tasks/preview", collectNewTaskBody());
        box.className = `test-result ${res.ok ? "ok" : "err"}`;
        if (res.ok && Array.isArray(res.sample) && res.sample.length) {
          const names = res.sample.map((m) => `${m.name}(LV${m.level}, ${m.days}天未发言)`).join("、");
          box.textContent = `${res.message}\n示例名单：${names}${res.count > res.sample.length ? " 等..." : ""}`;
        } else {
          box.textContent = res.message || "预览完成";
        }
      } catch (err) {
        box.className = "test-result err";
        box.textContent = `预览异常：${err.message}`;
      }
    });
  }

  if ($("btnCreateTask")) {
    $("btnCreateTask").addEventListener("click", async () => {
      const body = collectNewTaskBody();
      if (body.action === "announce" && !body.text) {
        toast("请填写定时播报内容", "err");
        return;
      }
      try {
        const res = await apiPost("/api/admin/tasks/create", body);
        toast(res.message || "周期任务已创建");
        await loadAdminOverview();
      } catch (err) {
        toast(`创建失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnUploadSticker") && $("admStickerFile")) {
    $("btnUploadSticker").addEventListener("click", () => $("admStickerFile").click());
    $("admStickerFile").addEventListener("change", async (e) => {
      try {
        await uploadStickerFiles(e.target.files);
      } finally {
        e.target.value = "";
      }
    });
  }

  if ($("stickerDropzone")) {
    const dz = $("stickerDropzone");
    dz.addEventListener("click", () => $("admStickerFile")?.click());
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", async (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      await uploadStickerFiles(e.dataTransfer?.files);
    });
  }

  if ($("btnSaveGuard")) {
    $("btnSaveGuard").addEventListener("click", async () => {
      try {
        const res = await apiPost("/api/admin/guard/save", {
          enabled: $("guardEnabled").checked,
          autoRecall: $("guardAutoRecall").checked,
          blockQrCodeImage: $("guardBlockQr").checked,
          notifyOwner: $("guardNotifyOwner").checked,
          muteMinutes: Math.max(0, Number($("guardMuteMinutes").value || 0)),
          blockLinksMaxLevel: Number($("guardLinkMaxLv").value ?? 2),
          bannedKeywords: splitList($("guardBannedKeywords").value),
          safeDomains: splitList($("guardSafeDomains").value),
        });
        toast(res.message || "防广告规则已保存");
        await loadAdminOverview();
      } catch (err) {
        toast(`保存失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnTestGuard")) {
    $("btnTestGuard").addEventListener("click", async () => {
      const text = $("guardTestText").value.trim();
      const lv = Number($("guardTestLv").value || 0);
      const box = $("guardTestResult");
      if (!text) {
        toast("请先输入测试消息内容", "err");
        return;
      }
      try {
        const res = await apiPost("/api/admin/guard/test", { text, memberLevel: lv });
        box.className = `test-result ${res.hit ? "err" : "ok"}`;
        box.textContent = res.message || "";
        box.classList.remove("hidden");
      } catch (err) {
        box.className = "test-result err";
        box.textContent = `测试失败：${err.message}`;
        box.classList.remove("hidden");
      }
    });
  }

  if ($("btnResetFaqForm")) {
    $("btnResetFaqForm").addEventListener("click", resetFaqForm);
  }

  if ($("btnSaveFaq")) {
    $("btnSaveFaq").addEventListener("click", async () => {
      const title = $("faqTitle").value.trim();
      const answer = $("faqAnswer").value.trim();
      if (!title || !answer) {
        toast("请填写条目标题和准确参考答案", "err");
        return;
      }
      try {
        const res = await apiPost("/api/admin/faq/save", {
          id: $("faqEditId").value || null,
          category: $("faqCategory").value.trim() || "群知识",
          title,
          keywords: splitKeywordList($("faqKeywords").value),
          answer,
        });
        toast(res.message || "知识库条目已保存");
        resetFaqForm();
        await loadAdminOverview();
      } catch (err) {
        toast(`保存失败：${err.message}`, "err");
      }
    });
  }

  if ($("btnSearchFaq")) {
    $("btnSearchFaq").addEventListener("click", async () => {
      const q = $("faqSearchInput").value.trim();
      const box = $("faqSearchResult");
      if (!q) {
        toast("请输入要测试检索的问题", "err");
        return;
      }
      try {
        const res = await apiPost("/api/admin/faq/search", { query: q });
        const hits = Array.isArray(res.hits) ? res.hits : [];
        box.className = `test-result ${hits.length ? "ok" : "err"}`;
        if (!hits.length) {
          box.textContent = "未命中任何知识库条目（普通闲聊不会注入额外上下文，节省 Token）。";
        } else {
          box.textContent =
            `命中 ${hits.length} 条知识库条目：\n` +
            hits.map((h, i) => `${i + 1}. [${h.category}] ${h.title}`).join("\n");
        }
        box.classList.remove("hidden");
      } catch (err) {
        box.className = "test-result err";
        box.textContent = `检索失败：${err.message}`;
        box.classList.remove("hidden");
      }
    });
  }
}
