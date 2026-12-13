# 多机器人群聊协同：实现与运维

> 对应审计：`docs/multibot-group-context-audit-2026-11-29.md`
> 代码入口：`backend/modules/channels/group_timeline.py`、`backend/modules/tools/handoff.py`

## 1. 现在的机制（三件事）

### 1.1 群时间线 = 唯一事实源

新增 `group_timeline` 表（一个群/话题一条时间线），记录：

- 人发的消息（**只要该消息能送达本机器人**：@ 本机器人的一定送达；未 @ 的要靠
  `include_bot` 权限或首次进群回填才拿得到）
- 机器人发的消息（自己的、同事机器人的）
- 机器人之间的任务移交（`kind=handoff`，带 `chain_id`）

写入点：

| 位置 | 覆盖的消息 |
| --- | --- |
| `feishu.py::_process_message` | 飞书事件送达的每条群消息，在 mention 过滤**之前**写入（未 @ 本机器人也不丢） |
| `persistence.py::_record_inbound_group_message` | 其他渠道（企业微信/钉钉/QQ）进入处理器后写入，用 `_timeline_recorded` 去重 |
| `feishu.py::_record_outbound_group_message` | 命令回执、定时推送等主动发出的群消息 |
| `persistence.py::_record_group_bot_reply` | 每轮 Agent 回复（流式与非流式都覆盖） |

约束：

- 唯一键 `(channel, chat_id, message_id)`，同一条消息重复投递不会重复入库；
- 单群最多保留 1200 条，超过后按批裁剪最旧的 200 条；
- 按 `created_at` 排序，历史回填插入的旧消息不会跑到最新消息后面；
- 写入与读取必须用**同一个**连接工厂（`self.db_session_factory`）：写入若走全局库，
  多实例/测试场景会出现「写 A 库、读 B 库，历史永远为空」。

### 1.2 上下文重建：归属必须正确

每轮构建历史时，群会话不再读「自己那条 Session 的消息表」，而是从时间线渲染：

- **自己说的话** → `role=assistant`，纯文本（保持原有行为，避免模型复述内部标签）；
- **其他人的发言、同事机器人的发言** → `role=user`，带
  `[群聊消息][时间][发送者:张三|机器人[B]（同事机器人）][目标:机器人[A]]`；
- 连续同角色消息会合并成一条，保证 role 交替（Anthropic 要求 user/assistant 交替）；
- 首条如果是 assistant 会被丢弃（避免以助理发言开场）；
- 每轮注入的群历史还有 **24000 字符**总上限：超了先丢最旧的整条，再补齐「首条必须是 user」。

老会话迁移：如果这个群的时间线里**除当前这条以外没有任何记录**，说明是功能上线后的
第一轮，此时回退读会话消息表（并按内容匹配剥掉当前这条），让升级前的历史不断档；
一旦群里有第二条消息，就只信时间线，避免两个来源重复喂同一条。

这条规则解决的是最伤人的一个 bug：镜像进主会话的「其他机器人回答」以前是 `role=assistant` 裸文本，主机器人会把它当成**自己说过的话**。

### 1.3 协作协议：`handoff_to_bot`

工具入参：`target`（账号或显示名，如 `bot2`、`分析师`、`机器人[PRD助手]`）、`task`、`wait_seconds`（0=异步，>0=同步等待）。

执行路径：

1. 校验：必须在群聊、目标必须是同渠道已配置且启用的机器人、本账号 `handoff_enabled=true`；
2. 防环：沿用 `_handoff.chain_id`，跳数 +1，超过 `handoff_max_hops` 直接拒绝；
3. 走**进程内消息总线**把任务以 `sender_type=bot`、`sender_id=bot:<account>` 投递给目标机器人的会话（不依赖飞书 `@` 权限）；
4. 目标机器人在群里可见地回复，回复写入同一条时间线并带同一个 `chain_id`；
5. `wait_seconds>0` 时轮询时间线等待对方回复，把内容带回当前轮次（上限受工具超时约束，默认约 50s）；
6. 群内播报一条 `🔁 已把任务移交给 机器人[X]：…`，让人看见「谁把什么交给了谁」（播报不进模型上下文）。

此外：

- 源机器人最终回复里会带上 `已移交给 机器人[X]` 的确认，模型不会假装自己完成了对方的工作；
- `## Group Peers` 段落会把同渠道的其他机器人名单注入动态上下文，模型知道「可以找谁」。

## 2. 飞书权限清单（必须配，否则协同是「静默失效」）

| 权限 / 能力 | 用途 | 缺失表现 |
| --- | --- | --- |
| `im:message`（接收消息事件） | 基础收发 | 完全收不到消息 |
| `im:message.group_at_msg` | 群里 @ 机器人时收到消息 | 群里 @ 了也不回 |
| `im:message.group_at_msg.include_bot:readonly` | **接收其他机器人 @ 本机器人** | 同事机器人叫你，你收不到（无报错） |
| `im:message.group_msg.include_bot:read` | 接收群里**所有**消息（含机器人发言） | 时间线只能看到 @ 自己的消息 |
| `im:message.group_msg` + `im:message` | 历史消息接口 `im/v1/messages` 回填 | 回填失败，进程重启后断档 |
| `application:bot.basic_info:read`（或 `bot/v3/info` 可用） | 取机器人自身 open_id，用于判断「是否 @ 我」 | 身份解析失败 → 多账号场景下禁用「单 @ 兜底」，群里可能不回 |

飞书的失败是**静默**的：没有「权限自检」接口，缺权限时事件就是不推。因此这里给了两个可观测点：

- 日志 `[Feishu] 群历史回填跳过：code=…` —— 回填权限不足；
- 日志 `机器人身份解析失败，多账号场景已禁用「单 @ 兜底」` —— 身份/权限问题，同时会说明需要 `include_bot`。

## 3. 配置项

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `group_context_enabled` | `true` | 群聊是否使用共享时间线（关掉即回到旧的「每机器人独立会话」） |
| `group_context_max_messages` | `100` | 每轮最多带多少条群历史 |
| `group_context_window_hours` | `72` | 回看时间窗（小时） |
| `handoff_enabled` | `true` | 是否允许把任务移交给同事机器人 |
| `handoff_max_hops` | `3` | 协作链路最大跳数（防 A→B→A 死循环） |
| `group_reply_mention_sender` | `true` | 群聊回复是否 @ 提问者（仅对普通用户，不 @ 机器人） |
| `group_backfill_enabled` | `true` | 首次进入某群时是否回填历史 |
| `group_backfill_limit` | `30` | 回填条数（飞书单页上限 50） |

配置粒度是「渠道 + 账号」，`channels.feishu.accounts.bot2.group_context_enabled=false` 可以只对某个机器人关掉共享上下文。

## 4. 行为语义（会不会抢答）

- `group_require_mention=true`（默认）：**只回复 @ 了自己的消息**；没 @ 的消息仍然进时间线，供其他机器人参考，但不会产生回复。
- `group_require_mention=false`：收到就回复；多机器人场景下不建议开，否则全群消息会被所有机器人各回一遍。
- `_is_bot_mentioned` 的「单 @ 兜底」只在**本渠道只配置了一个飞书机器人**时生效；配置了多个账号时，身份解析失败会直接不回复并告警，避免「@ 了别人，所有人都跳出来」。
- 只 @ 不带正文：会替换成一句提示 `（对方只 @ 了你，没有写具体内容…）`，让模型有落点，不再「已读不回」。
- 机器人之间的 @：飞书要求用**富文本 post**，卡片 markdown 里的 `@` 不会触发对方。我们的 handoff 走内部总线，不依赖这个；收到外部机器人的 post @ 时，worker 会解析 `tag=at` 并补齐 mentions，normal 情况能正确识别。
- 主机器人镜像：只对管理员（`owner_id` 为空）启用，避免普通用户的机器人把对话写进 `default` 会话造成跨租户串味。

## 5. 三分钟验证

1. **看库里有没有时间线**（不需要 UI）：
   ```
   sqlite3 data/countbot.db "select datetime(created_at), sender_name, sender_type, substr(content,1,30) from group_timeline order by created_at desc limit 20;"
   ```
2. **双机器人场景**：群里 @ 机器人 A 让它「把这个任务交给 B」。预期：
   - 群里出现 `🔁 已把任务移交给 机器人[B]：…`；
   - B 在自己的会话里回复（因为它拿到了 A 的移交消息，且历史里有群时间线）；
   - A 的回复里会转述 B 的结论（如果 `wait_seconds>0`）。
3. **连续性**：让人在群里 @ A 聊三轮，再 @ B 问「刚才聊到哪了」。B 能说出上一轮结论，说明时间线生效。
4. **不抢答**：只 @ B 一句话，A 不应该回复；B 的回复应带 `@提问者`。

## 6. 已知限制

- **共享依赖同一个数据库**。多机部署需要共享 DB（当前 SQLite 适合单机/单实例）；否则时间线各写各的。
- **`handoff_to_bot` 走进程中转**：多个机器人必须在**同一个进程**（同一套 channel manager）里运行；
  拆成多进程部署时总线不通，只能回退到飞书原生 @（需要 `include_bot` 权限且必须发 post）。
- **`/compact` 与共享上下文不同源**：`/compact` 压缩的是会话摘要，不裁剪群时间线；
  群历史由 `group_context_max_messages` + 24000 字符上限控制。想彻底重开一段，用 `/new`。
- **时间线在群内是共享的**：同一群里不同租户的机器人会看到同一份群消息。这符合「群里所有人都能看到」的平台语义，但如果你不希望这个机器人看到「没 @ 它」的消息，把该账号的 `group_context_enabled` 关掉。
- **时间线覆盖范围受渠道权限约束**：飞书未配 `include_bot` 时，只能记录到 @ 本机器人的消息
  与首次进群回填的 30 条；「同事机器人说了什么」依赖它自己的回复被写进来（这条不受权限限制）。
- **外部机器人**（不是本系统配置的账号）无法 `handoff`，只能靠飞书原生 @（需要 `include_bot` 权限，且必须 post）。
- **同步等待受工具超时约束**（默认 60s，实际预算约 50s）；更长的协作请用异步模式，下一轮从上下文里取结果。
- **飞书权限无法自检**，只能靠日志诊断；上线前请按第 2 节逐项勾选。
- **发送失败可能留下「幽灵发言」**：回复是在发送前写入时间线的，若渠道发送失败，时间线里
  仍会留下这条内容。概率低，但如果看到「机器人说过但群里没有」，按这个方向排查。
- 时间线保留上限为单群 1200 条；超长群聊会丢最旧的消息（可按需调 `MAX_ENTRIES_PER_CHAT`）。

## 7. 一个 PM 场景（对标 TAG 的用法）

群里有三个机器人：`主控`（PM）、`分析师`（数据）、`文档`（产出）。

主控的系统提示词只需要一条规则：

> 你是群里的 PM。收到需求先拆成「数据」「文档」两部分：数据类用 `handoff_to_bot(target="分析师", wait_seconds=45)`，文档类用 `handoff_to_bot(target="文档")`；汇总时注明每条结论是谁给的，不要假装自己查过数据。群里其他人的发言以 `[群聊消息][发送者:…]` 开头，那不是你说的。

这样一轮里：主控拆解 → 同步拿到分析师结论 → 异步交给文档 → 在群里给出带署名的汇总；全程群里可见，其他机器人下一轮也能接上。

## 8. 改动清单

| 文件 | 改动 |
| --- | --- |
| `backend/models/group_timeline.py` | 新增 `group_timeline` / `channel_bot_identities` 两张表 |
| `backend/modules/channels/group_timeline.py` | 时间线读写、渲染、合并、链路回复查询 |
| `backend/modules/channels/peers.py` | 同事机器人名单与目标解析 |
| `backend/modules/channels/inbound_utils.py` | assistant 归属标记、sender_type、群上下文格式 |
| `backend/modules/channels/persistence.py` | 群历史从时间线重建、入站/出站记录 |
| `backend/modules/channels/sessions.py` | 会话查询按 owner 隔离、镜像归属 |
| `backend/modules/channels/handler.py` | 入站记录、插话说话人标签 |
| `backend/modules/channels/turn.py` / `direct_route.py` | 回复写入时间线 |
| `backend/modules/channels/feishu.py` | mention 前记录、post 解析、sender_type、严格 @ 判定、空 @ 兜底、回复 @ 提问者、历史回填、身份登记 |
| `backend/modules/channels/feishu_websocket_worker.py` | 透传 `sender_type`、解析 post 的 `at` |
| `backend/modules/tools/handoff.py` | `handoff_to_bot` 工具（防环、同步等待、播报） |
| `backend/modules/agent/session_gate.py` | 插话合并带说话人 |
| `backend/modules/agent/context.py` | `## Group Peers` 注入 |
| `backend/modules/config/schema.py` | 新增群共享/移交/回填配置 |
| `backend/modules/channels/bus_registry.py` | 工具侧访问进程内总线 |
| `tests/test_group_timeline.py` | 8 个单测（归属、合并、去重、排除、链路回复、目标解析、私聊拒绝、跳数上限、正常移交） |
