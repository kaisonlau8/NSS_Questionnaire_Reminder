# NSS 问卷提醒（猛士售后智能管理）

隶属于 **猛士售后智能管理** 平台的交付满意度问卷（NSS）到期回访提醒与周报分析子系统（默认端口 `:9005`，网关前缀 `/nss/`）。

默认在车辆交付日期 **+89 天**（可按通知规则自定义偏移天数与多条件筛选）当天北京时间 **09:00**，经 **HeroClaw 通知中台（`:9017`）** 向对应**门店服务经理与区域服务督导**下发带直达交互按钮的飞书通知卡片与飞书待办（问卷次日到达，提前一天提醒跟进）。不爬 DMS，不使用共享 Chromium。

---

## 入口与架构定位

| 项 | 说明 |
|----|------|
| 本地控制台 | `http://127.0.0.1:9005/`（反向代理网关入口：`https://<your-hostname>/nss/`） |
| 顶栏导航 | `概览与发送`（`/`）、`回访车辆数据`（`/data`）、`周报下载`（`/weekly-reports`）、`通知管理`（`/notifications`，旧 `/rules` 自动 `302` 跳转） |
| 单店工作台 | `GET /stores/<store_code>`（及 `GET /api/stores/<store_code>`，内置跨系统单店切换栏） |
| 时区 | `Asia/Shanghai`（UTC+8） |
| 自动调度 | 每日 `00:00` 后台自动同步门店名录与问卷参与状态；按通知规则设定时刻自动触发回访提醒与周报 |

> 公网域名仅配置在运行环境 `.env`（如 `MHERO_PUBLIC_BASE_URL=https://<your-hostname>`），不写入代码仓库。

---

## 中台协同与数据流

```text
DMS 数据同步控制台（:9003） ──自动同步──▶ 门店与用户分群（:9016，人 / 车 / 店三实体档案与分群 API）
                                                │
猛士联络人（:9015，110 家标准门店与督导/经理） ──┼──实时只读同步──▶ NSS 问卷提醒（:9005）
                                                │                      │
飞书多维表「NPS调研-90天」（参与状态 / 售后 NPS） ┘                      ▼
                                                        HeroClaw 通知中台（:9017）
                                                  （飞书交互卡片双按钮 + 飞书待办统一下发）
```

1. **四大中台协同**：
   - **DMS 数据同步控制台（`:9003`）**：定时自动同步车辆、车主及客户车辆关系底表数据。
   - **猛士联络人（`:9015`）**：门店、售后区域、服务督导与门店售后负责人唯一权威数据源；NSS 实时只读同步门店名录与联系人（非中台系统门店联系人严格只读，不支持在 NSS 内修改门店联系人）。
   - **门店与用户分群（`:9016`）**：NSS 通过内部 API（`MHERO_GROUPS_URL`，默认 `http://127.0.0.1:9016`，携带 `X-MHero-Token`）拉取「人 / 车 / 门店」三类实体分群及分群明细（含本地磁盘缓存兜底），并在页面提供一车一档（`/segments/vehicles/<VIN>`）、一人一档（`/segments/owners/<customer_id>`）与一店一档（`/stores/<store_code>`）直链穿透；NSS 前端不自建第二套用户分群管理。
   - **HeroClaw 通知管理（`:9017`）**：原独立「提醒规则（`/rules`）」已与 **通知管理（`/notifications`）** 彻底合并为唯一配置入口，规则变更自动注册同步至 HeroClaw 控制台（`/api/v1/configs/nss`），消除双配置源冲突。
2. **全自动同步与无跳动交互反馈**：
   - 前端全面依赖后台定时自动同步，**已移除所有前端手动同步 / 手动刷新按钮**；
   - 操作反馈统一采用 `MheroFeedback`（`ds/feedback.js`）右上/居中固定浮层提示与确认弹窗，零顶部流内横幅推挤、零页面滚动跳动。
3. **人员展示与隐私脱敏规范**：
   - 全系统界面、通知日志、收件人胶囊与人员选择器**一律展示人员姓名，不展示员工手机号**；
   - 数据出口仅对 **11 位手机号**（`138****5678`）与 **18 位身份证号**脱敏，VIN、客户姓名、车牌号、地址与客户编号等业务字段保持原样展示。

---

## HeroClaw 通知管理（`/notifications`）与卡片交互按钮

在合并后的 `/notifications` 页面中，统一管理**问卷回访提醒规则**与**每周填写率周报推送规则**：

- **目标分群与筛选条件**：支持按「车（VIN）/ 人（客户编号）/ 门店（门店编码）」两级级联选择中台分群，叠加多条件组筛选（默认车系 `全新M817`、剔除 `试驾车`）、基准日期偏移天数（默认交付后 `+89` 天）与每日触发时刻（默认 `09:00`），可选自动剔除已参与问卷客户。
- **接收对象**：支持勾选门店服务经理、区域服务督导、全国收件人及按姓名搜索添加额外指定接收人。默认单车到期规则仅发**门店服务经理 + 对应门店督导**，**全国收件人不抄送单车到期私聊**（仅在规则显式勾选「全国收件人」或周报汇总规则启用时投递）。收件人按 `open_id`/姓名自动去重，同一人兼任多角色仅发一条。
- **发送方式与模板**：支持 `仅发飞书通知` / `仅发飞书待办` / `同时发飞书通知与待办`，内置模板变量实时语法校验、示例预览、草稿试算及**安全单人测试发送**（必须显式指定单个测试接收人，严禁误群发全量门店）。
- **HeroClaw 交互卡片结构化按钮（`buttons` + `multi_url`）**：
  - **单店回访提醒卡片**：附带 **`[查看待回访名单]`**（`primary`，直链 `https://<your-hostname>/nss/stores/<store_code>`）+ **`[前往 NSS 概览]`**（`default`，直链 `https://<your-hostname>/nss/`）；
  - **周报 / 汇总提醒卡片**：附带 **`[查看回访周报]`**（`primary`，直链 `https://<your-hostname>/nss/weekly-reports`）+ **`[查看待回访数据]`**（`default`，直链 `https://<your-hostname>/nss/data`）。
- **去重机制**：同一 `{rule_id}:{record_key}:{due_date}` 仅发送一次（记录于 `data/sent_log.json`，飞书待办支持幂等 `upsert`）。

---

## 五级角色权限与行级数据隔离

接入全平台统一 `mh_sso` 会话与 `permissions-policy.json` 五级角色策略（`app_id="nss"`）：

| 角色 | 数据与功能权限 |
|------|----------------|
| `admin`（超级管理员） | 全页面浏览、通知规则与全国收件人增删改、安全测试发送、问卷已参与名单导入与手动补发 |
| `readonly_admin`（只读管理员） | 全国全量页面与 `/notifications` 只读浏览；前端隐藏全部写控件，所有非 GET 写接口返回 `403` |
| `supervisor`（督导） | 全国回访概览、区域/门店统计、待回访命中明细、单店工作台与周报只读对标；隐藏并 `403` 拦截 `/notifications` 及全部写接口 |
| `store`（门店） | 严格按绑定 `store_codes`（结合 `store_groups` 标准编码与旧称映射）行级过滤概览、待回访列表、分群车辆预览、单店工作台（跨店访问 `403`）及周报 Excel 按店内存过滤导出；未绑店账号展示友好空态绝不回退全量；全只读 |
| `user`（普通用户） | 仅开放首页全国 / 售后区域 / 考核门店汇总统计与单店汇总头（零单车 VIN / 单客明细行）；访问 `/data`、`/api/due`、`/weekly-reports*`、`/notifications*` 均返回 `403` |

---

## 用户是否参与调研与售后 NPS 打分

数据源为飞书多维表「NPS调研-90天」（table `tbl21UrApvymjWv9`、view `vewlkVO06W`，只读 `GET records`），同时支持在 `/data` 页面由超级管理员导入「NSS 问卷已参与名单（`.xlsx` / `.csv`）」合并或替换更新：

- 匹配键为归一化 **VIN**（去空白转大写）：表内存在记录即视为「参加」，否则为「未参加」（从未同步时显示「未同步」）。
- 售后 NPS 取第 12 题满意度字段解析 `0~10` 整数（不混用第 1 题推荐分；未参加或无有效分留空，不以 `0` 代替；真实 `0` 分正常保留）。同 VIN 多条记录优先取有有效分、问卷提交时间最新、任务生成时间最新的记录。
- 每日北京时间 **00:00** 自动同步并写入 `data/survey_participation.json`；拉取异常或可疑空响应时自动保留上一份有效快照。

---

## NSS 周报

周报任务默认每周一北京时间 **09:30** 统计上一完整自然周（周一 `00:00` 至周日 `23:59:59`），推送配置统一由 `/notifications` 中的周报规则管理：

### 统计口径

- 提醒集合按 `sent_log.json` 的 `sent_at` 入周并按归一化 VIN 去重（同周重复提醒保留最早时间、合并接收人）。
- 已填写判定：本周被提醒 VIN 存在 `NPS调研` + `90天` 记录且 `任务生成时间` 位于最早提醒当日 `00:00` 至本周末内（问卷提交时间仅作展示）。填写率 = 已填写去重 VIN / 提醒去重 VIN。
- 输出 `data/weekly_reports/YYYY-MM-DD_weekly.xlsx`（含「提醒明细」「未提醒但已填写」「汇总」三张工作表，以及参与调研与售后 NPS 列）和 `YYYY-MM-DD_brief.txt`。
- 状态与并发锁：默认使用 `data/weekly_report_state.json` 与同目录 `weekly_report.lock`（`fcntl.flock` 非阻塞排他锁 + 临时文件 `fsync` 原子替换），`sent` 周键持久化防重发。

### CLI 离线生成与补发

```bash
python3 -m nss.weekly_report --week 2026-10-19 --dry-run
# 完全离线指定快照目录输出
python3 -m nss.weekly_report --week 2026-10-19 --dry-run \
  --sent-log /path/to/sent_log.json --rows-json /path/to/nps_items.json \
  --data-dir /path/to/snapshot --out /path/to/output
# 明确触发发送（共享周键去重与文件锁）
python3 -m nss.weekly_report --send --week 2026-10-19
```

### 常用环境变量（详见 `.env.example`）

| 环境变量 | 用途 |
|----------|------|
| `MHERO_PUBLIC_BASE_URL` | 统一网关公网基址（如 `https://<your-hostname>`），用于拼装通知卡片按钮与待办深链 |
| `MHERO_GROUPS_URL` / `MHERO_GROUPS_TOKEN` | 门店与用户分群中台（`:9016`）内部 API 地址与服务令牌 |
| `MHERO_HEROCLAW_URL` / `MHERO_HEROCLAW_TOKEN` | HeroClaw 通知中台（`:9017`）内部 API 地址与服务令牌 |
| `NSS_WEEKLY_BITABLE_APP_TOKEN` / `TABLE_ID` / `VIEW_ID` | 问卷多维表数据源配置（默认同时用于参与调研与售后 NPS） |
| `NSS_SURVEY_BITABLE_APP_TOKEN` / `TABLE_ID` / `VIEW_ID` | 可选：单独覆盖参与调研 / 售后 NPS 多维表数据源 |
| `NSS_WEEKLY_CHAT_ID` | 周报默认目标飞书群标识 |
| `NSS_DMS_REGION_DB` | 只读 DMS `reportdb.sqlite3` 门店区域映射路径 |

---

## 本地开发与测试

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python app.py
```

运行全量离线单元测试（默认阻断一切真实外部网络请求）：

```bash
PYTHONPATH="../m-hero-1/m-hero-auth:." pytest -q
```
