# AstrBot Smart Context Saver v2.0 | 智能省流与群聊引用锚定插件

**English** | [中文](#中文说明)

A **3C Prefix-Cache-Friendly** dual-model token-saving & QQ group quote-anchoring plugin for AstrBot v4+.

### ✨ Key Features
- **Cold Compression with Atomic SQLite Commit (`enable_cold_compress`)**: Never mutates the conversation prefix during active hot chats (preserving 75%–90% Prompt Cache discounts). Only triggers when a session is idle (`>= 10 min`) and older history exceeds `8k` tokens — summarizes via a cheap auxiliary model (`qwen3.7-flash`), verifies `>= 30%` reduction, writes an `fsync`'d backup (retaining 5 snapshots), and atomically updates `data_v4.db`.
- **Cold-Only Persistent Base64 Image Stripping**: Permanently strips giant inline Base64 images from older messages during cold maintenance without invalidating hot prompt cache.
- **Historical Tool Output Folding**: Automatically folds oversized older `role="tool"` payloads into compact previews during cold maintenance or hot emergency overflow (`>= 60k` tokens).
- **3C Prefix Cache Fingerprint Diagnostics**: Computes lightweight SHA1 hashes of `system_prompt`, `func_tool`, and `history_prefix` to measure real cache hit rate and pinpoint what broke the cache (`/scs_cache`).
- **Ultra-Compact Group Speaker QQ Tag**: Prepends `[当前发言人：{QQ}]` (no nickname, preventing long-nickname/prompt-injection bloat) + static cached owner rule so group chats never confuse group members with the bot owner.
- **Strict Same-Sender QQ Quote Anchoring**: Explicit `@` mentions quote immediately (`0ms`); multi-message follow-ups only disambiguate among the **same sender's** recent messages — eliminating cross-user misquoting.

### 🛠 Commands
- `/省流统计` (`/saver_stats`): Token savings, cold compressions, cache hit rate & quote anchor stats
- `/缓存诊断` (`/scs_cache`): Live 3C prefix fingerprint diagnostics
- `/冷压缩` (`/cold_compress`, Admin): Manually trigger cold compression on current session
- `/瘦身历史` (`/slim_history`, Admin): Trim & clean database history with automatic backup

---

<a id="中文说明"></a>
## 中文说明

专为 AstrBot v4+ 打造的 **3C 前缀缓存友好型**双模型省流 + QQ 群聊精准引用锚定插件。

### ✨ 核心特性
- **冷压缩事务落库（保住 75%~90% 前缀缓存折扣）**：热聊期绝不改写历史前缀；仅当会话空闲 ≥10 分钟且旧历史 ≥8k tokens 时，调用轻量辅助模型（如 `qwen3.7-flash`）一次性压缩，校验缩减率 ≥30% 后先 `fsync` 备份（保留最近 5 份），再以 SQLite 事务替换 `data_v4.db` 并清零 `token_usage`。
- **冷态持久化 Base64 图片瘦身**：热聊不破坏缓存，冷态一次性永久剥离旧历史里的巨型 Base64 图片。
- **旧工具结果折叠**：冷态或单轮上下文超过紧急阈值（默认 60k tokens）时，自动把较早轮次的超大 `role="tool"` 输出折叠为简短预览。
- **3C 前缀缓存指纹诊断**：实时追踪 `system_prompt`、`func_tool` 与 `history_prefix` 哈希，精准统计热聊命中率并定位未命中原因。
- **群聊极简 QQ 号身份标签**：仅附加 `[当前发言人：{QQ号}]`（不带昵称，防超长昵称/注入且省 Token），配合静态缓存的主人 QQ 规则，彻底避免群聊认错人。
- **严格同发送者隔离的 QQ 引用锚定**：明确 `@` 零延迟直引；非 `@` 场景仅在**同一发送者**的近期消息中挑选目标，杜绝跨人错引。

### 🛠 指令列表
- `/省流统计`（`/saver_stats`）：查看冷压缩、图片瘦身、工具折叠、缓存命中率与引用统计
- `/缓存诊断`（`/scs_cache`）：查看当前会话的 3C 前缀指纹状态
- `/冷压缩`（`/cold_compress`，管理员）：手动立即执行冷压缩并落库
- `/瘦身历史`（`/slim_history`，管理员）：一键清理膨胀历史并自动备份

## 📄 License
MIT License
