# pairwise-stream-markdown-render

## 领域

应用开发

## 主题

流式 Markdown 渲染

## 说明

表格按增量、代码块按容错、滚动按用户意图。

## 六个流式修复点与模块映射

| 修复点 | 入口函数 | 策略 |
| --- | --- | --- |
| 表格按增量解析 | `smd_table_parse` | 表头 + 分隔行齐备即升级为表格；未换行的尾行作为 `partial` 行直接进表，不再先显示一行原始竖线 |
| 代码块按未闭合容错 | `smd_code_tolerant` | EOF 未闭合围栏仍产出 `closed=False` 代码块并渲染进 `<pre>`，不回退成普通 Markdown |
| 公式按完整片段渲染 | `smd_formula_fragment` | 只对配对完整的 `$…$` / `$$…$$` 产出 formula 片段；未闭合定界符保留原文（`pending`），不触发公式渲染器 |
| 滚动按用户意图锁定 | `smd_scroll_lock` | 距底阈值内 pinned 才跟随；上滑后 `hold_anchor` 保持锚点；回底自动重新 pinned |
| 结尾按补全标记 | `smd_closing_marker` | 流结束时补全未闭合的围栏（```` ``` ````）与公式（`$` / `$$`）标记 |
| 重排按最小区域 | `smd_min_repaint` | 稳定块 id + 内容 hash 做块级 diff，只下发 updated/added/removed 区域 |

## 目录

- `ai/__init__.py`
- `ai/streammd.py`：流式 Markdown 解析 / 渲染管线（15 个公开入口）
- `tests/test_streammd.py`：15 个参数化契约用例
- `tests/test_streaming_fixes.py`：六个修复点的 26 个行为回归用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 流式管线

`load_streammd(chunk, state)` 逐片灌入文本 → 块模型（`build_streammd` /
`_parse_blocks`）→ 最小重绘指令（`smd_min_repaint`）→ HTML
（`render_streammd`）。辅助能力：

- `validate_streammd`：结构校验（块字段、表格列宽、公式闭合）
- `metrics_streammd`：块类型 / partial / 重绘区域指标
- `audit_streammd`：未闭合块与 pending 公式审计、缓冲一致性检查
- `fallback_streammd`：不抛异常的转义兜底渲染
- `determinism_streammd`：证明分片流式结果与一次性解析完全一致
- `replay_streammd`：按序回放分片并输出每步重绘轨迹

## 运行

```bash
python -m pytest -q
```

当前状态：41 个用例全部通过。
