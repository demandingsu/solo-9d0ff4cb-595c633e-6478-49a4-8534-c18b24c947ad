"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Version = Literal["old", "new"]


class ResolveRequest(BaseModel):
    envelope_house: str = Field(..., description="信封上的门牌号码", examples=["18"])
    version: Optional[Version] = Field(
        None, description="新旧标记：old=旧版 / new=新版；缺省两版都查"
    )


class IssueOrderRequest(BaseModel):
    mail_no: str = Field(..., description="邮件号", examples=["M1001"])
    envelope_house: str = Field(..., description="信封门牌", examples=["18"])
    version: Optional[Version] = Field(None, description="可选新旧标记，缺省两版都查")


class MappingEntry(BaseModel):
    version: Version
    house_no: str = Field(..., description="门牌号码")
    point: str = Field(..., description="投递点标识，如 P-A")


class CorrectionRequest(BaseModel):
    entries: list[MappingEntry] = Field(..., description="整批替换用的完整门牌对照")
    reason: Optional[str] = Field(None, description="更正说明")


class ConfirmRequest(BaseModel):
    order_no: str = Field(..., description="投递单号，如 DO-000001")


class CombinedRequest(BaseModel):
    correction: CorrectionRequest
    confirmation: ConfirmRequest


class MailItemRequest(BaseModel):
    mail_no: str
    point: str


# ---------- 换挂牌作业 ----------

class PlateJobStartRequest(BaseModel):
    batch_id: int = Field(..., description="已生效对照批次 id（GET /api/corrections 可查）", examples=[1])
    street: Optional[str] = Field(None, description="街名/作业路段（备注用）", examples=["幸福街"])


class PlateRemovalRequest(BaseModel):
    job_id: int = Field(..., description="换牌作业 id", examples=[1])
    point: str = Field(..., description="要领摘牌单的投递点（户），如 P-A", examples=["P-A"])
    reason: Optional[str] = Field(None, description="摘牌原因（如互换循环先摘一户）")


class PlateCancelRequest(BaseModel):
    reason: Optional[str] = Field(None, description="撤单原因", examples=["队员未到场，未动工"])
