# 多机器人群聊协同 & 上下文拼接 审计

> **落地状态**：已实现。机制、飞书权限清单、配置项与验证步骤见
> [`multibot-group-collaboration.md`](./multibot-group-collaboration.md)。
> 本文件保留当时的诊断证据，作为改动依据。

审计范围：`backend/modules/channels/*`、`backend/modules/agent/loop.py`、`backend/modules/agent/session_gate.py`
结论一句话：**群里有多个机器人时上下文确实是碎的，但不是一处拼接 bug，而是「平台事件层 → 会话路由层 → 历史渲染层」三段都只做了半个方案。** 现在的镜像机制是单向补丁，能把别人的发言「看见」，不能让别人「记得」。

---

## 一、先看结论：四个症状对应的根因

| 症状 | 直接根因 |
| --- | --- |
| 群里上下文没有连续性 | R1 事件层只收到 @ 自己的消息；R2 每个机器人一个独立会话，历史只读自己那一份 |
| 让 A 去问 B，B 完全听不懂 | R1 + R2 + R4（不区分「是人还是机器人」）+ 没有任何跨机器人投递工具 |
| 多个机器人抢答 / 重复回复 / 各说各话 | R5 mention 判定兜底太宽；关掉「必须 @」时全员响应无仲裁 |
| 模型把别人的话当成自己说过的 | R3 镜像单向 + assistant 历史被强制降级成纯文本，丢了机器人归属 |

---

## 二、逐层证据

### R1 事件层：机器人天生只看到「碎片」

`backend/modules/channels/feishu.py:484-491`

```python
if is_group_chat:
    if not bool(getattr(self.config, "group_enabled", True)): return
    if bool(getattr(self.config, "group_require_mention", True)):
        if not await self._is_bot_mentioned(msg_data):
            logger.debug(f"[Feishu] Group message without bot mention, ignored: {message_id}")
            return
```

`group_require_mention` 默认 `True`（`backend/modules/config/schema.py:496`）。也就是说：**群里别人 @ 另一个机器人、或者两人在闲聊，本机器人连事件都拿不到，直接 return。** 飞书侧也是同一套逻辑——机器人默认只推送「@ 了本机器人」的群消息，其他机器人发的消息要单独申请 `include_bot` 权限才会推过来（官方文档：需 `im:message.group_at_msg.include_bot:readonly` 或 `im:message.group_msg.include_bot:read`）。

所以「上下文不连续」的第一层不是模型记不住，是**消息压根没进这个机器人的进程**。

另外 worker 没有采信 `sender_type`：

`backend/modules/channels/feishu_websocket_worker.py:112-130` 只塞了 `sender_id / sender_name / chat_type / mentions`，**没有 `sender_type`**。飞书官方明确说「可通过 sender_type 字段区分消息发送者是 user 还是 bot」，这里丢掉了。于是一个机器人给另一个机器人发的消息，在我们系统里和普通用户发的消息长得一模一样。

### R2 会话层：一个机器人一个会话（这是设计，不是 bug）

`backend/modules/channels/inbound_utils.py:167-192`

```python
use_primary_group_context = supports_primary_group_shared and is_group and source_account_id == _PRIMARY_ACCOUNT_ID
context_owner_account_id = _PRIMARY_ACCOUNT_ID if use_primary_group_context else source_account_id
session_scope = "group_shared_primary" if use_primary_group_context else ("group_independent" if is_group else "private_independent")
```

只有 `account_id == "default"` 那个机器人才走群共享会话，**其余机器人 `group_independent`，各自一条 Session**。测试也把这个行为钉死为预期（`tests/test_channel_handler_characterization.py:145-155`，注释原文：*"非主账号的群聊走独立会话"*）。

历史读取只看本会话（`backend/modules/channels/persistence.py:155-176`，`where(Message.session_id == session_id)`）。所以 B 的上下文里永远只有「发给 B 的话」，A 和用户聊了 20 轮，B 一无所知。

### R3 镜像层：只单向、且写回去就丢了说话人

`backend/modules/channels/sessions.py:210-254` 的 `_mirror_group_exchange_to_primary_context`：

- 触发条件 `supports_primary_group_shared and is_group and source_account_id != "default"` —— **只有「非主 → 主」一个方向**；
- 主机器人的发言不会回写进其他机器人的会话；
- 全仓只有一处调用（`turn.py:146`），在主机器人之外没有任何反向或环形同步。

更关键的是渲染层把归属抹掉了：

`backend/modules/channels/inbound_utils.py:231-248`

```python
if role == "user":
    return f"[群聊消息][{scope_label}][发送者:{sender_name}][目标:{target_bot_label}]\n{content}"
if role == "assistant":
    # 助手历史只保留纯文本，避免模型把内部机器人标签复述到实际回复里。
    return content
```

user 消息有「发送者/目标机器人」，**assistant 消息一律裸文本**。于是主会话的历史长这样：

```
U [发送者:张三][目标:机器人[B]] 帮我查下财报
A B 的回答（裸文本）
```

主机器人在下一轮读这段历史时，会把 B 的回答当成**自己说过的话**——认错账、重复作答、答非所问，都会从这里长出来。这是「好蠢」里最直接的观感来源。

### R4 身份层：系统里没有「机器人同事」这个概念

- 模型侧只有 `## Channel: feishu | Chat ID: oc_xxx | Account ID: bot2`（`backend/modules/agent/context.py:931-936`）。没有机器人名、没有「群里还有哪些机器人」、没有「本轮是同事机器人在向你提问」。
- 工具侧只有 `send_media` 能往当前会话发文件，**没有任何「把任务移交给某个机器人」「给某个机器人发消息」的工具**（`backend/modules/tools/setup.py` 注册清单里没有 handoff 类工具）。
- 所以 A 想找 B，只能靠 A 在群里输出一句带 @ 的文本——而这句话能不能作为事件到达 B，取决于 B 有没有 `include_bot` 权限（见 R1）。就算到了，B 也只会把它当成「某个用户名叫 ou_xxx 的人说的话」，落在 B 自己的独立会话里。

### R5 抢答：mention 判定兜底过宽

`backend/modules/channels/feishu.py:838-858`

```python
# 机器人身份接口不可用时，单条 @ 视为在叫机器人，避免群聊完全失联。
return len(mentions) == 1
```

`_get_bot_identity` 拿不到 tenant token 或接口失败时（`feishu.py:763-800`），**任何只有 1 个 @ 的消息都会被判定为「在叫本机器人」**。三个机器人同时处于这个降级状态，就是三条回复一起涌进群。

同时 `group_require_mention=False` 时没有任何仲裁：每个机器人都会处理群里每一条消息。

### R6 插话拼接：多人同时说话会被压成一个匿名块

这是字面意义上的「拼接问题」：

- `backend/modules/agent/session_gate.py:158-186`：排队消息用 `"\n".join(...)` 合成一段纯文本；
- `backend/modules/agent/loop.py:735-751`：注入时统一包一句

```python
"（同一会话中用户补充了以下内容，请一并考虑）\n{injected}"
```

在群里，张三和李四先后 @ 机器人时，模型看到的是**一个没有署名的合并块**，而数据库里却是两条带 sender 的独立消息。下一轮重建历史时又是两条——同一段内容，两轮之间「谁的、几句话」都对不上。

### R7 回复不带 @、非话题群没有锚点

`feishu.py:514-518`：`reply_to = chat_id`，回复发到整群，不带 `@提问者`。多个机器人同时回复时，人看不出谁在回应谁；非话题群里也没有消息级锚点。这是「群里看起来很蠢」的交互层放大器。

### R8 顺带发现：会话按名字查，不校验 owner（跨租户串味风险）

`backend/modules/channels/sessions.py:133-148` 与 `manager.session_name_matches`（`backend/modules/session/manager.py:15-20`）都只按 `Session.name` 前缀匹配，**没有 `owner_id` 过滤**。而 `handler_router.resolve_account_owner` 允许同渠道不同账号归属不同用户。于是：管理员的主机器人和某个普通用户的 bot2 在同一个群，bot2 镜像写入时按 `feishu:default:oc_xxx` 查到并写入的，可能是**别人的会话行**。多租户场景下这条需要单独修。

---

## 三、修复方案（按可落地优先级）

### P0 — 让群聊有唯一事实源（改 channels 层，2~3 天）

1. **新增「群时间线」表** `group_timeline`（channel + group_chat_id + thread_id 维度），写入**所有**能拿到的群消息（含未 @ 本机器人的、其他机器人发的），字段：`msg_id / sender_id / sender_name / sender_type(user|bot) / sender_bot_account / target_bot_account / content / created_at`。
2. **每轮重建历史时改为**：本会话历史 ∪ 群时间线窗口（按条数/时间窗），统一渲染为
   `[时间][发送者:张三|机器人B][目标:机器人B] 内容`，**自己说的标 `我(机器人A)`**，别人的发言绝不伪装成 assistant 自有消息。
3. **assistant 历史带上机器人归属**（`_format_message_for_model` 里 assistant 分支补 `[机器人:B]` 前缀，或在消息层拆成 `role=user, name=[机器人B]`）。这一条单独就能显著改善「认错账」。

### P1 — 让消息真的能流动（改渠道权限 + worker，1~2 天）

4. **飞书权限**：至少给需要协同的机器人配 `im:message.group_at_msg.include_bot:readonly`；要完整上下文就给 `im:message.group_msg.include_bot:read`。
5. **worker 采 `sender_type`**，并把 bot open_id 与本地 `account_id` 建立映射表（`/bot/v3/info` 已经能拿到自己的 open_id，注册进同一张表即可）。
6. **历史回填**：启动/进群时用 `GET /open-apis/im/v1/messages`（需 `im:message` + `im:message.group_msg`）拉最近 N 条补齐断档，避免「进程重启即失忆」。

### P2 — 让协同变成协议（1 周）

7. **路由仲裁**：群内消息按「@ 了谁」决定谁做主答；未被 @ 的机器人**只读加入上下文，不产生回复**。`_is_bot_mentioned` 去掉 `len(mentions)==1` 兜底，改为「身份解析失败则不响应并告警」。
8. **加 `handoff_to_bot` 工具**：不需要真的在群里 @，直接走内部总线把任务投给目标机器人 handler（带上下文摘要 + 期望产物），返回确认。省掉「bot @ bot 是否触达」这个平台不确定性。
9. **防环**：bot→bot 链路带 `chain_id` 与跳数上限（2~3），同一 chain 不重复触发。
10. **回复体验**：卡片 @ 提问者、标题里带机器人名；话题群继续用 `thread_reply_message_id` 锚定。

### 快速验证（10 分钟就能确认判断）

- 看日志里 `[Feishu] Group message without bot mention, ignored` 的条数：如果群里对话期间这个数很大，R1 成立。
- 把 `group_require_mention` 设为 `False`，群里说一句话：如果三台机器人同时回复，R5 成立。
- 在群里让 A 回答一句，再立刻让 B「接着刚才说」：B 如果完全不知道上文，R2 成立。
- 反查主机器人的会话记录：里面 B 的回答是不是以 `role=assistant` 存的（`R3` 成立）。

---

## 四、一句话给产品侧

现在的「多机器人协同」实际上是**「一个主机器人 + N 个各自失忆的分身，靠单向镜像勉强凑出一点共同记忆」**。要做成能对标 PM 职责的群内协同，需要把「群」提升为一等公民（群时间线 + 群级身份 + 群内路由），而不是继续在「会话」这一层做镜像补丁。

参考：
- 接收消息事件与权限（含 `sender_type`、`include_bot`）：https://open.feishu.cn/document/server-docs/im-v1/message/events/receive?lang=zh-CN
- 获取会话历史消息 `im/v1/messages`：https://open.feishu.cn/document/server-docs/im-v1/message/list?lang=zh-CN

---

## 五、落地后的批判性审查记录

实现完成不等于可用。以下是回看代码 + 用真实表结构跑链路时找出来的问题，都已修并补了测试：

| # | 问题 | 后果 | 修法 |
| --- | --- | --- | --- |
| 1 | `/new`、`/clear` 只换了 Session，历史却改读共享时间线 | 命令看起来没生效，换会话后模型仍看得见旧对话 | 写 `kind=reset` 边界（按账号 + 话题），重建历史时过滤边界之前的条目 |
| 2 | 时间线裁剪按 `id` | 历史回填的旧消息 `id` 更大，裁剪会把新消息删掉、留下旧的 | 改为按 `created_at` 定位第 N 新的条目再删除更旧的 |
| 3 | 时间线**写入走全局库**（`record_entry` 没传 `session_factory`），读取走 `self.db_session_factory` | 单实例下恰好是同一个库，看不出来；多实例/测试下「写 A 库、读 B 库」，历史永远为空 | 所有写入点显式传 `session_factory=self.db_session_factory` |
| 4 | 时间线为空回退会话表时，无条件剥掉「最后一条 user」 | 会把别人的发言当成当前消息删掉，老会话第一轮直接失忆 | 改为按内容匹配剥离；并用「除当前这条外是否还有条目」判断该不该回退 |
| 5 | 写入失败仍标记「已记录」（`_reply_recorded` / `_timeline_recorded`） | 以为记下了其实没记，下一轮上下文缺一条且无告警 | 依据 `record_entry` 返回值设置标记，失败留给渠道层重试 |
| 6 | 群历史只按条数限制（默认 100 条 × 单条 6000 字） | 繁忙群一轮就能塞进十几万 token，直接撑爆上下文 | 增加 24000 字符总上限，超出丢最旧整条 |

另外补了两处防御性校验：`handoff_to_bot` 拒绝把任务交给自己（`resolve_bot_target` 本来已排除自身，
但账号配置与真实账号不一致时仍可能自指）；群历史按字符预算**先挑选再合并**，避免「合并成一条后
超限、丢最旧一条等于清空历史」。

需要如实说明的三点：

- **没有在真实飞书租户上验证**。`include_bot` 的实际推送行为、post 解析字段、`im/v1/messages` 返回结构、卡片 @ 的渲染，都按官方文档推断；上线前必须按权限清单逐项核对日志。
- **「时间线包含没 @ 本机器人的消息」是有条件的**：需要 `include_bot` 权限或 30 条首次回填。真正不受权限限制的支点是：**每个机器人自己的回复都会写进同一张表**，所以 A 说过的话，B 下一轮一定看得到。
- **`messages` 表与 `group_timeline` 双写、群历史只读后者**：两者可能分叉（例如时间线写失败而消息表成功）。这是有意的取舍——宁可少一条，也不要两个来源互相污染；代价是排障时要分清「这条在哪个表里」。

测试基线：`1368 passed`（含新增的注入工厂、老会话只回退一轮、重置边界、归属标记、跳数上限等用例）。
