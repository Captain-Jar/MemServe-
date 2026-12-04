"""M02 鉴权与隔离（T2.2，REQ-017/018/019 / AC-010-5、013-4、017-1/2、018-1~3、019-1）。

职责边界（01 M02）：只产出约束（AccessContext），不执行数据面隔离；
不校验 user_id 真实性（信任边界，REQ-019）；不提供 Key 运行时管理界面
（G9 停用样本由部署配置 [[keys]] disabled=true 提供）。

判定顺序（不得乱序，乱序会把越权请求误报成登录失败）：
1. Key 缺失 / 无效 / 停用 → 401 unauthorized（对外文案一致，不泄露「存在但停用」）；
2. Key 有效但角色不足（caller 访问 admin_only 端点）→ 403 forbidden；
3. Key 有效但 namespace 与绑定不一致 → 403 forbidden（本模块纯判定，零读写副作用）；
4. 调用方显式传 state → 403 forbidden（message 含 AC-010-5 判定子串）；
5. user_id 格式非法（空 / 超配置上限）→ 400 invalid_argument（不是 401）。
admin 特有：namespace 省略 = None（全部已声明，D-A11）；传入未声明值 → 400。

日志纪律（api_rules §6.9）：任何日志不回显完整 Key，只记 key_fingerprint；
401 对内区分 reason=missing/unknown/disabled（排查「调用方突然 401」的诊断依据），
对外 message 三类一致。错误 retryable 恒 False（400/401/403，api_rules §6.7）。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass

from memserve.adapters.context import AccessContext
from memserve.runtime.config import Config

log = logging.getLogger("memserve.auth")

# AC-010-5 判定子串（响应体必须包含）；与 04 §2.2 / api_rules §6.5 口径一致
STATE_FORBIDDEN_MESSAGE = "state 过滤仅管理员 Key 可用"


class AuthError(Exception):
    """鉴权/权限失败：携带 HTTP 状态码与稳定错误码，T2.8 映射统一错误包络。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    @property
    def retryable(self) -> bool:
        return False  # 400/401/403 一律不可重试（api_rules §6.7）


def key_fingerprint(raw_key: str) -> str:
    """Key 指纹（sha256 前 16 位十六进制）：日志与验收断言用，不可逆推完整 Key。"""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def extract_bearer_key(authorization: str | None) -> str | None:
    """Authorization: Bearer <key> 解析（04 §1）；缺失/格式非法返回 None → 401。"""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        return None
    return parts[1]


@dataclass(frozen=True)
class KeyPrincipal:
    """Key 解析结果（角色 / 绑定 namespace / 指纹）；build_context 的输入。"""

    role: str
    namespace: str | None
    key_fingerprint: str


def _fail(status_code: int, code: str, message: str, *, reason: str,
          fingerprint: str | None = None, role: str | None = None) -> AuthError:
    """构造错误并打结构化日志（reason 对内诊断； fingerprint 脱敏）。"""
    fields: dict = {"reason": reason}
    if fingerprint is not None:
        fields["key_fingerprint"] = fingerprint
    if role is not None:
        fields["role"] = role
    log.warning(message, extra={"fields": fields})
    return AuthError(status_code, code, message)


def resolve_key(raw_key: str | None, cfg: Config) -> KeyPrincipal:
    """凭证 → KeyPrincipal；缺失/无效/停用一律 401（AC-017-2 / 013-4）。"""
    if not raw_key or not raw_key.strip():
        raise _fail(401, "unauthorized", "缺少有效的 API Key", reason="missing")
    fp = key_fingerprint(raw_key)
    matched = None
    for entry in cfg.keys:
        if hmac.compare_digest(entry.key.encode("utf-8"), raw_key.encode("utf-8")):
            matched = entry
            break
    if matched is None:
        raise _fail(401, "unauthorized", "API Key 无效", reason="unknown", fingerprint=fp)
    if matched.disabled:
        # G9：对外与「不存在」完全同文案（不泄露存在性）；日志 reason=disabled 对内可诊断
        raise _fail(401, "unauthorized", "API Key 无效", reason="disabled", fingerprint=fp)
    return KeyPrincipal(role=matched.role, namespace=matched.namespace, key_fingerprint=fp)


def build_context(principal: KeyPrincipal, cfg: Config, *, namespace: str | None = None,
                  user_id: str | None = None, state_requested: bool = False,
                  admin_only: bool = False) -> AccessContext:
    """权限判定 → 访问上下文（判定顺序见模块 docstring；纯判定，零读写副作用）。

    admin_only 由路由层按 /admin/* 前缀传入（04 §1）；state_requested 表示
    请求显式携带 state 参数（省略不算，D-A11 非对称语义）。
    """
    fp = principal.key_fingerprint
    role = principal.role

    # ① 角色不足 → 403（AC-017-1：caller 访问治理面）
    if admin_only and role != "admin":
        raise _fail(403, "forbidden", "该端点仅管理员 Key 可用",
                    reason="admin_only", fingerprint=fp, role=role)

    # ② namespace：caller 省略落位绑定值 / 不一致 403；admin 任一已声明 / 未声明 400
    if role == "caller":
        if namespace is None:
            ns = principal.namespace  # AC-018-2：省略取绑定值
        elif namespace != principal.namespace:
            raise _fail(403, "forbidden", "namespace 与 Key 绑定不一致",
                        reason="namespace_mismatch", fingerprint=fp, role=role)
        else:
            ns = namespace
    else:
        if namespace is None:
            ns = None  # D-A11：admin 省略 = 全部已声明
        elif namespace not in cfg.namespaces.declared:
            raise _fail(400, "invalid_argument",
                        f"namespace 未声明：{namespace}（已声明：{cfg.namespaces.declared}）",
                        reason="namespace_undeclared", fingerprint=fp, role=role)
        else:
            ns = namespace

    # ③ 调用方显式 state → 403（AC-010-5，不得静默忽略）
    if state_requested and role != "admin":
        raise _fail(403, "forbidden", STATE_FORBIDDEN_MESSAGE,
                    reason="state_forbidden", fingerprint=fp, role=role)

    # ④ user_id 格式 → 400（AC-019-1：非空 ≤ 配置上限；不校验真实性）
    max_len = cfg.auth.user_id_max_length
    if role == "caller" and (not isinstance(user_id, str) or not user_id):
        raise _fail(400, "invalid_argument", "user_id 必填且非空（调用方作用域强制）",
                    reason="user_id_invalid", fingerprint=fp, role=role)
    if user_id is not None:
        if not isinstance(user_id, str) or not user_id:
            raise _fail(400, "invalid_argument", "user_id 非法：期望非空字符串",
                        reason="user_id_invalid", fingerprint=fp, role=role)
        if len(user_id) > max_len:
            raise _fail(400, "invalid_argument",
                        f"user_id 超长：期望 ≤{max_len} 字符，实际 {len(user_id)}",
                        reason="user_id_invalid", fingerprint=fp, role=role)

    ctx = AccessContext(role=role, namespace=ns, user_id=user_id,
                        can_filter_state=(role == "admin"), key_fingerprint=fp)
    log.info("鉴权通过", extra={"fields": {
        "key_fingerprint": fp, "role": role, "namespace": ns,
        "user_id_present": user_id is not None,
    }})
    return ctx


def authenticate(authorization: str | None, cfg: Config, *, namespace: str | None = None,
                 user_id: str | None = None, state_requested: bool = False,
                 admin_only: bool = False) -> AccessContext:
    """一步式入口（T2.8 路由消费）：Bearer 解析 → Key 判定 → 权限判定 → 上下文。"""
    principal = resolve_key(extract_bearer_key(authorization), cfg)
    return build_context(principal, cfg, namespace=namespace, user_id=user_id,
                         state_requested=state_requested, admin_only=admin_only)