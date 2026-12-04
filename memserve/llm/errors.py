"""M05 错误分类契约（T2.1，架构 D5 / 01-功能模块梳理.md §9.1 单测项 1）。

口径（需求 REQ-005 / AC-005-2/3，mock 契约 §2）：
- 可重试：超时 / 429 / 5xx → M04 指数退避；
- 不可重试：400 参数错 / 内容违规 → 直接 failed，不入重试队列；
- gateway 输出 error_type，M04 据此分流；分类代码是真实被测对象——
  mock 在 provider 边界构造 openai SDK 同形态异常，经本模块真实分类路径。

实现口径（T2.1 定稿，契约未冻结处的补充说明）：
- 401/403/404 等其余 4xx：归入 bad_request（不可重试）——配置/请求错误重试无意义；
- 内容违规识别：400 响应体含供应商标记（DashScope data_inspection_failed /
  OpenAI 系 content_filter），标记清单可扩展；
- 未分类异常（未知网络错误/编程错误）：保守归 server_error（可重试）——
  宁可多重试几次，不静默丢数据；最终仍受 M04 重试上限约束。
"""

from __future__ import annotations

from enum import Enum

import openai


class ErrorType(str, Enum):
    """五类错误（需求列举）；值为落库/记录用字符串。"""

    TIMEOUT = "timeout"                    # 可重试
    RATE_LIMIT = "rate_limit"              # 可重试（429）
    SERVER_ERROR = "server_error"          # 可重试（5xx）
    BAD_REQUEST = "bad_request"            # 不可重试（400 参数错及其余 4xx）
    CONTENT_VIOLATION = "content_violation"  # 不可重试（内容违规）


RETRYABLE_TYPES = frozenset({ErrorType.TIMEOUT, ErrorType.RATE_LIMIT, ErrorType.SERVER_ERROR})

# 网关语义码 → DB 存储码（两层，不得互相替代）：
# - 语义码（ErrorType 值）：M05 网关契约面，mock 记录 / 错误分类输出；
# - 存储码：tasks.error_type 落库值与 REQ-026 API 读取面值
#   （schema.sql CHECK 五枚举；03-数据库设计.md §2.7 D-6；openapi.yaml TaskStatusData.error_type）。
# M04 写库经 to_storage_code 转换；网关契约值不因存储码改动（2026-12-04 裁决，5→5 映射）。
_STORAGE_CODES = {
    ErrorType.TIMEOUT: "timeout",
    ErrorType.RATE_LIMIT: "http_429",
    ErrorType.SERVER_ERROR: "http_5xx",
    ErrorType.BAD_REQUEST: "http_400",
    ErrorType.CONTENT_VIOLATION: "content_violation",
}


def to_storage_code(error_type: ErrorType | str) -> str:
    """语义码 → tasks.error_type 存储码（M04 失败上报写库用）。"""
    return _STORAGE_CODES[ErrorType(error_type)]

# 内容违规供应商标记（小写比对；400 响应体/消息命中即判内容违规）
_CONTENT_MARKERS = ("data_inspection_failed", "content_filter")


class GatewayError(Exception):
    """M05 统一错误出口：携带 error_type，retryable 由分类契约推导。"""

    def __init__(self, error_type: ErrorType | str, message: str):
        super().__init__(message)
        self.error_type = ErrorType(error_type)

    @property
    def retryable(self) -> bool:
        return self.error_type in RETRYABLE_TYPES


def _has_content_marker(exc: openai.APIStatusError) -> bool:
    text = f"{exc.body} {exc}".lower()
    return any(marker in text for marker in _CONTENT_MARKERS)


def classify(exc: Exception) -> GatewayError:
    """provider 层异常 → GatewayError（不抛出，由 gateway 统一 raise）。

    已是 GatewayError 的原样返回（gateway 内部错误如 JSON 契约违反/维度漂移）。
    """
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return GatewayError(ErrorType.TIMEOUT, f"模型 API 超时/连接失败：{exc}")
    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        if status == 429:
            return GatewayError(ErrorType.RATE_LIMIT, f"模型 API 限流（429）：{exc}")
        if status >= 500:
            return GatewayError(ErrorType.SERVER_ERROR, f"模型 API 服务端错误（{status}）：{exc}")
        if status == 400 and _has_content_marker(exc):
            return GatewayError(ErrorType.CONTENT_VIOLATION, f"模型 API 内容违规（400）：{exc}")
        return GatewayError(ErrorType.BAD_REQUEST, f"模型 API 请求错误（{status}）：{exc}")
    return GatewayError(ErrorType.SERVER_ERROR, f"未分类异常 {type(exc).__name__}（保守按可重试）：{exc}")