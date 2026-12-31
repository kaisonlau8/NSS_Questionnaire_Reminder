"""控制台现有页面应使用 Ant Design / BoardUI 原生反馈与规则管理交互。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
NOTIFY_HTML = (ROOT / "templates" / "notifications.html").read_text(encoding="utf-8")
WEEKLY_HTML = (ROOT / "templates" / "weekly_reports.html").read_text(encoding="utf-8")
CSS = (ROOT / "ds" / "antd-lite.css").read_text(encoding="utf-8")
SPRITE = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")


def test_uses_boardui_blue_and_avoids_animation_libraries():
    assert "--color-blue-400: #3392ff" in CSS
    assert "--color-accent-400: var(--color-blue-400)" in CSS
    assert "--ant-primary: var(--color-accent-600)" in CSS
    for banned in ("anime.js", "lottie", "framer-motion", "gsap", "unpkg.com/antd", "cdn.jsdelivr.net/npm/antd"):
        assert banned not in HTML
        assert banned not in NOTIFY_HTML
        assert banned not in WEEKLY_HTML
        assert banned not in CSS


def test_feedback_styles_match_antd_components():
    for marker in (
        ".ant-btn-loading",
        ".ant-spin-dot-item",
        "@keyframes antSpinMove",
        "@keyframes antRotate",
        ".ant-progress-bg",
        ".ant-upload-list",
        ".ant-message",
        ".ant-notification",
    ):
        assert marker in CSS
    assert 'id="i-loading"' in SPRITE


def test_dashboard_is_rule_driven_without_legacy_90_day_copy():
    # 提醒规则与通知管理已彻底合并为唯一「通知管理」（/notifications），dashboard 不再保留独立 panel-rules
    assert 'id="panel-rules"' not in HTML
    assert 'id="due-rule-filter"' in HTML
    assert 'id="due-cohort-filter"' in HTML
    assert 'id="nm-drawer"' in NOTIFY_HTML
    assert 'id="ed-cond-groups"' in NOTIFY_HTML
    assert "+90 天" not in HTML
    assert "交付 90 天" not in HTML
    assert "+90 天" not in NOTIFY_HTML
    assert "交付 90 天" not in NOTIFY_HTML


def test_dashboard_wires_loading_spin_upload_and_toasts():
    store_html = (ROOT / "templates" / "store_detail.html").read_text(encoding="utf-8")
    for marker in (
        'id="page-spin"',
        'id="due-spin"',
        'id="btn-import-survey"',
        'id="btn-dry"',
        'id="btn-send"',
        'id="upload-progress"',
        'id="ant-message"',
        'id="ant-notification"',
        "ds_feedback()",
        "window.MheroFeedback",
        "function setButtonLoading",
        "function setSpin",
        "function showMessage",
        "function showNotification",
        "xhr.upload.onprogress",
    ):
        assert marker in HTML

    # 全站模板接入 ds_feedback() 并统一更名为「猛士售后智能管理」，移除手动同步/手动刷新按钮及流内结果横幅
    for tpl in (HTML, NOTIFY_HTML, WEEKLY_HTML, store_html):
        assert "ds_feedback()" in tpl
        assert "猛士售后智能管理" in tpl
        assert "猛士服务运营" not in tpl
        assert "服务运营 ·" not in tpl
        for removed_manual in ('id="btn-sync"', 'id="btn-due"', "syncBitable(", "刷新列表", "同步门店 / 调研"):
            assert removed_manual not in tpl
    for removed_flow_banner in ('id="run-hint"', 'id="survey-import-hint"', 'id="store-unbound-banner"', 'id="ed-form-err"', 'id="nat-err"', 'id="test-err"'):
        assert removed_flow_banner not in HTML
        assert removed_flow_banner not in NOTIFY_HTML


def test_dashboard_has_unmatched_vehicles_section():
    for marker in (
        "未匹配门店车辆",
        'id="unmatched-count"',
        'id="unmatched-summary"',
        'id="unmatched-body"',
        "function fillUnmatched",
        'api("/api/unmatched',
    ):
        assert marker in HTML
    assert "区域匹配督导" not in HTML


def test_primary_actions_keep_existing_api_payloads_and_rule_apis():
    assert 'api("/api/scheduler/start", { method: "POST" })' in HTML
    assert 'api("/api/scheduler/stop", { method: "POST" })' in HTML
    assert 'api("/api/run"' in HTML
    assert "{ date, dry_run: dry }" in HTML
    assert 'apiJson("/api/rules/schema' in NOTIFY_HTML
    assert 'apiJson("/api/rules/preview"' in NOTIFY_HTML
    assert 'apiJson("/api/notifications/rules"' in NOTIFY_HTML
    assert "confirm(" not in HTML
    assert "confirm(" not in NOTIFY_HTML


def test_weekly_reports_page_uses_boardui_back_navigation():
    assert "data-ds-back=" in WEEKLY_HTML
    assert "data-ds-primary" in WEEKLY_HTML
    assert "ds_cards()" in WEEKLY_HTML


def test_data_page_removes_legacy_dual_upload_form_and_guides_to_groups():
    for legacy_dual in (
        "更新默认回访车辆底表（双文件导入）",
        'id="dual-slots"',
        'id="slot-relation"',
        'id="slot-delivery"',
        "function uploadDual",
    ):
        assert legacy_dual not in HTML
    assert "/cohorts/manage?target=/segments/cohorts" in HTML
    assert "前往门店与用户分群管理" in HTML
    # 全站移除解释性页面副标题（.ant-page-header-sub）与单边粗色条
    for tpl in (HTML, NOTIFY_HTML, WEEKLY_HTML):
        assert "ant-page-header-sub" not in tpl
    assert "border-left:" not in HTML
    assert "border-left:" not in NOTIFY_HTML


def test_dashboard_results_show_only_matched_without_excluded_sections():
    for forbidden in ("今日排除", "已排除", "规则排除", "排除分布", "排除样本", "未满足的规则条件"):
        assert forbidden not in HTML
        assert forbidden not in NOTIFY_HTML
    assert "今日命中" in HTML
    assert "试算命中车辆" in NOTIFY_HTML


def test_dashboard_api_urls_compatible_with_nginx_prefix_sub_filter():
    # 网关 /nss/ 使用 nginx sub_filter 重写 `"/api/` 与 `'/api/`，禁止反引号模板字面量 `\`/api/`
    assert "`/api/" not in HTML
    assert "`/api/" not in NOTIFY_HTML
    assert 'data-nav="rules"' not in HTML
    assert 'data-nav="rules"' not in NOTIFY_HTML
    assert 'data-nav="rules"' not in WEEKLY_HTML
    assert '"/api/cohorts/" + encodeURIComponent(cid) + "/vehicles?' in HTML
    assert '"/api/notifications/rules/" + encodeURIComponent(rid) + "/duplicate"' in NOTIFY_HTML
    assert '"/api/notifications/rules/" + encodeURIComponent(rid) + "/toggle"' in NOTIFY_HTML
    assert '"/api/notifications/rules/" + encodeURIComponent(rid) + "/delete"' in NOTIFY_HTML


def test_dashboard_toasts_banners_and_modals_use_semantic_styles():
    assert "MheroFeedback.toast" in HTML
    assert "MheroFeedback.modal" in HTML
    assert "MheroFeedback.toast" in NOTIFY_HTML
    assert "function setBanner(" in HTML
    assert "function syncBodyScrollLock(" in HTML
    assert "function syncScrollLock(" in NOTIFY_HTML
    assert "overscroll-behavior: contain" in HTML
    assert "overscroll-behavior: contain" in NOTIFY_HTML
    assert "modal-icon-badge" in HTML
    assert "feishu-preview-body" in HTML
    assert "confirm-kv-grid" in HTML


def test_dashboard_integrates_groups_cohorts_and_strips_self_built_dataset_ui():
    # NSS 前端移除自建数据集/自定义用户分群上传、模板固化与管理界面
    for removed in (
        'id="datasets-card"',
        'id="datasets-grid"',
        'id="dataset-create-modal"',
        'id="dataset-template-modal"',
        'id="import-dataset-select"',
        'id="chk-expand-template"',
        "function openDatasetCreateModal",
        "function expandDatasetTemplateNow",
    ):
        assert removed not in HTML
        assert removed not in NOTIFY_HTML

    # 统一改由「门店与用户分群」中台交叉调用 API 并提供跳转链接，/data 聚焦回访底表预览与已参与名单导入
    for marker in (
        'id="due-cohort-filter"',
        'id="data-cohort-select"',
        'id="file-survey-list"',
        'id="btn-import-survey"',
        '"/api/survey-participation/import"',
        "/cohorts/manage?target=/segments/cohorts",
        "前往门店与用户分群管理",
    ):
        assert marker in HTML
    for notify_marker in (
        'id="ed-cohort"',
        "/cohorts/manage?target=/segments/cohorts",
        "前往门店与用户分群管理",
    ):
        assert notify_marker in NOTIFY_HTML


def test_dashboard_and_rules_copy_avoid_internal_jargon():
    rules_py = (ROOT / "nss" / "rules.py").read_text(encoding="utf-8")
    for forbidden in (
        "系统将自动过滤个人敏感信息",
        "个人敏感信息已自动过滤",
        "已自动过滤个人敏感列",
        "已过滤敏感列",
        "非敏感自定义列",
        "非敏感业务列",
        "记录唯一键",
        "p.name || p.open_id",
        "i-caret-down",
        "→",
        "▼",
        "▾",
    ):
        assert forbidden not in HTML
        assert forbidden not in NOTIFY_HTML
        assert forbidden not in WEEKLY_HTML
    assert 'href="#i-down"' in NOTIFY_HTML
    assert "DMS reportdb" not in rules_py


def test_topbar_meta_yields_space_to_docked_userbar():
    assert ".nss-meta { margin-left: 0; flex: none;" in HTML
    assert "@media (max-width: 1200px) { .nss-meta { display: none; } }" in HTML


def test_nss_heroclaw_notifications_and_routing(tmp_path, monkeypatch):
    import io
    import json
    import app as nss_app
    from nss import feishu_client as nss_fc
    import nss.settings as settings_mod

    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")
    rules_file = tmp_path / "nss_notify_rules.json"
    monkeypatch.setenv("NSS_NOTIFY_RULES_FILE", str(rules_file))
    monkeypatch.setattr(nss_app, "save_settings", lambda cfg: None)
    if nss_app._nss_notify_store is not None:
        monkeypatch.setattr(nss_app._nss_notify_store, "path", rules_file)

    client = nss_app.app.test_client()
    r = client.get("/notifications")
    assert r.status_code == 200
    page_html = r.get_data(as_text=True)
    assert "通知管理" in page_html
    assert "车辆交付满指定偏移天数" in page_html
    assert "▼" not in page_html and "▾" not in page_html
    assert '"/api/notifications/rules"' in page_html

    r_save = client.post(
        "/api/notifications/rules",
        json={
            "id": "nss_90d_reminder",
            "name": "NSS 交付满89天提醒与待办",
            "trigger_type": "delivery_offset_due",
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["store"],
            "title_template": "NSS调研回访 · {门店名称}",
            "body_template": "车架号：{车架号}",
            "todo_summary_template": "跟进NSS回访：{门店名称}",
        },
    )
    assert r_save.status_code == 200
    rid = r_save.get_json()["rule"]["id"]
    r_test = client.post("/api/notifications/test", json={"rule_id": rid, "dry_run": True})
    assert r_test.status_code == 200 and r_test.get_json()["ok"] is True

    # 启用 MHERO_HEROCLAW_URL 时，私聊、群聊与手机号解析均统一走 HeroClaw 接口
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")
    monkeypatch.setattr(nss_fc, "_PHONE_CACHE", tmp_path / "phone_cache.json")
    hc_calls = []

    def fake_hc_open(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        hc_calls.append((url, body))
        if url.endswith("/api/v1/notify/resolve-phones"):
            return io.BytesIO(json.dumps({"ok": True, "resolved": {"13800138000": "ou_nss_138"}}).encode())
        return io.BytesIO(json.dumps({"ok": True, "external_id": "om_nss_1"}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)
    assert nss_fc.resolve_phone_to_open_id("13800138000") == "ou_nss_138"
    assert nss_fc.send_text_message("ou_nss_138", "您好") == {"message_id": "om_nss_1"}
    assert nss_fc.send_chat_text("oc_nss_group", "周报") == {"message_id": "om_nss_1"}
    assert len(hc_calls) == 3

    # 验证 run_reminders 真正应用通知管理规则（卡片格式、角色过滤仅发 store、自定义待办摘要与上下文元数据）
    from nss import reminder as nss_rem

    monkeypatch.setattr(nss_rem, "SENT_PATH", tmp_path / "sent_log.json")
    monkeypatch.setattr(nss_rem, "JOB_LOG_PATH", tmp_path / "job_log.jsonl")
    sample_v = {
        "vin": "LSVTEST0000099999",
        "delivery_date": "2026-10-01",
        "due_date": "2026-12-29",
        "store": "武汉光谷店",
        "store_code": "S02",
        "region": "华中区",
        "plate": "鄂A99999",
        "series": "全新M817",
        "series_name": "全新M817",
        "model": "全新M817 HERO",
        "aftersales_series": "全新M817",
        "data_type": "客户",
        "managers": [{"name": "李经理", "open_id": "ou_mgr_9"}],
        "supervisors": [{"name": "张督导", "open_id": "ou_sup_9"}],
    }
    monkeypatch.setattr(nss_rem, "due_on", lambda day=None: [dict(sample_v)])
    monkeypatch.setattr(nss_rem, "enrich_vehicles", lambda vs, stores=None: [dict(v) for v in vs])
    hc_calls.clear()
    res_rem = nss_rem.run_reminders(day="2026-12-29", dry_run=False)
    assert res_rem["sent"] == 1
    send_bodies = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    # 仅发给 store 角色（ou_mgr_9）：1 条 interactive 卡片 + 1 条 todo，ou_sup_9 被角色过滤
    assert any(b.get("channel") == "notify" and b.get("sub_type") == "interactive" and b.get("open_id") == "ou_mgr_9" and b.get("store_name") == "武汉光谷店" for b in send_bodies)
    assert any(b.get("channel") == "todo" and b.get("open_id") == "ou_mgr_9" and b["todo"]["summary"] == "跟进NSS回访：武汉光谷店" for b in send_bodies)
    assert not any(b.get("open_id") == "ou_sup_9" for b in send_bodies)


def test_kpi_rules_card_prevents_ds_link_icon_wrapping_and_hover_underline():
    assert '<a class="stat is-clickable" href="/notifications" data-ds-link="off">' in HTML
    assert '<div class="label">启用回访规则<svg class="ai stat-arrow" aria-hidden="true"><use href="#i-right"/></svg></div>' in HTML
    assert ".nss-kpi-grid a.stat:hover" in HTML
    assert "white-space: nowrap;" in HTML

