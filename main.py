from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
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


def _resolve_plugin_data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        p = Path(StarTools.get_data_dir("astrbot_plugin_smart_context_saver")).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    except Exception:
        p = Path.home() / ".astrbot" / "data" / "plugin_data" / "astrbot_plugin_smart_context_saver"
        p.mkdir(parents=True, exist_ok=True)
        return p


def _resolve_astrbot_data_root() -> Path:
    p = _resolve_plugin_data_dir()
    if p.parent.name == "plugin_data":
        return p.parent.parent
    cwd_data = Path.cwd() / "data"
    if (cwd_data / "cmd_config.json").is_file():
        return cwd_data
    return Path.home() / ".astrbot" / "data"


PLUGIN_DATA_DIR = _resolve_plugin_data_dir()
BACKUP_DIR = PLUGIN_DATA_DIR / "backups"
ASTRBOT_DATA_ROOT = _resolve_astrbot_data_root()
CMD_CFG_PATH = ASTRBOT_DATA_ROOT / "cmd_config.json"
DB_PATH = ASTRBOT_DATA_ROOT / "data_v4.db"


# ==================== Helpers ====================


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


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk * 0.72 + other * 0.28))


def _estimate_message_tokens(msg: Any) -> int:
    if not isinstance(msg, dict):
        return 0
    total = 4
    content = msg.get("content")
    if isinstance(content, str):
        total += _estimate_text_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                ptype = part.get("type")
                if ptype == "text":
                    total += _estimate_text_tokens(str(part.get("text") or ""))
                elif ptype == "image_url":
                    url = str((part.get("image_url") or {}).get("url") or "")
                    total += 256 + (len(url) // 4 if url.startswith("data:image") and len(url) > 1000 else 0)
                else:
                    total += _estimate_text_tokens(json.dumps(part, ensure_ascii=False))
    tcs = msg.get("tool_calls")
    if tcs:
        total += _estimate_text_tokens(json.dumps(tcs, ensure_ascii=False))
    return total


def _estimate_contexts_tokens(contexts: list[Any]) -> int:
    return sum(_estimate_message_tokens(m) for m in contexts)


def _strip_b64_in_message(msg: Any) -> tuple[Any, int, int]:
    """Replace large inline base64 image payloads in a context message dict."""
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


def _fold_tool_message(msg: Any, min_chars: int) -> tuple[Any, int]:
    """Fold oversized historical role='tool' output into a compact preview."""
    if not isinstance(msg, dict) or msg.get("role") != "tool":
        return msg, 0
    content = msg.get("content")
    if isinstance(content, str):
        raw = content
    elif isinstance(content, list):
        raw = json.dumps(content, ensure_ascii=False)
    else:
        return msg, 0
    if len(raw) < min_chars or raw.startswith("[历史工具结果已折叠"):
        return msg, 0
    preview = re.sub(r"\s+", " ", raw[:140]).strip()
    folded = f"[历史工具结果已折叠，原长 {len(raw)} 字符；预览：{preview}...]"
    saved = max(0, len(raw) - len(folded))
    new_msg = dict(msg)
    new_msg["content"] = folded
    return new_msg, saved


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
        if msg.get("tool_calls"):
            names = [str((tc.get("function") or {}).get("name") or "") for tc in msg.get("tool_calls", []) if isinstance(tc, dict)]
            body = f"[调用工具: {', '.join(n for n in names if n)}]"
        else:
            return ""
    label = {"user": "用户", "assistant": "助手", "tool": "工具"}.get(role, role)
    limit = 160 if role == "tool" else 260
    return f"{label}: {body[:limit]}"


def _find_safe_cut_index(contexts: list[Any], keep_recent_turns: int) -> int | None:
    """Find a safe split index at a user-message boundary that does not bisect tool loops."""
    user_idxs = [i for i, m in enumerate(contexts) if isinstance(m, dict) and m.get("role") == "user"]
    if len(user_idxs) <= keep_recent_turns:
        return None
    cut = user_idxs[-keep_recent_turns]
    if cut <= 0:
        return None
    # Walk back slightly if preceding message is an unfinished assistant tool_calls
    while cut > 0:
        prev = contexts[cut - 1]
        if isinstance(prev, dict) and prev.get("role") == "assistant" and prev.get("tool_calls"):
            cut -= 1
        else:
            break
    return cut if cut >= 2 else None


def _safe_filename(umo: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", umo)[:80]


def _stage_backup(umo: str, row_id: int, content_json: str, retain: int = 5) -> Path | None:
    """Write an fsync'd pre-compression backup and retain the latest N snapshots per session."""
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        prefix = _safe_filename(umo)
        ts = time.strftime("%Y%m%d_%H%M%S")
        target = BACKUP_DIR / f"{prefix}_{ts}_{row_id}.json"
        with open(target, "w", encoding="utf-8") as f:
            f.write(content_json)
            f.flush()
            os.fsync(f.fileno())
        # Prune older backups for this session
        existing = sorted(BACKUP_DIR.glob(f"{prefix}_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[retain:]:
            old.unlink(missing_ok=True)
        return target
    except Exception as e:
        logger.warning(f"[SmartContextSaver] 写入压缩备份失败: {e}")
        return None


def _sha1_short(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _fingerprint_tools(func_tool: Any) -> str:
    if func_tool is None:
        return "none"
    try:
        tools = getattr(func_tool, "tools", None)
        if tools is None:
            return _sha1_short(repr(func_tool))
        sig_parts = []
        for t in tools:
            name = getattr(t, "name", "") or str(t)
            desc = getattr(t, "description", "") or ""
            params = getattr(t, "parameters", None)
            sig_parts.append(f"{name}:{len(desc)}:{json.dumps(params, sort_keys=True, ensure_ascii=False) if params else ''}")
        return _sha1_short("|".join(sig_parts))
    except Exception:
        return "err"


def _parse_db_utc_ts(ts_str: str | None) -> float | None:
    if not ts_str:
        return None
    try:
        s = ts_str.strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except Exception:
        return None


# ==================== Main Plugin ====================


@register(
    "astrbot_plugin_smart_context_saver",
    "Xiyuuu2333",
    "3C 前缀缓存友好型双模型省流插件：冷压缩事务落库+备份、冷态 Base64 瘦身、旧工具结果折叠、前缀缓存指纹诊断与群聊智能引用锚定。",
    "2.0.0",
    "https://github.com/Xiyuuu2333/astrbot_plugin_smart_context_saver",
)
class SmartContextSaver(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._group_buffers: dict[str, deque[dict[str, Any]]] = {}
        self._last_activity_ts: dict[str, float] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        # Cache fingerprint state per umo: {ts, sys, tools, hist, hist_len}
        self._last_fp: dict[str, dict[str, Any]] = {}
        self._stats: dict[str, int] = {
            "cold_compress_runs": 0,
            "cold_compress_turns": 0,
            "cold_compress_tokens_saved": 0,
            "cold_compress_skipped_ratio": 0,
            "b64_images_stripped": 0,
            "b64_chars_saved": 0,
            "tool_outputs_folded": 0,
            "tool_chars_saved": 0,
            "fp_hot_turns": 0,
            "fp_cache_hits": 0,
            "fp_miss_sys": 0,
            "fp_miss_tools": 0,
            "fp_miss_hist": 0,
            "anchor_fast": 0,
            "anchor_aux": 0,
            "anchor_general_skip": 0,
            "anchor_fallback": 0,
        }
        logger.info(
            f"[SmartContextSaver v2.0] 已启动（辅助模型={self._cfg('aux_provider_source_id', 'qwen')}/"
            f"{self._cfg('aux_model', 'qwen3.7-flash')} | 冷压缩={self._cfg('enable_cold_compress', True)} | "
            f"冷态B64瘦身={self._cfg('b64_strip_cold_only', True)} | 工具折叠={self._cfg('enable_tool_fold', True)} | "
            f"缓存诊断={self._cfg('enable_cache_fingerprint', True)} | 引用锚定={self._cfg('enable_quote_anchor', True)}）"
        )

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            val = self.config.get(key, default)
            return default if val is None else val
        except Exception:
            return default

    def _get_lock(self, umo: str) -> asyncio.Lock:
        lock = self._session_locks.get(umo)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[umo] = lock
        return lock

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
        max_tokens: int = 360,
        temperature: float = 0.15,
        timeout_sec: int = 15,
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

    # ==================== SQLite Conversation Helpers ====================

    def _load_latest_conv_row(self, umo: str) -> tuple[int, list[dict[str, Any]], float | None, int] | None:
        if not umo or not DB_PATH.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=2.0)
            row = conn.execute(
                "SELECT inner_conversation_id, content, updated_at, token_usage "
                "FROM conversations WHERE user_id = ? ORDER BY updated_at DESC LIMIT 1",
                (umo,),
            ).fetchone()
            conn.close()
            if not row:
                return None
            row_id, content_str, updated_at, token_usage = row
            arr = json.loads(content_str) if content_str else []
            if not isinstance(arr, list):
                return None
            return int(row_id), arr, _parse_db_utc_ts(updated_at), int(token_usage or 0)
        except Exception as e:
            logger.warning(f"[SmartContextSaver] 读取 conversations 失败: {e}")
            return None

    def _commit_conv_row(self, umo: str, row_id: int, new_history: list[dict[str, Any]], reset_tokens: bool = False) -> bool:
        if not DB_PATH.is_file():
            return False
        conn = None
        try:
            conn = sqlite3.connect(str(DB_PATH), timeout=5.0, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            cur_row = conn.execute(
                "SELECT content FROM conversations WHERE inner_conversation_id = ?",
                (row_id,),
            ).fetchone()
            if not cur_row:
                conn.execute("ROLLBACK")
                return False
            _stage_backup(umo, row_id, cur_row[0] or "[]", retain=5)
            new_str = json.dumps(new_history, ensure_ascii=False)
            if reset_tokens:
                conn.execute(
                    "UPDATE conversations SET content = ?, token_usage = 0 WHERE inner_conversation_id = ?",
                    (new_str, row_id),
                )
            else:
                conn.execute(
                    "UPDATE conversations SET content = ? WHERE inner_conversation_id = ?",
                    (new_str, row_id),
                )
            conn.execute("COMMIT")
            return True
        except Exception as e:
            logger.error(f"[SmartContextSaver] 事务更新 conversations 失败，已回滚: {e}")
            if conn:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            return False
        finally:
            if conn:
                conn.close()

    # ==================== Cold Compress & Maintenance ====================

    def _apply_b64_strip(self, contexts: list[Any]) -> tuple[list[Any], int, int]:
        keep_n = max(1, int(self._cfg("keep_recent_image_messages", 4) or 4))
        cutoff = max(0, len(contexts) - keep_n)
        total_imgs = 0
        total_chars = 0
        out = list(contexts)
        for i in range(cutoff):
            cleaned, imgs, saved = _strip_b64_in_message(out[i])
            if imgs > 0:
                out[i] = cleaned
                total_imgs += imgs
                total_chars += saved
        return out, total_imgs, total_chars

    def _apply_tool_fold(self, contexts: list[Any]) -> tuple[list[Any], int, int]:
        keep_turns = max(1, int(self._cfg("tool_fold_keep_recent_turns", 2) or 2))
        min_chars = max(300, int(self._cfg("tool_fold_min_chars", 1200) or 1200))
        user_idxs = [i for i, m in enumerate(contexts) if isinstance(m, dict) and m.get("role") == "user"]
        cutoff = user_idxs[-keep_turns] if len(user_idxs) > keep_turns else 0
        if cutoff <= 0:
            return contexts, 0, 0
        folded_cnt = 0
        chars_saved = 0
        out = list(contexts)
        for i in range(cutoff):
            new_m, saved = _fold_tool_message(out[i], min_chars)
            if saved > 0:
                out[i] = new_m
                folded_cnt += 1
                chars_saved += saved
        return out, folded_cnt, chars_saved

    async def _summarize_for_cold_compress(self, older_msgs: list[dict[str, Any]]) -> str | None:
        compact_lines = [line for m in older_msgs if (line := _msg_to_compact_line(m))]
        if not compact_lines:
            return None
        joined = "\n".join(compact_lines)[-16000:]
        sys_p = (
            "你是高保真对话冷压缩助手。请把下面较早的聊天记录浓缩成一段结构清晰的中文脉络摘要"
            "（控制在 400~1200 字内）：\n"
            "1. 保留关键话题、人物关系、已做决定、待办约定、重要事实和未完结的梗；\n"
            "2. 若是群聊记录，务必保留 [当前发言人：QQ号] 区分不同群友与哥哥，绝不要把所有人笼统写成“用户”；\n"
            "3. 删去重复寒暄、试探性废话与已过时的工具查询细节；\n"
            "4. 直接输出客观摘要正文，不要加寒暄或元说明。"
        )
        return await self._call_aux_chat(
            system_prompt=sys_p,
            user_prompt=joined,
            max_tokens=1400,
            temperature=0.2,
            timeout_sec=25,
        )

    async def _run_cold_compress_on_db(
        self, umo: str, force: bool = False
    ) -> tuple[bool, list[dict[str, Any]] | None, str]:
        """Run cold compression directly against data_v4.db with backup & ratio verification."""
        loaded = self._load_latest_conv_row(umo)
        if not loaded:
            return False, None, "未找到可压缩的会话记录"
        row_id, db_hist, _, _ = loaded
        if len(db_hist) < 6:
            return False, None, "历史消息过短，无需冷压缩"

        keep_turns = max(2, int(self._cfg("cold_keep_recent_turns", 3) or 3))
        cut = _find_safe_cut_index(db_hist, keep_turns)
        if cut is None:
            return False, None, f"历史轮数不足（保留最近 {keep_turns} 轮后无可压段落）"

        older = [m for m in db_hist[:cut] if isinstance(m, dict)]
        recent = db_hist[cut:]
        old_tokens = _estimate_contexts_tokens(older)
        min_tokens = max(1000, int(self._cfg("cold_min_tokens", 8000) or 8000))
        if not force and old_tokens < min_tokens:
            return False, None, f"旧历史估算 {old_tokens} tokens < 门槛 {min_tokens}"

        summary = await self._summarize_for_cold_compress(older)
        if not summary:
            return False, None, "辅助模型未返回有效摘要"

        new_prefix = [
            {"role": "user", "content": f"【较早聊天脉络摘要（冷压缩归档）】\n{summary}"},
            {"role": "assistant", "content": "明白，我已记下前面的对话脉络，下面接着聊。"},
        ]
        new_tokens = _estimate_contexts_tokens(new_prefix)
        reduction = (old_tokens - new_tokens) / max(1, old_tokens)
        min_ratio = max(0.1, min(0.8, float(self._cfg("cold_min_reduction_ratio", 0.3) or 0.3)))
        if not force and reduction < min_ratio:
            self._stats["cold_compress_skipped_ratio"] += 1
            return False, None, f"缩减率 {reduction*100:.1f}% < 门槛 {min_ratio*100:.0f}%，跳过落库"

        # Also clean old base64 & oversized tool outputs inside recent before committing
        cleaned_recent = list(recent)
        if self._cfg("enable_b64_strip", True):
            cleaned_recent, imgs, saved_c = self._apply_b64_strip(cleaned_recent)
            if imgs > 0:
                self._stats["b64_images_stripped"] += imgs
                self._stats["b64_chars_saved"] += saved_c
        if self._cfg("enable_tool_fold", True):
            cleaned_recent, f_cnt, f_saved = self._apply_tool_fold(cleaned_recent)
            if f_cnt > 0:
                self._stats["tool_outputs_folded"] += f_cnt
                self._stats["tool_chars_saved"] += f_saved

        new_hist = [*new_prefix, *cleaned_recent]
        ok = self._commit_conv_row(umo, row_id, new_hist, reset_tokens=True)
        if not ok:
            return False, None, "SQLite 事务提交失败（已安全回滚）"

        saved_toks = max(0, old_tokens - new_tokens)
        compressed_turns = sum(1 for m in older if m.get("role") == "user")
        self._stats["cold_compress_runs"] += 1
        self._stats["cold_compress_turns"] += compressed_turns
        self._stats["cold_compress_tokens_saved"] += saved_toks
        msg = (
            f"冷压缩落库成功：{len(db_hist)} -> {len(new_hist)} 条 "
            f"(旧历史 {old_tokens:,} -> {new_tokens:,} tokens，缩减 {reduction*100:.1f}%)"
        )
        logger.info(f"[SmartContextSaver] [{umo}] {msg}")
        return True, new_hist, msg

    # ==================== Prefix Cache Fingerprint Diagnostics ====================

    def _record_cache_fingerprint(self, umo: str, req: ProviderRequest, now: float) -> None:
        if not self._cfg("enable_cache_fingerprint", True):
            return
        sys_prompt = str(getattr(req, "system_prompt", "") or "")
        contexts = getattr(req, "contexts", None) or []
        func_tool = getattr(req, "func_tool", None)

        sys_h = _sha1_short(sys_prompt)
        tools_h = _fingerprint_tools(func_tool)
        # Prefix of up to first 6 messages (the stable head of conversation)
        head_n = min(len(contexts), 6)
        hist_h = _sha1_short(json.dumps(contexts[:head_n], sort_keys=True, ensure_ascii=False)) if head_n > 0 else "empty"

        prev = self._last_fp.get(umo)
        self._last_fp[umo] = {
            "ts": now,
            "sys": sys_h,
            "tools": tools_h,
            "hist": hist_h,
            "head_n": head_n,
        }
        # Only evaluate cache hit/miss within 5-min hot cache window when head_n hasn't shrunk
        if prev and (now - prev["ts"]) <= 300 and prev["head_n"] >= 2 and head_n >= prev["head_n"]:
            self._stats["fp_hot_turns"] += 1
            # Compare against same prefix length if head grew from <6 to 6
            same_sys = prev["sys"] == sys_h
            same_tools = prev["tools"] == tools_h
            same_hist = prev["hist"] == hist_h if head_n == prev["head_n"] else True
            if same_sys and same_tools and same_hist:
                self._stats["fp_cache_hits"] += 1
            else:
                reasons = []
                if not same_sys:
                    self._stats["fp_miss_sys"] += 1
                    reasons.append("system_prompt")
                if not same_tools:
                    self._stats["fp_miss_tools"] += 1
                    reasons.append("tools")
                if not same_hist:
                    self._stats["fp_miss_hist"] += 1
                    reasons.append("history_prefix")
                logger.info(
                    f"[SmartContextSaver] [CacheDiag] [{umo}] 热聊前缀未命中缓存，变动段={','.join(reasons)}"
                )

    # ==================== Group Quote Anchor ====================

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

    # ==================== Event Hooks ====================

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=95)
    async def on_group_observe(self, event: AstrMessageEvent):
        if not self._cfg("enabled", True):
            return
        if self._cfg("enable_quote_anchor", True):
            self._record_group_msg(event)

    @filter.on_llm_request(priority=5)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._cfg("enabled", True):
            return
        contexts = getattr(req, "contexts", None)
        if not isinstance(contexts, list):
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        now = time.time()
        idle_thresh = max(60, int(self._cfg("cold_idle_seconds", 600) or 600))

        # Determine real idle duration (falling back to DB updated_at after bot restart)
        last_ts = self._last_activity_ts.get(umo) if umo else None
        if last_ts is None and umo:
            loaded = self._load_latest_conv_row(umo)
            if loaded and loaded[2] is not None:
                last_ts = loaded[2]
        is_cold = (last_ts is not None) and ((now - last_ts) >= idle_thresh)

        if umo:
            async with self._get_lock(umo):
                cold_compressed = False

                # 1. Cold Compression (idle >= 10m + older >= 8k tokens -> backup + SQLite commit + sync req.contexts)
                if is_cold and self._cfg("enable_cold_compress", True):
                    try:
                        ok, new_hist, _ = await self._run_cold_compress_on_db(umo, force=False)
                        if ok and new_hist is not None:
                            req.contexts = new_hist
                            contexts = new_hist
                            cold_compressed = True
                    except Exception as e:
                        logger.warning(f"[SmartContextSaver] 冷压缩异常（已跳过）: {type(e).__name__}: {e!r}")

                # 2. Cold Maintenance: persist B64 strip & old tool folding when cold (protects hot prefix cache!)
                if not cold_compressed and is_cold:
                    loaded = self._load_latest_conv_row(umo)
                    if loaded:
                        row_id, db_hist, _, _ = loaded
                        mutated = False
                        cleaned = list(db_hist)
                        if self._cfg("enable_b64_strip", True):
                            cleaned, imgs, saved_c = self._apply_b64_strip(cleaned)
                            if imgs > 0:
                                mutated = True
                                self._stats["b64_images_stripped"] += imgs
                                self._stats["b64_chars_saved"] += saved_c
                        if self._cfg("enable_tool_fold", True):
                            cleaned, f_cnt, f_saved = self._apply_tool_fold(cleaned)
                            if f_cnt > 0:
                                mutated = True
                                self._stats["tool_outputs_folded"] += f_cnt
                                self._stats["tool_chars_saved"] += f_saved
                        if mutated and self._commit_conv_row(umo, row_id, cleaned, reset_tokens=False):
                            req.contexts = cleaned
                            contexts = cleaned
                            logger.info(f"[SmartContextSaver] [{umo}] 冷态持久化瘦身完成（图片/工具结果）")

                # 3. Hot-path fallback: only strip B64 immediately if user disabled b64_strip_cold_only
                if self._cfg("enable_b64_strip", True) and not self._cfg("b64_strip_cold_only", True) and contexts:
                    cleaned, imgs, saved_c = self._apply_b64_strip(contexts)
                    if imgs > 0:
                        req.contexts = cleaned
                        contexts = cleaned
                        self._stats["b64_images_stripped"] += imgs
                        self._stats["b64_chars_saved"] += saved_c

                # 4. Hot-path emergency overflow guard: fold old tool outputs if context explodes mid-chat
                if self._cfg("enable_tool_fold", True) and contexts:
                    emerg = max(16000, int(self._cfg("tool_fold_emergency_tokens", 60000) or 60000))
                    if _estimate_contexts_tokens(contexts) >= emerg:
                        cleaned, f_cnt, f_saved = self._apply_tool_fold(contexts)
                        if f_cnt > 0:
                            req.contexts = cleaned
                            contexts = cleaned
                            self._stats["tool_outputs_folded"] += f_cnt
                            self._stats["tool_chars_saved"] += f_saved
                            logger.info(
                                f"[SmartContextSaver] [{umo}] 热聊防爆窗：折叠 {f_cnt} 条旧工具结果，省 {f_saved:,} 字符"
                            )

                self._last_activity_ts[umo] = now

            # 4.5 Group speaker QQ tag (ultra-compact, no nickname injection, 100% cache-safe)
            if not event.is_private_chat() and self._cfg("enable_group_speaker_tag", True):
                sender_id = str(event.get_sender_id() or "").strip()
                if sender_id:
                    tag = f"[当前发言人：{sender_id}]"
                    cur_prompt = str(getattr(req, "prompt", "") or "")
                    if tag not in cur_prompt:
                        req.prompt = f"{tag} {cur_prompt}" if cur_prompt else tag
                owner_qq = str(self._cfg("owner_qq_id", "") or "").strip()
                if owner_qq:
                    rule = f"[群聊身份规则] 仅 QQ:{owner_qq} 是你的哥哥夕语；其他 QQ 均为群友，严禁叫哥/老哥/哥哥。"
                    cur_sys = str(getattr(req, "system_prompt", "") or "")
                    if rule not in cur_sys:
                        req.system_prompt = f"{cur_sys}\n{rule}" if cur_sys else rule

            # 5. Record 3C prefix cache fingerprint
            self._record_cache_fingerprint(umo, req, now)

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
        trigger_sender_id = str(event.get_sender_id() or "").strip()

        # Rule 1: Explicit @-mention always quotes the exact triggering message (0ms, never hijacked by later chats)
        if trigger_msg_id and _is_at_bot(event):
            result.chain.insert(0, Reply(id=trigger_msg_id))
            self._stats["anchor_fast"] += 1
            logger.info(
                f"[SmartContextSaver] group={group_id} fast-anchor(at) msg_id={trigger_msg_id} sender={trigger_sender_id}"
            )
            return

        now = time.time()
        max_age = max(60, int(self._cfg("anchor_max_age_seconds", 900) or 900))
        buf = self._group_buffers.get(group_id)
        all_recent = [
            m for m in (list(buf) if buf else [])
            if now - float(m.get("ts", 0)) <= max_age
        ]

        # Rule 2: Strict same-sender isolation — never quote a different group member's message
        if trigger_sender_id:
            same_sender = [m for m in all_recent if m.get("sender_id") == trigger_sender_id][-6:]
            if trigger_msg_id and not any(m.get("msg_id") == trigger_msg_id for m in same_sender):
                same_sender.insert(0, {
                    "msg_id": trigger_msg_id,
                    "sender_id": trigger_sender_id,
                    "sender_name": str(event.get_sender_name() or trigger_sender_id).strip()[:24],
                    "text": (_extract_plain_text(event) or str(event.message_str or "") or "[媒体消息]")[:160],
                    "at_bot": _is_at_bot(event),
                    "ts": now,
                })
            if len(same_sender) <= 1:
                target_id = same_sender[0]["msg_id"] if same_sender else trigger_msg_id
                if target_id:
                    result.chain.insert(0, Reply(id=target_id))
                    self._stats["anchor_fast"] += 1
                    logger.info(
                        f"[SmartContextSaver] group={group_id} fast-anchor(same-sender) msg_id={target_id} sender={trigger_sender_id}"
                    )
                return
            recent = same_sender
        else:
            recent = all_recent[-10:]
            if not recent:
                if trigger_msg_id:
                    result.chain.insert(0, Reply(id=trigger_msg_id))
                    self._stats["anchor_fast"] += 1
                return

        t0 = time.perf_counter()
        chosen_idx: int | None = None
        try:
            chosen_idx = await self._pick_anchor_index(recent, reply_text, trigger_msg_id)
        except Exception as e:
            logger.warning(f"[SmartContextSaver] 辅助模型锚定异常，回退触发消息: {type(e).__name__}: {e!r}")

        dt_sec = time.perf_counter() - t0
        if chosen_idx is None:
            if trigger_msg_id:
                result.chain.insert(0, Reply(id=trigger_msg_id))
                self._stats["anchor_fallback"] += 1
                logger.info(f"[SmartContextSaver] group={group_id} fallback msg_id={trigger_msg_id} ({dt_sec:.2f}s)")
            return

        if chosen_idx == 0:
            self._stats["anchor_general_skip"] += 1
            logger.info(f"[SmartContextSaver] group={group_id} general reply (no quote) ({dt_sec:.2f}s)")
            return

        target = recent[chosen_idx - 1]
        result.chain.insert(0, Reply(id=target["msg_id"]))
        self._stats["anchor_aux"] += 1
        logger.info(
            f"[SmartContextSaver] group={group_id} anchored=#{chosen_idx} "
            f"msg_id={target['msg_id']} sender={target['sender_name']} ({dt_sec:.2f}s)"
        )

    # ==================== Utility Commands ====================

    @filter.command("省流统计", alias={"saver_stats"})
    async def cmd_stats(self, event: AstrMessageEvent):
        """查看 Smart Context Saver v2.0 省流、冷压缩与前缀缓存统计。"""
        s = self._stats
        b64_tok = s["b64_chars_saved"] // 4
        tool_tok = s["tool_chars_saved"] // 3
        hot = s["fp_hot_turns"]
        hit_rate = f"{(s['fp_cache_hits'] / hot * 100):.1f}% ({s['fp_cache_hits']}/{hot})" if hot > 0 else "暂无热聊样本"
        lines = [
            "📊 Smart Context Saver v2.0 运行统计",
            "━━━━━━━━━━━━━━━━",
            f"• 冷压缩落库：{s['cold_compress_runs']} 次（压 {s['cold_compress_turns']} 轮，省约 {s['cold_compress_tokens_saved']:,} tokens）",
            f"• 剥离历史图片 Base64：{s['b64_images_stripped']} 张（省约 {b64_tok:,} tokens）",
            f"• 折叠旧工具输出：{s['tool_outputs_folded']} 条（省约 {tool_tok:,} tokens）",
            f"• 3C 前缀缓存命中率：{hit_rate}",
            f"  └ 未命中归因：system变动 {s['fp_miss_sys']}｜tools变动 {s['fp_miss_tools']}｜历史前缀变动 {s['fp_miss_hist']}",
            f"• 群聊引用锚定：直引 {s['anchor_fast']}｜小模型 {s['anchor_aux']}｜全群跳过 {s['anchor_general_skip']}｜回退 {s['anchor_fallback']}",
            f"• 辅助模型：{self._cfg('aux_provider_source_id', 'qwen')}/{self._cfg('aux_model', 'qwen3.7-flash')}",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.command("缓存诊断", alias={"scs_cache"})
    async def cmd_cache_diag(self, event: AstrMessageEvent):
        """查看当前会话的前缀缓存指纹状态。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        fp = self._last_fp.get(umo)
        s = self._stats
        if not fp:
            yield event.plain_result("当前会话尚未采集到 LLM 请求指纹，先聊一轮再查看。")
            return
        ago = int(time.time() - fp["ts"])
        yield event.plain_result(
            f"🔍 3C 前缀缓存指纹诊断\n"
            f"• 最近请求：{ago} 秒前（前缀长度 {fp['head_n']} 条）\n"
            f"• system_prompt 指纹：{fp['sys']}\n"
            f"• func_tool 指纹：{fp['tools']}\n"
            f"• history_prefix 指纹：{fp['hist']}\n"
            f"• 累计热聊命中：{s['fp_cache_hits']}/{s['fp_hot_turns']} "
            f"(miss: sys={s['fp_miss_sys']}, tools={s['fp_miss_tools']}, hist={s['fp_miss_hist']})"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("冷压缩", alias={"cold_compress"})
    async def cmd_cold_compress(self, event: AstrMessageEvent):
        """管理员立即对当前会话执行一次冷压缩并事务落库（自动备份）。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo:
            yield event.plain_result("未定位到当前会话。")
            return
        async with self._get_lock(umo):
            ok, _, msg = await self._run_cold_compress_on_db(umo, force=True)
        yield event.plain_result(f"{'🧊 ' if ok else '⚠️ '}{msg}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("瘦身历史", alias={"slim_history"})
    async def cmd_slim_history(self, event: AstrMessageEvent, keep_turns: int = 16):
        """管理员一键清理当前会话数据库中膨胀的旧对话、历史图片 Base64 与超大工具输出。"""
        keep_turns = max(4, min(60, int(keep_turns or 16)))
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        loaded = self._load_latest_conv_row(umo)
        if not loaded:
            yield event.plain_result("当前会话暂无可瘦身的历史记录。")
            return
        row_id, arr, _, _ = loaded
        old_chars = len(json.dumps(arr, ensure_ascii=False))
        user_idxs = [i for i, m in enumerate(arr) if isinstance(m, dict) and m.get("role") == "user"]
        trimmed = arr[user_idxs[-keep_turns]:] if len(user_idxs) > keep_turns else list(arr)
        cleaned, stripped_cnt, _ = self._apply_b64_strip(trimmed)
        cleaned, folded_cnt, _ = self._apply_tool_fold(cleaned)
        if not self._commit_conv_row(umo, row_id, cleaned, reset_tokens=True):
            yield event.plain_result("瘦身历史失败：数据库写入异常（已安全回滚）。")
            return
        new_chars = len(json.dumps(cleaned, ensure_ascii=False))
        yield event.plain_result(
            f"✂️ 会话历史瘦身完成（已自动备份原记录）！\n"
            f"消息数：{len(arr)} → {len(cleaned)} 条\n"
            f"体积：{old_chars:,} → {new_chars:,} 字符（剥离图片 {stripped_cnt} 张，折叠工具输出 {folded_cnt} 条）"
        )
