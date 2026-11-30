"""对话任务（`kind='chat'`）的契约测试。

盯的是「对话与文档哪里不一样」——那正是这次改造的全部风险所在：

1. **只追加、不覆盖**：一个任务产出两条轮次（进去的一条 + 出来的一条），
   幂等靠唯一索引，不靠调用方自觉；
2. **历史由后端拼**：前端回传的那份不再是权威，否则两台设备各持一份就没有裁决者；
3. **停止 ≠ 退订**：用户按停止要真停，且已说出口的话保留（标 `interrupted`）；
4. **单写者**：同一线程同时只允许一轮，第二条请求被拒而不是顶替前一条。

所有用例零 token：真实 LLM 工厂不参与，对话服务被替换成注入了脚本模型的实例。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import job_get, register, users

from sqlalchemy import func, select

from backend.core.contracts import StreamEvent
from backend.core.engine import session_scope
from backend.core.errors import AppError
from backend.core.models import ChatTurn
from backend.repositories.chat_turn_repo import ChatTurnRepository
from backend.services import conversation_service, job_service, job_runtime, solution_service
from fakes import ScriptedLLM
from ticket_support import (
    build_and_register,
    chat_request_from_ticket,
    run_ticket,
    run_ticket_async,
    run_ticket_events,
    run_ticket_in_flight,
)


@pytest.fixture(autouse=True)
def clean_job_state():
    """清空进程内运行时与任务集合，避免用例互相污染。"""
    job_runtime._RUNTIMES.clear()  # noqa: SLF001
    job_runtime._TASKS.clear()  # noqa: SLF001
    yield
    job_runtime._RUNTIMES.clear()  # noqa: SLF001
    job_runtime._TASKS.clear()  # noqa: SLF001


@pytest.fixture
def alice(client):
    """注册 alice 并返回 (owner_id, solution_id)。"""
    register(client)
    from backend.services import auth_service

    user = users.get_by_username("alice")
    assert user is not None
    created = client.post("/api/solutions", json={"title": "对话方案"})
    assert created.status_code == 201, created.text
    return int(user["id"]), int(created.json()["id"])


def _use_llm(monkeypatch, llm) -> None:
    """把对话服务换成注入了脚本模型的实例。

    换实例而不是换 `get_llm`：`ConversationService` 的 llm 是惰性 property，
    已经建好的单例会一直用它自己那份缓存，打补丁打不到。
    """
    monkeypatch.setattr(
        conversation_service,
        "get_service",
        lambda: conversation_service.ConversationService(llm=llm),
    )


def _create(owner_id: int, solution_id: int, request: dict) -> int:
    """造单 → 登记一条对话任务（不派发），返回 job_id。

    只造单不派发的边界用例（单写者、方案归属等）走公开正门的登记语义，
    不再借任何旧入口。
    """
    return build_and_register(
        owner_id=owner_id,
        solution_id=solution_id,
        kind="chat",
        request=dict(request),
    ).job_id


def _run(owner_id: int, solution_id: int, request: dict) -> tuple[int, list, dict]:
    """造单 → 登记 → 派发 → 一路订阅到结束。

    返回 (job_id, 事件, 单②上明写的四个 chat 派生字段)。假环境（生成事件流
    来源、配置快照）在造单时传入；这里用生产真值，模型边界仍是离线假 LLM。
    """
    registered, events = run_ticket(
        owner_id=owner_id,
        solution_id=solution_id,
        kind="chat",
        request=dict(request),
    )
    return registered.job_id, events, chat_request_from_ticket(registered)


def _turns(owner_id: int, solution_id: int, stage: str = "requirement"):
    """读某条线程的全部轮次（返回 `ChatTurn` 模型对象）。"""
    with session_scope() as session:
        return ChatTurnRepository(session).list_thread(owner_id, solution_id, stage)


# ---------------------------------------------------------------------------
# 一轮对话 = 两条轮次
# ---------------------------------------------------------------------------


def test_start_writes_opening_and_assistant_turns(client, alice, monkeypatch):
    """开新会话：开场白存成 system 轮次，回复存成 assistant 轮次。"""
    owner_id, solution_id = alice
    _use_llm(monkeypatch, ScriptedLLM(["你好，", "我先问三个问题。"]))

    _, events, _ = _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "start", "form_data": {"product_name": "周报"}},
    )

    assert any(event.type == "done" for event in events)
    turns = _turns(owner_id, solution_id)
    assert [turn.role for turn in turns] == ["system", "assistant"]
    # 开场白是「喂给模型但不展示给用户」的那部分上下文：不存它，第二轮模型就只看到
    # 自己上一句话，完全不知道用户提交过什么
    assert turns[0].content.strip() != ""
    assert turns[1].content == "你好，我先问三个问题。"


def test_continue_appends_user_and_assistant_turns(client, alice, monkeypatch):
    """续聊：追加 user + assistant 两条，顺序由 id 决定。"""
    owner_id, solution_id = alice
    _use_llm(monkeypatch, ScriptedLLM(["第一次回复"]))
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "start", "form_data": {}},
    )

    _use_llm(monkeypatch, ScriptedLLM(["第二次回复"]))
    _, events, request = _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": "再说细一点"},
    )

    assert any(event.type == "done" for event in events)
    turns = _turns(owner_id, solution_id)
    assert [turn.role for turn in turns] == ["system", "assistant", "user", "assistant"]
    assert turns[-2].content == "再说细一点"
    assert turns[-2].job_id == request["job_id"]


def test_history_comes_from_turns_not_from_request(client, alice, monkeypatch):
    """续聊时后端自己拼历史：模型能看到上一轮的回复。"""
    owner_id, solution_id = alice
    llm = ScriptedLLM(["上一轮我说过的话"])
    _use_llm(monkeypatch, llm)
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "start", "form_data": {}},
    )

    llm2 = ScriptedLLM(["好"])
    _use_llm(monkeypatch, llm2)
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": "继续"},
    )

    # 第二次调用收到的消息里必须既有上一轮的 assistant，也有本轮的用户输入
    joined = "\n".join(str(message.content) for message in llm2.calls[0])
    assert "上一轮我说过的话" in joined
    assert "继续" in joined


def test_threads_do_not_leak_into_each_other(client, alice, monkeypatch):
    """PRD 澄清线程看不到需求澄清的对话——四条线程各拼各的历史。"""
    owner_id, solution_id = alice
    _use_llm(monkeypatch, ScriptedLLM(["需求线程的回复"]))
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "start", "form_data": {}},
    )

    llm = ScriptedLLM(["文档线程的回复"])
    _use_llm(monkeypatch, llm)
    _run(
        owner_id,
        solution_id,
        {
            "stage": "prd-clarify",
            "chat_mode": "start",
            "form_data": {"document": "# PRD 正文"},
        },
    )

    joined = "\n".join(str(message.content) for message in llm.calls[0])
    assert "需求线程的回复" not in joined
    assert "PRD 正文" in joined


# ---------------------------------------------------------------------------
# 单写者：同一线程同时只允许一轮
# ---------------------------------------------------------------------------


def test_second_turn_on_same_thread_is_rejected(client, alice):
    """同线程已有 running 任务时，新发起被拒（不是顶替）。"""
    owner_id, solution_id = alice
    _create(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": "第一句"},
    )

    with pytest.raises(AppError) as raised:
        _create(
            owner_id,
            solution_id,
            {"stage": "requirement", "chat_mode": "continue", "content": "第二句"},
        )
    assert "还在生成中" in str(raised.value)


def test_other_thread_is_not_blocked(client, alice):
    """不同线程互不相干：一条在跑，不该拦住另一条。"""
    owner_id, solution_id = alice
    _create(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": "第一句"},
    )
    # 不抛异常即为通过
    _create(
        owner_id,
        solution_id,
        {"stage": "prd-clarify", "chat_mode": "continue", "content": "另一条线程"},
    )


def test_unknown_stage_is_rejected(client, alice):
    """线程标识必须合法：猜一个默认值等于把对话记到别人头上。"""
    owner_id, solution_id = alice
    with pytest.raises(AppError) as raised:
        _create(owner_id, solution_id, {"stage": "nope", "chat_mode": "continue", "content": "x"})
    assert "未知的对话线程" in str(raised.value)


# ---------------------------------------------------------------------------
# 停止：真停、且保留已生成的部分
# ---------------------------------------------------------------------------


def test_cancel_stops_and_keeps_partial_reply(client, alice, monkeypatch):
    """用户按停止：轮次照样写、打上 interrupted，正文是已经流出的那部分。"""
    from langchain_core.messages import AIMessageChunk

    from backend.services import job_stream

    owner_id, solution_id = alice
    # 合并写生效后，瞬时吐完的假流会被合并进收尾一笔；用门闩模拟「说到第一段时暂停，
    # 等用户点停止后再继续」，确保测的是运行中的真实中断而非竞态。
    monkeypatch.setattr(job_stream, "POLL_SECONDS", 0.02)

    async def scenario() -> int:
        subscribed = asyncio.Event()
        stop_issued = asyncio.Event()

        class _GatedChatLLM(ScriptedLLM):
            async def astream(self, messages):  # noqa: ANN001
                self.calls.append(list(messages))
                await asyncio.wait_for(subscribed.wait(), timeout=5.0)
                yield AIMessageChunk(content="很长的一段")
                await asyncio.wait_for(stop_issued.wait(), timeout=5.0)
                yield AIMessageChunk(content="还在继续说")
                yield AIMessageChunk(content="第三段")

        _use_llm(monkeypatch, _GatedChatLLM())

        seen: list = []
        cancel_target = [0]

        def _stop_on_first_chunk(event):
            seen.append(event)
            if event.type == "snapshot":
                subscribed.set()
            # 收到第一段增量就按停止：模拟「说到一半用户点了停止」
            if event.type == "chunk" and not any(e.type == "run_summary" for e in seen):
                job_service.cancel_job(owner_id, cancel_target[0])
                stop_issued.set()

        registered, _ = await run_ticket_async(
            owner_id=owner_id,
            solution_id=solution_id,
            kind="chat",
            request={
                "stage": "requirement",
                "chat_mode": "continue",
                "content": "讲个长故事",
            },
            # 派发之后、订阅之前记下公开可观察的 job_id，供停止动作使用。
            before_open=lambda job_id: cancel_target.__setitem__(0, job_id),
            on_event=_stop_on_first_chunk,
        )
        return registered.job_id

    job_id = asyncio.run(scenario())

    turns = [turn for turn in _turns(owner_id, solution_id) if turn.role == "assistant"]
    assert len(turns) == 1
    assert turns[0].interrupted is True
    # 已经说出口的话要留下——用户按停止通常是「够了」，不是「不要了」
    assert "很长的一段" in turns[0].content
    assert turns[0].job_id == job_id


def test_cancel_finished_job_reports_false(client, alice, monkeypatch):
    """任务已经结束再点停止：返回「没取消到」，而不是报错。"""
    owner_id, solution_id = alice
    _use_llm(monkeypatch, ScriptedLLM(["说完了"]))
    job_id, _, _ = _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": "你好"},
    )

    assert job_service.cancel_job(owner_id, job_id) is False


# ---------------------------------------------------------------------------
# 存储形状 ≠ 展示形状
# ---------------------------------------------------------------------------


def test_tool_answer_is_stored_as_tool_but_served_as_user(client, alice, monkeypatch):
    """作答轮：库里存 `tool`（上游协议要求），接口投影成用户气泡。"""
    owner_id, solution_id = alice
    _use_llm(monkeypatch, ScriptedLLM(["收到"]))
    _run(
        owner_id,
        solution_id,
        {
            "stage": "requirement",
            "chat_mode": "continue",
            "content": "第 1 题：A",
            "tool_result": {
                "tool_call_id": "call-1",
                "answers": [{"question": "目标用户", "texts": ["运营"]}],
            },
        },
    )

    stored = _turns(owner_id, solution_id)
    assert stored[0].role == "tool"
    assert stored[0].tool_call_id == "call-1"

    response = client.get(
        f"/api/solutions/{solution_id}/turns", params={"stage": "requirement"}
    )
    assert response.status_code == 200
    served = response.json()["turns"]
    # 前端类型里没有 `tool`：让它流过去会在复建时被白名单整条丢掉
    assert [turn["role"] for turn in served] == ["user", "assistant"]
    assert served[0]["answers"] == [{"question": "目标用户", "texts": ["运营"]}]


def test_turns_endpoint_rejects_unknown_stage(client, alice):
    """未知线程返回 400，而不是悄悄返回需求澄清的对话。"""
    _, solution_id = alice
    response = client.get(f"/api/solutions/{solution_id}/turns", params={"stage": "nope"})
    assert response.status_code == 400


def test_turns_endpoint_hides_other_users_threads(client, alice):
    """越权读轮次返回 404（不是空列表：空列表是「这条线程还没聊过」）。"""
    _, solution_id = alice
    client.post("/api/auth/logout")
    register(client, username="bob", invite_code="test-invite")

    response = client.get(
        f"/api/solutions/{solution_id}/turns", params={"stage": "requirement"}
    )
    assert response.status_code == 404


def test_done_carries_clarification_asks_into_the_turn(monkeypatch, client, alice):
    """`done` 里的选择题必须落进轮次，否则选项卡永远不出现。

    这条守的是一个**键名**：对话服务下发的字段叫 `clarification_asks`。
    若收尾时读成 `asks`，不会报任何错，只会每轮都存下空数组——
    界面表现为「选项卡再也没出现过」，而日志里 `asks_count` 明明是 3。

    归位后跨「造单 → 登记 → 派发 → 订阅」：把带选择题的 `done` 作为假事件流在
    造单时传入（不绕开模型也不摆裸运行时），只断言公开可观察的轮次表。
    """
    owner_id, solution_id = alice
    turns_before = _turns(owner_id, solution_id)
    assert turns_before == []

    _, _ = run_ticket_events(
        owner_id,
        solution_id,
        "chat",
        {"stage": "requirement", "chat_mode": "start", "content": "开始吧"},
        StreamEvent(
            type="done",
            content="",
            data={
                "reply": "我先问几个问题。",
                "clarification_asks": [
                    {
                        "id": "q1",
                        "question": "目标用户是谁？",
                        "options": [{"label": "A", "title": "运营"}],
                    }
                ],
                "tool_calls": [
                    {"id": "call-1", "name": "ask_clarification_questions", "args": {}}
                ],
            },
        ),
    )

    assistant = [t for t in _turns(owner_id, solution_id) if t.role == "assistant"]
    assert len(assistant) == 1
    stored = json.loads(assistant[0].asks)
    assert len(stored) == 1
    assert stored[0]["question"] == "目标用户是谁？"


def test_duplicate_turn_is_idempotent_even_without_the_precheck(alice, monkeypatch):
    """预检漏掉时，唯一索引 `ux_chat_turns_job_role` + SAVEPOINT 必须兜住幂等写。

    这是 v6 重写里最容易悄悄坏掉的一段。旧实现是 `INSERT OR IGNORE` + 回查——
    一行 SQL 自带幂等；新实现是「先查 → 没有才插」，于是「两个请求同时查到没有」
    这个窗口就只剩唯一索引一道门。

    兜不住的症状不是报错，而是三种更难查的形态：撞成 500、flush 失败把**整个**外层
    事务带塌（同一事务里已经写好的东西一起丢）、或者安静地多写一条让对话出现重复。

    这里把第一次预检人为改成「没查到」来复现那个窗口，不做真并发（真并发只能靠
    撞运气，而守卫不能靠运气）。
    """
    owner_id, solution_id = alice
    with session_scope() as session:
        first = ChatTurnRepository(session).create(
            owner_id,
            solution_id,
            stage="requirement",
            role="assistant",
            content="第一句",
            job_id=42,
        )
    assert first > 0

    real_find = ChatTurnRepository._find_id_by_job_role  # noqa: SLF001 - 刻意替换私有实现
    calls = {"n": 0}

    def fake_find(self, job_id: int, role: str) -> int | None:
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # 模拟「并发的另一边还没提交」
        return real_find(self, job_id, role)

    monkeypatch.setattr(ChatTurnRepository, "_find_id_by_job_role", fake_find)

    with session_scope() as session:
        again = ChatTurnRepository(session).create(
            owner_id,
            solution_id,
            stage="requirement",
            role="assistant",
            content="第二句",
            job_id=42,
        )
        count = session.execute(
            select(func.count()).select_from(ChatTurn).where(ChatTurn.job_id == 42)
        ).scalar_one()

    assert calls["n"] == 2, "应当先预检一次、撞索引后再回查一次"
    assert again == first, "撞唯一索引后必须回查到同一条，而不是 0 或新 id"
    assert count == 1, "只该有一行：幂等写不许留下第二条"

# ---------------------------------------------------------------------------
# 登记的边界：没有方案 / 方案不是自己的 / 同线程已有一轮在跑
#
# 三条都是「不满足前置条件就直接拒」的分支。归位后全部走公开动作：
# 「在途」由 `run_ticket_in_flight` 用会卡住的假事件流造出来，不摆内部登记表。
# ---------------------------------------------------------------------------


def test_in_memory_running_turn_blocks_a_second_one(client, alice):
    """在途任务**先于库**被查到：它是权威，库只是重启后的残留证据。

    一支第一轮还没跑完（派发了、卡在模型调用里）时再登记第二轮，公开的
    `register_job_ticket` 必须拒。少了这一路，同一线程会同时跑两轮，历史被重放一遍。
    """
    owner_id, solution_id = alice

    def second_registration() -> None:
        with pytest.raises(AppError) as raised:
            _create(
                owner_id,
                solution_id,
                {"stage": "requirement", "chat_mode": "continue", "content": "第二轮"},
            )
        assert "还在生成中" in str(raised.value)

    run_ticket_in_flight(
        owner_id,
        solution_id,
        "chat",
        {"stage": "requirement", "chat_mode": "continue", "content": "第一句"},
        second_registration,
        StreamEvent(type="chunk", content="第一轮", data={}),
        reply="第一轮的回复",
    )


def test_chat_job_requires_a_solution(client, alice):
    """对话必须挂在具体方案上：没有方案就没有「这轮回复记到谁头上」。"""
    owner_id, _ = alice

    with pytest.raises(AppError) as raised:
        _create(
            owner_id,
            None,
            {"stage": "requirement", "chat_mode": "continue", "content": "说点什么"},
        )
    assert raised.value.code.value == "INVALID_REQUEST"
    assert "必须关联一份方案" in str(raised.value)


def test_chat_job_rejects_a_solution_that_is_not_yours(client, alice):
    """方案不属于本人时按「不存在」拒（不泄露别人的方案是否存在）。"""
    owner_id, solution_id = alice

    with pytest.raises(AppError) as raised:
        _create(
            owner_id,
            solution_id + 999,
            {"stage": "requirement", "chat_mode": "continue", "content": "说点什么"},
        )
    assert raised.value.code.value == "SOLUTION_NOT_FOUND"
    assert "方案不存在" in str(raised.value)


# ---------------------------------------------------------------------------
# 轮次落点：什么时候**不**写、写失败时任务算不算失败
# ---------------------------------------------------------------------------


def test_chat_turn_is_skipped_when_there_is_nothing_to_write(client, alice):
    """没有线程、或正文一个字都没有时不写轮次：空气泡比没有更糟。

    这两个早退是「对话只追加」的另一半——追加的前提是**确实有东西**。
    跨主接缝造出两种「没什么可写」的任务，断言公开可观察的轮次表为空。
    """
    owner_id, solution_id = alice

    # ① 不是对话任务（没有线程）→ 不写
    run_ticket_events(owner_id, solution_id, "prompts", {}, reply="接口正文")
    assert _turns(owner_id, solution_id) == []

    # ② 线程在，但定稿正文全是空白 → 不写
    run_ticket_events(
        owner_id,
        solution_id,
        "chat",
        {"stage": "requirement", "chat_mode": "start", "content": "开始吧"},
        reply="  \n\t",
    )
    assert _turns(owner_id, solution_id) == []


def test_chat_turn_is_skipped_after_the_solution_is_gone(client, alice):
    """方案已删除时对话收尾也不写轮次：写进一个不存在的方案等于造幽灵数据。"""
    owner_id, solution_id = alice

    def delete_while_in_flight() -> None:
        assert solution_service.delete_solution(owner_id, solution_id) is True

    run_ticket_in_flight(
        owner_id,
        solution_id,
        "chat",
        {"stage": "requirement", "chat_mode": "start", "content": "开始吧"},
        delete_while_in_flight,
        StreamEvent(type="chunk", content="已经说完了", data={}),
        reply="已经说完了",
    )
    assert _turns(owner_id, solution_id) == []


def test_failed_turn_write_does_not_turn_a_finished_chat_into_a_failure(
    client, alice, monkeypatch
):
    """写轮次时库出错只记日志：正文已经在 `generation_jobs.draft_content` 里存了一份。

    与文档落库同一口径——「升格成轮次」这一步失败，不该把已经成功的一轮判成失败，
    更不该让用户看到「生成失败」而其实内容都在。
    """
    owner_id, solution_id = alice

    def _boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("考核点：写轮次时库出错")

    def break_turn_write() -> None:
        # 登记阶段也要写一条「用户输入」轮次：补丁必须在登记**之后**才装上，
        # 否则整笔登记事务会一起回滚，测不到「收尾写轮次失败」这一条。
        monkeypatch.setattr(ChatTurnRepository, "create", _boom)

    registered, events = run_ticket_in_flight(
        owner_id,
        solution_id,
        "chat",
        {"stage": "requirement", "chat_mode": "continue", "content": "你好"},
        break_turn_write,
        StreamEvent(type="chunk", content="这一轮的回复", data={}),
        reply="这一轮的回复",
    )

    assert events[-1].data["status"] == "succeeded"
    row = job_get(owner_id, registered.job_id)
    assert row is not None
    assert row["status"] == "succeeded"
    assert row["draft_content"] == "这一轮的回复"
    # 输入轮次已经落库，只是助手回复「升格成轮次」这一步失败。
    assert [turn.role for turn in _turns(owner_id, solution_id)] == ["user"]


# ---------------------------------------------------------------------------
# 没有输入轮次时的历史
# ---------------------------------------------------------------------------


def test_empty_continue_does_not_replay_the_whole_thread(client, alice, monkeypatch):
    """空消息续聊没有输入轮次，历史因此为空：不把整条线程重放给模型。

    「历史从 `chat_turns` 拼」的取数基准是输入轮次的 id。没有输入轮次时若退化成
    「取全部历史」，模型会把上一轮的回复再当成上下文重放一遍——用户看到的是
    它把自己的话又复述了一次，而日志里一切正常。
    """
    owner_id, solution_id = alice
    llm = ScriptedLLM(["开场白就先说到这儿"])
    _use_llm(monkeypatch, llm)
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "start", "form_data": {}},
    )

    llm2 = ScriptedLLM(["好的"])
    _use_llm(monkeypatch, llm2)
    _run(
        owner_id,
        solution_id,
        {"stage": "requirement", "chat_mode": "continue", "content": ""},
    )

    joined = "\n".join(str(message.content) for message in llm2.calls[0])
    assert "开场白就先说到这儿" not in joined
