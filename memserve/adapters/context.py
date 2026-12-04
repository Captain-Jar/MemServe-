"""M02 访问上下文数据契约（T2.2，01-功能模块梳理.md M02 / 04-API接口设计.md §1）。

定位：**M02 只产出约束，不执行数据面隔离**——隔离的数据面执行在各查询模块 /
M17 作用域原语中完成。本对象由 auth.build_context 产出，贯穿全链路被消费：
- M03（add）/ M12（search/get_core）：namespace + user_id 作为作用域下推查询原语；
- M13（治理查询）/ M14（清理）：namespace（admin 可为 None = 全部已声明，D-A11）
  与 user_id（admin 可为 None = 不限用户）作为过滤约束；
- can_filter_state：state 参数许可（caller 恒 False；调用方显式传 state 在
  auth 层已 403，本字段是下游二次防线）；
- key_fingerprint：日志与验收断言用（sha256 前 16 位，**不回显完整 Key**，api_rules §6.9）。

契约不变量（__post_init__ 强制，防下游误构造）：
- caller 必须携带绑定 namespace 与非空 user_id（作用域强制，AC-016-4 / 019-2）；
- can_filter_state 恒等于「角色为 admin」（AC-010-5）。
agent_id 是逐请求业务参数（作用域第三维），不在鉴权上下文内，由下游显式传递。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Role = Literal["admin", "caller"]


@dataclass(frozen=True)
class AccessContext:
    """访问上下文：角色 / namespace / user 约束 / state 过滤许可 / Key 指纹。"""

    role: Role
    namespace: str | None   # caller=绑定值（必有）；admin=指定值或 None（全部已声明）
    user_id: str | None     # caller=必填非空（代调）；admin=可选（None=不限用户）
    can_filter_state: bool  # caller=False / admin=True
    key_fingerprint: str    # sha256(key) 前 16 位十六进制；日志/断言用，非完整 Key

    def __post_init__(self):
        if self.role not in ("admin", "caller"):
            raise ValueError(f"role 非法：{self.role!r}（期望 admin/caller）")
        if self.role == "caller":
            if not self.namespace:
                raise ValueError("caller 上下文必须携带绑定 namespace（REQ-018）")
            if not self.user_id:
                raise ValueError("caller 上下文必须携带非空 user_id（作用域强制，AC-019-2）")
        if self.can_filter_state != (self.role == "admin"):
            raise ValueError("can_filter_state 必须与角色一致：state 过滤仅管理员 Key 可用（AC-010-5）")