"""重试防重发：内存记录兜底。不用真浏览器、不用账号。

2026-11-29 实测：固定会话里重试时，_already_sent 只读页面气泡，消息刚发出去
0.06 秒、气泡还没渲染出来，检查以为没发过，于是又发了一遍。修法是 _send 成功
后在内存里记一笔，重试先查内存。

覆盖：
- _already_sent 直测：同会话同文本命中；不同会话 / 不同文本 / 超过 300 秒 /
  新会话（key 为 None）不命中；气泡已渲染时仍靠气泡命中（旧逻辑保留）。
- chat_stream 级别：首轮发送记一笔，立即重试（气泡还没出来）不重发；
  换个会话重试照发；记录过期后重试照发；全新发送同一条文本照发
  （内存记录只拦重试，绝不拦新请求）。

Run: python tests/test_retry_memory_dedup.py
"""
import importlib.util
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("retry_memory_candidate", ROOT / "engine.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

PROMPT = "能不能搞个脚本，监控我这几个项目有没有更新"
THREAD = "https://muse.ai/thread/6a9c9ed3-c876-4b89-a2ff-6d41a99efd5a"
OTHER = "https://muse.ai/thread/00000000-0000-0000-0000-000000000000"


class FakePage:
    """page.js 桩：bubble 是页面上最后一条用户气泡的文本（空 = 还没渲染出来）。"""

    def __init__(self):
        self.bubble = ""

    def js(self, *args, **kwargs):
        return self.bubble


with tempfile.TemporaryDirectory() as home:
    cfg = SimpleNamespace(
        chromium="chromium", cdp_port=18923, home_dir=home, extra_path="",
        profile_dir=home + "/profile", data_dir=home, download_dir=home + "/downloads")
    engine = module.MuseEngine(cfg)
    page = FakePage()
    engine.page = page

    # --- _already_sent 直测：气泡一直是空的（模拟 0.06 秒内重试）---
    assert engine._already_sent(PROMPT, THREAD) is False
    # 模拟首轮 _send 成功后记的一笔
    engine._last_sent = (engine._norm_text(PROMPT), THREAD, time.monotonic())
    assert engine._already_sent(PROMPT, THREAD) is True
    # 换个会话：不认
    assert engine._already_sent(PROMPT, OTHER) is False
    # 换个文本：不认
    assert engine._already_sent("另一条消息", THREAD) is False
    # 超过 300 秒：过期不认
    engine._last_sent = (engine._norm_text(PROMPT), THREAD, time.monotonic() - 301)
    assert engine._already_sent(PROMPT, THREAD) is False
    # 新会话（key 为 None）：内存记录不认，只走页面
    engine._last_sent = (engine._norm_text(PROMPT), THREAD, time.monotonic())
    assert engine._already_sent(PROMPT, None) is False
    # 气泡已渲染时仍靠气泡命中（旧逻辑保留，内存记录清空也不影响）
    engine._last_sent = None
    page.bubble = PROMPT
    assert engine._already_sent(PROMPT, THREAD) is True
    page.bubble = ""
    assert engine._already_sent(PROMPT, THREAD) is False
    print("PASS: _already_sent 内存记录：同会话同文本命中，不同会话/文本/过期/新会话不命中；气泡逻辑保留")

    # --- chat_stream 级别：不碰真浏览器，桩掉页面交互 ---
    engine._last_sent = None
    sends = []
    polls = {"n": 0}

    def fake_poll():
        polls["n"] += 1
        if polls["n"] == 1:
            return 0, "", False  # 首轮采样前的基准
        return 1, "你好", False  # 首字 + 稳定文本（3 次稳定后正常结束）

    def run_stream(**kwargs):
        polls["n"] = 0
        return "".join(engine.chat_stream({}, PROMPT, **kwargs))

    with (patch.object(engine, "ensure_page"),
          patch.object(engine, "reset_thread"),
          patch.object(engine, "_poll_chat", side_effect=fake_poll),
          patch.object(engine, "_send",
                       side_effect=lambda p: sends.append(p) or "clicked"),
          patch.object(engine, "_sample_thread_url", return_value=THREAD),
          patch.object(engine, "_last_user_text", return_value="")):
        # 1. 首轮：发出去，记一笔
        assert run_stream(thread_url=THREAD) == "你好"
        assert sends == [PROMPT], sends
        assert engine._last_sent is not None
        assert engine._last_sent[0] == engine._norm_text(PROMPT)
        assert engine._last_sent[1] == THREAD
        # 2. 立即重试（气泡还没出来）：不重发，只等回复
        assert run_stream(thread_url=THREAD, skip_send_if_present=True) == "你好"
        assert sends == [PROMPT], sends
        # 3. 换个会话重试：照发（不是同一会话）
        assert run_stream(thread_url=OTHER, skip_send_if_present=True) == "你好"
        assert sends == [PROMPT, PROMPT], sends
        # 4. 记录过期后重试：照发
        engine._last_sent = (engine._norm_text(PROMPT), THREAD, time.monotonic() - 301)
        assert run_stream(thread_url=THREAD, skip_send_if_present=True) == "你好"
        assert sends == [PROMPT, PROMPT, PROMPT], sends
        # 5. 全新发送同一条文本：照发（内存记录只拦重试，绝不拦新请求）
        assert run_stream(thread_url=THREAD) == "你好"
        assert sends == [PROMPT, PROMPT, PROMPT, PROMPT], sends
    print("PASS: chat_stream 首轮记一笔、重试不重发、换会话/过期/全新发送照发")
