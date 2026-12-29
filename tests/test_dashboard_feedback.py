"""控制台现有页面应使用 Ant Design / BoardUI 原生反馈与规则管理交互。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
WEEKLY_HTML = (ROOT / "templates" / "weekly_reports.html").read_text(encoding="utf-8")
CSS = (ROOT / "ds" / "antd-lite.css").read_text(encoding="utf-8")
SPRITE = (ROOT / "ds" / "sprite.svg").read_text(encoding="utf-8")


def test_uses_boardui_blue_and_avoids_animation_libraries():
    assert "--color-blue-400: #3392ff" in CSS
    assert "--color-accent-400: var(--color-blue-400)" in CSS
    assert "--ant-primary: var(--color-accent-600)" in CSS
    for banned in ("anime.js", "lottie", "framer-motion", "gsap", "unpkg.com/antd", "cdn.jsdelivr.net/npm/antd"):
        assert banned not in HTML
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
    assert 'id="panel-rules"' in HTML
    assert 'id="rule-drawer"' in HTML
    assert 'id="due-rule-filter"' in HTML
    assert 'id="ed-cond-groups"' in HTML
    assert "+90 天" not in HTML
    assert "交付 90 天" not in HTML


def test_dashboard_wires_loading_spin_upload_and_toasts():
    for marker in (
        'id="page-spin"',
        'id="due-spin"',
        'id="btn-sync"',
        'id="btn-upload"',
        'id="btn-due"',
        'id="btn-dry"',
        'id="btn-send"',
        'id="upload-progress"',
        'id="ant-message"',
        'id="ant-notification"',
        "function setButtonLoading",
        "function setSpin",
        "function showMessage",
        "function showNotification",
        "xhr.upload.onprogress",
    ):
        assert marker in HTML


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
    assert 'api("/api/sync", { method: "POST" })' in HTML
    assert 'api("/api/scheduler/start", { method: "POST" })' in HTML
    assert 'api("/api/scheduler/stop", { method: "POST" })' in HTML
    assert 'api("/api/run"' in HTML
    assert "{ date, dry_run: dry }" in HTML
    assert 'api("/api/rules/schema")' in HTML
    assert 'api("/api/rules")' in HTML
    assert 'api("/api/rules/preview"' in HTML
    assert "confirm(" not in HTML


def test_weekly_reports_page_uses_boardui_back_navigation():
    assert "data-ds-back=" in WEEKLY_HTML
    assert "data-ds-primary" in WEEKLY_HTML
    assert "ds_cards()" in WEEKLY_HTML


def test_dual_upload_summary_wraps_long_content_without_overflow():
    assert ".dual-sum-detail" in HTML
    assert ".dual-sum-row .ant-tag" in HTML
    assert "white-space: normal; overflow-wrap: anywhere; word-break: break-word;" in HTML
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in HTML


def test_dashboard_results_show_only_matched_without_excluded_sections():
    for forbidden in ("今日排除", "已排除", "规则排除", "排除分布", "排除样本", "未满足的规则条件"):
        assert forbidden not in HTML
    assert "今日命中" in HTML
    assert "命中总数" in HTML


def test_dashboard_api_urls_compatible_with_nginx_prefix_sub_filter():
    # 网关 /nss/ 使用 nginx sub_filter 重写 `"/api/` 与 `'/api/`，禁止反引号模板字面量 `\`/api/`
    assert "`/api/" not in HTML
    assert '"/api/rules/" + encodeURIComponent(id) + "/duplicate"' in HTML
    assert '"/api/rules/" + encodeURIComponent(id) + "/toggle"' in HTML
    assert '"/api/rules/" + encodeURIComponent(id)' in HTML
    assert '.ant-menu-item[data-nav="rules"] a' in HTML


def test_dashboard_toasts_banners_and_modals_use_semantic_styles():
    assert "ant-message-custom-content ant-message-" in HTML
    assert "ant-notification-notice--" in HTML
    assert "function setBanner(" in HTML
    assert "modal-icon-badge" in HTML
    assert "feishu-preview-body" in HTML
    assert "confirm-kv-grid" in HTML


def test_dashboard_has_dataset_management_and_rule_binding_ui():
    for marker in (
        'id="datasets-card"',
        'id="datasets-grid"',
        'id="dataset-create-modal"',
        'id="dataset-template-modal"',
        'id="import-dataset-select"',
        'id="chk-reuse-relation"',
        'id="chk-expand-template"',
        'id="new-cols-banner"',
        'id="due-dataset-filter"',
        'id="rules-dataset-filter"',
        'id="ed-dataset"',
        "function openDatasetCreateModal",
        "function expandDatasetTemplateNow",
        "function onEditorDatasetChange",
        '"/api/datasets/" + encodeURIComponent(',
    ):
        assert marker in HTML
    assert "`/api/" not in HTML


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
        assert forbidden not in WEEKLY_HTML
    assert 'href="#i-down"' in HTML
    assert "DMS reportdb" not in rules_py


def test_topbar_meta_yields_space_to_docked_userbar():
    assert ".nss-meta { margin-left: 0; flex: none;" in HTML
    assert "@media (max-width: 1200px) { .nss-meta { display: none; } }" in HTML
