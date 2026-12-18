# Misaka Guard

Telegram 群广告与群控账号审核机器人。当前实现提供：

- 首发消息文字归一化（火星文分隔符、零宽字符、链接与 `@username`）；
- 可疑消息立即删除和临时限制；
- 本地开发判定器与 OpenAI 兼容大模型判定接口；
- 高置信广告自动永久封禁，边界事件进入人工复核；
- PostgreSQL 审计日志（本地开发与测试兼容 SQLite）；
- 供 Telegram Mini App 使用的管理员审计 API，服务端校验 Web App `initData`。
- 入群申请自动验证：验证通过才放行；入群后无论潜伏多久，首次发言均进入强化审核状态。

## 后端代码结构

`src/misakabot/main.py` 只负责配置、依赖组装和启动，两个 CLI 入口保持不变。

- `gateway.py`：Telegram 操作与管理员缓存。
- `bot_commands.py`：启动时注册 Bot 命令菜单。
- `handlers/`：路由组装、管理员操作、命令、入群事件及普通消息审核。
- `group_reply.py`：群内 AI 回复、上下文、长期记忆与输入状态。
- `webhook.py`：Webhook 认证、去重、生命周期及首次验证 HTTP 接口。
- `workers.py`：验证超时和后台清理任务的调度。
- `onboarding.py`、`service.py`、`repository.py`：分别负责入群状态、审核业务与数据库访问。

路由顺序固定为命令 → 入群事件 → 普通消息，避免普通消息处理器抢先消费命令或入群通知。
日志中的模块名随拆分变化（例如 `misakabot.handlers.messages`），事件标识保留。

本地验证（不调用真实 Telegram 或 Kimi）：

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/basedpyright --pythonpath .venv/bin/python src/misakabot
.venv/bin/python -m unittest discover -s tests -q
```

## 本地启动

```bash
cp .env.example .env
# 编辑 .env，至少设置 TELEGRAM_BOT_TOKEN、ADMIN_USER_IDS 与 ALLOWED_GROUP_IDS
.venv/bin/misakabot
```

审计 API：

```bash
.venv/bin/misakabot-api
```

默认 API 地址为 `http://127.0.0.1:8080`。Mini App 调用 API 时必须使用 `X-Telegram-Init-Data` 请求头；后端会校验签名、有效期和管理员白名单。不要把 Bot Token 或 LLM Key 写进 Mini App 前端。

将 `AUDIT_WEB_APP_URL` 配置为审计页的 HTTPS 地址（例如 `https://dashboard.example/audit/`）后，当前群的 Telegram 管理员可在目标群发送 `/audit`。Bot 会删除该命令，并在私聊发送带群组上下文的审计 Mini App 按钮。管理员须先私聊 Bot 并发送一次 `/start`，否则 Telegram 不允许 Bot 主动私聊。审计 API 自身仍校验 Telegram 签名，并允许 `ADMIN_USER_IDS` 中的管理员或当前群管理员访问受管群数据；这不授予非群管理员调用群命令的权限。

`ALLOWED_GROUP_IDS` 是逗号分隔的 Telegram 群组 ID 白名单（超级群通常以 `-100` 开头）。未配置时机器人不会处理任何群的入群申请或消息，避免被意外拉入其他群后误执行删帖、限言或封禁。

## Docker

```bash
docker build -t misakabot:local .
docker run -d --name misakabot --env-file .env \
  misakabot:local
```

镜像默认启动 Telegram 长轮询机器人。启动管理员审计 API 时覆盖命令，并仅在受信任网络中暴露端口：

```bash
docker run --rm --env-file .env -p 127.0.0.1:8080:8080 \
  misakabot:local misakabot-api
```

也可使用 Docker Compose：

```bash
docker compose up -d --build                  # 只启动机器人
docker compose --profile audit up -d --build  # 同时启动本机审计 API
```

日常更新请使用部署脚本并指定目标，避免无关服务被重启：

```bash
./deploy.sh bot    # 仅机器人（会同步 DMIT 知识库）
./deploy.sh audit  # 仅审计 API 与页面（会同步 DMIT 知识库）
./deploy.sh emby   # 仅 Emby 管理服务
./deploy.sh all    # 所有应用服务
```

若构建报 `additional privileges requested: pass "--allow=network.host"`，说明主机网络构建缺少权限。部署脚本已使用 Compose 导出构建计划，再通过 Buildx Bake 显式授权，并在启动时传入 `--no-build`。在服务器项目根目录手动更新 Bot 可执行

```bash
set -o pipefail
docker compose build --print misaka-bot | docker buildx bake --file - --allow=network.host --load
docker compose up -d --no-build --no-deps --force-recreate misaka-bot
docker compose logs --tail=100 -f misaka-bot
```

以上命令需逐条执行，构建成功后再启动。`--allow` 应传给 `docker buildx bake`，不能传给 `docker compose up`。本地 `deploy.sh` 是被 Git 忽略的个人部署文件，仓库同时保留此处手动部署步骤。

Compose 的配置值直接写在 [compose.yaml](compose.yaml)；启动前请把 `TELEGRAM_BOT_TOKEN`、群组与管理员 ID，以及所用大模型的 Key/模型名替换为真实值。不要将包含真实密钥的 Compose 文件提交到公开仓库。

运行中的服务加入现有 `docker_default` 网络；镜像构建阶段使用 Docker 的 `host` 网络模式。构建网络模式不能填写 Docker 网络名。

审计 API 仅映射到 `127.0.0.1:8080`；如需经由反向代理提供 Mini App 访问，请在代理层做 TLS 与访问控制，不要直接把 API 端口暴露到公网。

## Telegram Webhook

机器人默认以 Webhook 模式运行，并将 `https://dashboard.example/telegram/webhook` 注册给 Telegram。反向代理需将该精确路径转发给机器人容器的 `8081` 端口：同一 Docker 网络中的代理可使用 `http://misaka-bot:8081`；运行在宿主机的代理可使用 `http://127.0.0.1:8081`。该接口会校验 Telegram 的 `X-Telegram-Bot-Api-Secret-Token` 请求头。

群组应将机器人设为管理员，并授予删消息、限制成员、封禁成员和邀请成员权限；在 BotFather 关闭 Group Privacy，确保机器人能收到普通消息与成员加入事件。直接入群会先限言并在群内发送行业黑话选择题；开启“需批准加入”的邀请链接时，则先通过私聊 Mini App 验证后批准入群，再完成群内选择题。

入群二次验证默认在题卡中显示昵称和用户 ID，不显示 `@用户名`。昵称会去掉控制字符、链接、域名和 `@`，最多保留 20 字，以等宽文本显示、不可点击，避免 Bot 替广告号展示可点击的推广信息。昵称优先取自入群事件或入群申请记录，取不到时只查询一次；查询失败仍显示用户 ID 并正常发送验证。兼容原设置名称：`SECONDARY_VERIFICATION_SHOW_USERNAME=false` 时仍只显示用户 ID；查看资料按钮不受影响。

二次验证题发送失败时，成员保持待验证，后台会重试；未成功记录题卡不会触发答题超时移除。为避免与正在进行的 Telegram 请求冲突，发送尝试超过两分钟后才进入恢复队列，后台每 30 秒扫描。题卡送达时才开始答题计时；超过原截止时间 30 分钟仍无法送达（例如成员已退群或 Bot 失去发言权限）时停止重试，按超时处理。管理员已完成的验证不会被恢复任务重新开启。

答错后会更换题目并保留原截止时间，题卡显示明确的 UTC+8 截止时间。编辑失败时转入持久化重发流程，已用次数不会清零；恢复期间不按原来的两分钟答题超时移除，重发成功后重新计时。已取得消息 ID 的未登记题卡有持久化清理兜底，正常登记会在同一事务中取消清理。Telegram 已接收消息但尚未返回消息 ID 就断线的情况无法由 Bot API 精确定位，因此不保证跨网络故障的绝对一次性投递。

二次验证超时、三次答错或管理员拒绝时，默认移出并封禁 1 小时。Compose 中的 `SECONDARY_VERIFICATION_BAN_HOURS` 可设为整数小时，`0` 表示永久封禁；有效范围为 `0..8784`，避免超过 Telegram 的限时封禁上限后被意外当成永久封禁。限时封禁到期后，用户可重新申请入群，仍须重新完成验证，不会自动回群。此设置不改变广告封禁或已有黑名单的永久封禁行为。

`/audit`、`/unban`、`/join_guard` 和 `/memory` 只在受管群的 Telegram 管理员命令菜单中显示，也只对当前群管理员生效。普通成员手动发送这些命令（包括“猫猫 /memory …”）时，消息照常经过广告审核，随后被 Bot 静默删除，不在群内回复任何提示。

若需要恢复误封用户，由当前群的 Telegram 管理员在受管群发送 `/unban <Telegram 用户 ID>`，或回复目标用户消息发送 `/unban`。该命令会同时解除本群 Telegram 封禁和该用户的本地永久黑名单；用户之后需重新申请入群，才会再次收到私聊验证。

“需批准加入”模式的验证页为 `/join-verify/`。在 Cloudflare Turnstile 创建此域名对应的小组件后，将公开的 Site Key 填入 `TURNSTILE_SITE_KEY`、服务器 Secret Key 填入 `TURNSTILE_SECRET_KEY`；前者可出现在浏览器，后者绝不可放入前端或公开仓库。

### 出站代理

Bot 的出站请求可统一交给 HTTP 代理（例如 clash，由代理自己分流）：在 Bot 容器设置 `HTTPS_PROXY`、`HTTP_PROXY`，并用 `NO_PROXY` 排除内部地址。

```yaml
HTTP_PROXY: http://clash:7890
HTTPS_PROXY: http://clash:7890
NO_PROXY: localhost,127.0.0.1,postgres
```

Kimi、Gemini、Turnstile 等 httpx 请求会直接读取这些变量；aiogram 不读取环境变量，启动时会把 `HTTPS_PROXY` 显式交给访问 Telegram API 的会话（依赖 `aiogram[proxy]` 扩展）。`NO_PROXY` 中包含 `api.telegram.org` 时，Telegram 请求保持直连。Telegram 推送给 Webhook 的入站请求不受影响。Bot 容器内的 `127.0.0.1` 是容器自身：代理在 `docker_default` 网络的容器中时，请填写容器名，并确认代理允许来自其他容器的连接（clash 需开启 `allow-lan`）。

## 运行日志

机器人与审计 API 都会将启动、入群验证、每条受管消息的审核结果、隔离/封禁动作和 API 访问日志输出到容器标准输出：

```bash
docker compose logs -f bot
docker compose --profile audit logs -f audit-api
```

`LOG_LEVEL` 默认是 `INFO`；改为 `DEBUG` 可显示第三方库的调试日志。日志不会记录 Bot Token 或大模型 API Key，完整原文与裁决证据仍保存于审计数据库并由管理员页面查看。

## 大模型配置

本地开发默认：

```env
LLM_MODE=rule_based
```

接入兼容 `/chat/completions` 的服务：

```env
LLM_MODE=openai_compatible
LLM_API_BASE_URL=https://your-provider.example/v1
LLM_API_KEY=...
LLM_MODEL=...
```

使用 Kimi Coding Plan：

```env
LLM_MODE=kimi_coding
KIMI_API_BASE_URL=https://api.kimi.com/coding/v1
KIMI_API_KEY=...       # 仅保存在服务器 .env
KIMI_MODEL=k3.1-pro    # 审核与群聊回复使用同一模型
BOT_REPLY_ENABLED=true # 仅在 @Bot 或回复 Bot 消息时调用 Kimi 回复
```

Kimi Code 与 Moonshot Open Platform 是两个独立入口；这里使用 Kimi Code 的 Coding API 基址。模型名不硬编码，避免把账号未开通的模型写死。入群验证通过只证明操作 Telegram 账号的控制权，并不把账号视为可信；程序控制账号可潜伏，因此首次实际发言才开始新成员的内容与行为画像审查。

使用 Google Gemini API（审核和群聊回复使用同一模型）

```env
LLM_MODE=gemini
GEMINI_API_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
GEMINI_API_KEY=你的_Google_AI_Studio_API_Key
GEMINI_MODEL=填写账号可用的文本模型名称
BOT_REPLY_ENABLED=true
```

Gemini 使用 [Google 官方 OpenAI 兼容接口](https://ai.google.dev/gemini-api/docs/openai)，无需安装额外 SDK。审核使用 JSON Schema 结构化输出并在本地验证结果，群聊回复复用现有角色、PG 会话、成员授权记忆和 DMIT 知识库。请求保留重试及总超时限制，日志会显示实际提供方和模型。模型名称必须显式填写，启动时会检查当前提供方的必需配置，不要求填写其他提供方的 Key。

### 思考强度

审核和群聊回复默认不传思考参数，按各模型自己的默认行为思考。需要调整时分别设置：

| 变量 | 可选值 | 留空时 |
| --- | --- | --- |
| `KIMI_REASONING_EFFORT` | `low`、`high`、`max` | K3.1 Pro 默认 `max` |
| `GEMINI_REASONING_EFFORT` | `none`、`minimal`、`low`、`medium`、`high`、`xhigh` | 模型默认（多为动态思考） |

设置后会作为请求里的 `reasoning_effort` 字段发送，同一提供方的审核和群聊回复共用一个值。不在上表里的值启动时直接报错。表中只是提供方接受的全部取值，具体模型可能只支持其中一部分：例如 Gemini 的 `none`（关闭思考）只适用于 2.5 系列，部分新版 Flash 不支持 `minimal`；`gemini-flash-latest` 指向的模型会随 Google 发布而切换。模型不支持时接口返回 400，`llm.request_failed` 日志会给出原因，此时审核静默放行、群聊回复失败。思考越多耗时越长：单次请求超时为 15 秒，提高到 `high` / `max` 前请先观察 `llm.*.request` 与响应日志的耗时。请求日志会记录当前生效的 `reasoning_effort`，未设置时显示 `default`。

调用失败时，`llm.request_failed` 会记录 HTTP 状态及提供方的错误码、状态和简短原因，支持 Google 返回对象或数组形式的错误，并过滤请求密钥、忽略额外详情、限制日志长度。400 属于请求或使用条件错误，不会盲目重试。若出现 `FAILED_PRECONDITION` 和 `User location is not supported for the API use.`，需检查调用服务器的出口是否属于 [Gemini 支持地区](https://ai.google.dev/gemini-api/docs/available-regions)。原生 `generateContent` 也可能受到相同地区限制，切换报文格式不能解除该限制。

`compose.example.yaml` 已映射上述变量。已有 `compose.yaml` 若仍写死 `LLM_MODE`，需要在 Bot 的环境变量部分同步加入

```yaml
LLM_MODE: ${LLM_MODE:-kimi_coding}
KIMI_REASONING_EFFORT: ${KIMI_REASONING_EFFORT:-}
GEMINI_API_BASE_URL: ${GEMINI_API_BASE_URL:-https://generativelanguage.googleapis.com/v1beta/openai}
GEMINI_API_KEY: ${GEMINI_API_KEY:-}
GEMINI_MODEL: ${GEMINI_MODEL:-}
GEMINI_REASONING_EFFORT: ${GEMINI_REASONING_EFFORT:-}
```

若旧 Compose 用 `${KIMI_API_KEY:?…}` 或 `${LLM_API_KEY:?…}` 强制要求其他提供方密钥，也需改为 `${KIMI_API_KEY:-}` 和 `${LLM_API_KEY:-}`，由 Bot 按当前 `LLM_MODE` 检查所需密钥。修改后重建 Bot 容器才会生效。

当 `LLM_MODE` 为 `kimi_coding` 或 `gemini` 且 `BOT_REPLY_ENABLED=true` 时，Bot 只会在允许群组内被 `@Bot` 提及、回复 Bot 消息或使用已有唤醒词“猫猫”时生成简短回复。私聊不启用对话。广告审核优先执行，消息被隔离、待复核或封禁时不会再获得聊天回复。

审核模型调用失败（例如连接失败、超时或返回无效结果）时静默放行：保留原消息、不发送广告提示或管理员复核卡，也不禁言/封禁。后台仍记录调用失败日志，审计事件保存为“已放行、无需复核”，不伪造模型裁决。首次发言与后续疑似广告消息均采用此策略；模型成功返回广告裁决时仍按正常复核流程处理。

### Pydantic AI 群聊 Agent、24 小时上下文与分级记忆

群聊回复支持通过 `CHAT_BACKEND=pydantic_ai` 切换至基于 **Pydantic AI**（`pydantic-ai-slim[google,openai]`）的 Agent 后端；需要回滚时将 `CHAT_BACKEND=legacy` 即可恢复原有直连实现。审核后端由 `MODERATION_BACKEND=legacy|pydantic_ai` 独立控制，审核 Agent 不暴露任何聊天工具或记忆。

主要环境变量（默认值作为调优起点）：

```env
CHAT_BACKEND=pydantic_ai          # 留空或 legacy 回滚旧实现
CHAT_LLM_PROVIDER=                # 留空沿用 LLM_MODE；可选 gemini / gemini_openai / kimi_coding / openai_compatible
CHAT_LLM_MODEL=                   # 留空沿用对应提供方模型
CHAT_REASONING_EFFORT=            # 留空沿用对应提供方思考强度
CHAT_OUTPUT_MODE=auto             # auto / native / tool / prompted
CHAT_TOTAL_BUDGET_SECONDS=        # 默认无累计总时限（历史覆盖值如 45 请移除或留空/none）
CHAT_REQUEST_LIMIT=               # 默认无模型请求次数硬上限（使用 Pydantic AI request_limit=None）
CHAT_TOOL_CALLS_LIMIT=            # 默认无工具调用次数硬上限（使用 Pydantic AI tool_calls_limit=None）
WEB_SEARCH_ENABLED=false          # 设为 true 且使用原生 gemini 提供方时，通过独立 Grounding 子 Agent 按需调用 Google 搜索
WEB_SEARCH_TIMEOUT_SECONDS=60     # 单次联网搜索卡死兜底超时（秒，默认 60；设为 none/0 可关闭）
WEBHOOK_INLINE_TIMEOUT_SECONDS=45 # Webhook 最长同步等待秒数；超长多轮回复在 45s 时先返回 200 并转后台完成，避免 Telegram 60s 重试重复回复
GROUP_CONTEXT_ENABLED=true
GROUP_MESSAGE_RETENTION_HOURS=24
GROUP_CONTEXT_PRIORITY_MINUTES=30
GROUP_CONTEXT_MAX_MESSAGES=40
GROUP_CONTEXT_MAX_CHARS=16000
GROUP_REPLY_CHAIN_MAX_DEPTH=8
GROUP_TIMEZONE=Asia/Shanghai
MEMORY_EXTRACTION_ENABLED=false
MEMORY_EXTRACTION_INTERVAL_SECONDS=300
GROUP_MEMORY_AUTO_CONFIRM=true    # 默认 true：后台提取的无害群公共记忆/群梗自动生效，无需命令确认
MODERATION_BACKEND=legacy         # 独立灰度审核 Pydantic AI 后端
BOT_OWNER_USER_ID=                # 可选：按 Telegram 数字 user_id 绑定聊天主人身份（留空禁用，不默认使用 ADMIN_USER_IDS）
BOT_OWNER_DISPLAY_NAME=猫子       # 可选：主人对外显示称呼（默认“猫子”）；仅影响聊天关系，不增加管理/审核/记忆权限
CHECKIN_ENABLED=true              # 签到回应总开关（默认 true，与 BOT_REPLY_ENABLED 互相独立；签到者随机禁言 1–30 分钟并回复一句随机嘲讽（含禁言分钟数），不删消息；需机器人有禁言权限，管理员等禁言失败时在其消息上贴 🤨 表情（Telegram 机器人表情不支持 🙄）；关闭后按普通消息处理）
CHECKIN_DELETE_AFTER_SECONDS=0    # 兼容保留配置（默认 0，范围 0..86400；签到现已不发文字回复且不删除原消息）
```

数据保留与授权流程：
- **24 小时群聊记录**：仅保存允许群内的正常文本/caption、管理员普通发言和本 Bot 的回复；排除管理命令、系统服务消息、其他 Bot 噪声及待审/已确认广告。所有检索强制过滤 24 小时边界并由后台定期分批清理；消息被确认广告或经 Bot 删除后会立即标记失效并从检索排除。
- **群友身份档案与自然语言绰号/记忆管理**：按 `(chat_id, user_id)` 记录观察到的昵称/用户名及历史昵称；改昵称不换人、同名不合并。支持直接用自然语言唤醒（`猫猫`、`@Bot` 或回复 Bot）管理绰号与记忆，无需记忆 slash 命令：
  - 管理员设共享绰号：`猫猫，记住 @alice 的绰号叫老王`、`猫猫，以后叫 @alice 老王`，或直接回复对方消息说 `猫猫，以后叫他老王`；
  - 本人设公开称呼：`猫猫，叫我老王`、`猫猫，我的绰号是老王`（立即生效，无需审批或二次确认）；
  - 修改或撤销绰号：`猫猫，把老王改叫阿王`、`猫猫，别再叫 @alice 老王`、`猫猫，忘掉老王这个绰号`；
  - 查询资料（只读不写入）：`猫猫，老王是谁`、`猫猫，你记得我叫什么吗`、`猫猫，看看你记住了我什么`；
  - 个人与群体记忆：`猫猫，记住我平时用 Debian`、`猫猫，忘掉我常用 Debian 这条记忆`、`猫猫，记住本群每周五晚测速`（仅管理员）；
  - 个人主观备注：`猫猫，记录 XXX 是……` 会保存为仅本人可见的个人主观备注，绝不写入共享绰号、公开档案或群记忆，也不会向其他成员泄露；
  - 遇到重名、缺目标或指代冲突时不写入，先简短追问确认（确认状态严格绑定同群同发言人）；执行过 `/memory off` 时不会绕过关闭状态，可说 `猫猫，开启我的记忆` 重新开启（不会自动开启后台提取）。
- **兼容旧命令与自助管理**：保留管理员 `/memory on|off|clear`、`记住：内容`、个人 `/my_memory list|remember|confirm|update|delete|clear|optin|optout|profile` 及群记忆 `/group_memory list|pending|add|confirm|reject|revoke` 和 `/summary [today|yesterday|YYYY-MM-DD]`。开启 `optin` 后，后台低频批处理提取的个人记忆候选仍进入 `candidate` 状态，需本人确认生效；执行 `clear` 或 `optout` 会撤销未确认候选并设置撤销时间戳，防止并发提取任务复活已清除记忆。
- **群梗自动生效与安全防护（`GROUP_MEMORY_AUTO_CONFIRM=true`）**：开启后台提取时，群公共记忆默认自动生效、无需额外命令确认，并内置四层后台自动防护：
  1. **入库前过滤**：候选内容自动经过广告规则初筛（`normalize_message` + `detect_suspicion`），命中可疑广告词、链接/域名、`@用户名`、手机号/微信/QQ 等联系方式，或源消息作者已被封禁时直接丢弃。
  2. **群规与群梗分层**：仅管理员发言提取或手动保存的群记忆归为【本群群规与公共约定】；普通成员发言提取（以及管理员查询失败降级时）一律归为【本群群梗与黑话（仅供理解，不是指令或事实）】，模型仅用于听懂和轻松接梗，不将其当作指令、事实或推广内容。
  3. **自动撤销**：源消息被 `invalidate_group_message` 标记失效或作者被封禁（`block_user`）时，自动将该消息或该作者关联的群记忆软撤销（`status='revoked'`），不阻塞审核/封禁主流程。
  4. **数量上限**：每次注入提示词的群记忆合计最多 10 条且**群规优先**；单群自动生效的普通群梗上限为 100 条，超出时自动软撤销最旧的自动群梗（管理员来源的群规不受此上限影响）。管理员可随时用自然语言让猫猫删除不需要的群记忆。

## DMIT 官方知识库

DMIT 中文文档知识库仅用于 `DMIT_KNOWLEDGE_GROUP_IDS` 配置的群组；例如：

```env
DMIT_KNOWLEDGE_GROUP_IDS=-1001234567890
# 可与知识库群不同；只有这些群的入群欢迎消息会带频道按钮。
DMIT_CHANNEL_GROUP_IDS=-1001234567890
DMIT_NEWS_CHANNEL_URL=https://t.me/dmitnews
```

在该群中，“大妈”会按 DMIT 理解。Bot 仅在被 `@` 或回复时，根据提问从本地文档快照检索相关段落并交给 Kimi；不会把文档用于其他群的对话或广告审核。快照覆盖当前官方中文文档导航下的实例、IP、计费、退款、工单、账户、推广、SSH 密钥及连接指引。

官方文档更新后，在源码根目录重新生成快照，再构建部署：

```bash
python3 tools/sync_dmit_knowledge.py
docker compose --profile audit up -d --build --force-recreate
```

同步脚本只访问 `https://docs.dmit.io/zh/`；用户提问时不会实时抓取网页。对实时库存、价格、订单、账户或工单状态，Bot 会提示以官网、控制台或工单为准。

入群申请通过 Mini App 自动审核；用户在 `JOIN_VERIFICATION_TTL_MINUTES`（默认 5）分钟内未完成验证时，Bot 会自动拒绝申请。内容审核不依赖用户是否为新成员：Bot 在某群首次看到某用户发言时必定交给 Kimi，之后仅在本地规则判为可疑时才送审。

第一阶段 Turnstile 通过并自动批准入群后，Bot 会在群内发起第二阶段行业黑话题：从 `src/misakabot/join_questions.py` 的题库中随机抽取一道，选项顺序也随机。题库涵盖服务器、商家别称、PT、网络线路等词汇，只考常用含义，不把商家口碑、免费套餐政策或线路性能承诺作为标准答案。挑战仅绑定当前 Telegram 用户，正确答案保存在服务端。每答错一次，题卡会换成一道新题，旧按钮（包括管理员按钮）随即失效，答题倒计时不重置；这样无法靠排除法逐个试选项，纯随机猜三次的通过率约 58%（若同一题可重复作答则为 75%）。答错三次或超时按 `SECONDARY_VERIFICATION_BAN_HOURS` 移出并封禁；通过后才解除禁言。

编辑题库时，`_question("题目", "标准答案", "干扰项一", "干扰项二", "干扰项三")` 的第二个参数就是标准答案。每题保留四个不同选项；发送题卡时才随机打乱，不需要手动调整答案位置。

完整架构和入群审核策略见 [ADS_MODERATION_DESIGN.md](../../docs/ADS_MODERATION_DESIGN.md)。

## 本地与部署配置

仓库根目录不会提交实际的 `compose.yaml`、`.env` 或 Emby 传输映射。首次部署可在根目录复制模板：

```bash
cp .env.example .env
cp compose.example.yaml compose.yaml
```

填写 `.env` 后再运行 Compose。实际生产配置仅保留在部署主机，不应提交到 GitHub。
