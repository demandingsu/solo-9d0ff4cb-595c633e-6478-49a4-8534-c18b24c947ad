"""FastAPI 入口：街道投递复核。

启动后访问 /docs 可交互演示全部接口。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse

from . import services
from .database import db_cursor, init_db
from .plate_router import router as plate_router
from .schemas import (
    CombinedRequest,
    ConfirmRequest,
    CorrectionRequest,
    IssueOrderRequest,
    MailItemRequest,
    ResolveRequest,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(seed=True)
    yield


app = FastAPI(
    title="街道投递复核 + 换挂牌作业 API",
    description=(
        "街道改号后的两套业务：\n"
        "1) 投递复核：信封门牌按新旧版对照解析，唯一命中才出单，同号歧义列候选，"
        "整批更正重号即退回，确认时校验投递点与现门牌；\n"
        "2) 换挂牌作业（/api/plate）：工长选已生效对照批次开工，旧版为起初实挂号、"
        "新版为目标；领换挂单占本户与目标号，目标号被别户挂着或被别单占用则等待；"
        "互换成环可先领摘牌单破环，全街最多一户暂时无牌；凭单号完工才改实挂牌号，"
        "未动工可撤单并解除占用，撤过的单再报完工拒绝。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)

app.include_router(plate_router)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["运维"])
def health():
    with db_cursor() as conn:
        batch_id = services.active_batch_id(conn)
        job = conn.execute(
            "SELECT job_no FROM plate_jobs WHERE status = 'active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return {
        "status": "ok",
        "active_batch_id": batch_id,
        "active_plate_job_no": job["job_no"] if job else None,
    }


# ---------- 门牌解析 / 出单 ----------

@app.post("/api/resolve", tags=["投递复核"], summary="解析信封门牌（不出单）")
def resolve(req: ResolveRequest):
    return services.resolve_envelope(req.envelope_house, req.version)


@app.post("/api/orders", tags=["投递复核"], summary="录入邮件并出单")
def create_order(req: IssueOrderRequest):
    result = services.issue_order(req.mail_no, req.envelope_house, req.version)
    if "error" in result:
        status = {
            "not_found": 404,
            "candidates": 409,
            "mail_point_mismatch": 409,
            "mail_unknown": 404,
            "bad_version": 422,
        }.get(result["error"], 400)
        raise HTTPException(status_code=status, detail=result)
    return result


@app.get("/api/orders", tags=["投递复核"], summary="投递单列表")
def list_orders(mail_no: Optional[str] = None):
    with db_cursor() as conn:
        if mail_no:
            rows = conn.execute(
                "SELECT * FROM orders WHERE mail_no = ? ORDER BY id", (mail_no,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
        return [services._order_to_dict(r) for r in rows]


@app.get("/api/orders/{order_no}", tags=["投递复核"], summary="按单号查投递单")
def get_order(order_no: str):
    with db_cursor() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_no = ?", (order_no,)).fetchone()
        if row is None:
            raise HTTPException(404, detail={"error": "order_not_found",
                                             "message": f"单号 {order_no} 不存在。"})
        return services._order_to_dict(row)


# ---------- 投递确认 ----------

@app.post("/api/deliveries/confirm", tags=["投递复核"], summary="凭单号确认投递")
def confirm(req: ConfirmRequest):
    result = services.confirm_delivery(req.order_no)
    if "error" in result:
        status = 404 if result["error"] == "order_not_found" else 409
        raise HTTPException(status_code=status, detail=result)
    return result


# ---------- 门牌对照 ----------

@app.get("/api/mappings", tags=["门牌对照"], summary="查询现行门牌对照")
def get_mappings(
    house_no: Optional[str] = Query(None, description="按门牌过滤"),
    version: Optional[str] = Query(None, description="old / new，缺省两版"),
):
    if version is not None and version not in services.VERSIONS:
        raise HTTPException(422, detail={"error": "bad_version",
                                         "message": "version 只接受 old 或 new。"})
    result = services.query_mapping(house_no, version) if house_no is not None else None
    if result is not None:
        return result
    sql = "SELECT version, house_no, point FROM house_mapping WHERE batch_id = ?"
    params: list = []
    with db_cursor() as conn:
        batch_id = services.active_batch_id(conn)
        params.append(batch_id)
        if version:
            sql += " AND version = ?"
            params.append(version)
        sql += " ORDER BY version, CAST(house_no AS INTEGER), house_no, point"
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/mappings/correction", tags=["门牌对照"], summary="整批更正门牌对照")
def correct(req: CorrectionRequest):
    entries = [e.model_dump() for e in req.entries]
    result = services.apply_correction(entries, req.reason)
    if "error" in result:
        raise HTTPException(status_code=422, detail=result)
    return result


@app.get("/api/corrections", tags=["门牌对照"], summary="更正批次记录（含退回批次）")
def list_corrections():
    with db_cursor() as conn:
        rows = conn.execute(
            "SELECT id, status, reason, applied_at FROM correction_batches ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


# ---------- 更正 + 确认同时提交 ----------

@app.post("/api/process", tags=["投递复核"],
          summary="更正与确认同时提交（先生效更正，再办理确认）")
def process_combined(req: CombinedRequest):
    entries = [e.model_dump() for e in req.correction.entries]
    result = services.process_combined(entries, req.confirmation.order_no,
                                       req.correction.reason)
    # HTTP 层：只要有一步失败整体 409，但两步的明细都在 body 中
    if "error" in result["correction"] or "error" in result["confirmation"]:
        raise HTTPException(status_code=409, detail=result)
    return result


# ---------- 邮件登记（演示用） ----------

@app.post("/api/mails", tags=["邮件登记"], summary="登记邮件（演示用；出单时也会自动登记）")
def register_mail(req: MailItemRequest):
    with db_cursor(commit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM mail_items WHERE mail_no = ?", (req.mail_no,)
        ).fetchone()
        if exists:
            raise HTTPException(409, detail={"error": "duplicate_mail",
                                             "message": f"邮件 {req.mail_no} 已登记。"})
        conn.execute("INSERT INTO mail_items (mail_no, point) VALUES (?, ?)",
                     (req.mail_no, req.point))
    return {"mail_no": req.mail_no, "point": req.point, "status": "registered"}


@app.get("/api/mails", tags=["邮件登记"], summary="邮件列表")
def list_mails():
    with db_cursor() as conn:
        rows = conn.execute("SELECT * FROM mail_items ORDER BY mail_no").fetchall()
        return [dict(r) for r in rows]
