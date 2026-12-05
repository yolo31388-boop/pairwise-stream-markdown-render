"""六个流式渲染修复点的回归用例。

与 test_streammd.py 的契约测试互补：这里验证真实的流式行为，覆盖
表格增量、代码容错、公式片段、滚动意图、结尾补全、最小重排，
以及端到端管线的确定性与兜底能力。
"""

import pytest

import ai.streammd as mod


# --- 修复点 1：表格按增量解析 ---------------------------------------------

def test_table_upgrades_when_delimiter_arrives():
    desc = mod.smd_table_parse("| a | b |\n|---|---|\n| 1 | 2 |", stream_tail=True)
    assert desc["matched"] is True
    assert desc["header"] == ["a", "b"]
    assert desc["rows"] == [["1", "2"]]


def test_table_partial_tail_row_renders_as_table():
    # 最后一行没有换行结束，仍应进入表格模型而不是回退成原始竖线文本
    desc = mod.smd_table_parse("| a |\n|---|\n| 1 |\n| 2", stream_tail=True)
    assert desc["partial"] is True
    assert desc["closed"] is False
    assert desc["rows"][-1] == ["2"]


def test_table_one_shot_string_is_closed():
    desc = mod.smd_table_parse("| a |\n|---|\n| 1 |")
    assert desc["matched"] is True
    assert desc["partial"] is False
    assert desc["closed"] is True


def test_table_raw_pipe_line_before_delimiter_is_not_table():
    assert mod.smd_table_parse("| just a pipe\nplain text")["matched"] is False


def test_table_escaped_pipe_cell():
    desc = mod.smd_table_parse("| a \\| b |\n|---|\n| 1 |")
    assert desc["header"] == ["a | b"]


# --- 修复点 2：代码块按未闭合容错 -----------------------------------------

def test_unclosed_fence_still_emits_code_block():
    segs = mod.smd_code_tolerant("intro\n```python\nprint(1)\n# no closing fence")
    code = [s for s in segs if s["type"] == "code"]
    assert len(code) == 1
    assert code[0]["closed"] is False
    assert code[0]["lang"] == "python"
    assert "print(1)" in code[0]["code"]


def test_closed_fence_detected_with_tilde_variant():
    segs = mod.smd_code_tolerant("~~~\nls -la\n~~~")
    assert segs[0]["type"] == "code"
    assert segs[0]["closed"] is True


def test_unclosed_code_renders_inside_pre_not_paragraph():
    blocks = mod.build_streammd("```js\nconst x = 1;")
    assert blocks[0]["type"] == "code"
    assert blocks[0]["closed"] is False
    html_out = mod.render_streammd(blocks)
    assert "<pre" in html_out and "language-js" in html_out


# --- 修复点 3：公式按完整片段渲染 -----------------------------------------

def test_only_closed_inline_formula_becomes_segment():
    segs = mod.smd_formula_fragment("a=$1+2$ b=$3+")
    formulas = [s for s in segs if s["type"] == "formula"]
    assert len(formulas) == 1
    assert formulas[0]["expr"] == "1+2"
    pending = [s for s in segs if s["type"] == "text" and s.get("pending")]
    assert pending and pending[0]["pending"] == "$"


def test_display_formula_pairing():
    segs = mod.smd_formula_fragment("$$\nx^2\n$$")
    assert segs[0]["type"] == "formula"
    assert segs[0]["display"] is True


def test_escaped_dollar_is_text():
    segs = mod.smd_formula_fragment(r"price \$5 only")
    assert all(s["type"] == "text" for s in segs)


def test_formula_segments_do_not_duplicate_buffered_text():
    segs = mod.smd_formula_fragment("前缀 $a+b$ 后缀 $c=")
    text_pieces = [s["text"] for s in segs if s["type"] == "text"]
    assert text_pieces == ["前缀 ", " 后缀 $c="]
    # 所有片段拼回原文（formula 段用 raw），无丢失无重复
    rebuilt = "".join(s.get("text", s.get("raw", "")) for s in segs)
    assert rebuilt == "前缀 $a+b$ 后缀 $c="
    html_out = mod.render_streammd(mod.build_streammd("前缀 $a+b$ done"))
    assert html_out.count("前缀") == 1


def test_unclosed_block_formula_kept_raw_in_render():
    blocks = mod.build_streammd("$$\nE = mc^2")
    assert blocks[0]["type"] == "formula"
    assert blocks[0]["closed"] is False
    assert "math-pending" in mod.render_streammd(blocks)


# --- 修复点 4：滚动按用户意图锁定 -----------------------------------------

def test_scroll_holds_anchor_after_user_scrolls_up():
    result = mod.smd_scroll_lock([
        {"type": "user_scroll", "scrollTop": 100,
         "scrollHeight": 1000, "clientHeight": 500},
        {"type": "content"},
    ])
    assert result["pinned"] is False
    assert result["decisions"][1]["action"] == "hold_anchor"


def test_scroll_follows_bottom_while_pinned():
    result = mod.smd_scroll_lock([{"type": "content"}])
    assert result["pinned"] is True
    assert result["decisions"][0]["action"] == "scroll_to_bottom"


def test_scroll_repins_when_user_returns_to_bottom():
    result = mod.smd_scroll_lock([
        {"type": "user_scroll", "scrollTop": 100,
         "scrollHeight": 1000, "clientHeight": 500},
        {"type": "user_scroll", "scrollTop": 477,
         "scrollHeight": 1000, "clientHeight": 500},
    ], threshold=24)
    assert result["pinned"] is True


# --- 修复点 5：结尾按补全标记 ---------------------------------------------

def test_closing_marker_completes_unclosed_fence():
    out = mod.smd_closing_marker("```python\nprint(1)")
    assert out["changed"] is True
    assert out["text"].rstrip().endswith("```")
    assert out["markers"][0]["type"] == "code_fence"


def test_closing_marker_completes_unclosed_inline_formula():
    out = mod.smd_closing_marker("half formula $a+b")
    assert any(m["type"] == "formula_inline" for m in out["markers"])
    assert out["text"].endswith("$")


def test_closing_marker_noop_when_everything_closed():
    out = mod.smd_closing_marker("ok $x$ done\n")
    assert out["changed"] is False
    assert out["markers"] == []


def test_closing_marker_uses_matching_tilde_fence():
    out = mod.smd_closing_marker("~~~\nls -la")
    assert out["markers"][0]["marker"] == "~~~"
    # 补全后重新解析应得到闭合代码块，审计干净
    assert mod.audit_streammd(out["text"])["ok"] is True


# --- 修复点 6：重排按最小区域 ---------------------------------------------

def test_min_repaint_only_touches_changed_regions():
    state = mod.load_streammd("# title\n\nfirst para")
    before = [b["id"] for b in state["blocks"]]
    state = mod.load_streammd(" extended\n\n| a |\n|---|\n| 1 |", state)
    repaint = state["repaint"]
    assert before == [b["id"] for b in state["blocks"]][: len(before)]
    assert repaint["unchanged"] == ["b0"]
    assert repaint["updated"] == ["b1"]
    assert repaint["added"] == ["b2"]
    assert repaint["removed"] == []
    assert repaint["regions"] == 2


def test_min_repaint_detects_removal():
    old = mod.build_streammd("# a\n\n# b")
    new = mod.build_streammd("# a")
    repaint = mod.smd_min_repaint(old, new)
    # 序号规则下 # a 仍为 b0（内容不动），b1 被删除
    assert repaint["removed"] == ["b1"]
    assert repaint["unchanged"] == ["b0"]
    assert repaint["regions"] == 1


# --- 端到端管线 -----------------------------------------------------------

def test_streaming_converges_to_oneshot_result():
    chunks = ["# H\n", "| a | b |", "\n|---|---|\n", "| 1 |\n",
              "| 2 | 3", "\n\n```py\n", "x=1\n", "```\n\n", "$y=2$ ok"]
    result = mod.determinism_streammd(chunks)
    assert result["deterministic"] is True
    assert result["chunks"] == len(chunks)


def test_replay_trace_covers_every_chunk():
    chunks = ["abc", " def", "\n\n- item"]
    out = mod.replay_streammd(chunks)
    assert len(out["trace"]) == 3
    assert out["html"] == mod.render_streammd(out["state"])


def test_validate_flags_table_width_mismatch():
    blocks = [
        {"id": "x", "type": "table", "header": ["a", "b"],
         "align": [None, None], "rows": [["only-one"]],
         "partial": False, "closed": True, "hash": "h"},
    ]
    report = mod.validate_streammd(blocks)
    assert report["ok"] is False
    assert report["errors"]


def test_fallback_never_raises_and_escapes_html():
    class Weird:
        def __str__(self):
            return "<script>x</script>"
    out = mod.fallback_streammd(Weird())
    assert "fallback" in out
    assert "<script>" not in out


def test_metrics_counts_partial_and_types():
    state = mod.load_streammd("| a |\n|---|\n| 1")
    metrics = mod.metrics_streammd(state)
    assert metrics["by_type"].get("table") == 1
    assert metrics["partial_blocks"] == 1


def test_audit_clean_after_closing_markers():
    state = None
    for piece in ["```py\n", "print(1)", "\n\n$x="]:
        state = mod.load_streammd(piece, state)
    closed = mod.smd_closing_marker(state["buffer"])["text"]
    assert mod.audit_streammd(closed)["ok"] is True
