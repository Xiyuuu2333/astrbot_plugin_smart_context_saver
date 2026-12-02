from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain, Reply
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register


def _resolve_astrbot_data_root() -> Path:
    try:
        from astrbot.api.star import StarTools

        p = Path(StarTools.get_data_dir("astrbot_plugin_smart_context_saver")).resolve()
        if p.parent.name == "plugin_data":
            return p.parent.parent
    except Exception:
        pass
    cwd_data = Path.cwd() / "data"
    if (cwd_data / "cmd_config.json").is_file():
        return cwd_data
    return Path.home() / ".astrbot" / "data"


ASTRBOT_DATA_ROOT = _resolve_astrbot_data_root()
CMD_CFG_PATH = ASTRBOT_DATA_ROOT / "cmd_config.json"
DB_PATH = ASTRBOT_DATA_ROOT / "data_v4.db"


def _is_at_bot(event: AstrMessageEvent) -> bool:
    try:
        self_id = str(event.get_self_id() or "").strip()
        for seg in event.get_messages():
            if isinstance(seg, At):
                qq = str(getattr(seg, "qq", "") or "").strip()
                if self_id and qq == self_id:
                    return True
    except Exception:
        pass
    try:
        return bool(getattr(event, "is_at_or_wake_command", False))
    except Exception:
        return False


def _extract_plain_text(event: AstrMessageEvent) -> str:
    parts: list[str] = []
    try:
        for seg in event.get_messages():
            if isinstance(seg, Plain):
                parts.append(getattr(seg, "text", "") or "")
    except Exception:
        pass
    text = "".join(parts).strip()
    if not text:
        text = (event.message_str or "").strip()
    return text


def _extract_json_obj(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        try:
            obj = json.loads(fenced.group(1))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    s, e = text.find("{"), text.rfind("}")
    if s != -1 and e > s:
        try:
            obj = json.loads(text[s : e + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return {}


def _strip_b64_in_message(msg: Any) -> tuple[Any, int, int]:
    """Replace large inline base64 image payloads in a context message dict.

    Returns (possibly_new_msg, images_stripped, chars_saved).
    """
    if not isinstance(msg, dict):
        return msg, 0, 0
    content = msg.get("content")
    if not isinstance(content, list):
        return msg, 0, 0

    stripped = 0
    chars_saved = 0
    new_parts: list[Any] = []
    changed = False
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            if url.startswith("data:image") and len(url) > 1000:
                stripped += 1
                chars_saved += len(url)
                new_parts.append({"type": "text", "text": "[历史图片]"})
                changed = True
                continue
        new_parts.append(part)
    if not changed:
        return msg, 0, 0
    new_msg = dict(msg)
    new_msg["content"] = new_parts
    return new_msg, stripped, chars_saved


def _msg_to_compact_line(msg: dict[str, Any]) -> str:
    role = str(msg.get("role") or "unknown")
    content = msg.get("content")
    if isinstance(content, str):
        body = content.strip()
    elif isinstance(content, list):
        texts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    texts.append(str(p.get("text") or "").strip())
                elif p.get("type") == "image_url":
                    texts.append("[图片]")
        body = " ".join(t for t in texts if t)
    else:
        body = ""
    if not body:
        return ""
    label = "用户" if role == "user" else ("助手" if role == "assistant" else role)
    return f"{label}: {body[:200]}"


@register(
    "astrbot_plugin_smart_context_saver",
    "Xiyuuu2333",
    "双模型协同省流 + 群聊智能引用锚定：自动剥离历史 Base64 图片、可选小模型滚动摘要旧上下文、群聊回复前精准锚定目标消息并附加 QQ 引用回复。",
    "1.0.0",
    "https://github.com/Xiyuuu2333/astrbot_plugin_smart_context_saver",
)
class SmartContextSaver(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._group_buffers: dict[str, deque[dict[str, Any]]] = {}
        # Cache rolling summary by (umo, hash_of_older_messages) to preserve prompt cache
        self._summary_cache: dict[str, tuple[str, str]] = {}
        self._stats: dict[str, int] = {
            "b64_images_stripped": 0,
            "b64_chars_saved": 0,
            "rolling_summaries": 0,
            "summary_turns_compressed": 0,
            "anchor_fast": 0,
            "anchor_aux": 0,
            "anchor_general_skip": 0,
            "anchor_fallback": 0,
        }
        logger.info(
            f"[SmartContextSaver] 已启动（辅助模型={self._cfg('aux_provider_source_id', 'qwen')}/"
            f"{self._cfg('aux_model', 'qwen3.7-flash')} | Base64瘦身={self._cfg('enable_b64_strip', True)} | "
            f"滚动摘要={self._cfg('enable_rolling_summary', False)} | 群聊引用锚定={self._cfg('enable_quote_anchor', True)}）"
        )

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            val = self.config.get(key, default)
            return default if val is None else val
        except Exception:
            return default

    def _get_aux_creds(self) -> tuple[str, str, str] | None:
        if not CMD_CFG_PATH.is_file():
            return None
        target_id = str(self._cfg("aux_provider_source_id", "qwen") or "qwen").strip()
        try:
            cfg = json.loads(CMD_CFG_PATH.read_text(encoding="utf-8-sig"))
            for src in cfg.get("provider_sources", []):
                if isinstance(src, dict) and src.get("id") == target_id and src.get("enable", True):
                    base = str(src.get("api_base") or "").rstrip("/")
                    keys = src.get("key") or []
                    key = str(keys[0]).strip() if isinstance(keys, list) and keys else str(keys).strip()
                    proxy = str(src.get("proxy") or "").strip()
                    if base and key:
                        return base, key, proxy
        except Exception as e:
            logger.warning(f"[SmartContextSaver] 读取辅助模型凭据失败: {e}")
        return None

    async def _call_aux_chat(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 300,
        temperature: float = 0.15,
        timeout_sec: int = 10,
    ) -> str | None:
        creds = self._get_aux_creds()
        if not creds:
            return None
        api_base, api_key, proxy = creds
        model = str(self._cfg("aux_model", "qwen3.7-flash") or "qwen3.7-flash").strip()
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if model.lower().startswith("qwen"):
            payload["enable_thinking"] = False
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            kwargs: dict[str, Any] = {"headers": headers, "json": payload}
            if proxy:
                kwargs["proxy"] = proxy
            async with session.post(f"{api_base}/chat/completions", **kwargs) as resp:
                if resp.status >= 400:
                    return None
                data = json.loads(await resp.text())
                return str(
                    data.get("choices", [{}])[0].get("message", {}).get("content", "")
                ).strip()

    def _record_group_msg(self, event: AstrMessageEvent) -> None:
        group_id = str(event.get_group_id() or "").strip()
        if not group_id:
            return
        msg_obj = getattr(event, "message_obj", None)
        msg_id = str(getattr(msg_obj, "message_id", "") or "").strip()
        if not msg_id:
            return
        sender_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if not sender_id or sender_id == "0" or (self_id and sender_id == self_id):
            return
        text = _extract_plain_text(event)
        if not text:
            raw = str(event.message_str or "").strip()
            text = raw[:80] if raw else "[媒体消息]"
        sender_name = str(event.get_sender_name() or sender_id).strip()[:24]
        buf_size = max(5, min(50, int(self._cfg("anchor_buffer_size", 15) or 15)))
        buf = self._group_buffers.get(group_id)
        if buf is None or buf.maxlen != buf_size:
            old_items = list(buf) if buf else []
            buf = deque(old_items[-buf_size:], maxlen=buf_size)
            self._group_buffers[group_id] = buf
        if buf and buf[-1]["msg_id"] == msg_id:
            return
        buf.append({
            "msg_id": msg_id,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "text": text[:160],
            "at_bot": _is_at_bot(event),
            "ts": time.time(),
        })

    async def _pick_anchor_index(
        self,
        recent_msgs: list[dict[str, Any]],
        reply_text: str,
        trigger_msg_id: str,
    ) -> int | None:
        lines = []
        for idx, m in enumerate(recent_msgs, 1):
            mark = " [触发本轮]" if m["msg_id"] == trigger_msg_id else ""
            at_mark = " [@机器人]" if m.get("at_bot") else ""
            lines.append(f"#{idx} {m['sender_name']}{at_mark}{mark}: {m['text']}")
        history_block = "\n".join(lines)

        sys_p = (
            "你是 QQ 群聊消息引用锚定助手。给定群里最近几条消息（编号 #1 到 #N）以及机器人即将发出的回复，"
            "请判断这条回复最明确是在回应哪一条群消息。\n"
            "规则：\n"
            "1. 如果回复明确在回答、接梗、吐槽或回应某一条消息，返回该消息的编号 index（1 到 N）。\n"
            "2. 只有当回复明显是面向全群的泛泛寒暄、开场白或总结，引用任何单条都会很奇怪时，才返回 0。\n"
            "3. 若多条消息相关，优先选最直接被回应或带 [触发本轮] 的那条。\n"
            '只输出合法 JSON：{"index": 整数}'
        )
        user_p = f"【近期群消息】\n{history_block}\n\n【机器人即将发出的回复】\n{reply_text[:300]}"
        timeout_sec = max(3, min(20, int(self._cfg("anchor_timeout_seconds", 8) or 8)))
        content = await self._call_aux_chat(
            system_prompt=sys_p,
            user_prompt=user_p,
            max_tokens=60,
            temperature=0.1,
            timeout_sec=timeout_sec,
        )
        if not content:
            return None
        obj = _extract_json_obj(content)
        idx_val = obj.get("index")
        if isinstance(idx_val, int) and 0 <= idx_val <= len(recent_msgs):
            return idx_val
        return None

    async def _summarize_older_contexts(self, umo: str, older_msgs: list[dict[str, Any]]) -> str | None:
        compact_lines = [line for m in older_msgs if (line := _msg_to_compact_line(m))]
        if not compact_lines:
            return None
        joined = "\n".join(compact_lines)[-6000:]
        sig = hashlib.sha1(joined.encode("utf-8", errors="ignore")).hexdigest()[:16]
        cached = self._summary_cache.get(umo)
        if cached and cached[0] == sig:
            return cached[1]

        sys_p = (
            "你是对话上下文压缩助手。请把下面较早的聊天记录浓缩成一段不超过 220 字的客观中文脉络摘要，"
            "保留关键话题、人物、约定与未完结梗，省略无意义寒暄和重复废话，直接输出摘要正文。"
        )
        summary = await self._call_aux_chat(
            system_prompt=sys_p,
            user_prompt=joined,
            max_tokens=360,
            temperature=0.2,
            timeout_sec=15,
        )
        if summary:
            self._summary_cache[umo] = (sig, summary)
            self._stats["rolling_summaries"] += 1
            self._stats["summary_turns_compressed"] += sum(
                1 for m in older_msgs if isinstance(m, dict) and m.get("role") == "user"
            )
        return summary

    # ==================== Event Hooks ====================

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=95)
    async def on_group_observe(self, event: AstrMessageEvent):
        if not self._cfg("enabled", True):
            return
        if self._cfg("enable_quote_anchor", True):
            self._record_group_msg(event)

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._cfg("enabled", True):
            return
        contexts = getattr(req, "contexts", None)
        if not isinstance(contexts, list) or not contexts:
            return

        # 1. Strip old inline base64 images from older context entries
        if self._cfg("enable_b64_strip", True):
            keep_n = max(1, int(self._cfg("keep_recent_image_messages", 4) or 4))
            cutoff = max(0, len(contexts) - keep_n)
            total_imgs = 0
            total_chars = 0
            new_contexts = list(contexts)
            for i in range(cutoff):
                cleaned, imgs, saved = _strip_b64_in_message(new_contexts[i])
                if imgs > 0:
                    new_contexts[i] = cleaned
                    total_imgs += imgs
                    total_chars += saved
            if total_imgs > 0:
                req.contexts = new_contexts
                contexts = new_contexts
                self._stats["b64_images_stripped"] += total_imgs
                self._stats["b64_chars_saved"] += total_chars
                logger.info(
                    f"[SmartContextSaver] 剥离历史图片 Base64: count={total_imgs} chars_saved={total_chars:,}"
                )

        # 2. Optional auxiliary-model rolling summary of old turns
        if self._cfg("enable_rolling_summary", False):
            trigger_turns = max(6, int(self._cfg("summary_trigger_turns", 18) or 18))
            keep_turns = max(3, min(trigger_turns - 2, int(self._cfg("summary_keep_recent_turns", 8) or 8)))
            user_idxs = [i for i, m in enumerate(contexts) if isinstance(m, dict) and m.get("role") == "user"]
            if len(user_idxs) > trigger_turns:
                cut = user_idxs[-keep_turns]
                older = [m for m in contexts[:cut] if isinstance(m, dict)]
                recent = contexts[cut:]
                umo = str(getattr(event, "unified_msg_origin", "") or "default")
                try:
                    summary = await self._summarize_older_contexts(umo, older)
                except Exception as e:
                    logger.warning(f"[SmartContextSaver] 滚动摘要异常: {type(e).__name__}: {e!r}")
                    summary = None
                if summary:
                    req.contexts = [
                        {"role": "user", "content": f"【较早聊天脉络摘要（由辅助模型压缩）】\n{summary}"},
                        {"role": "assistant", "content": "明白，我已记下前面的对话脉络，下面接着聊。"},
                        *recent,
                    ]
                    logger.info(
                        f"[SmartContextSaver] 已用辅助模型滚动压缩旧上下文: {len(contexts)} -> {len(req.contexts)} 条"
                    )

    @filter.on_decorating_result(priority=50)
    async def on_decorating_result(self, event: AstrMessageEvent):
        if not self._cfg("enabled", True) or not self._cfg("enable_quote_anchor", True):
            return
        if event.is_private_chat():
            return
        result = event.get_result()
        if not result or not result.chain:
            return
        if any(isinstance(c, Reply) for c in result.chain):
            return

        reply_text = "".join(
            getattr(c, "text", "") or "" for c in result.chain if isinstance(c, Plain)
        ).strip()
        if not reply_text:
            return

        group_id = str(event.get_group_id() or "").strip()
        if not group_id:
            return
        trigger_msg_id = str(
            getattr(getattr(event, "message_obj", None), "message_id", "") or ""
        ).strip()

        now = time.time()
        max_age = max(60, int(self._cfg("anchor_max_age_seconds", 900) or 900))
        buf = self._group_buffers.get(group_id)
        recent = [
            m for m in (list(buf) if buf else [])
            if now - float(m.get("ts", 0)) <= max_age
        ][-10:]

        if not recent:
            if trigger_msg_id:
                result.chain.insert(0, Reply(id=trigger_msg_id))
                self._stats["anchor_fast"] += 1
            return

        # Fast path: explicit @-mention and it's the latest message -> 0ms, 0 tokens
        if trigger_msg_id and _is_at_bot(event) and recent[-1]["msg_id"] == trigger_msg_id:
            result.chain.insert(0, Reply(id=trigger_msg_id))
            self._stats["anchor_fast"] += 1
            logger.info(f"[SmartContextSaver] group={group_id} fast-anchor msg_id={trigger_msg_id}")
            return

        t0 = time.perf_counter()
        chosen_idx: int | None = None
        try:
            chosen_idx = await self._pick_anchor_index(recent, reply_text, trigger_msg_id)
        except Exception as e:
            logger.warning(f"[SmartContextSaver] 辅助模型锚定异常，回退触发消息: {type(e).__name__}: {e!r}")

        dt = time.perf_counter() - t0
        if chosen_idx is None:
            if trigger_msg_id:
                result.chain.insert(0, Reply(id=trigger_msg_id))
                self._stats["anchor_fallback"] += 1
                logger.info(f"[SmartContextSaver] group={group_id} fallback msg_id={trigger_msg_id} ({dt:.2f}s)")
            return

        if chosen_idx == 0:
            self._stats["anchor_general_skip"] += 1
            logger.info(f"[SmartContextSaver] group={group_id} general reply (no quote) ({dt:.2f}s)")
            return

        target = recent[chosen_idx - 1]
        result.chain.insert(0, Reply(id=target["msg_id"]))
        self._stats["anchor_aux"] += 1
        logger.info(
            f"[SmartContextSaver] group={group_id} anchored=#{chosen_idx} "
            f"msg_id={target['msg_id']} sender={target['sender_name']} ({dt:.2f}s)"
        )

    # ==================== Utility Commands ====================

    @filter.command("省流统计", alias={"saver_stats"})
    async def cmd_stats(self, event: AstrMessageEvent):
        """查看本次运行以来的省流与引用锚定统计。"""
        s = self._stats
        est_tokens = s["b64_chars_saved"] // 4
        lines = [
            "📊 Smart Context Saver 运行统计",
            "━━━━━━━━━━━━━━",
            f"• 剥离历史图片 Base64：{s['b64_images_stripped']} 张（省约 {est_tokens:,} tokens）",
            f"• 辅助模型滚动摘要：{s['rolling_summaries']} 次（压缩 {s['summary_turns_compressed']} 轮）",
            f"• 群聊引用锚定：直引 {s['anchor_fast']} 次｜小模型锚定 {s['anchor_aux']} 次｜全群跳过 {s['anchor_general_skip']} 次｜回退 {s['anchor_fallback']} 次",
            f"• 当前辅助模型：{self._cfg('aux_provider_source_id', 'qwen')}/{self._cfg('aux_model', 'qwen3.7-flash')}",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("瘦身历史", alias={"slim_history"})
    async def cmd_slim_history(self, event: AstrMessageEvent, keep_turns: int = 16):
        """管理员一键清理当前会话数据库中膨胀的旧对话与历史图片 Base64。"""
        keep_turns = max(4, min(60, int(keep_turns or 16)))
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or not DB_PATH.is_file():
            yield event.plain_result("未定位到当前会话或数据库文件。")
            return
        try:
            conn = sqlite3.connect(str(DB_PATH))
            row = conn.execute(
                "SELECT inner_conversation_id, content FROM conversations WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1",
                (umo,),
            ).fetchone()
            if not row:
                conn.close()
                yield event.plain_result("当前会话暂无可瘦身的历史记录。")
                return
            row_id, content = row
            arr = json.loads(content) if content else []
            old_chars = len(content or "")
            user_idxs = [i for i, m in enumerate(arr) if isinstance(m, dict) and m.get("role") == "user"]
            trimmed = arr[user_idxs[-keep_turns]:] if len(user_idxs) > keep_turns else list(arr)
            cleaned = []
            stripped_cnt = 0
            for i, m in enumerate(trimmed):
                if i < len(trimmed) - 2:
                    cm, imgs, _ = _strip_b64_in_message(m)
                    stripped_cnt += imgs
                    cleaned.append(cm)
                else:
                    cleaned.append(m)
            new_str = json.dumps(cleaned, ensure_ascii=False)
            conn.execute(
                "UPDATE conversations SET content = ? WHERE inner_conversation_id = ?",
                (new_str, row_id),
            )
            conn.commit()
            conn.close()
            yield event.plain_result(
                f"✂️ 会话历史瘦身完成！\n"
                f"消息数：{len(arr)} → {len(cleaned)} 条\n"
                f"体积：{old_chars:,} → {len(new_str):,} 字符（剥离历史图片 {stripped_cnt} 张）"
            )
        except Exception as e:
            logger.error(f"[SmartContextSaver] 瘦身历史失败: {e}")
            yield event.plain_result(f"瘦身历史失败：{e}")
