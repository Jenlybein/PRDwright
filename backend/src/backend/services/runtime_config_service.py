"""运行时热配置与模型供应商的统一读写深模块（票 #113 / T8）。

合并原 `core/runtime_config.py`（读侧）与 `services/admin_config_service.py`（写侧）：
- 彻底消除 `core/ → repositories/` 分层倒挂；
- 21 项热配置元数据（白名单 / 分组 / 标签 / 说明 / 高危标记 / 枚举选项 / 校验边界）
  全部从 `core/config.py::Settings` 字段注解单源派生；
- 全部写操作经 `_write_config_tx()` 在单事务内完成并于提交后自动失效进程内快照，
  消除 6 处手工 `invalidate()` 与新增供应商的多事务碎片；
- `test_provider` 经公开 `llm_factory.build_llm` 探测，不再穿透私有 `_BUILDERS`。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, Iterator, Literal, get_args, get_origin

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from backend.core import crypto
from backend.core.config import HotConfigMeta, Settings, get_settings, hot_config_fields
from backend.core.engine import session_scope
from backend.core.errors import AppError, ErrorCode
from backend.core.providers import (
    PRESETS,
    PROTOCOL_LABELS,
    PROTOCOLS,
    ModelLimits,
    ProviderSpec,
    input_ceiling,
    new_config_id,
    spec_from_row,
)
from backend.core.request_context import current_request_id
from backend.repositories.admin_repo import AuditRepository
from backend.repositories.runtime_config_repo import (
    ModelProviderRepository,
    SystemConfigRepository,
    decode_extra,
)

if TYPE_CHECKING:
    from backend.services.auth_service import User

logger = logging.getLogger(__name__)


def record_audit(actor: User, action: str, target: str = "", detail: str = "") -> None:
    """写一条管理后台操作审计日志（失败降级告警，不拖垮业务写入）。"""
    try:
        with session_scope() as session:
            AuditRepository(session).record(
                actor_id=actor.id,
                actor_name=actor.username,
                action=action,
                target=target,
                detail=detail,
                request_id=current_request_id() or None,
            )
    except Exception:  # noqa: BLE001 - 审计失败不能连累业务操作
        logger.warning(
            "管理员操作审计写入失败",
            extra={"event": "admin.audit_failed", "action": action, "target": target},
            exc_info=True,
        )

ACTIVE_PROVIDER_KEY = "active_provider_id"

# 白名单与字段元数据全部由 `Settings` 上的 `HotConfigMeta` 注解单源派生。
_HOT_META: dict[str, HotConfigMeta] = hot_config_fields()
WHITELIST: tuple[str, ...] = tuple(_HOT_META.keys())

_TTL_OK = 5.0
_TTL_DEGRADED = 1.0
_ID_ATTEMPTS = 3

_loading = False

_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("review", "审核与改写", "审核是锦上添花：它自己失败不会拖垮正文，但会多花 token。"),
    ("llm", "调用与预算", "单次调用的超时、重试，以及发出请求前的 token 预算检查。"),
    ("quota", "每日额度", "每个用户每天能生成多少。默认全为不限——不配置就等于没这层限制。"),
    (
        "auth",
        "安全与登录",
        "登录失败限流与注册开关改完立刻生效；会话有效期只影响新登录"
        "（已发出的会话在签发时就写死了过期时间），想立刻踢人用用户页的「强制下线」。",
    ),
)


@dataclass(frozen=True)
class RuntimeConfig:
    """某一刻的生效配置快照。"""

    settings: Settings
    active_provider: ProviderSpec | None
    overrides: dict[str, Any] = field(default_factory=dict)
    source: str = "env"
    loaded_at: float = 0.0
    revision: str = ""

    def provider_missing_key(self) -> str:
        """激活供应商缺密钥时的提示文案；不缺则返回空串。"""
        spec = self.active_provider
        if spec is None or not spec.value_token:
            return ""
        return "" if crypto.is_configured(spec.value_token) else spec.key_hint


_frozen: ContextVar[RuntimeConfig | None] = ContextVar("runtime_config_frozen", default=None)
_snapshot: RuntimeConfig | None = None
_snapshot_base: Settings | None = None


def _revision_of(overrides: dict[str, Any]) -> str:
    """配置指纹。"""
    payload = json.dumps(overrides, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(payload.encode("utf-8")).hexdigest()[:12]


def _validator_for(key: str) -> TypeAdapter:
    """按 `Settings` 里的字段定义造一个单字段校验器（剔除展示注解 `HotConfigMeta`）。"""
    info = Settings.model_fields[key]
    constraints = [m for m in info.metadata if not isinstance(m, HotConfigMeta)]
    if not constraints:
        return TypeAdapter(info.annotation)
    annotated = Annotated.__class_getitem__((info.annotation, *constraints))
    return TypeAdapter(annotated)


def validate_value(key: str, value: Any) -> Any:
    """校验并归一一个覆盖值；非法时抛 `ValueError`（带中文说明）。"""
    if key not in _HOT_META:
        raise ValueError(f"配置项 {key} 不允许在后台修改")
    try:
        return _validator_for(key).validate_python(value)
    except ValidationError as exc:
        detail = exc.errors()[0].get("msg", "取值不合法")
        raise ValueError(f"配置项 {key} 的取值不合法：{detail}") from exc


def _apply_overrides(base: Settings, decoded: dict[str, Any]) -> Settings:
    if not decoded:
        return base
    return base.model_copy(update=decoded)


def _resolve_active_provider(override_id: str | None) -> ProviderSpec | None:
    """定出当前使用中那一条配置；一条都没有时返回 `None`。"""
    rows: list[dict[str, Any]] = []
    try:
        with session_scope() as session:
            rows = [row.model_dump() for row in ModelProviderRepository(session).list_all()]
    except Exception:  # noqa: BLE001 - 表可能还不存在
        rows = []

    if not rows:
        return None

    by_id = {str(row["id"]): row for row in rows}

    if override_id:
        row = by_id.get(override_id)
        if row is None:
            logger.warning(
                "使用中的配置已不存在，回退到第一条可用配置",
                extra={"event": "config.active_provider_missing", "provider_id": override_id},
            )
        elif not bool(row.get("enabled")):
            logger.warning(
                "使用中的配置已被停用，回退到第一条可用配置",
                extra={"event": "config.active_provider_disabled", "provider_id": override_id},
            )
        else:
            return spec_from_row({**row, "extra": decode_extra(row.get("extra_json"))})

    for row in rows:
        if not bool(row.get("enabled")):
            continue
        return spec_from_row({**row, "extra": decode_extra(row.get("extra_json"))})

    logger.warning(
        "所有模型配置都已停用，生成将无法进行",
        extra={"event": "config.no_enabled_provider"},
    )
    return None


def _load() -> RuntimeConfig:
    """读一次配置并组装快照（永不抛异常，库不可用时降级为 env 配置）。"""
    global _loading
    base = get_settings()
    source = "env"
    overrides: dict[str, Any] = {}
    active_id: str | None = None

    if _loading:
        return RuntimeConfig(
            settings=base,
            active_provider=None,
            source="env",
            loaded_at=time.monotonic(),
            revision=_revision_of({}),
        )

    _loading = True
    try:
        try:
            with session_scope() as session:
                raw = SystemConfigRepository(session).get_all()
        except Exception:  # noqa: BLE001 - 表不存在 / 库不可用：降级而不是抛
            logger.warning(
                "读取运行时配置失败，本次使用环境变量配置",
                exc_info=True,
                extra={"event": "config.load_degraded"},
            )
            raw = {}
            source = "degraded"

        for key, text in raw.items():
            if key == ACTIVE_PROVIDER_KEY:
                try:
                    active_id = str(json.loads(text))
                except (ValueError, TypeError):
                    logger.warning(
                        "激活供应商的值无法解析，忽略",
                        extra={"event": "config.bad_override", "key": key},
                    )
                continue
            if key not in _HOT_META:
                logger.warning(
                    "配置项不在白名单内，已忽略",
                    extra={"event": "config.unknown_key", "key": key},
                )
                continue
            try:
                overrides[key] = validate_value(key, json.loads(text))
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "配置项取值非法，已回落到环境变量：%s",
                    exc,
                    extra={"event": "config.bad_override", "key": key},
                )

        if overrides:
            source = "db"

        settings = _apply_overrides(base, overrides)
        provider = _resolve_active_provider(active_id)

        return RuntimeConfig(
            settings=settings,
            active_provider=provider,
            overrides=overrides,
            source=source,
            loaded_at=time.monotonic(),
            revision=_revision_of(overrides),
        )
    finally:
        _loading = False


def get_runtime_config() -> RuntimeConfig:
    """取当前生效配置（带进程内 5 秒缓存，支持任务级冻结）。"""
    frozen = _frozen.get()
    if frozen is not None:
        return frozen

    global _snapshot, _snapshot_base
    base = get_settings()
    now = time.monotonic()
    if _snapshot is not None and _snapshot_base is base:
        ttl = _TTL_DEGRADED if _snapshot.source == "degraded" else _TTL_OK
        if now - _snapshot.loaded_at < ttl:
            return _snapshot
    _snapshot = _load()
    _snapshot_base = get_settings()
    return _snapshot


def invalidate() -> None:
    """丢掉进程内快照缓存，下一次访问重新读库。"""
    global _snapshot, _snapshot_base
    _snapshot = None
    _snapshot_base = None


@contextmanager
def _write_config_tx() -> Iterator[Session]:
    """写热配置 / 供应商的统一事务上下文：提交后自动失效进程内快照，回滚不失效。"""
    with session_scope() as session:
        yield session
    invalidate()


@contextmanager
def use_config(config: RuntimeConfig | None) -> Iterator[None]:
    """把一份快照冻在上下文里（任务级）。"""
    if config is None:
        yield
        return
    token = _frozen.set(config)
    try:
        yield
    finally:
        try:
            _frozen.reset(token)
        except ValueError:
            pass


def active_provider() -> ProviderSpec | None:
    """当前激活的供应商。"""
    return get_runtime_config().active_provider


def resolve_model_limits() -> ModelLimits:
    """当前激活供应商的物理上限（委托 `ProviderSpec.limits()` 单真源）。"""
    spec = get_runtime_config().active_provider
    if spec is None:
        return ModelLimits(context_window=32_000, max_output=4_096)
    return spec.limits()


def current_input_ceiling(override: int = 0) -> int:
    """当前配置下可用于输入的 token 上限（委托 `ProviderSpec.input_ceiling()` 单真源）。"""
    spec = get_runtime_config().active_provider
    if spec is None:
        return input_ceiling("", "", override=override)
    return spec.input_ceiling(override=override)


def provider_key_present(spec: ProviderSpec | None = None) -> bool:
    """该供应商的密钥是否可用（非空且能被当前主密钥解开）。"""
    target = spec or active_provider()
    if target is None or not target.value_token:
        return False
    return crypto.is_configured(target.value_token)


def lookup_provider_key(spec: ProviderSpec) -> str:
    """取该供应商的密钥明文；缺失或解不开时抛 `RuntimeError`。"""
    if not spec.value_token:
        raise RuntimeError(spec.key_hint)
    value = crypto.decrypt_value(spec.value_token)
    if not value:
        raise RuntimeError(spec.key_hint)
    return value


# ---------------------------------------------------------------------------
# 管理后台：热配置项展示与更新（全部元数据由 `Settings` 注解单源派生）
# ---------------------------------------------------------------------------


def _is_bool(key: str) -> bool:
    info = Settings.model_fields.get(key)
    return info is not None and info.annotation is bool


def _enum_options(key: str) -> list[str] | None:
    """从 `Literal[...]` 字段注解自动派生枚举选项，不另维护手写表。"""
    info = Settings.model_fields.get(key)
    if info is None or get_origin(info.annotation) is not Literal:
        return None
    return [str(v) for v in get_args(info.annotation)]


def _constraints(key: str) -> dict[str, Any]:
    info = Settings.model_fields.get(key)
    if info is None:
        return {}
    bounds: dict[str, Any] = {}
    for meta in info.metadata:
        if isinstance(meta, HotConfigMeta):
            continue
        for attr, name in (("ge", "min"), ("le", "max"), ("gt", "min_exclusive")):
            value = getattr(meta, attr, None)
            if value is not None:
                bounds[name] = value
    return bounds


def _item_of(key: str, overrides: dict[str, Any]) -> dict[str, Any]:
    defaults = get_settings()
    meta = _HOT_META[key]
    effective = overrides.get(key, getattr(defaults, key))
    options = _enum_options(key)
    if _is_bool(key):
        kind = "bool"
    elif options is not None:
        kind = "enum"
    elif isinstance(getattr(defaults, key), (int, float)):
        kind = "number"
    else:
        kind = "text"
    return {
        "key": key,
        "value": effective,
        "default": getattr(defaults, key),
        "source": "db" if key in overrides else "env",
        "type": kind,
        "label": meta.label,
        "help": meta.help,
        "danger": meta.danger,
        "options": options,
        **_constraints(key),
    }


def _provider_view(spec: ProviderSpec | None) -> dict[str, Any] | None:
    if spec is None:
        return None
    return {
        "id": spec.id,
        "name": spec.name,
        "protocol": spec.protocol,
        "protocol_label": PROTOCOL_LABELS.get(spec.protocol, spec.protocol),
        "base_url": spec.base_url,
        "default_model": spec.model,
        "max_tokens": spec.max_tokens,
        "context_window": spec.context_window,
        "max_output": spec.max_output,
        "thinking_enabled": spec.thinking,
    }


def get_config() -> dict[str, Any]:
    """分组返回全部可调项 + 当前激活供应商 + 版本指纹。"""
    config = get_runtime_config()
    overrides = config.overrides

    groups = []
    for key, label, help_text in _GROUPS:
        items = [_item_of(name, overrides) for name in WHITELIST if _HOT_META[name].group == key]
        groups.append({"key": key, "label": label, "help": help_text, "items": items})

    spec = config.active_provider
    return {
        "groups": groups,
        "active_provider_id": spec.id if spec else "",
        "active_provider": _provider_view(spec) if spec else None,
        "config_source": config.source,
        "revision": config.revision,
        "missing_key": config.provider_missing_key(),
    }


def _diff_detail(before: dict[str, Any], after: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(after):
        old = before.get(key)
        new = after[key]
        if old == new:
            continue
        if key == "value_token" or any(marker in key.lower() for marker in ("key", "secret")):
            parts.append(f"{key}: ***")
            continue
        parts.append(f"{key}: {old!r} → {new!r}")
    return "；".join(parts)


def update_config(actor: User, updates: dict[str, Any]) -> dict[str, Any]:
    """批量修改配置项（全量校验 → 单事务落库 → 提交自动失效缓存）。"""
    if not updates:
        return get_config()

    unknown = [key for key in updates if key not in _HOT_META]
    if unknown:
        raise AppError(
            ErrorCode.INVALID_REQUEST,
            f"以下配置项不可在后台修改：{'、'.join(unknown)}",
            status_code=400,
        )

    validated: dict[str, Any] = {}
    for key, raw in updates.items():
        try:
            validated[key] = validate_value(key, raw)
        except ValueError as exc:
            raise AppError(ErrorCode.INVALID_REQUEST, str(exc), status_code=400) from exc

    before = get_runtime_config().overrides
    with _write_config_tx() as session:
        SystemConfigRepository(session).upsert_many(
            {key: json.dumps(value, ensure_ascii=False) for key, value in validated.items()},
            updated_by=actor.id,
        )

    record_audit(
        actor,
        "config.update",
        target=",".join(sorted(validated)),
        detail=_diff_detail(before, {**before, **validated}),
    )
    return get_config()


def reset_config(actor: User, keys: list[str] | None = None) -> dict[str, Any]:
    """删除覆盖项（恢复 env 默认），单事务提交后自动失效缓存。"""
    targets = keys if keys else list(WHITELIST)
    bad = [key for key in targets if key not in _HOT_META]
    if bad:
        raise AppError(
            ErrorCode.INVALID_REQUEST,
            f"以下配置项不可在后台修改：{'、'.join(bad)}",
            status_code=400,
        )

    with _write_config_tx() as session:
        deleted = SystemConfigRepository(session).delete_many(targets)

    record_audit(
        actor,
        "config.reset",
        target=",".join(sorted(targets)) if keys else "全部",
        detail=f"已删除 {deleted} 条覆盖项",
    )
    return get_config()


# ---------------------------------------------------------------------------
# 管理后台：模型供应商 CRUD 与连通性探测
# ---------------------------------------------------------------------------


def _raw_active_pointer(session: Session) -> str:
    """在当前事务内读取 `system_config.active_provider_id` 的原始指针值。"""
    raw = SystemConfigRepository(session).get_all().get(ACTIVE_PROVIDER_KEY)
    if not raw:
        return ""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    return value if isinstance(value, str) else ""


def _encrypt_key(api_key: str) -> str:
    if not api_key:
        return ""
    try:
        return crypto.encrypt_value(api_key)
    except RuntimeError as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, str(exc), status_code=500) from exc


def _check_protocol(protocol: str) -> str:
    value = (protocol or "").strip()
    if value not in PROTOCOLS:
        raise AppError(
            ErrorCode.INVALID_REQUEST,
            f"不支持的协议：{value or '(空)'}。可选：{'、'.join(PROTOCOLS)}",
            status_code=400,
        )
    return value


def list_providers() -> dict[str, Any]:
    """全部配置条目 + 当前使用中的那一条。"""
    config = get_runtime_config()
    active_id = config.active_provider.id if config.active_provider else ""
    with session_scope() as session:
        rows = [row.model_dump() for row in ModelProviderRepository(session).list_all()]
    providers = []
    for row in rows:
        extra = decode_extra(row.get("extra_json"))
        providers.append(
            {
                "id": row["id"],
                "name": row["name"],
                "protocol": row["protocol"],
                "protocol_label": PROTOCOL_LABELS.get(row["protocol"], row["protocol"]),
                "base_url": row["base_url"],
                "key_present": crypto.is_configured(row.get("value_token") or ""),
                "default_model": row["default_model"],
                "max_tokens": row["max_tokens"],
                "context_window": row["context_window"],
                "max_output": row["max_output"],
                "thinking_enabled": bool(row["thinking_enabled"]),
                "enabled": bool(row["enabled"]),
                "sort_order": row["sort_order"],
                "active": row["id"] == active_id,
                "extra": extra,
            }
        )
    return {
        "providers": providers,
        "active_provider_id": active_id,
        "presets": PRESETS,
        "protocols": [
            {"value": value, "label": PROTOCOL_LABELS[value]} for value in PROTOCOLS
        ],
    }


def _provider_or_404(session: Session, provider_id: str) -> dict[str, Any]:
    row = ModelProviderRepository(session).get(provider_id)
    if row is None:
        raise AppError(ErrorCode.SOLUTION_NOT_FOUND, "该配置不存在")
    return row.model_dump()


def create_provider(actor: User, payload: dict[str, Any]) -> dict[str, Any]:
    """新增一条模型配置（单事务建行 + 判定悬空指针 + 自动激活 + 提交自动失效缓存）。"""
    name = str(payload.get("name") or "").strip()
    if not name:
        raise AppError(ErrorCode.INVALID_REQUEST, "配置名不能为空", status_code=400)

    protocol = _check_protocol(str(payload.get("protocol") or ""))
    api_key = str(payload.get("api_key") or "").strip()
    value_token = _encrypt_key(api_key)

    fields = {
        "name": name,
        "protocol": protocol,
        "base_url": str(payload.get("base_url") or ""),
        "value_token": value_token,
        "default_model": str(payload.get("default_model") or ""),
        "max_tokens": int(payload.get("max_tokens") or 4096),
        "context_window": int(payload.get("context_window") or 0),
        "max_output": int(payload.get("max_output") or 0),
        "thinking_enabled": bool(payload.get("thinking_enabled")),
        "extra_json": json.dumps(payload.get("extra") or {}, ensure_ascii=False),
        "sort_order": payload.get("sort_order"),
    }

    provider_id = ""
    activated = False
    for _ in range(_ID_ATTEMPTS):
        candidate = new_config_id()
        try:
            with _write_config_tx() as session:
                repo = ModelProviderRepository(session)
                repo.create(provider_id=candidate, **fields)
                known_ids = {str(row.id) for row in repo.list_all()}
                pointer = _raw_active_pointer(session)
                if not pointer or pointer not in known_ids:
                    SystemConfigRepository(session).upsert_many(
                        {ACTIVE_PROVIDER_KEY: json.dumps(candidate)},
                        updated_by=actor.id,
                    )
                    activated = True
        except IntegrityError:
            continue
        provider_id = candidate
        break

    if not provider_id:
        raise AppError(
            ErrorCode.INTERNAL_ERROR, "生成配置 id 连续冲突，请重试", status_code=500
        )

    record_audit(
        actor,
        "provider.create",
        target=provider_id,
        detail=f"{name}｜{protocol} {fields['base_url']}｜{'已配置密钥' if value_token else '未配置密钥'}".strip(),
    )
    data = list_providers()
    if activated:
        data["warning"] = (
            f"已新增并设为使用中：{name}。"
            + ("" if value_token else "但还没有配置密钥：下一次生成会直接报错。")
        ).strip()
    return data


def update_provider(actor: User, provider_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """编辑一条配置（单事务查+写 + 提交自动失效缓存）。"""
    fields: dict[str, Any] = {}
    before: dict[str, Any] = {}
    changed = False

    with _write_config_tx() as session:
        row = _provider_or_404(session, provider_id)
        if "protocol" in payload and payload["protocol"]:
            wanted = _check_protocol(str(payload["protocol"]))
            current = str(row.get("protocol") or "")
            if wanted != current:
                raise AppError(
                    ErrorCode.INVALID_REQUEST,
                    "协议创建后不可修改（换供应商请新建一条配置）",
                    status_code=400,
                )

        if "name" in payload:
            name = str(payload["name"] or "").strip()
            if not name:
                raise AppError(ErrorCode.INVALID_REQUEST, "配置名不能为空", status_code=400)
            fields["name"] = name

        for key in ("base_url", "default_model"):
            if key in payload:
                fields[key] = str(payload[key] or "")
        if payload.get("clear_key"):
            fields["value_token"] = ""
        elif payload.get("api_key"):
            fields["value_token"] = _encrypt_key(str(payload["api_key"]).strip())
        for key in ("max_tokens", "context_window", "max_output", "sort_order"):
            if key in payload and payload[key] is not None:
                fields[key] = int(payload[key])
        for key in ("thinking_enabled", "enabled"):
            if key in payload:
                fields[key] = bool(payload[key])
        if "extra" in payload:
            fields["extra_json"] = json.dumps(payload["extra"] or {}, ensure_ascii=False)

        if fields:
            before = {key: row.get(key) for key in fields}
            ModelProviderRepository(session).update(provider_id, fields)
            changed = True

    if changed:
        record_audit(
            actor,
            "provider.update",
            target=provider_id,
            detail=_diff_detail(before, fields),
        )
    return list_providers()


def delete_provider(actor: User, provider_id: str) -> dict[str, Any]:
    """删除一条配置（单事务校验原始指针 + 删除 + 提交自动失效缓存）。"""
    with _write_config_tx() as session:
        _provider_or_404(session, provider_id)
        if _raw_active_pointer(session) == provider_id:
            raise AppError(
                ErrorCode.FORBIDDEN,
                "这是使用中的配置，请先切换到另一条再删除",
                status_code=403,
            )
        ModelProviderRepository(session).delete(provider_id)

    record_audit(actor, "provider.delete", target=provider_id, detail="已删除")
    return list_providers()


def activate_provider(actor: User, provider_id: str) -> dict[str, Any]:
    """把一条配置设为使用中（单事务查+写指针 + 提交自动失效缓存）。"""
    with _write_config_tx() as session:
        row = _provider_or_404(session, provider_id)
        if not bool(row.get("enabled")):
            raise AppError(
                ErrorCode.INVALID_REQUEST, "这条配置已停用，请先启用再切换", status_code=400
            )
        SystemConfigRepository(session).upsert_many(
            {ACTIVE_PROVIDER_KEY: json.dumps(provider_id)}, updated_by=actor.id
        )

    record_audit(
        actor, "provider.activate", target=provider_id, detail=f"协议 {row['protocol']}"
    )
    warning = ""
    if not crypto.is_configured(str(row.get("value_token") or "")):
        warning = "已激活，但还没有配置密钥：下一次生成会直接报错。"

    data = list_providers()
    data["warning"] = warning
    return data


def reveal_provider_key(actor: User, provider_id: str) -> dict[str, Any]:
    """解密并返回一条配置的密钥明文（记审计）。"""
    with session_scope() as session:
        row = _provider_or_404(session, provider_id)
    token = str(row.get("value_token") or "")
    if not token:
        raise AppError(ErrorCode.INVALID_REQUEST, "这条配置还没有密钥", status_code=400)
    try:
        value = crypto.decrypt_value(token)
    except RuntimeError as exc:
        raise AppError(ErrorCode.INVALID_REQUEST, str(exc), status_code=400) from exc
    record_audit(actor, "provider.reveal_key", target=provider_id, detail="已查看密钥")
    return {"api_key": value}


async def test_provider(actor: User, provider_id: str) -> dict[str, Any]:
    """真发一次最小调用验证连通性（经公开 `llm_factory.build_llm` 构造实例）。"""
    with session_scope() as session:
        row = _provider_or_404(session, provider_id)
    spec = spec_from_row({**row, "extra": decode_extra(row.get("extra_json"))})

    from backend.services.llm_factory import build_llm  # noqa: PLC0415

    try:
        llm = build_llm(spec.with_max_tokens(16), temperature=0.0, timeout=15.0)
    except RuntimeError as exc:
        record_audit(actor, "provider.test", target=provider_id, detail=f"缺密钥：{exc}")
        return {"ok": False, "detail": str(exc), "latency_ms": 0}
    except ValueError as exc:
        return {"ok": False, "detail": str(exc), "latency_ms": 0}

    started = time.monotonic()

    async def _probe() -> str:
        chunks: list[str] = []
        async for chunk in llm.astream([{"role": "user", "content": "hi"}]):  # type: ignore[arg-type]
            text = getattr(chunk, "content", "")
            if isinstance(text, str) and text:
                chunks.append(text)
            if chunks:
                break
        return "".join(chunks)

    try:
        reply = await asyncio.wait_for(_probe(), timeout=20)
        latency = int((time.monotonic() - started) * 1000)
        detail = f"连通正常（{latency} ms）"
        if not reply:
            detail = f"连通正常，但未返回文本（{latency} ms）"
        record_audit(actor, "provider.test", target=provider_id, detail=detail)
        return {"ok": True, "detail": detail, "latency_ms": latency}
    except Exception as exc:  # noqa: BLE001
        latency = int((time.monotonic() - started) * 1000)
        detail = f"调用失败：{type(exc).__name__}: {exc}"
        logger.warning(
            "供应商连通性测试失败",
            extra={"event": "provider.test_failed", "provider_id": provider_id},
        )
        record_audit(actor, "provider.test", target=provider_id, detail=detail)
        return {"ok": False, "detail": detail, "latency_ms": latency}
