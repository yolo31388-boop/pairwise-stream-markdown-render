# pairwise-stream-markdown-render

## 领域

应用开发

## 主题

流式 Markdown 渲染

## 说明

表格按增量、代码块按容错、滚动按用户意图。

## 目录

- `ai/__init__.py`
- `ai/streammd.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_streammd.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
