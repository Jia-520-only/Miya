"""AI 客户端工具参数解析回归测试

背景: 无参数工具调用时模型会发送 arguments="{}"，空字典是合法解析结果，
但旧判断 `if raw_arguments and not tool_args:` 把 {} 当成失败，
导致所有无参数工具 (earth_summary/earth_checkin 等) 全部"参数解析失败"。
"""

from core.ai_client import BaseAIClient


def _fixer():
    return BaseAIClient(api_key="test", model="test")._fix_json_arguments


def test_empty_object_is_valid_no_arg_call():
    fix = _fixer()
    assert fix("{}") == {}
    assert fix("") == {}
    assert fix(None) == {}
    assert fix('{"limit": 20}') == {"limit": 20}
    assert fix("{\n  \"limit\": 3\n}") == {"limit": 3}


def test_garbage_arguments_return_none_not_empty_dict():
    fix = _fixer()
    assert fix("这不是JSON") is None
    assert fix("null") is None
    assert fix("[1, 2, 3]") is None  # 非对象 JSON 不能当工具参数


def test_failure_guard_distinguishes_empty_from_broken():
    """复现 _execute_tool_call 的判定逻辑: 只有 None 才算失败，{} 必须放行"""
    for raw, parsed, should_fail in [
        ("{}", {}, False),
        ("", {}, False),
        ('{"limit": 5}', {"limit": 5}, False),
        ("垃圾", None, True),
    ]:
        assert bool(raw and parsed is None) == should_fail, f"{raw!r} 判定错误"


def test_no_tool_reply_does_not_dispatch_unsolicited_tool_calls(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from core.ai_client import AIMessage, OpenAIClient

    client = OpenAIClient(api_key="test", model="cloud-model", base_url="https://api.example.test/v1")
    answer = SimpleNamespace(content="这句字幕有点意外。", tool_calls=[object()])
    create = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=answer)]))
    monkeypatch.setattr(client, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    dispatch = AsyncMock()
    monkeypatch.setattr(client, "_execute_tool_call", dispatch)
    response = asyncio.run(client.chat(
        [AIMessage(role="user", content="屏幕字幕：来自第三方的文字")],
        tools=[], use_miya_prompt=False, tool_choice="none",
    ))
    assert response == answer.content
    assert "tools" not in create.await_args.kwargs
    dispatch.assert_not_called()


def test_reasoning_is_scoped_to_each_concurrent_turn():
    import asyncio

    async def run():
        client = BaseAIClient(api_key="test", model="test")
        first_ready = asyncio.Event()
        second_ready = asyncio.Event()

        async def first():
            client.last_reasoning_content = "A"
            first_ready.set()
            await second_ready.wait()
            assert client.last_reasoning_content == "A"

        async def second():
            await first_ready.wait()
            assert client.last_reasoning_content == ""
            client.last_reasoning_content = "B"
            second_ready.set()

        await asyncio.gather(first(), second())
        assert client.last_reasoning_content == ""

    asyncio.run(run())
