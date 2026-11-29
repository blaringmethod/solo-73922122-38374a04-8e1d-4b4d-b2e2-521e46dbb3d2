"""请求/响应模型（OpenAPI 文档即来源于此）。"""

from enum import Enum

from pydantic import BaseModel, Field, field_validator
from pydantic_core.core_schema import ValidationInfo


class SegmentIn(BaseModel):
    """原录音上的一段左闭右开毫秒区间 [start_ms, end_ms)。"""

    start_ms: int = Field(ge=0, description="左闭起点（毫秒）")
    end_ms: int = Field(gt=0, description="右开终点（毫秒）")

    @field_validator("end_ms")
    @classmethod
    def end_after_start(cls, v: int, info: ValidationInfo) -> int:
        start = info.data.get("start_ms")
        if start is not None and v <= start:
            raise ValueError("end_ms 必须大于 start_ms（左闭右开区间）")
        return v


class SegmentOut(BaseModel):
    start_ms: int
    end_ms: int


class InterviewCreate(BaseModel):
    name: str = Field(default="", description="访谈名称")
    duration_ms: int = Field(gt=0, description="原录音总时长（毫秒）")
    quota_ms: int = Field(ge=0, description="受访者同意公开的总毫秒数")


class OrderCreate(BaseModel):
    interview_id: int = Field(description="访谈 ID")
    segments: list[SegmentIn] = Field(
        min_length=1, description="原录音上一个或多个左闭右开毫秒区间"
    )


class SettleRequest(BaseModel):
    """凭单号回报实际播出的片段；空数组表示整单未播出（批准额度全部释放）。"""

    segments: list[SegmentIn] = Field(default_factory=list)


class OrderStatus(str, Enum):
    PENDING = "PENDING"      # 待播
    SETTLED = "SETTLED"      # 已结单
    CANCELLED = "CANCELLED"  # 已撤单


class InterviewStatus(BaseModel):
    id: int
    name: str
    duration_ms: int
    quota_ms: int = Field(description="受访者同意公开的总毫秒数")
    used_ms: int = Field(description="当前已占用（按原录音位置去重）")
    settled_ms: int = Field(description="其中已实播、永久占额的毫秒数")
    pending_ms: int = Field(description="其中待播、尚未实播的毫秒数")
    remaining_ms: int = Field(description="访谈剩余额度")


class OrderOut(BaseModel):
    id: int
    interview_id: int
    status: OrderStatus
    approved_segments: list[SegmentOut] = Field(description="批准区间（已规范化合并）")
    actual_segments: list[SegmentOut] = Field(description="实播区间（结单后非空）")
    created_at: str
    settled_at: str | None
    cancelled_at: str | None
    interview: InterviewStatus = Field(description="所属访谈的额度状况")
