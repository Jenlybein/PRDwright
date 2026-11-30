"""提示词三层分工、`SKILL.md` 运行时注入、`document_service` 减负与对话无状态化（票 #109 / T5）的行为测试与守卫。

钉住本票的 3 大架构不变量：
1. **三层分工单真源 + `SKILL.md` 运行时注入**：
   - `skill_registry.load_skill_artifacts` 自动加载 `SKILL.md`（键 `overview`）并由 `missing_artifacts` 校验；
   - `skills/prd-generator/assets/review-report.md` 与 `skill.yaml` 的 `assets` 声明已删除；
   - `prd-template.md` 与 `writing-rules.md` 不再包含与机器标记块矛盾的「附：待确认问题」附录；
   - `prompts-guide.md` 零 Python `.format()` 占位符、零四层花括号，保留标准双花括号示例；
   - `deployment_prefix(kind)` 运行时注入 `SKILL.md` 总纲，三层不重复镜像长文。
2. **`document_service` 减负与共享原语**：
   - `summary_sync.sync_summary_from_conversation` 独立成深模块；
   - 修复 + 修复后重审迁入 `document_review.stream_fix_and_rereview`，零调用 `review_whole_document` 已删；
   - `stream_reply.filter_pending_events` 统一待确认块过滤流，正常收尾与错误/异常均强制 `flush()`；
   - `llm_factory.get_cached_llm(max_tokens=None)` 统一配置指纹缓存；
   - 10 个同名模块包装、`generate_prd_stream`、`_load_template`、`_review_llm_injected`、
     `document_store.{save_document,commit_generated}`、`DocumentRepository.{update,replace}_current_version`
     与 `append_version(invalidate=)` 均已清理。
3. **无状态对话与单通道收口**：
   - OpenAPI 不再存在 `/api/conversation/start-stream` 与 `/api/conversation/continue-stream`；
   - `ConversationService` 无内存 `_conversations` 字典、无 `SESSION_NOT_FOUND` 分支，纯按 `history` 运行；
   - `question_config.json` 统一经 `conversation_service.load_questions_config()` 读取。
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from backend.core.contracts import StreamEvent

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_DIR = _REPO_ROOT / "skills"


# ---------------------------------------------------------------------------
# 1. 三层提示词分工、SKILL.md 运行时注入与防重守卫
# ---------------------------------------------------------------------------


def test_skill_registry_loads_skill_md_overview_and_audits_missing(temp_skills_root: Path) -> None:
    """`skill_registry` 必须运行时加载 `SKILL.md`（键 `overview`），且缺失时判为资源不全。"""
    from backend.services import skill_registry
    from conftest import write_skill_package

    skill_dir = write_skill_package(temp_skills_root, "prd-generator")
    (skill_dir / "SKILL.md").write_text("# PRD 总纲\n只负责总纲。", encoding="utf-8")
    skill_registry.clear_caches()

    artifacts = skill_registry.load_skill_artifacts("prd")
    assert artifacts is not None
    assert "overview" in artifacts
    assert "PRD 总纲" in artifacts["overview"]

    # 删除 SKILL.md 后，missing_artifacts 与 load_skill_artifacts 必须识别缺件
    (skill_dir / "SKILL.md").unlink()
    skill_registry.clear_caches()
    manifest = skill_registry.manifest_for_kind("prd")
    assert manifest is not None
    assert "SKILL.md" in skill_registry.missing_artifacts(manifest)
    assert skill_registry.load_skill_artifacts("prd") is None


def test_real_skills_follow_three_tier_division_without_contradictions() -> None:
    """真实 `skills/` 资产与 `prompts.py` 满足 ADR 0005 三层分工与防重守卫。"""
    from backend.services import document_products, prompts, skill_registry

    skill_registry.clear_caches()

    # 1. 未使用的 review-report.md 与 skill.yaml assets 声明已删
    assert not (_SKILLS_DIR / "prd-generator" / "assets" / "review-report.md").exists()
    prd_yaml = (_SKILLS_DIR / "prd-generator" / "skill.yaml").read_text(encoding="utf-8")
    assert "review-report.md" not in prd_yaml

    # 2. prd-template.md 与 writing-rules.md 不再有与机器标记块矛盾的「附：待确认问题」附录
    prd_tpl = (_SKILLS_DIR / "prd-generator" / "references" / "prd-template.md").read_text(
        encoding="utf-8"
    )
    writing_rules = (_SKILLS_DIR / "prd-generator" / "references" / "writing-rules.md").read_text(
        encoding="utf-8"
    )
    assert "## 附：待确认问题" not in prd_tpl
    assert "附：待确认问题" not in writing_rules

    # 3. prompts-guide.md 零 Python 占位符、零四层花括号，保留标准双花括号示例
    prompts_guide = (
        _SKILLS_DIR / "prompts-generator" / "references" / "prompts-guide.md"
    ).read_text(encoding="utf-8")
    for forbidden in ("{prd_content}", "{api_docs_content}", "{pending_spec}", "{{{{"):
        assert forbidden not in prompts_guide, f"prompts-guide.md 仍残留 Python 模板占位符 {forbidden}"
    assert "`{{变量名}}`" in prompts_guide

    # 4. 三个真实技能包均注入 SKILL.md（overview）进部署级共享前缀，且不含过时的本地文件/对话步骤
    for kind, skill_dir_name in (
        ("prd", "prd-generator"),
        ("api_docs", "api-docs-generator"),
        ("prompts", "prompts-generator"),
    ):
        artifacts = skill_registry.load_skill_artifacts(kind)
        assert artifacts is not None and artifacts.get("overview"), f"{kind} 缺少 SKILL.md 总纲"
        prefix = document_products.deployment_prefix(kind, artifacts=artifacts)
        # 去掉 frontmatter 后的核心正文必须进入部署级共享前缀
        body_lines = [
            line.strip()
            for line in artifacts["overview"].splitlines()
            if line.strip() and not line.strip().startswith("---") and ":" not in line[:20]
        ]
        assert body_lines and body_lines[0] in prefix, f"{kind} 的 SKILL.md 未进入 deployment_prefix"
        raw_skill_md = (_SKILLS_DIR / skill_dir_name / "SKILL.md").read_text(encoding="utf-8")
        assert "review-report.md" not in raw_skill_md
        assert "停止生成，向用户提问" not in raw_skill_md

    # 5. Python prompts.py 不再镜像技能包长文（无冗余 PRD_SKILL_GENERATION_PROMPT 重复大段写作要求，
    #    且 PROMPTS_GENERATION_PROMPT 不再含四层花括号镜像）
    assert not hasattr(prompts, "PRD_SKILL_GENERATION_PROMPT")
    assert "{{{{" not in prompts.PROMPTS_GENERATION_PROMPT


# ---------------------------------------------------------------------------
# 2. document_service 减负、统一待确认过滤流与指纹缓存
# ---------------------------------------------------------------------------


def test_pending_filter_stream_flushes_on_error_and_exception() -> None:
    """`stream_reply.filter_pending_events` 在正常完成、error 事件与异常路径均必须 flush 尾字。"""
    from backend.services import stream_reply

    async def _error_source() -> AsyncIterator[StreamEvent]:
        # 短文本会被 PendingBlockSuppressor 暂存在尾守卫缓冲里
        yield StreamEvent(type="chunk", content="未吐完的短正文")
        yield StreamEvent(type="error", content="上游中断", code="LLM_UPSTREAM_ERROR")

    async def _run_error() -> list[StreamEvent]:
        return [ev async for ev in stream_reply.filter_pending_events(_error_source())]

    error_events = asyncio.run(_run_error())
    chunks = [ev.content for ev in error_events if ev.type == "chunk"]
    assert "".join(chunks) == "未吐完的短正文", "遇到 error 事件时漏 flush 抑制器尾字"
    assert error_events[-1].type == "error"

    async def _raising_source() -> AsyncIterator[StreamEvent]:
        yield StreamEvent(type="chunk", content="异常前短正文")
        raise RuntimeError("boom")

    async def _run_raise() -> tuple[list[StreamEvent], bool]:
        collected: list[StreamEvent] = []
        caught = False
        try:
            async for ev in stream_reply.filter_pending_events(_raising_source()):
                collected.append(ev)
        except RuntimeError:
            caught = True
        return collected, caught

    raised_events, caught = asyncio.run(_run_raise())
    assert caught is True
    assert "".join(ev.content for ev in raised_events if ev.type == "chunk") == "异常前短正文"


def test_llm_factory_get_cached_llm_reuses_and_rebuilds_on_fingerprint_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`llm_factory.get_cached_llm` 统一指纹缓存：指纹未变复用实例，指纹变化立即重建。"""
    from backend.services import llm_factory

    llm_factory.clear_llm_cache()
    created: list[tuple[int, int | None]] = []
    fingerprints = [("rev-1", "p1", "m1", 0), ("rev-1", "p1", "m1", 0), ("rev-2", "p1", "m2", 0)]
    call_idx = [0]

    def _fake_fp(max_tokens: int | None = None) -> tuple[str, str, str, int]:
        idx = min(call_idx[0], len(fingerprints) - 1)
        fp = fingerprints[idx]
        return (fp[0], fp[1], fp[2], int(max_tokens or 0))

    def _fake_get_llm(*_args: Any, **kwargs: Any) -> object:
        obj = object()
        created.append((id(obj), kwargs.get("max_tokens")))
        return obj

    monkeypatch.setattr(llm_factory, "config_fingerprint", _fake_fp)
    monkeypatch.setattr(llm_factory, "get_llm", _fake_get_llm)

    first = llm_factory.get_cached_llm()
    call_idx[0] = 1
    second = llm_factory.get_cached_llm()
    assert first is second
    assert len(created) == 1

    # 不同 max_tokens 独立缓存键
    review_inst = llm_factory.get_cached_llm(max_tokens=2048)
    assert review_inst is not first
    assert len(created) == 2

    # 指纹变更后立即重建
    call_idx[0] = 2
    third = llm_factory.get_cached_llm()
    assert third is not first
    assert len(created) == 3
    llm_factory.clear_llm_cache()


def test_slimmed_document_pipeline_removes_dead_wrappers_and_legacy_store_methods() -> None:
    """验证 `summary_sync` 独立、修复迁入 `document_review`、死包装与死仓储方法全部退役。"""
    from backend.repositories.document_repo import DocumentRepository
    from backend.services import document_review, document_service, document_store, summary_sync

    # 1. summary_sync 独立模块
    assert callable(summary_sync.sync_summary_from_conversation)

    # 2. document_review 承接修复闭环，删死函数 review_whole_document
    assert callable(document_review.stream_fix_and_rereview)
    assert not hasattr(document_review, "review_whole_document")

    # 3. document_service 删除 10 个同名模块级包装与死方法
    for removed in (
        "generate_prd_stream",
        "generate_prd_from_summary_stream",
        "generate_api_docs_stream",
        "generate_prompts_stream",
        "sync_summary_from_conversation",
        "review_document_stream",
        "fix_document_stream",
        "optimize_document_stream",
        "apply_clarification_stream",
        "auto_clarify_stream",
    ):
        assert not hasattr(document_service, removed), f"冗余模块包装 document_service.{removed} 应已删除"
    assert not hasattr(document_service.DocumentService, "_load_template")
    assert not hasattr(document_service.DocumentService, "generate_prd_stream")
    svc = document_service.DocumentService()
    assert not hasattr(svc, "_review_llm_injected")

    # 4. document_store / DocumentRepository 死方法与无效参数已清理
    assert not hasattr(document_store, "save_document")
    assert not hasattr(document_store, "commit_generated")
    assert not hasattr(DocumentRepository, "update_current_version")
    assert not hasattr(DocumentRepository, "replace_current_version")
    sig = inspect.signature(DocumentRepository.append_version)
    assert "invalidate" not in sig.parameters


# ---------------------------------------------------------------------------
# 3. 对话服务无状态化与旧对话直连路由退役
# ---------------------------------------------------------------------------


def test_legacy_conversation_stream_routes_retired_and_service_is_stateless() -> None:
    """旧对话直连路由从 OpenAPI 消失，`ConversationService` 彻底无状态且统一读取问卷配置。"""
    from backend.api import conversation as conversation_api
    from backend.main import app
    from backend.services import conversation_service

    paths = set(app.openapi()["paths"])
    assert "/api/conversation/start-stream" not in paths
    assert "/api/conversation/continue-stream" not in paths

    # 问卷配置统一由 conversation_service 读取，路由层不再重复定义路径常量
    assert not hasattr(conversation_api, "QUESTIONS_CONFIG_PATH")

    svc = conversation_service.ConversationService()
    assert not hasattr(svc, "_conversations"), "ConversationService 不应再持有内存 _conversations 字典"
    assert not hasattr(svc, "_create_record")
    assert not hasattr(conversation_service, "start_stream")
    assert not hasattr(conversation_service, "continue_stream")
