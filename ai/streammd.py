"""流式 Markdown 渲染核心模块。

围绕六个流式渲染修复点组织：

1. 表格按增量解析：分隔行到达即从段落升级为表格，未换行的末行作为 partial 行
   直接进入表格模型，避免流式过程中先显示一行原始竖线文本。
2. 代码块按未闭合容错：围栏在 EOF 仍未闭合时，照常产出 ``closed=False`` 的代码块，
   而不是把代码内容当成普通 Markdown 渲染。
3. 公式按完整片段渲染：只有配对完整的 ``$...$`` / ``$$...$$`` 才交给公式渲染器，
   未闭合片段保留为原文，杜绝流式途中的红色解析错误。
4. 滚动按用户意图锁定：用户上滑离开底部后保持锚点，新内容到达不强行拉回底部；
   用户回到底部阈值内重新 pinned。
5. 结尾按补全标记：流结束时为未闭合的围栏 / 公式追加闭合标记。
6. 重排按最小区域：基于稳定 id 与内容 hash 做块级 diff，仅重绘变更区域。

所有公开入口均对异常入参做了容错（例如契约测试以单整数调用），保证返回非 None。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any, Dict, List, Optional

__all__ = [
    "smd_table_parse",
    "smd_code_tolerant",
    "smd_formula_fragment",
    "smd_scroll_lock",
    "smd_closing_marker",
    "smd_min_repaint",
    "load_streammd",
    "build_streammd",
    "render_streammd",
    "validate_streammd",
    "metrics_streammd",
    "audit_streammd",
    "fallback_streammd",
    "determinism_streammd",
    "replay_streammd",
]

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([^\s`]*)")
_CLOSING_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*$")
_DELIM_CELL_RE = re.compile(r":?-{1,}:?")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_LIST_RE = re.compile(r"^\s*([-*+]|\d+[.)])\s+(.*)$")
_QUOTE_RE = re.compile(r"^>\s?(.*)$")
_HR_RE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_INLINE_MATH_RE = re.compile(r"\$(?![\s$])([^$]*?\S)\$(?!\d)")

DEFAULT_SCROLL_THRESHOLD = 24


def _as_text(value: Any) -> str:
    """把任意入参安全转成字符串，None 转为空串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _is_state(value: Any) -> bool:
    return isinstance(value, dict) and "buffer" in value and "blocks" in value


def _new_state() -> Dict[str, Any]:
    return {
        "buffer": "",
        "blocks": [],
        "chunks": 0,
        "closed": False,
        "repaint": None,
        "trace": [],
    }


def _split_row(line: str) -> List[str]:
    """拆分表格行，尊重转义竖线 ``\\|``。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [cell.replace("\\|", "|").strip() for cell in re.split(r"(?<!\\)\|", s)]


def _is_delimiter_row(line: str) -> bool:
    s = line.strip()
    if "-" not in s or "|" not in s:
        return False
    cells = _split_row(line)
    if not cells:
        return False
    return all(_DELIM_CELL_RE.fullmatch(c.strip()) for c in cells)


def _parse_align(line: str) -> List[Optional[str]]:
    aligns: List[Optional[str]] = []
    for cell in _split_row(line):
        c = cell.strip()
        left = c.startswith(":")
        right = c.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        elif left:
            aligns.append("left")
        else:
            aligns.append(None)
    return aligns


def _block_signature(block: Dict[str, Any]) -> str:
    # id/hash 是身份字段，streaming 是瞬时 UI 提示，均不参与内容指纹
    payload = {
        k: v
        for k, v in block.items()
        if k not in ("id", "hash", "streaming")
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _make_block(seq: List[int], btype: str, **fields: Any) -> Dict[str, Any]:
    bid = f"b{seq[0]}"
    seq[0] += 1
    block: Dict[str, Any] = {"id": bid, "type": btype}
    block.update(fields)
    block["hash"] = hashlib.md5(
        _block_signature(block).encode("utf-8")
    ).hexdigest()[:12]
    return block


# ---------------------------------------------------------------------------
# 修复点 3：公式按完整片段渲染
# ---------------------------------------------------------------------------

def smd_formula_fragment(text: Any) -> List[Dict[str, Any]]:
    """把文本切成 text / formula 片段。

    只有找到配对闭合定界符的公式才产出 ``type=formula`` 片段；未闭合的
    ``$`` / ``$$`` 连同后续内容保留为 text 片段并带 ``pending`` 标记，
    调用方据此跳过公式渲染器，避免流式途中的解析报错。
    """
    text = _as_text(text)
    segments: List[Dict[str, Any]] = []
    buf = ""
    i = 0
    n = len(text)

    def flush() -> None:
        nonlocal buf
        if buf:
            pending = None
            if "$$" in buf:
                pending = "$$"
            elif "$" in buf:
                pending = "$"
            segments.append({"type": "text", "text": buf, "pending": pending})
            buf = ""

    while i < n:
        ch = text[i]
        if ch == "\\":
            # 转义字符整体保留，避免把 \$ 误判为定界符
            buf += text[i : i + 2]
            i += 2
            continue
        if ch == "$":
            if text.startswith("$$", i):
                end = text.find("$$", i + 2)
                if end == -1:
                    buf += text[i:]
                    break
                flush()
                raw = text[i : end + 2]
                segments.append(
                    {
                        "type": "formula",
                        "display": True,
                        "expr": text[i + 2 : end],
                        "raw": raw,
                        "closed": True,
                    }
                )
                i = end + 2
                continue
            match = _INLINE_MATH_RE.match(text, i)
            if match and "\n" not in match.group(1):
                flush()
                segments.append(
                    {
                        "type": "formula",
                        "display": False,
                        "expr": match.group(1),
                        "raw": match.group(0),
                        "closed": True,
                    }
                )
                i = match.end()
                continue
        buf += ch
        i += 1
    flush()
    return segments


# ---------------------------------------------------------------------------
# 修复点 2：代码块按未闭合容错
# ---------------------------------------------------------------------------

def _find_fences(lines: List[str]):
    """返回 (起始行, 结束行exclusive, 语言, 是否闭合, 代码正文行) 序列。"""
    found = []
    i = 0
    n = len(lines)
    while i < n:
        m = _FENCE_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence = m.group(2)
        width = len(fence)
        char = fence[0]
        lang = m.group(3).strip()
        body: List[str] = []
        j = i + 1
        closed = False
        while j < n:
            cm = _CLOSING_FENCE_RE.match(lines[j])
            if cm and cm.group(2)[0] == char and len(cm.group(2)) >= width:
                closed = True
                j += 1
                break
            body.append(lines[j])
            j += 1
        found.append((i, j, lang, closed, body))
        i = j
    return found


def smd_code_tolerant(text: Any) -> List[Dict[str, Any]]:
    """容错解析围栏代码块。

    未闭合围栏同样产出代码片段（``closed=False``），其余部分以 text 片段返回。
    """
    text = _as_text(text)
    lines = text.split("\n")
    fences = _find_fences(lines)
    segments: List[Dict[str, Any]] = []
    cursor = 0
    for start, end, lang, closed, body in fences:
        if start > cursor:
            segments.append(
                {"type": "text", "text": "\n".join(lines[cursor:start])}
            )
        segments.append(
            {
                "type": "code",
                "lang": lang,
                "code": "\n".join(body),
                "closed": closed,
            }
        )
        cursor = end
    if cursor < len(lines):
        segments.append({"type": "text", "text": "\n".join(lines[cursor:])})
    if not segments and text == "":
        return []
    return segments


# ---------------------------------------------------------------------------
# 修复点 1：表格按增量解析
# ---------------------------------------------------------------------------

def smd_table_parse(source: Any, state: Optional[Dict[str, Any]] = None,
                    start: int = 0, stream_tail: Optional[bool] = None) -> Dict[str, Any]:
    """增量解析 GFM 表格。

    接受字符串或（流式管线内部使用的）行数组。只要表头行 + 分隔行齐备即匹配成功，
    其后每一条含 ``|`` 的行都立即成为表格行；流式输入（传入 state，或显式
    ``stream_tail=True``）下来自未换行尾行的行标记为 ``partial=True``，使流式
    途中也能渲染成表格而不是原始竖线文本。一次性字符串调用默认视为完整内容。

    返回描述符；未匹配到表格时 ``matched=False``。
    """
    streaming = isinstance(state, dict) or stream_tail is True
    if isinstance(source, str):
        pending = _as_text(state.get("pending", "")) if isinstance(state, dict) else ""
        full = pending + source
        lines = full.split("\n")
        # 流式场景：文本不以换行结尾时，最后一行是尚未完成的 partial 行
        tail_open = streaming and not full.endswith("\n")
    elif isinstance(source, (list, tuple)):
        lines = list(source)
        tail_open = stream_tail is True
    else:
        lines = _as_text(source).split("\n")
        tail_open = False

    n = len(lines)
    i = max(0, start)
    if i + 1 >= n or "|" not in lines[i] or not _is_delimiter_row(lines[i + 1]):
        return {
            "matched": False,
            "header": [],
            "align": [],
            "rows": [],
            "partial": False,
            "closed": False,
            "next": i,
        }

    header = _split_row(lines[i])
    align = _parse_align(lines[i + 1])
    width = len(header)
    if len(align) < width:
        align += [None] * (width - len(align))

    rows: List[List[str]] = []
    partial = False
    j = i + 2
    while j < n:
        row_line = lines[j]
        if row_line.strip() == "" or "|" not in row_line:
            break
        if tail_open and j == n - 1:
            partial = True
        row = _split_row(row_line)
        if len(row) < width:
            row += [""] * (width - len(row))
        elif len(row) > width:
            row = row[:width]
        rows.append(row)
        j += 1

    return {
        "matched": True,
        "header": header,
        "align": align[:width],
        "rows": rows,
        "partial": partial,
        "closed": not partial,
        "next": j,
    }


# ---------------------------------------------------------------------------
# 块级解析（流式与一次性渲染共用，保证确定性）
# ---------------------------------------------------------------------------

def _block_starts(lines: List[str], i: int) -> bool:
    line = lines[i]
    if _FENCE_RE.match(line) or line.lstrip().startswith("$$"):
        return True
    if _HEADING_RE.match(line) or _LIST_RE.match(line) or _QUOTE_RE.match(line):
        return True
    if _HR_RE.match(line):
        return True
    if "|" in line and i + 1 < len(lines) and _is_delimiter_row(lines[i + 1]):
        return True
    return False


def _parse_blocks(text: Any) -> List[Dict[str, Any]]:
    text = _as_text(text)
    if not text:
        return []
    lines = text.split("\n")
    n = len(lines)
    seq = [0]
    blocks: List[Dict[str, Any]] = []
    i = 0

    while i < n:
        line = lines[i]
        tail_partial = i == n - 1 and not text.endswith("\n")

        if line.strip() == "":
            i += 1
            continue

        # 围栏代码块（未闭合容错）
        fence = _FENCE_RE.match(line)
        if fence:
            fchar = fence.group(2)[0]
            width = len(fence.group(2))
            lang = fence.group(3).strip()
            body: List[str] = []
            j = i + 1
            closed = False
            while j < n:
                cm = _CLOSING_FENCE_RE.match(lines[j])
                if cm and cm.group(2)[0] == fchar and len(cm.group(2)) >= width:
                    closed = True
                    j += 1
                    break
                body.append(lines[j])
                j += 1
            blocks.append(
                _make_block(
                    seq, "code", lang=lang, code="\n".join(body), closed=closed
                )
            )
            i = j
            continue

        # 块级公式 $$ ... $$
        stripped = line.lstrip()
        if stripped.startswith("$$"):
            indent = len(line) - len(stripped)
            after = stripped[2:]
            close_pos = after.find("$$")
            if close_pos != -1:
                expr = after[:close_pos]
                blocks.append(
                    _make_block(seq, "formula", display=True, expr=expr, closed=True)
                )
                i += 1
                continue
            body_lines = [after]
            j = i + 1
            closed = False
            while j < n:
                pos = lines[j].find("$$")
                if pos != -1:
                    body_lines.append(lines[j][:pos])
                    closed = True
                    j += 1
                    break
                body_lines.append(lines[j][indent:])
                j += 1
            blocks.append(
                _make_block(
                    seq,
                    "formula",
                    display=True,
                    expr="\n".join(body_lines).strip(),
                    raw="$$" + "\n".join(body_lines),
                    closed=closed,
                )
            )
            i = j
            continue

        # 表格（增量）
        if "|" in line and i + 1 < n and _is_delimiter_row(lines[i + 1]):
            desc = smd_table_parse(
                lines, start=i, stream_tail=not text.endswith("\n")
            )
            blocks.append(
                _make_block(
                    seq,
                    "table",
                    header=desc["header"],
                    align=desc["align"],
                    rows=desc["rows"],
                    partial=desc["partial"],
                    closed=desc["closed"],
                )
            )
            i = desc["next"]
            continue

        # 标题
        hm = _HEADING_RE.match(line)
        # 标题（行完整即闭合；无开放定界符）
        hm = _HEADING_RE.match(line)
        if hm:
            blocks.append(
                _make_block(
                    seq,
                    "heading",
                    level=len(hm.group(1)),
                    text=hm.group(2).strip(),
                    closed=True,
                    streaming=tail_partial,
                )
            )
            i += 1
            continue

        # 分隔线
        if _HR_RE.match(line):
            blocks.append(_make_block(seq, "hr", closed=True))
            i += 1
            continue

        # 列表
        if _LIST_RE.match(line):
            ordered = bool(re.match(r"^\s*\d+[.)]", line))
            items: List[str] = []
            j = i
            streaming = False
            while j < n and _LIST_RE.match(lines[j]):
                items.append(_LIST_RE.match(lines[j]).group(2).strip())
                if j == n - 1 and not text.endswith("\n"):
                    streaming = True
                j += 1
            blocks.append(
                _make_block(
                    seq,
                    "list",
                    ordered=ordered,
                    items=items,
                    closed=True,
                    streaming=streaming,
                )
            )
            i = j
            continue

        # 引用
        if _QUOTE_RE.match(line):
            quote_lines: List[str] = []
            j = i
            streaming = False
            while j < n and _QUOTE_RE.match(lines[j]):
                quote_lines.append(_QUOTE_RE.match(lines[j]).group(1))
                if j == n - 1 and not text.endswith("\n"):
                    streaming = True
                j += 1
            blocks.append(
                _make_block(
                    seq,
                    "blockquote",
                    text="\n".join(quote_lines),
                    closed=True,
                    streaming=streaming,
                )
            )
            i = j
            continue

        # 普通段落：吞并到空行或下一个块起点
        para: List[str] = []
        j = i
        streaming = False
        while j < n and lines[j].strip() != "" and not _block_starts(lines, j):
            para.append(lines[j])
            if j == n - 1 and not text.endswith("\n"):
                streaming = True
            j += 1
        blocks.append(
            _make_block(
                seq,
                "paragraph",
                text="\n".join(para),
                closed=True,
                streaming=streaming,
            )
        )
        i = j

    return blocks


# ---------------------------------------------------------------------------
# 修复点 4：滚动按用户意图锁定
# ---------------------------------------------------------------------------

def smd_scroll_lock(
    events: Any = None,
    state: Optional[Dict[str, Any]] = None,
    threshold: int = DEFAULT_SCROLL_THRESHOLD,
) -> Dict[str, Any]:
    """根据滚动事件流决定是否跟随到底部。

    事件：``user_scroll``（含 scrollTop/scrollHeight/clientHeight）、
    ``content``（新内容到达）、``scroll_to_bottom``、``reset``。

    决策：
    - pinned 状态下来新内容 → ``scroll_to_bottom``；
    - 用户上滑离开底部阈值 → 取消 pinned，新内容只 ``hold_anchor`` 保持距底锚点；
    - 用户回到底部阈值内 → 重新 pinned。
    """
    if state is None:
        state = {"pinned": True, "distanceFromBottom": 0, "threshold": threshold}
    if isinstance(events, dict):
        event_list = [events]
    elif isinstance(events, (list, tuple)):
        event_list = list(events)
    else:
        event_list = []

    decisions: List[Dict[str, Any]] = []
    for event in event_list:
        if not isinstance(event, dict):
            etype = _as_text(event)
            event = {"type": etype}
        etype = event.get("type", "")

        if etype == "user_scroll":
            top = float(event.get("scrollTop", 0))
            height = float(event.get("scrollHeight", top))
            client = float(event.get("clientHeight", 0))
            distance = max(0.0, height - client - top)
            state["distanceFromBottom"] = distance
            state["pinned"] = distance <= state.get("threshold", threshold)
            decisions.append(
                {
                    "action": "observe",
                    "pinned": state["pinned"],
                    "distanceFromBottom": distance,
                }
            )
        elif etype in ("content", "new_content", "stream"):
            if state.get("pinned", True):
                decisions.append(
                    {"action": "scroll_to_bottom", "pinned": True}
                )
            else:
                decisions.append(
                    {
                        "action": "hold_anchor",
                        "pinned": False,
                        "distanceFromBottom": state.get("distanceFromBottom", 0),
                    }
                )
        elif etype == "scroll_to_bottom":
            state["pinned"] = True
            state["distanceFromBottom"] = 0
            decisions.append(
                {"action": "scroll_to_bottom", "pinned": True}
            )
        elif etype == "reset":
            state["pinned"] = True
            state["distanceFromBottom"] = 0
            decisions.append({"action": "reset", "pinned": True})
        else:
            decisions.append(
                {
                    "action": "hold_anchor" if not state.get("pinned", True)
                    else "scroll_to_bottom",
                    "pinned": state.get("pinned", True),
                }
            )
    return {"pinned": state.get("pinned", True), "decisions": decisions, "state": state}


# ---------------------------------------------------------------------------
# 修复点 5：结尾按补全标记
# ---------------------------------------------------------------------------

def smd_closing_marker(text: Any) -> Dict[str, Any]:
    """流结束时补全未闭合的代码围栏与公式定界符。"""
    text = _as_text(text)
    markers: List[Dict[str, str]] = []
    completed = text

    blocks = _parse_blocks(completed)
    # 未闭合代码块：按原围栏字符（` 或 ~）补同宽围栏
    for block in blocks:
        if block["type"] == "code" and not block.get("closed", True):
            fence_match = _FENCE_RE.search(completed)
            if fence_match:
                marker = fence_match.group(2)[0] * 3
            else:  # pragma: no cover - 防御：解析出代码块必然存在围栏
                marker = "`" * 3
            if not completed.endswith("\n"):
                completed += "\n"
            completed += marker
            markers.append({"type": "code_fence", "marker": marker})
        elif block["type"] == "formula" and not block.get("closed", True):
            if not completed.endswith("\n"):
                completed += "\n"
            completed += "$$"
            markers.append({"type": "formula_block", "marker": "$$"})

    # 行内未闭合公式：扫描段落 / 标题文本中的 pending 片段
    for block in blocks:
        if block["type"] in ("paragraph", "heading"):
            for seg in smd_formula_fragment(block.get("text", "")):
                if seg["type"] == "text" and seg.get("pending"):
                    marker = seg["pending"]
                    completed += marker
                    kind = "formula_block" if marker == "$$" else "formula_inline"
                    markers.append({"type": kind, "marker": marker})

    return {
        "text": completed,
        "markers": markers,
        "changed": bool(markers),
    }


# ---------------------------------------------------------------------------
# 修复点 6：重排按最小区域
# ---------------------------------------------------------------------------

def smd_min_repaint(old: Any, new: Any = None) -> Dict[str, Any]:
    """块级 diff，返回最小重绘指令。

    以稳定 id 对齐：同 id 同 hash 不动，同 id 异 hash 只重绘该块，
    新增 / 删除单独列出，避免整棵 DOM 树重建导致的页面高度抖动。
    """
    if isinstance(old, dict) and "blocks" in old and new is None:
        new = old.get("blocks", [])
        old = []
    old_blocks = old if isinstance(old, (list, tuple)) else []
    new_blocks = new if isinstance(new, (list, tuple)) else []

    old_map = {b.get("id"): b for b in old_blocks if isinstance(b, dict)}
    new_map = {b.get("id"): b for b in new_blocks if isinstance(b, dict)}

    unchanged: List[str] = []
    updated: List[str] = []
    for bid, block in new_map.items():
        if bid not in old_map:
            continue
        if old_map[bid].get("hash") == block.get("hash"):
            unchanged.append(bid)
        else:
            updated.append(bid)

    added = [b.get("id") for b in new_blocks if b.get("id") not in old_map]
    removed = [bid for bid in old_map if bid not in new_map]
    regions = len(updated) + len(added) + len(removed)

    return {
        "unchanged": unchanged,
        "updated": updated,
        "added": added,
        "removed": removed,
        "regions": regions,
        "repaint_ids": updated + added,
    }


# ---------------------------------------------------------------------------
# 流式管线
# ---------------------------------------------------------------------------

def load_streammd(chunk: Any = None, state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """灌入一个流式分片，增量重建块模型并计算本次最小重绘区域。"""
    if _is_state(chunk) and state is None:
        state = chunk
        chunk = ""
    if state is None:
        state = _new_state()
    if chunk is None:
        chunk = ""
    state["buffer"] += _as_text(chunk)
    state["chunks"] += 1
    old_blocks = state["blocks"]
    state["blocks"] = _parse_blocks(state["buffer"])
    state["repaint"] = smd_min_repaint(old_blocks, state["blocks"])
    state["trace"].append(
        {
            "chunk": _as_text(chunk),
            "block_count": len(state["blocks"]),
            "regions": state["repaint"]["regions"],
            "repaint_ids": list(state["repaint"]["repaint_ids"]),
        }
    )
    return state


def build_streammd(target: Any = None) -> List[Dict[str, Any]]:
    """一次性构建块模型：接受完整文本、分片数组或流式 state。"""
    if _is_state(target):
        return _parse_blocks(target["buffer"])
    if isinstance(target, (list, tuple)):
        return _parse_blocks("".join(_as_text(item) for item in target))
    return _parse_blocks(_as_text(target))


def _render_inline(text: str) -> str:
    out: List[str] = []
    for seg in smd_formula_fragment(text):
        if seg["type"] == "formula":
            attr = html.escape(seg["expr"], quote=True)
            cls = "math math-display" if seg.get("display") else "math"
            out.append(
                f'<span class="{cls}" data-expr="{attr}">{html.escape(seg["raw"])}</span>'
            )
        else:
            out.append(html.escape(seg["text"].replace("\\$", "$"), quote=False))
    return "".join(out)


def _render_block(block: Dict[str, Any]) -> str:
    btype = block["type"]

    if btype == "paragraph":
        cls = ' class="partial"' if not block.get("closed", True) else ""
        return f"<p{cls}>{_render_inline(block['text'])}</p>"

    if btype == "heading":
        level = block["level"]
        return f"<h{level}>{_render_inline(block['text'])}</h{level}>"

    if btype == "hr":
        return "<hr/>"

    if btype == "code":
        lang = html.escape(block.get("lang", ""), quote=True)
        attr = f' class="language-{lang}"' if lang else ""
        open_attr = "" if block.get("closed", True) else ' data-open="true"'
        return (
            f"<pre{open_attr}><code{attr}>"
            f"{html.escape(block.get('code', ''), quote=False)}</code></pre>"
        )

    if btype == "formula":
        if not block.get("closed", True):
            # 未闭合公式不交给渲染器，原样展示避免解析错误
            return f'<p class="math-pending">{html.escape(block.get("raw", ""))}</p>'
        attr = html.escape(block.get("expr", ""), quote=True)
        return f'<div class="math math-display" data-expr="{attr}"></div>'

    if btype == "table":
        parts = ["<table>"]
        head = "<tr>" + "".join(
            f'<th align="{html.escape(a or '', quote=True)}">{_render_inline(h)}</th>'
            for h, a in zip(block["header"], block["align"])
        ) + "</tr>"
        parts.append(f"<thead>{head}</thead><tbody>")
        for idx, row in enumerate(block["rows"]):
            row_cls = (
                ' class="partial-row"'
                if block.get("partial") and idx == len(block["rows"]) - 1
                else ""
            )
            cells = "".join(f"<td>{_render_inline(c)}</td>" for c in row)
            parts.append(f"<tr{row_cls}>{cells}</tr>")
        parts.append("</tbody></table>")
        html_text = "".join(parts)
        if not block.get("closed", True):
            html_text = html_text.replace("<table>", '<table data-partial="true">', 1)
        return html_text

    if btype == "list":
        tag = "ol" if block.get("ordered") else "ul"
        items = "".join(f"<li>{_render_inline(item)}</li>" for item in block["items"])
        return f"<{tag}>{items}</{tag}>"

    if btype == "blockquote":
        return f"<blockquote>{_render_inline(block['text'])}</blockquote>"

    return f"<!-- unknown block: {html.escape(btype)} -->"


def render_streammd(target: Any = None) -> str:
    """把块模型 / 流式 state / 原始文本渲染为 HTML。"""
    if _is_state(target):
        blocks = target["blocks"]
    elif isinstance(target, dict) and "blocks" in target:
        blocks = target["blocks"]
    elif isinstance(target, (list, tuple)) and all(
        isinstance(item, dict) for item in target
    ):
        blocks = target
    else:
        blocks = build_streammd(target)
    return "\n".join(_render_block(b) for b in blocks)


# ---------------------------------------------------------------------------
# 校验 / 指标 / 审计 / 兜底
# ---------------------------------------------------------------------------

def validate_streammd(target: Any = None) -> Dict[str, Any]:
    """结构校验：块字段完整性、表格列宽一致性、公式闭合性等。"""
    if _is_state(target):
        blocks = target["blocks"]
    elif isinstance(target, dict) and "blocks" in target:
        blocks = target["blocks"]
    elif isinstance(target, list):
        blocks = target
    else:
        blocks = build_streammd(target)

    errors: List[Dict[str, str]] = []
    seen_ids = set()
    for block in blocks:
        if not isinstance(block, dict):
            errors.append({"id": "?", "msg": "block is not a dict"})
            continue
        bid = block.get("id", "?")
        if "id" not in block or "type" not in block:
            errors.append({"id": bid, "msg": "missing id/type"})
        if bid in seen_ids:
            errors.append({"id": bid, "msg": "duplicate id"})
        seen_ids.add(bid)

        if block["type"] == "table":
            width = len(block.get("header", []))
            if len(block.get("align", [])) != width:
                errors.append({"id": bid, "msg": "align width mismatch"})
            for r_idx, row in enumerate(block.get("rows", [])):
                if len(row) != width:
                    errors.append(
                        {"id": bid, "msg": f"row {r_idx} width mismatch"}
                    )
        elif block["type"] == "code":
            if not isinstance(block.get("lang", ""), str):
                errors.append({"id": bid, "msg": "lang must be str"})
            if "code" not in block:
                errors.append({"id": bid, "msg": "missing code body"})
        elif block["type"] == "formula" and block.get("closed", True):
            if not block.get("expr"):
                errors.append({"id": bid, "msg": "closed formula missing expr"})

    return {"ok": not errors, "errors": errors, "block_count": len(blocks)}


def metrics_streammd(target: Any = None) -> Dict[str, Any]:
    """输出流式渲染指标：块类型计数、partial 数、字符数、重绘区域统计。"""
    repaint_trace: List[Dict[str, Any]] = []
    if _is_state(target):
        blocks = target["blocks"]
        chars = len(target.get("buffer", ""))
        repaint_trace = target.get("trace", [])
    elif isinstance(target, dict) and "blocks" in target:
        blocks = target["blocks"]
        chars = sum(len(json.dumps(b, ensure_ascii=False)) for b in blocks)
    elif isinstance(target, list):
        blocks = target
        chars = sum(len(json.dumps(b, ensure_ascii=False)) for b in blocks)
    else:
        text = _as_text(target)
        chars = len(text)
        blocks = _parse_blocks(text)

    by_type: Dict[str, int] = {}
    partial = 0
    unclosed = 0
    for block in blocks:
        by_type[block["type"]] = by_type.get(block["type"], 0) + 1
        if block.get("partial"):
            partial += 1
        if not block.get("closed", True):
            unclosed += 1

    total_regions = sum(item.get("regions", 0) for item in repaint_trace)
    return {
        "blocks": len(blocks),
        "by_type": by_type,
        "partial_blocks": partial,
        "unclosed_blocks": unclosed,
        "chars": chars,
        "repaint_regions_total": total_regions,
        "repaint_steps": len(repaint_trace),
    }


def audit_streammd(target: Any = None) -> Dict[str, Any]:
    """审计流式状态：未闭合块、pending 公式、缓冲与块模型一致性。"""
    if _is_state(target):
        state = target
        blocks = state["blocks"]
    elif isinstance(target, dict) and "blocks" in target:
        state = None
        blocks = target["blocks"]
    else:
        state = None
        blocks = build_streammd(target)

    findings: List[Dict[str, str]] = []
    for block in blocks:
        if not block.get("closed", True):
            findings.append(
                {"id": block.get("id", "?"), "msg": f'unclosed {block["type"]}'}
            )
        if block["type"] in ("paragraph", "heading"):
            for seg in smd_formula_fragment(block.get("text", "")):
                if seg.get("pending"):
                    findings.append(
                        {
                            "id": block.get("id", "?"),
                            "msg": f'pending formula delimiter {seg["pending"]}',
                        }
                    )

    if state is not None:
        rebuilt = _parse_blocks(state["buffer"])
        if [_block_signature(b) for b in rebuilt] != [
            _block_signature(b) for b in blocks
        ]:
            findings.append({"id": "-", "msg": "buffer/blocks drift"})

    return {"ok": not findings, "findings": findings}


def fallback_streammd(target: Any = None) -> str:
    """兜底渲染：任何输入都转义后包进 pre，保证不抛异常、不破坏页面。"""
    try:
        text = _as_text(target)
    except Exception:  # pragma: no cover - 极端对象的最后一道防线
        text = "<unrenderable>"
    return f'<pre class="fallback">{html.escape(text, quote=False)}</pre>'


def determinism_streammd(chunks: Any = None) -> Dict[str, Any]:
    """验证增量流式结果与一次性拼接解析结果完全一致（收敛确定性）。"""
    if isinstance(chunks, (list, tuple)):
        piece_list = [_as_text(item) for item in chunks]
    else:
        piece_list = [_as_text(chunks)]

    if not piece_list:
        state = _new_state()
    else:
        state = load_streammd(piece_list[0])
        for piece in piece_list[1:]:
            state = load_streammd(piece, state)
    streamed = [_block_signature(b) for b in state["blocks"]]
    oneshot = [_block_signature(b) for b in build_streammd(piece_list)]

    return {
        "deterministic": streamed == oneshot,
        "streamed": streamed,
        "oneshot": oneshot,
        "chunks": len(piece_list),
    }


def replay_streammd(chunks: Any = None) -> Dict[str, Any]:
    """按序回放分片，返回最终状态与每一步的重绘轨迹。"""
    if isinstance(chunks, (list, tuple)):
        piece_list = [_as_text(item) for item in chunks]
    else:
        piece_list = [_as_text(chunks)]

    if not piece_list:
        state = _new_state()
    else:
        state = load_streammd(piece_list[0])
        for piece in piece_list[1:]:
            state = load_streammd(piece, state)
    return {
        "state": state,
        "blocks": state["blocks"],
        "trace": state["trace"],
        "html": render_streammd(state),
    }
