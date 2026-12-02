# astrbot_plugin_smart_context_saver

面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（v4.27+）的 **双模型协同省流与群聊智能引用锚定插件**。

适合用昂贵旗舰模型（如 Gemini / Claude / GPT 等）作为机器人主力大脑、但又想在高频私聊与热闹 QQ 群聊中把 Token 消耗压低 70%–90% 的场景。

## 核心能力

### 1. 历史图片 Base64 自动剥离（省流头号利器）
- 多模态聊天中，几张旧图片的内联 `data:image/...;base64,...` 往往会把单次请求上下文撑到几十万甚至上百万字符；
- 本插件在 `on_llm_request` 阶段自动保留最近 N 条消息的原图，将更早历史中的巨型 Base64 图片替换为 `[历史图片]` 轻量占位符，**不丢对话语义、直接砍掉绝大部分无效输入 Token**。

### 2. 双模型协同：轻量小模型滚动摘要 → 旗舰主模型思考回复（可选）
- 可配置一个极低成本的高速小模型（如阿里云百炼 `qwen3.7-flash`、DeepSeek 等，Qwen 系列自动关闭思考模式以压低延迟）；
- 当上下文超过设定轮数时，由小模型将更早历史压缩为简明脉络摘要（带内容哈希缓存，不频繁刷新以免破坏主模型 Prompt Cache），只把「精简摘要 + 最近原文」交给旗舰主模型思考回复；
- 若你已启用 AstrBot v4 原生 `agent_runner.config.compression`（并将压缩模型指向低成本模型），可保持 `enable_rolling_summary: false`，与原生压缩完美互补、避免重复摘要。

### 3. 群聊智能引用锚定（QQ 原生 `Reply` 气泡）
- 在群聊中多人穿插发言、或机器人自主插话/兴趣词接梗时，直接发纯文本经常让人看不出在回谁；
- 本插件在内存中维护每个群最近 15 条消息的轻量环形队列，在 `on_decorating_result` 阶段自动为回复挂载精准引用：
  - **快路径（0 延迟、0 Token）**：明确 `@机器人` 且触发消息正是群内最新一条时，直接引用该消息；
  - **智能锚定（~0.4s，约 ¥0.0001/次）**：自主插话、喊名唤醒或多人连续发言时，由轻量小模型判断机器人即将发出的内容最明确在回应哪一条群消息，自动注入 QQ `Reply(id=...)`；若属于面向全群的泛泛寒暄则自动不强行引用；
  - **零冲突**：若回复已携带 `Reply`（如海龟汤等自带引用的插件）则自动跳过；超时或网络异常自动平滑回退，绝不阻塞回复。

### 4. 内置运维指令
- `/省流统计`（别名 `/saver_stats`）：查看本次启动以来剥离的历史图片数、估算节省 Token 数、滚动摘要次数以及群聊引用锚定命中统计；
- `/瘦身历史 [保留轮数]`（别名 `/slim_history`，仅管理员）：一键清理当前会话数据库中已膨胀的旧对话与历史图片 Base64（默认保留最近 16 轮）。

---

## 安装方式

### 方式一：AstrBot WebUI 安装（推荐）
1. 打开 AstrBot WebUI → **插件管理** → **安装插件**；
2. 粘贴仓库地址：
   ```text
   https://github.com/Xiyuuu2333/astrbot_plugin_smart_context_saver
   ```
3. 在插件设置页中确认 `aux_provider_source_id` 与 `aux_model`（默认为 `qwen` / `qwen3.7-flash`），保存并重载即可。

### 方式二：手动克隆安装
```bash
cd <你的 AstrBot 数据目录>/plugins
git clone https://github.com/Xiyuuu2333/astrbot_plugin_smart_context_saver.git
```
重启 AstrBot 或在 WebUI 重载插件即可。

---

## 配置项说明

对应 [`_conf_schema.json`](./_conf_schema.json)，均可在 WebUI 可视化调整：

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 插件总开关 |
| `aux_provider_source_id` | `"qwen"` | 辅助小模型来源 ID（复用 `cmd_config.json` 中 `provider_sources` 的 API Base、Key 与代理） |
| `aux_model` | `"qwen3.7-flash"` | 辅助轻量模型名（Qwen 系列自动关闭思考模式） |
| `enable_b64_strip` | `true` | 是否剥离旧消息中的巨型图片 Base64 |
| `keep_recent_image_messages` | `4` | 保留原图 Base64 的最近消息条数 |
| `enable_rolling_summary` | `false` | 是否启用小模型滚动摘要（若未开 AstrBot 原生压缩建议开启） |
| `summary_trigger_turns` | `18` | 触发滚动摘要的用户轮数阈值 |
| `summary_keep_recent_turns` | `8` | 滚动摘要后保留原文的最近轮数 |
| `enable_quote_anchor` | `true` | 是否启用群聊回复智能引用锚定 |
| `anchor_buffer_size` | `15` | 每个群内存中保留的近期消息条数 |
| `anchor_max_age_seconds` | `900` | 引用锚定有效回溯窗口（秒，默认 15 分钟） |
| `anchor_timeout_seconds` | `8` | 小模型锚定超时（秒），超时自动回退触发消息 |

---

## 搭配建议（极致省流组合）

1. **AstrBot 原生上下文压缩**：在 WebUI → 模型/Agent 配置中，将 `compression.max_turns` 设为 `20`、`overflow_strategy` 设为 `llm_compress`、`provider_id` 设为低成本模型（如 `qwen/qwen3.7-flash`）；
2. **配合本插件**：开启 `enable_b64_strip: true` 与 `enable_quote_anchor: true`，既省下历史图片与超长上下文的昂贵输入，又让旗舰主大脑在群聊中精准引用回复；
3. **配合分段回复插件**：如果你同时使用了第三方分段回复插件（如 `astrbot_plugin_custome_segment_reply`），请确保其在清空原消息链重发第一段时保留链首的 `Reply` 组件，这样仅第一段会带引用气泡、后续分段自然续发。

---

## 开源协议

本项目采用 [MIT License](./LICENSE) 开源。
