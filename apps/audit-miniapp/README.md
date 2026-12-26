# Misaka Guard 审计 Mini App

Telegram 群管理员在机器人菜单中打开的审计日志界面。首版包含事件筛选、搜索、证据详情及“确认封禁/误封恢复”交互。

部署后的审计入口为 `/audit/`，例如 `https://你的域名/audit/`。

## 接入 Python 机器人后端

前端不能直接访问数据库，也不能仅根据 Mini App 浏览器传入的用户 ID 授权。所有数据与操作均由 Python 后端处理：

```text
Telegram Mini App
  └─ HTTPS API（携带原始 Telegram WebApp initData）
       └─ Python API：校验 initData HMAC → 检查管理员 user_id → 审计数据库
```

建议 API：

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/v1/audit/events` | 分页读取日志，支持状态、风险、关键词与时间筛选 |
| `GET` | `/v1/audit/events/{event_id}` | 读取原文、OCR、模型输出与处置记录 |
| `POST` | `/v1/audit/events/{event_id}/confirm-ban` | 管理员确认永久封禁 |
| `POST` | `/v1/audit/events/{event_id}/restore` | 解除限制并标记误封 |
| `GET` | `/v1/audit/summary` | 读取今日拦截、待审核与封禁计数 |

每个请求使用 `X-Telegram-Init-Data` 传递 Telegram Web App 的原始 `initData`。后端应以 Bot Token 校验其 HMAC，验证 `auth_date` 时效，并只允许 `ADMIN_USER_IDS` 中的 Telegram 用户访问或操作。所有写操作还须记录操作者、请求时间和原动作。

两个写操作的请求体必须带上页面所显示内容的版本 `content_version`（取自读取接口）。消息在此期间被编辑、或未带版本时返回 `409`，页面应刷新后按最新内容重新处理；若 Telegram 操作已在编辑前完成，会如实说明已执行的操作以及新内容的实际状态（待单独审核、正在自动审核或已自动放行）。还应带上读取接口返回的 `review_status` 与 `decision_version`：后者随每次封禁、解封和处理增加（包括只完成一半的），与当前值不同时返回 `409` 且不执行任何操作；不带则跳过这两项检查。已放行但 `ban_carried_out` 不为 0 的记录仍可恢复成员。封禁成功但删除原消息失败时返回 `502`，封禁已记录（`ban_carried_out`：0 未封禁，1 已封禁，2 封禁或解封结果不明），值为 1 时再次确认只重试删除，为 2 时会重新封禁；原消息已不存在则视为删除完成。恢复分为解除封禁和恢复发言权限两步，只完成第一步时同样返回 `502` 并说明。

请求体还应带上页面所显示的审核状态 `review_status`：与当前状态不同（例如其他管理员已在群内卡片上处理）时返回 `409`，不执行任何操作；不带则不检查。`action` 为 `allow` 表示只放行了消息，`release` 才表示恢复了成员，页面分别显示为“已放行”和“已恢复”。

在将真实 API 地址写入应用前，界面仅展示匿名化演示数据；不得将 Bot Token、数据库密码或任意管理员名单放进前端代码。
