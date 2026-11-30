"""T8（#113）行为与分层守卫：热配置读写分层收拢、llm_factory 公开接缝与浅残骸清理。"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from conftest import register

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BACKEND_DIR = _REPO_ROOT / "backend"
_BACKEND_SRC = _BACKEND_DIR / "src" / "backend"
_CORE_DIR = _BACKEND_SRC / "core"
_SERVICES_DIR = _BACKEND_SRC / "services"


def test_core_layer_never_imports_repositories_or_services() -> None:
    """`core/` 作为最底层，绝不得反向导入 `repositories/` 或 `services/`。"""
    violations: list[str] = []
    for path in sorted(_CORE_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rel = path.relative_to(_BACKEND_SRC).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(("backend.repositories", "backend.services")):
                        violations.append(f"{rel}:{node.lineno} import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod.startswith(("backend.repositories", "backend.services")):
                    violations.append(f"{rel}:{node.lineno} from {mod} import ...")
    assert violations == [], "core/ 存在反向依赖：\n" + "\n".join(violations)


def test_runtime_config_service_merges_read_write_and_auto_invalidates(client) -> None:
    """原 `core/runtime_config.py` 与 `services/admin_config_service.py` 合并为 `services/runtime_config_service.py` 且写后自动失效缓存。"""
    assert not (_CORE_DIR / "runtime_config.py").exists(), "core/runtime_config.py 应已迁出"
    assert not (_SERVICES_DIR / "admin_config_service.py").exists(), (
        "services/admin_config_service.py 应已合并进 runtime_config_service.py"
    )
    rcs = importlib.import_module("backend.services.runtime_config_service")

    # 校验单事务写后自动失效缓存（无需外层手调 invalidate）
    register(client, username="cfgadmin", password="password123")
    from backend.services.auth_service import User

    actor = User(id=1, username="cfgadmin", is_active=True, is_admin=True)
    before = rcs.get_runtime_config()
    assert before.settings.llm_max_retries == 1

    rcs.update_config(actor, {"llm_max_retries": 3})
    after = rcs.get_runtime_config()
    assert after.settings.llm_max_retries == 3

    # create_provider 创建第一条供应商后自动激活且立即反映到缓存
    res = rcs.create_provider(
        actor,
        {
            "name": "测试方舟",
            "protocol": "ark",
            "base_url": "https://ark.example/v3",
            "default_model": "doubao-test",
            "api_key": "sk-test-123",
        },
    )
    assert res["active_provider_id"]
    active = rcs.get_runtime_config().active_provider
    assert active is not None and active.id == res["active_provider_id"]


def test_hot_config_metadata_is_single_sourced_from_settings_without_sqlite_casts() -> None:
    """21 项热配置元数据由 `Settings` 注解单源派生；清理 3 处 SQLite 0/1 布尔强转与矛盾注释。"""
    from backend.core.config import Settings, hot_config_fields

    fields = hot_config_fields()
    assert len(fields) == 21, f"热配置项应为 21 项，实际：{len(fields)}"

    rcs = importlib.import_module("backend.services.runtime_config_service")
    assert tuple(fields.keys()) == rcs.WHITELIST

    rcs_src = (_SERVICES_DIR / "runtime_config_service.py").read_text(encoding="utf-8")
    assert "1 if payload[key] else 0" not in rcs_src, "残留 SQLite 0/1 布尔强转"
    assert 'int(row.get("enabled") or 0)' not in rcs_src, "残留 SQLite enabled 整型强转"

    config_src = (_CORE_DIR / "config.py").read_text(encoding="utf-8")
    assert "core/secrets.lookup_env" not in config_src, "config.py 残留与加密入库矛盾的旧注释"
    assert "skills_dir" in Settings.model_fields, "PRDWRIGHT_SKILLS_DIR 应进入 Settings.skills_dir"


def test_llm_factory_exposes_build_llm_and_provider_spec_owns_input_ceiling() -> None:
    """`llm_factory.build_llm` 公开替代 `_BUILDERS` 穿透；`model_registry` 并入 `core/providers.py`。"""
    assert not (_CORE_DIR / "model_registry.py").exists(), (
        "core/model_registry.py 应已并入 core/providers.py"
    )
    from backend.core.providers import ModelLimits, ProviderSpec, resolve_limits
    from backend.services import llm_factory

    assert callable(getattr(llm_factory, "build_llm", None)), "llm_factory 必须公开 build_llm"
    rcs_tree = ast.parse((_SERVICES_DIR / "runtime_config_service.py").read_text(encoding="utf-8"))
    used_names = {
        node.id for node in ast.walk(rcs_tree) if isinstance(node, ast.Name)
    } | {
        node.attr for node in ast.walk(rcs_tree) if isinstance(node, ast.Attribute)
    } | {
        alias.name
        for node in ast.walk(rcs_tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert "_BUILDERS" not in used_names, "test_provider 不得再穿透 llm_factory._BUILDERS"

    spec = ProviderSpec(
        id="cfg_test",
        name="自定义",
        protocol="openai_compatible",
        base_url="https://example.com/v1",
        value_token="",
        model="custom-model",
        max_tokens=4096,
        context_window=200_000,
        max_output=10_000,
    )
    assert spec.input_ceiling() == 190_000
    assert spec.input_ceiling(override=50_000) == 40_000
    assert isinstance(resolve_limits("anthropic", "claude"), ModelLimits)


def test_shallow_remnants_deleted_and_auth_cli_migrated() -> None:
    """删 `core/secrets.py`、`core/paths.py`、单实现 `TokenIssuer`、多方言死封装，修 `auth_cli.py`。"""
    assert not (_CORE_DIR / "secrets.py").exists(), "core/secrets.py 应已删除"
    assert not (_CORE_DIR / "paths.py").exists(), "core/paths.py 应已删除"

    from backend.services import auth_service

    assert not hasattr(auth_service, "TokenIssuer"), "单实现 TokenIssuer 协议应已移除"

    db_src = (_CORE_DIR / "database.py").read_text(encoding="utf-8")
    assert "_CONNECT_HOOKS" not in db_src, "单后端无需 _CONNECT_HOOKS 字典分发"
    types_src = (_CORE_DIR / "types.py").read_text(encoding="utf-8")
    assert "def _impl(" not in types_src, "Variant 已删，无需残留 _impl 剥壳函数"

    cli_src = (_BACKEND_DIR / "scripts" / "auth_cli.py").read_text(encoding="utf-8")
    assert "backend.core.db" not in cli_src, "auth_cli.py 不得再引已删的 core.db"
    assert "backend.core.migrations" not in cli_src, "auth_cli.py 不得再引已删的 core.migrations"
    assert ".db_file" not in cli_src, "auth_cli.py 不应再打印旧 SQLite db_file 路径"
