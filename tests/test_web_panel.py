"""可视化 Web 设置面板 API 与静态资源自动化测试。"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config
import web_panel


@pytest.fixture
def panel_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import group_admin
    import group_guard
    import knowledge_base
    import muse_store
    import scheduled_tasks
    import token_usage
    import tool_registry

    cfg_file = tmp_path / "qq-channel.config.json"
    ctrl_file = tmp_path / "bot-control.json"
    groups_file = tmp_path / "groups.json"
    groups_file.write_text(json.dumps({"123456": {"name": "测试群", "seen_at": 1}}), encoding="utf-8")

    monkeypatch.setattr(web_panel, "CONTROL_PATH", ctrl_file)
    monkeypatch.setattr(web_panel, "GROUPS_PATH", groups_file)
    monkeypatch.setattr(web_panel, "PANEL_SETTINGS_PATH", tmp_path / "panel-settings.json")
    monkeypatch.setattr(muse_store, "DB_PATH", tmp_path / "muse.db")
    monkeypatch.setattr(group_admin, "ADMIN_CFG_PATH", tmp_path / "group-admin-config.json")
    monkeypatch.setattr(group_guard, "GUARD_CFG_PATH", tmp_path / "group-guard-config.json")
    monkeypatch.setattr(knowledge_base, "FAQ_PATH", tmp_path / "group-faq.json")
    monkeypatch.setattr(scheduled_tasks, "TASKS_PATH", tmp_path / "scheduled-tasks.json")
    monkeypatch.setattr(tool_registry, "AUDIT_PATH", tmp_path / "admin-audit.jsonl")
    monkeypatch.setattr(token_usage, "LOG_PATH", tmp_path / "token-usage.jsonl")
    group_guard._CFG_CACHE = (-1.0, {})
    bot_config.invalidate_caches()

    proto_mgr = web_panel.ProtocolEngineManager(engine_dir=tmp_path / "napcat_isolated", webui_port=16099)
    proto_mgr._ob_http_port = 13000
    server = web_panel.create_server("127.0.0.1", 0, config_file=cfg_file, protocol_manager=proto_mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}", cfg_file, ctrl_file
    server.shutdown()
    server.server_close()


def test_static_pages_served(panel_server):
    base, _, _ = panel_server
    r_html = requests.get(f"{base}/", timeout=5)
    assert r_html.status_code == 200
    assert "春日野穹" in r_html.text

    r_css = requests.get(f"{base}/assets/style.css", timeout=5)
    assert r_css.status_code == 200 and "text/css" in r_css.headers["Content-Type"]

    r_js = requests.get(f"{base}/assets/app.js", timeout=5)
    assert r_js.status_code == 200 and "saveAll" in r_js.text
    assert "application/javascript" in r_js.headers["Content-Type"]

    for sub_js in ("js/core.js", "js/admin.js", "js/muse.js"):
        r_sub = requests.get(f"{base}/assets/{sub_js}", timeout=5)
        assert r_sub.status_code == 200 and "application/javascript" in r_sub.headers["Content-Type"]

    # 阻止路径穿越
    r_bad = requests.get(f"{base}/assets/..%2Fscripts%2Fweb_panel.py", timeout=5)
    assert r_bad.status_code in (403, 404)


def test_config_read_write_and_pause_switch(panel_server):
    base, cfg_file, ctrl_file = panel_server

    r1 = requests.get(f"{base}/api/config", timeout=5)
    assert r1.status_code == 200
    payload = r1.json()
    assert payload["configExists"] is False
    assert "123456" in payload["discoveredGroups"]
    assert any(p["dir"] == "persona" for p in payload["personaDirs"])

    cfg = payload["config"]
    cfg["protocol"] = "onebot"
    cfg["groupId"] = "123456"
    cfg["ownerUserId"] = "987654"
    cfg["llm"]["apiKey"] = "sk-test-123"
    cfg["proactive"] = True

    r_save = requests.post(f"{base}/api/config", json={"config": cfg, "pause": True}, timeout=5)
    assert r_save.status_code == 200 and r_save.json()["ok"] is True
    assert cfg_file.exists()

    saved = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved["groupId"] == "123456"
    assert saved["ownerUserId"] == "987654"
    assert saved["llm"]["apiKey"] == "sk-test-123"
    assert saved["proactive"] is True

    ctrl = json.loads(ctrl_file.read_text(encoding="utf-8"))
    assert ctrl["pause"] is True

    # 校验非法 protocol 被拒绝
    bad = dict(cfg)
    bad["protocol"] = "invalid_proto"
    r_bad = requests.post(f"{base}/api/config", json={"config": bad}, timeout=5)
    assert r_bad.status_code == 400


def test_persona_get_and_save_isolated(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, _, _ = panel_server

    # 读取默认春日野穹人设
    r_get = requests.get(f"{base}/api/persona", params={"dir": "persona"}, timeout=5)
    assert r_get.status_code == 200
    data = r_get.json()
    assert data["profile"]["botName"] == "穹"
    assert "春日野穹" in data["personaTxt"]

    # 阻止目录穿越到项目外以及写入非 persona/ 代码/日志目录
    r_bad = requests.get(f"{base}/api/persona", params={"dir": "../../etc"}, timeout=5)
    assert r_bad.status_code == 400
    r_bad2 = requests.post(f"{base}/api/persona", json={"dir": "scripts", "personaTxt": "x"}, timeout=5)
    assert r_bad2.status_code == 400

    # 保存测试人设目录（隔离到 tmp_path，不污染真实仓库目录）
    iso_root = tmp_path / "persona_root"
    iso_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(web_panel, "PERSONA_ROOT", iso_root)
    tmp_persona_abs = iso_root / "_test_persona_panel"
    r_save = requests.post(
        f"{base}/api/persona",
        json={
            "dir": str(tmp_persona_abs),
            "profile": {"botName": "测试穹", "fullName": "春日野穹测试"},
            "personaTxt": "测试人设正文",
            "loreTxt": "测试背景设定",
        },
        timeout=5,
    )
    assert r_save.status_code == 200 and r_save.json()["ok"] is True
    assert (tmp_persona_abs / "persona.txt").read_text(encoding="utf-8") == "测试人设正文"
    assert json.loads((tmp_persona_abs / "profile.json").read_text(encoding="utf-8"))["botName"] == "测试穹"


def test_connectivity_validation_and_bot_status(panel_server):
    base, _, _ = panel_server
    r_llm = requests.post(f"{base}/api/test/llm", json={"llm": {"apiUrl": "", "apiKey": ""}}, timeout=5)
    assert r_llm.status_code == 200 and r_llm.json()["ok"] is False

    r_ob = requests.post(f"{base}/api/test/onebot", json={"onebot": {"wsUrl": "", "httpUrl": ""}}, timeout=5)
    assert r_ob.status_code == 200 and r_ob.json()["ok"] is False

    r_st = requests.get(f"{base}/api/bot/status", timeout=5)
    assert r_st.status_code == 200 and r_st.json()["running"] is False

    r_pe = requests.get(f"{base}/api/protocol-engine/status", timeout=5)
    assert r_pe.status_code == 200 and "installed" in r_pe.json() and r_pe.json()["running"] is False

    r_qr = requests.get(f"{base}/api/protocol-engine/qrcode", timeout=5)
    assert r_qr.status_code == 200 and "ok" in r_qr.json()


def test_admin_overview_rules_tasks_and_stickers(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import base64
    import io
    from PIL import Image
    import group_admin
    import scheduled_tasks
    import tool_registry
    import token_usage

    base, cfg_file, _ = panel_server
    monkeypatch.setattr(group_admin, "ADMIN_CFG_PATH", tmp_path / "group-admin-config.json")
    monkeypatch.setattr(scheduled_tasks, "TASKS_PATH", tmp_path / "scheduled-tasks.json")
    monkeypatch.setattr(tool_registry, "AUDIT_PATH", tmp_path / "admin-audit.jsonl")
    monkeypatch.setattr(token_usage, "LOG_PATH", tmp_path / "token-usage.jsonl")
    monkeypatch.setattr(web_panel, "PANEL_SETTINGS_PATH", tmp_path / "panel-settings.json")
    monkeypatch.setattr(web_panel, "STICKER_DIR", tmp_path / "stickers")

    # 先写入一个带主群号的配置
    cfg_file.write_text(json.dumps({"protocol": "onebot", "groupId": "100860001", "ownerUserId": "100010001"}), encoding="utf-8")

    # 1. 更新入群审批与联启告警规则
    r_rules = requests.post(
        f"{base}/api/admin/rules",
        json={
            "groupId": "100860001",
            "minQQLevel": 45,
            "autoApprove": True,
            "keywords": ["阴阳师"],
            "panelSettings": {
                "autoStartAll": True,
                "offlineDesktopAlert": False,
                "offlineWebhookUrl": "https://example.com/hook",
            },
        },
        timeout=5,
    )
    assert r_rules.status_code == 200 and r_rules.json()["ok"] is True
    assert r_rules.json()["joinRules"]["minQQLevel"] == 45
    assert r_rules.json()["panelSettings"]["offlineWebhookUrl"] == "https://example.com/hook"

    # 2. 新增周期群管任务并检查总览接口
    r_task = requests.post(
        f"{base}/api/admin/tasks/create",
        json={
            "groupId": "100860001",
            "action": "cleanup",
            "freq": "weekly",
            "weekday": 6,
            "hour": 23,
            "minute": 59,
            "exactLevel": 0,
        },
        timeout=5,
    )
    assert r_task.status_code == 200 and r_task.json()["ok"] is True
    tid = r_task.json()["task"]["id"]

    # 3. 上传并访问专属表情包，再删除
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (240, 220, 230)).save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    r_up = requests.post(
        f"{base}/api/stickers/upload",
        json={"filename": "cute_test.png", "dataUrl": data_url},
        timeout=5,
    )
    assert r_up.status_code == 200 and r_up.json()["ok"] is True
    st_name = r_up.json()["name"]
    assert st_name.startswith("sora-") and st_name.endswith(".jpg")

    r_img = requests.get(f"{base}/api/stickers/{st_name}", timeout=5)
    assert r_img.status_code == 200 and len(r_img.content) > 100

    # 4. 读取 /api/admin/overview 汇总校验
    r_ov = requests.get(f"{base}/api/admin/overview", timeout=5)
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["ok"] is True
    assert ov["joinRules"]["minQQLevel"] == 45
    assert any(t["id"] == tid for t in ov["tasks"])
    assert any(s["name"] == st_name for s in ov["stickers"])
    assert len(ov["auditLogs"]) >= 2

    # 5. 删除任务与表情包
    assert requests.post(f"{base}/api/admin/tasks/delete", json={"id": tid}, timeout=5).json()["ok"] is True
    assert requests.post(f"{base}/api/stickers/delete", json={"name": st_name}, timeout=5).json()["ok"] is True
    ov2 = requests.get(f"{base}/api/admin/overview", timeout=5).json()
    assert not any(t["id"] == tid for t in ov2["tasks"])
    assert not any(s["name"] == st_name for s in ov2["stickers"])


def test_panel_guard_faq_and_hide_policy_apis(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import group_admin
    import group_guard
    import knowledge_base
    import tool_registry

    base, cfg_file, _ = panel_server
    monkeypatch.setattr(group_admin, "ADMIN_CFG_PATH", tmp_path / "group-admin-config.json")
    monkeypatch.setattr(group_guard, "GUARD_CFG_PATH", tmp_path / "guard-config.json")
    monkeypatch.setattr(knowledge_base, "FAQ_PATH", tmp_path / "group-faq.json")
    monkeypatch.setattr(tool_registry, "AUDIT_PATH", tmp_path / "admin-audit.jsonl")

    cfg_file.write_text(json.dumps({"protocol": "onebot", "groupId": "100860001", "ownerUserId": "100010001"}), encoding="utf-8")

    # 1. 保存隐藏等级策略
    r_hp = requests.post(
        f"{base}/api/admin/rules",
        json={"groupId": "100860001", "minQQLevel": 45, "hideQQLevelPolicy": "auto_reject"},
        timeout=5,
    )
    assert r_hp.status_code == 200 and r_hp.json()["joinRules"]["hideQQLevelPolicy"] == "auto_reject"

    # 2. 保存与测试防广告风控
    r_gs = requests.post(
        f"{base}/api/admin/guard/save",
        json={
            "groupId": "100860001",
            "enabled": True,
            "autoRecall": True,
            "muteMinutes": 15,
            "blockLinksMaxLevel": 2,
            "blockQrCodeImage": True,
            "bannedKeywords": ["兼职刷单", "测试违禁词"],
            "safeDomains": ["bilibili.com"],
        },
        timeout=5,
    )
    assert r_gs.status_code == 200 and r_gs.json()["guardConfig"]["muteMinutes"] == 15

    r_gt1 = requests.post(f"{base}/api/admin/guard/test", json={"text": "测试违禁词来啦", "memberLevel": 5}, timeout=5).json()
    assert r_gt1["hit"] is True
    r_gt2 = requests.post(f"{base}/api/admin/guard/test", json={"text": "看看 https://www.bilibili.com/video/BV1", "memberLevel": 0}, timeout=5).json()
    assert r_gt2["hit"] is False

    # 3. 知识库 FAQ 增改查删
    r_add = requests.post(
        f"{base}/api/admin/faq/save",
        json={"category": "道馆攻略", "title": "寮道馆开馆时间", "keywords": ["道馆", "开馆"], "answer": "本寮每晚 19:30 准时开道馆。"},
        timeout=5,
    ).json()
    assert r_add["ok"] is True
    eid = r_add["entry"]["id"]

    r_srch = requests.post(f"{base}/api/admin/faq/search", json={"query": "咱们寮道馆几点开馆"}, timeout=5).json()
    assert r_srch["ok"] is True and any(h["id"] == eid for h in r_srch["hits"])

    ov = requests.get(f"{base}/api/admin/overview", timeout=5).json()
    assert ov["guardConfig"]["muteMinutes"] == 15
    assert any(f["id"] == eid for f in ov["faqEntries"])

    r_del = requests.post(f"{base}/api/admin/faq/delete", json={"id": eid}, timeout=5).json()
    assert r_del["ok"] is True


def test_backup_restore_and_frontend_dom_id_integrity(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import re
    import group_admin
    import group_guard
    import knowledge_base
    import scheduled_tasks
    import tool_registry

    base, cfg_file, _ = panel_server
    monkeypatch.setattr(group_admin, "ADMIN_CFG_PATH", tmp_path / "group-admin-config.json")
    monkeypatch.setattr(group_guard, "GUARD_CFG_PATH", tmp_path / "guard-config.json")
    monkeypatch.setattr(knowledge_base, "FAQ_PATH", tmp_path / "group-faq.json")
    monkeypatch.setattr(scheduled_tasks, "TASKS_PATH", tmp_path / "scheduled-tasks.json")
    monkeypatch.setattr(tool_registry, "AUDIT_PATH", tmp_path / "admin-audit.jsonl")
    monkeypatch.setattr(web_panel, "PANEL_SETTINGS_PATH", tmp_path / "panel-settings.json")

    cfg_file.write_text(json.dumps({"protocol": "onebot", "groupId": "100860001", "llm": {"apiKey": "sk-secret-must-not-export"}}), encoding="utf-8")
    group_admin.set_min_qq_level("100860001", 55)
    group_guard.save_guard_config("100860001", {"muteMinutes": 25})

    # 1. 导出备份不含 API Key
    r_bk = requests.get(f"{base}/api/admin/backup", timeout=5)
    assert r_bk.status_code == 200
    assert "sk-secret-must-not-export" not in r_bk.text
    bundle = r_bk.json()["backup"]
    assert bundle["joinRules"]["minQQLevel"] == 55
    assert bundle["guardConfig"]["muteMinutes"] == 25

    # 2. 改乱后通过 /api/admin/restore 完整还原
    group_admin.set_min_qq_level("100860001", 0)
    group_guard.save_guard_config("100860001", {"muteMinutes": 1})
    r_rs = requests.post(f"{base}/api/admin/restore", json={"backup": bundle}, timeout=5)
    assert r_rs.status_code == 200 and r_rs.json()["ok"] is True
    assert group_admin.get_auto_approve("100860001")["minQQLevel"] == 55
    assert group_guard.get_guard_config("100860001")["muteMinutes"] == 25

    # 3. 静态一致性校验：web/ 下全部 JS 模块中所有 $("...") 引用的元素 ID 均存在于 web/index.html
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    html_ids = set(re.findall(r'id="([^"]+)"', html))
    js_files = sorted((ROOT / "web").rglob("*.js"))
    assert len(js_files) >= 4
    js_ids: set[str] = set()
    for jf in js_files:
        js_ids.update(re.findall(r'\$\("([A-Za-z0-9_\-]+)"\)', jf.read_text(encoding="utf-8")))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"前端 JS 模块引用了 index.html 中不存在的元素 ID: {missing}"


def test_panel_security_csrf_unfiltered_cleanup_and_backup_redaction(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import group_admin
    import group_guard
    import scheduled_tasks
    import tool_registry

    base, cfg_file, _ = panel_server
    cfg_file.write_text(json.dumps({"protocol": "onebot", "groupId": "", "llm": {"apiKey": "sk-secret"}}), encoding="utf-8")
    monkeypatch.setattr(group_admin, "ADMIN_CFG_PATH", tmp_path / "admin.json")
    monkeypatch.setattr(group_guard, "GUARD_CFG_PATH", tmp_path / "guard.json")
    monkeypatch.setattr(scheduled_tasks, "TASKS_PATH", tmp_path / "tasks.json")
    monkeypatch.setattr(tool_registry, "AUDIT_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(web_panel, "PANEL_SETTINGS_PATH", tmp_path / "panel.json")

    # 1. 跨站 Sec-Fetch-Site / 伪造 Host / 外部 Origin 必须返回 HTTP 403（阻断 Headless Edge SSRF 窃密）
    r_cross = requests.get(f"{base}/api/config", headers={"Sec-Fetch-Site": "cross-site"}, timeout=5)
    assert r_cross.status_code == 403
    r_origin = requests.post(f"{base}/api/config", headers={"Origin": "https://evil.example.com"}, json={}, timeout=5)
    assert r_origin.status_code == 403
    r_host = requests.get(f"{base}/api/config", headers={"Host": "evil.nip.io:8765"}, timeout=5)
    assert r_host.status_code == 403

    # 2. 未填主群号时保存群管/防广告规则必须报错 HTTP 400（不能静默吞掉）
    r_nog = requests.post(f"{base}/api/admin/rules", json={"minQQLevel": 30}, timeout=5)
    assert r_nog.status_code == 400
    r_nog2 = requests.post(f"{base}/api/admin/guard/save", json={"enabled": True}, timeout=5)
    assert r_nog2.status_code == 400

    # 3. 无筛选条件的定时清理任务必须被 HTTP 400 拦截
    cfg_file.write_text(json.dumps({"protocol": "onebot", "groupId": "100860001"}), encoding="utf-8")
    r_bad_task = requests.post(
        f"{base}/api/admin/tasks/create",
        json={"action": "cleanup", "freq": "weekly", "weekday": 6, "hour": 23, "minute": 0, "exactLevel": "", "minDays": ""},
        timeout=5,
    )
    assert r_bad_task.status_code == 400

    # 4. 备份导出必须脱敏 offlineWebhookUrl
    web_panel.save_panel_settings({"offlineWebhookUrl": "https://oapi.dingtalk.com/robot/send?access_token=SECRET123"})
    r_bk = requests.get(f"{base}/api/admin/backup", timeout=5)
    assert r_bk.status_code == 200
    assert "SECRET123" not in r_bk.text
    assert r_bk.json()["backup"]["panelSettings"]["offlineWebhookUrl"] == ""


def test_panel_search_config_save_and_test_endpoint(panel_server, monkeypatch: pytest.MonkeyPatch):
    import web_research

    base, cfg_file, _ = panel_server
    # 保存 search 配置并回读校验
    payload = {
        "config": {
            "protocol": "onebot",
            "personaDir": "persona",
            "search": {
                "provider": "bocha",
                "apiKey": "sk-bocha-demo",
                "apiKeyEnv": "BOCHA_API_KEY",
                "endpoint": "",
                "freshnessDays": 7,
            },
        },
        "pause": False,
    }
    r_save = requests.post(f"{base}/api/config", json=payload, timeout=5)
    assert r_save.status_code == 200 and r_save.json()["ok"] is True

    r_get = requests.get(f"{base}/api/config", timeout=5)
    assert r_get.status_code == 200
    sc = r_get.json()["config"]["search"]
    assert sc["provider"] == "bocha" and sc["freshnessDays"] == 7

    # 校验 POST /api/test/search 转发至 web_research.test_search_engine
    seen: list[tuple[dict, str]] = []

    def fake_test(sc_arg, query="阴阳师 最新式神"):
        seen.append((sc_arg, query))
        return {"ok": True, "message": "博查 AI Search 连通正常（0.2s，命中 3 条）"}

    monkeypatch.setattr(web_research, "test_search_engine", fake_test)
    r_test = requests.post(
        f"{base}/api/test/search",
        json={"search": sc, "query": "阴阳师 最新式神"},
        timeout=5,
    )
    assert r_test.status_code == 200
    assert r_test.json()["ok"] is True and "博查" in r_test.json()["message"]
    assert seen and seen[0][1] == "阴阳师 最新式神"


def test_panel_muse_workspace_apis_and_voice_mcp(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import muse_agent
    import muse_approval
    import muse_store
    import voice_engine

    base, cfg_file, _ = panel_server
    monkeypatch.setattr(muse_store, "DB_PATH", tmp_path / "panel_muse.db")
    monkeypatch.setattr(voice_engine, "VOICE_DIR", tmp_path / "panel_voice")
    monkeypatch.setattr(muse_agent, "check_watcher_now", lambda code, **kw: {"ok": True, "changed": False, "message": "ok"})

    # 1. 保存 muse / voice / mcp 配置并回读
    r_cfg = requests.post(
        f"{base}/api/config",
        json={
            "config": {
                "protocol": "onebot",
                "personaDir": "persona",
                "groupId": "100860001",
                "ownerUserId": "10000",
                "muse": {"enabled": True, "autoExtractMemory": True, "planApprovalForAiHighRisk": True, "watcherQuietStart": "23:00", "watcherQuietEnd": "08:00"},
                "voice": {"ttsEnabled": True, "replyMode": "smart", "ttsProvider": "sapi"},
                "mcp": {"enabled": True, "servers": [{"name": "demo", "enabled": True, "transport": "http", "url": "http://127.0.0.1:9999/mcp", "approvalMode": "confirm"}]},
            },
            "pause": False,
        },
        timeout=5,
    )
    assert r_cfg.status_code == 200 and r_cfg.json()["ok"] is True

    # 2. 创建盯梢哨兵 + 写入人物记忆 + 面板驳回计划单 + 总览接口
    r_w = requests.post(f"{base}/api/muse/watchers/create", json={"target": "阴阳师 新式神", "intervalMin": 60}, timeout=5)
    assert r_w.status_code == 200 and r_w.json()["ok"] is True
    w_code = r_w.json()["watcher"]["code"]

    r_m = requests.post(f"{base}/api/muse/memory/save", json={"userName": "哥哥", "category": "preference", "content": "喜欢斗技先手队"}, timeout=5)
    assert r_m.status_code == 200 and r_m.json()["ok"] is True

    plan = muse_approval.create_plan(
        group_id="100860001", requester_id="10000", requester_name="哥哥",
        action_type="whole_ban", title="测试全员禁言", summary="测试", payload={"enable": True},
    )
    r_dec = requests.post(f"{base}/api/muse/approvals/decide", json={"code": plan["code"], "approve": False, "reason": "测试驳回"}, timeout=5)
    assert r_dec.status_code == 200 and r_dec.json()["ok"] is True

    r_ov = requests.get(f"{base}/api/muse/overview", timeout=5)
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert ov["ok"] is True
    assert any(w["code"] == w_code for w in ov["watchers"])
    assert any("斗技先手队" in f["content"] for f in ov["memoryFacts"])
    assert any(a["code"] == plan["code"] and a["status"] == "rejected" for a in ov["approvals"])

    # 3. 语音合成测试接口 + 安全音频试听（含路径穿越拦截 403）
    r_vt = requests.post(f"{base}/api/test/voice", json={"voice": {"ttsProvider": "sapi"}}, timeout=20)
    assert r_vt.status_code == 200 and r_vt.json()["ok"] is True
    af = r_vt.json()["audioFile"]
    r_af = requests.get(f"{base}/api/voice/{af}", timeout=5)
    assert r_af.status_code == 200 and r_af.content[:4] == b"RIFF"
    r_trav = requests.get(f"{base}/api/voice/..%5C..%5Cscripts%5Cqq-channel.config.json", timeout=5)
    assert r_trav.status_code in (403, 404)

    # 4. 每日早报预览接口
    r_br = requests.get(f"{base}/api/muse/brief", timeout=8)
    assert r_br.status_code == 200 and r_br.json()["ok"] is True and "Muse 个人简报" in r_br.json()["brief"]

    # 5. Muse 后台任务产物安全下载（放行 GENERATED_DIR 内文件，拦截外部文件/穿越）
    import office_studio
    monkeypatch.setattr(office_studio, "GENERATED_DIR", tmp_path / "gen_dl")
    gen_sub = tmp_path / "gen_dl" / "100860001"
    gen_sub.mkdir(parents=True, exist_ok=True)
    xl_f = gen_sub / "report.xlsx"
    xl_f.write_bytes(b"PK\x03\x04FAKE_XLSX")
    out_secret = tmp_path / "secret.txt"
    out_secret.write_text("TOP_SECRET", encoding="utf-8")
    with muse_store._DB_LOCK, muse_store.connect() as conn:
        conn.execute(
            """
            INSERT INTO muse_tasks (code, group_id, user_id, user_name, goal, status, steps_json, notes_json, result_text, artifacts_json, created_ts, updated_ts)
            VALUES ('M99', '100860001', '10000', '哥哥', '测试产物', 'done', '[]', '[]', '完成', ?, 1, 1)
            """,
            (json.dumps([{"name": "report.xlsx", "path": str(xl_f)}, {"name": "secret.txt", "path": str(out_secret)}]),),
        )
        conn.commit()
    r_dl = requests.get(f"{base}/api/muse/artifacts/M99/report.xlsx", timeout=5)
    assert r_dl.status_code == 200 and r_dl.content == b"PK\x03\x04FAKE_XLSX"
    r_dl_sec = requests.get(f"{base}/api/muse/artifacts/M99/secret.txt", timeout=5)
    assert r_dl_sec.status_code in (403, 404)

    # 6. 一键备份/恢复必须包含 Muse 盯梢（且保留私聊哨兵不泄到公群）与深度人物记忆档案，且不清空本机已配 Webhook
    muse_agent.create_watcher(group_id="private:10000", user_id="10000", user_name="哥哥", target="私人盯梢A")
    web_panel.save_panel_settings({"offlineWebhookUrl": "https://oapi.dingtalk.com/robot/send?access_token=KEEP_ME"})
    r_ov2 = requests.get(f"{base}/api/muse/overview", timeout=5)
    assert "voiceConfig" not in r_ov2.json() and "mcpConfig" not in r_ov2.json()  # #17 轮询接口不得透出语音/MCP密钥

    r_bk = requests.get(f"{base}/api/admin/backup", timeout=5)
    assert r_bk.status_code == 200
    bk = r_bk.json()["backup"]
    assert any(w["target"] == "阴阳师 新式神" for w in bk.get("museWatchers", []))
    assert any("斗技先手队" in f["content"] for f in bk.get("museMemoryFacts", []))
    # 清空 Muse 库后从备份一键恢复
    monkeypatch.setattr(muse_store, "DB_PATH", tmp_path / "panel_muse_restored.db")
    r_rs = requests.post(f"{base}/api/admin/restore", json={"backup": bk}, timeout=5)
    assert r_rs.status_code == 200 and r_rs.json()["ok"] is True
    assert any("Muse盯梢" in x for x in r_rs.json()["restored"])
    assert any("Muse人物记忆" in x for x in r_rs.json()["restored"])
    # 恢复脱敏备份后，本机已有 Webhook 必须保留不被清空，私聊哨兵必须仍归属 private:10000
    assert web_panel.load_panel_settings()["offlineWebhookUrl"].endswith("KEEP_ME")
    restored_ws = muse_agent.list_watchers(limit=20)
    priv_ws = [w for w in restored_ws if w["target"] == "私人盯梢A"]
    assert priv_ws and priv_ws[0]["group_id"] == "private:10000"


def test_panel_hardening_headers_port_origin_and_token_summary(panel_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证安全响应头、跨端口 Origin/表单 CSRF 拦截、非媒体文件禁止内联服务以及损坏 JSONL 统计容错。"""
    import time
    import token_usage
    import voice_engine

    base, _, _ = panel_server
    # 1. 安全响应头与单一头像源
    r_idx = requests.get(f"{base}/", timeout=5)
    assert r_idx.headers.get("X-Content-Type-Options") == "nosniff"
    assert r_idx.headers.get("X-Frame-Options") == "DENY"
    r_av = requests.get(f"{base}/assets/avatar-sora.jpg", timeout=5)
    assert r_av.status_code == 200 and len(r_av.content) > 1000

    # 2. 同机跨端口 Origin 与非 JSON 表单 POST 必须拦截
    r_port = requests.post(f"{base}/api/config", headers={"Origin": "http://127.0.0.1:6099"}, json={}, timeout=5)
    assert r_port.status_code == 403
    r_form = requests.post(
        f"{base}/api/config",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data="config=1",
        timeout=5,
    )
    assert r_form.status_code == 415

    # 3. 表情包与语音目录禁止返回 .html / .svg 防止同源 XSS
    st_dir = tmp_path / "st_sec"
    st_dir.mkdir(parents=True, exist_ok=True)
    (st_dir / "xss.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    monkeypatch.setattr(web_panel, "STICKER_DIR", st_dir)
    assert requests.get(f"{base}/api/stickers/xss.html", timeout=5).status_code == 403

    v_dir = tmp_path / "v_sec"
    v_dir.mkdir(parents=True, exist_ok=True)
    (v_dir / "bad.svg").write_text("<svg></svg>", encoding="utf-8")
    monkeypatch.setattr(voice_engine, "VOICE_DIR", v_dir)
    assert requests.get(f"{base}/api/voice/bad.svg", timeout=5).status_code == 403

    # 4. token-usage.jsonl 中间混入坏行/空行不得中止后续统计
    now_ts = int(time.time())
    tlog = tmp_path / "token-usage.jsonl"
    monkeypatch.setattr(token_usage, "LOG_PATH", tlog)
    tlog.write_text(
        json.dumps({"ts": now_ts, "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}) + "\n"
        + "{broken_half_written_json\n"
        + "\n"
        + json.dumps({"ts": now_ts, "prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250}) + "\n",
        encoding="utf-8",
    )
    summary = web_panel.summarize_token_usage()
    assert summary["todayCalls"] == 2 and summary["todayTotalTokens"] == 370

    # 5. 非法数字参数 POST 必须优雅返回 HTTP 400 而非 500
    r_bad_num = requests.post(
        f"{base}/api/admin/rules",
        json={"groupId": "100860001", "minQQLevel": "not-a-number"},
        timeout=5,
    )
    assert r_bad_num.status_code == 400 and r_bad_num.json()["ok"] is False
