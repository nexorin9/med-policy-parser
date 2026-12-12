"""结构化异常类与 HTTP 等价映射。

设计要点：
- 所有业务异常继承自 AppError，统一携带 code / message / context 三个字段。
- HTTP 层把异常翻译为对应的 status_code，业务层不感知 HTTP 细节。
- 错误码一律大写加下划线（如 PDF_NO_TEXT_LAYER），便于日志聚合与跨模块引用。
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """业务异常基类。

    子类应当：
        1. 设置 class 属性 ``code`` 作为机器可读错误码；
        2. 通过 ``super().__init__(message, context=...)`` 写入上下文。
    """

    code: str = "APP_ERROR"

    def __init__(self, message: str, *, context: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.context: dict[str, Any] = context or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "context": self.context,
        }


# ---------------------------------------------------------------------------
# 具体异常
# ---------------------------------------------------------------------------


class PdfNoTextLayerError(AppError):
    """PDF 没有可识别文字层（扫描件或图像导出）。"""

    code = "PDF_NO_TEXT_LAYER"


class PdfTooLargeError(AppError):
    """上传 PDF 超过大小上限（默认 50 MB）。"""

    code = "PDF_TOO_LARGE"


class ModelUnreachableError(AppError):
    """模型服务不可达 / 超时 / 4xx-非 429。"""

    code = "MODEL_UNREACHABLE"


class ModelSchemaMismatchError(AppError):
    """模型响应不匹配 Pydantic schema。"""

    code = "MODEL_SCHEMA_MISMATCH"


class WhitelistViolationError(AppError):
    """试图写入不在白名单内的 HIS 表。"""

    code = "WHITELIST_VIOLATION"


class TemplateVersionMismatchError(AppError):
    """模板版本与字典 / grouper 版本不一致。"""

    code = "TEMPLATE_VERSION_MISMATCH"


class FieldContractViolationError(AppError):
    """关键字段缺失或非法取值。"""

    code = "FIELD_CONTRACT_VIOLATION"


class ConfirmRequiredError(AppError):
    """未确认即触发写库。"""

    code = "CONFIRM_REQUIRED"


class WriteFailedError(AppError):
    """HIS 写库失败。"""

    code = "WRITE_FAILED"


class ConfigMissingError(AppError):
    """必填环境变量缺省（fail-fast）。"""

    code = "CONFIG_MISSING"


class InvalidTransitionError(AppError):
    """状态机非法跃迁。"""

    code = "INVALID_TRANSITION"


class UnknownGrouperError(AppError):
    """target_codes 前缀无法定位到 grouper。"""

    code = "UNKNOWN_GROUPER"


class UnknownTemplateError(AppError):
    """template_id 不在路由白名单中。"""

    code = "UNKNOWN_TEMPLATE"


class FileNotFoundError_(AppError):
    """资源 / 文件不存在（注意：与 builtin FileNotFoundError 同名但语义更窄）。"""

    code = "FILE_NOT_FOUND"


# 让 web 层直接 import 并按表翻译 HTTP status code。
ERROR_HTTP_MAP: dict[str, int] = {
    "PDF_NO_TEXT_LAYER": 422,
    "PDF_TOO_LARGE": 413,
    "MODEL_UNREACHABLE": 502,
    "MODEL_SCHEMA_MISMATCH": 502,
    "WHITELIST_VIOLATION": 403,
    "TEMPLATE_VERSION_MISMATCH": 409,
    "FIELD_CONTRACT_VIOLATION": 422,
    "CONFIRM_REQUIRED": 409,
    "WRITE_FAILED": 502,
    "CONFIG_MISSING": 500,
    "INVALID_TRANSITION": 409,
    "UNKNOWN_GROUPER": 422,
    "UNKNOWN_TEMPLATE": 400,
    "FILE_NOT_FOUND": 404,
    "APP_ERROR": 500,
}


def http_status_for(code: str) -> int:
    """根据错误码返回等价 HTTP 状态码，未知码统一 500。"""
    return ERROR_HTTP_MAP.get(code, 500)
