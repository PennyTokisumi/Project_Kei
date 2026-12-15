"""llm_chat.utils.extract_text 图片过滤测试

关闭群聊读图后：
- 纯图片 / 纯表情包消息返回空串，由 handle_free_chat / handle_llm_at 直接跳过
- 图文混发只保留文字部分，不注入 [图片] 占位诱发模型脑补画面
"""

from types import SimpleNamespace

from plugins.llm_chat.utils import extract_text


def _seg(seg_type: str, **data):
    return SimpleNamespace(type=seg_type, data=data)


def _event(*segments, self_id: int = 3246711597):
    return SimpleNamespace(message=list(segments), self_id=self_id)


def test_pure_image_returns_empty():
    ev = _event(_seg("image", url="https://example.com/a.jpg", sub_type=0))
    assert extract_text(ev).strip() == ""


def test_pure_sticker_returns_empty():
    ev = _event(_seg("image", url="https://example.com/s.gif", sub_type=1, summary="[动画表情]"))
    assert extract_text(ev).strip() == ""


def test_at_self_plus_image_returns_empty():
    ev = _event(
        _seg("at", qq="3246711597"),
        _seg("text", text="  "),
        _seg("image", url="https://example.com/a.png", sub_type=0),
    )
    assert extract_text(ev).strip() == ""


def test_text_and_image_keeps_only_text():
    ev = _event(
        _seg("text", text="晚上好 "),
        _seg("image", url="https://example.com/a.png", sub_type=0),
        _seg("text", text="凯伊"),
    )
    assert extract_text(ev) == "晚上好 凯伊"
    assert "[图片]" not in extract_text(ev)


def test_other_at_and_text_preserved():
    ev = _event(
        _seg("at", qq="123456"),
        _seg("text", text=" 吃了吗"),
        _seg("image", url="https://example.com/s.jpg", sub_type=1),
    )
    assert extract_text(ev) == "[@用户123456] 吃了吗"
