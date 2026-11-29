"""领域异常：携带 HTTP 状态码与结构化错误信息。"""


class DomainError(Exception):
    status_code = 500
    code = "INTERNAL_ERROR"

    def __init__(self, message: str = "", **extra):
        super().__init__(message)
        self.message = message or self.code
        self.extra = extra


class InterviewNotFound(DomainError):
    status_code = 404
    code = "INTERVIEW_NOT_FOUND"


class OrderNotFound(DomainError):
    status_code = 404
    code = "ORDER_NOT_FOUND"


class QuotaExceeded(DomainError):
    """整单退回：受理后总额度将超出受访者同意公开的总毫秒数。"""

    status_code = 409
    code = "QUOTA_EXCEEDED"


class SegmentOutOfRange(DomainError):
    status_code = 422
    code = "SEGMENT_OUT_OF_RANGE"


class EmptySegments(DomainError):
    status_code = 422
    code = "EMPTY_SEGMENTS"


class OrderNotPending(DomainError):
    """撤单或结单后拒收播出回报 / 重复结单 / 重复撤单。"""

    status_code = 409
    code = "ORDER_NOT_PENDING"


class ReportOutOfApprovedRange(DomainError):
    """回报的实播片段超出原批准范围。"""

    status_code = 422
    code = "REPORT_OUT_OF_APPROVED_RANGE"
