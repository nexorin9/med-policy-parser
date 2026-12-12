"""med-policy-parser — 医保办政策文件条款抽取与对照系统。

公开 API：以 errors / config 为入口，子模块随 task 推进逐步暴露。
"""

from __future__ import annotations

from .config import Config
from .errors import (
    AppError,
    ConfirmRequiredError,
    ConfigMissingError,
    ERROR_HTTP_MAP,
    FieldContractViolationError,
    FileNotFoundError_,
    InvalidTransitionError,
    ModelSchemaMismatchError,
    ModelUnreachableError,
    PdfNoTextLayerError,
    PdfTooLargeError,
    TemplateVersionMismatchError,
    UnknownGrouperError,
    UnknownTemplateError,
    WhitelistViolationError,
    WriteFailedError,
    http_status_for,
)

__all__ = [
    # config
    "Config",
    # errors base
    "AppError",
    "ERROR_HTTP_MAP",
    "http_status_for",
    # errors concrete
    "PdfNoTextLayerError",
    "PdfTooLargeError",
    "ModelUnreachableError",
    "ModelSchemaMismatchError",
    "WhitelistViolationError",
    "TemplateVersionMismatchError",
    "FieldContractViolationError",
    "ConfirmRequiredError",
    "WriteFailedError",
    "ConfigMissingError",
    "InvalidTransitionError",
    "UnknownGrouperError",
    "UnknownTemplateError",
    "FileNotFoundError_",
]
