"""业务异常与 HTTP 映射所需的元数据。"""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    status_code = 409
    code = "conflict"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}


class NotFoundError(DomainError):
    status_code = 404
    code = "not_found"


class CapacityConflict(DomainError):
    status_code = 409
    code = "capacity_conflict"


class TemperatureConflict(DomainError):
    status_code = 409
    code = "temperature_conflict"


class AlreadyLoaded(DomainError):
    status_code = 409
    code = "already_loaded"


class PieceLimit(DomainError):
    status_code = 409
    code = "piece_limit"


class DuplicateCode(DomainError):
    status_code = 409
    code = "duplicate_code"
