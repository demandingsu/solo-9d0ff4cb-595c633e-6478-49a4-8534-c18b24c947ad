"""换挂牌 API 路由：工长开工、看板查询、领单/完工/撤单。"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, HTTPException

from . import plate_services as svc
from .schemas import PlateCancelRequest, PlateJobStartRequest, PlateRemovalRequest

router = APIRouter(prefix="/api/plate", tags=["换挂牌作业"])

# 业务错误码 -> HTTP 状态
_STATUS_BY_ERROR = {
    "job_not_found": 404,
    "order_not_found": 404,
    "batch_not_found": 404,
    "point_not_in_job": 404,
    "no_active_job": 404,
    "batch_not_applied": 409,
    "job_already_active": 409,
    "job_closed": 409,
    "job_not_finished": 409,
    "coverage_mismatch": 422,
    "point_multiple_numbers": 422,
    "empty_mapping": 422,
    "order_cancelled": 409,
    "order_completed": 409,
    "order_not_claimed": 409,
    "already_claimed": 409,
    "not_claimable": 409,
    "point_occupied": 409,
    "no_plate_quota_busy": 409,
    "already_no_plate": 409,
    "swap_already_completed": 409,
    "nothing_to_remove": 409,
    "bad_order_kind": 400,
}


def _raise_for(result: dict):
    code = result.get("error", "error")
    raise HTTPException(status_code=_STATUS_BY_ERROR.get(code, 400), detail=result)


@router.post("/jobs", summary="工长选一个已生效对照批次开工（旧版=起初实挂号，新版=目标）")
def start_job(req: PlateJobStartRequest):
    result = svc.start_job(req.batch_id, req.street)
    if "error" in result:
        _raise_for(result)
    return result


@router.get("/jobs", summary="换牌作业列表（含进度）")
def list_jobs():
    return {"jobs": svc.list_jobs()}


@router.get("/jobs/current", summary="当前进行中作业的完整看板")
def current_job():
    result = svc.current_board()
    if "error" in result:
        _raise_for(result)
    return result


@router.get("/jobs/{job_id}", summary="作业详情与进度")
def get_job(job_id: int):
    result = svc.get_job(job_id)
    if "error" in result:
        _raise_for(result)
    return result


@router.get("/jobs/{job_id}/board",
            summary="各户实挂牌号、无牌名额、可领工单与阻塞/换环分析")
def job_board(job_id: int):
    result = svc.board(job_id)
    if "error" in result:
        _raise_for(result)
    return result


@router.post("/jobs/{job_id}/close", summary="全部到位后收尾关闭作业")
def close_job(job_id: int):
    result = svc.close_job(job_id)
    if "error" in result:
        _raise_for(result)
    return result


@router.post("/orders/{order_no}/claim",
             summary="领取换挂单：原子占住本户与目标号，冲突则返回等待明细")
def claim_order(order_no: str):
    result = svc.claim_order(order_no)
    if "error" in result:
        _raise_for(result)
    return result


@router.post("/removals",
             summary="为指定户领摘牌单（即建即领，占住全街唯一无牌名额）")
def claim_removal(req: PlateRemovalRequest):
    result = svc.claim_removal(req.job_id, req.point, req.reason)
    if "error" in result:
        _raise_for(result)
    return result


@router.post("/orders/{order_no}/complete",
             summary="凭单号报完工（仅此步改实挂牌号；撤过的单拒绝）")
def complete_order(order_no: str):
    result = svc.complete_order(order_no)
    if "error" in result:
        _raise_for(result)
    return result


@router.post("/orders/{order_no}/cancel",
             summary="未动工撤单：解除本单占用；撤换挂单补发新单")
def cancel_order(
    order_no: str,
    req: Optional[PlateCancelRequest] = Body(default=None),
):
    reason = req.reason if req is not None else None
    result = svc.cancel_order(order_no, reason)
    if "error" in result:
        _raise_for(result)
    return result


@router.get("/orders/{order_no}", summary="按单号查换牌工单")
def get_order(order_no: str):
    result = svc.get_order(order_no)
    if "error" in result:
        _raise_for(result)
    return result
