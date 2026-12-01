"""FastAPI application: anonymous review re-assignment service."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import List

from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import responses, service
from .db import init_db
from .seed import seed


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    seed()
    yield


app = FastAPI(
    title="匿名审稿换审与答复单接口",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "评审人身份暴露后：登记回避 -> 原评阅立即作废 -> 异步求解补派。"
        " 每稿两人、同人不重派；补派先最小化全批缺评，再尽量保留未领原单。\n\n"
        "编辑还可按稿号向作者发出匿名答复单：有效且有文字的已交评阅从 1 编号，"
        "作者凭答复单号查看意见并逐条答复；回避生效后相关条目自动标为撤回。"
    ),
)


# ----------------------------------------------------------------- schemas

class RecusalIn(BaseModel):
    reviewer_id: str = Field(..., examples=["R1"])
    manuscript_id: str = Field(..., examples=["M1"])
    reason: str = ""


class ReassignmentIn(BaseModel):
    # simulated solving time, so /docs can demonstrate "claim while solving"
    delay_ms: int = Field(0, ge=0, le=60_000)


class ClaimIn(BaseModel):
    order_no: str


class SubmitIn(BaseModel):
    order_no: str
    # 评阅意见正文；留空也允许交回，但不会进入答复单
    review_text: str = ""


class DispatchIn(BaseModel):
    manuscript_id: str
    reviewer_id: str


class QuotaIn(BaseModel):
    reviewer_id: str
    quota: int = Field(..., ge=0)


class SheetIssueIn(BaseModel):
    manuscript_id: str = Field(..., examples=["M1"])
    # 交回评阅时编辑可附的一段意见
    editor_note: str = ""


class ReplyItemIn(BaseModel):
    item_no: int = Field(..., ge=1)
    content: str


class ReplyBatchIn(BaseModel):
    replies: List[ReplyItemIn] = Field(..., min_length=1)


def _raise(exc: Exception) -> None:
    if isinstance(exc, LookupError):
        raise HTTPException(status_code=404, detail=str(exc))
    raise HTTPException(status_code=409, detail=str(exc))


# --------------------------------------------------------------- endpoints

@app.get("/health", tags=["meta"])
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/batch", tags=["query"], summary="查看整批稿件、评阅人、派单与缺评")
def get_batch() -> dict:
    return service.batch_status()


@app.post("/api/recusals", tags=["recusal"], summary="登记回避并立即作废相关派单")
def post_recusal(body: RecusalIn) -> dict:
    try:
        return service.register_recusal(body.reviewer_id, body.manuscript_id, body.reason)
    except (LookupError, ValueError) as exc:
        _raise(exc)


@app.post("/api/reassignments", tags=["reassignment"],
          summary="启动换审求解（异步；delay_ms 可模拟求解耗时）", status_code=202)
def post_reassignment(body: ReassignmentIn, background: BackgroundTasks) -> dict:
    try:
        job_id = service.create_job(delay_ms=body.delay_ms)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    background.add_task(service.run_job, job_id)
    return {"job_id": job_id, "status": "running", "poll": f"/api/reassignments/{job_id}"}


@app.get("/api/reassignments/{job_id}", tags=["reassignment"], summary="查询换审作业结果")
def get_reassignment(job_id: int) -> dict:
    job = service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job {job_id} not found")
    return job


@app.post("/api/orders/claim", tags=["orders"], summary="领取一份未领派单")
def claim(body: ClaimIn) -> dict:
    try:
        return service.claim_order(body.order_no)
    except (LookupError, ValueError) as exc:
        _raise(exc)


@app.post("/api/orders/submit", tags=["orders"], summary="交回一份已领评阅（可带评阅文字）")
def submit(body: SubmitIn) -> dict:
    try:
        return service.submit_order(body.order_no, body.review_text)
    except (LookupError, ValueError) as exc:
        _raise(exc)


@app.post("/api/orders", tags=["orders"], summary="手工补一条原派单（管理/测试用）")
def add_order(body: DispatchIn) -> dict:
    try:
        return service.dispatch_order(body.manuscript_id, body.reviewer_id)
    except (LookupError, ValueError) as exc:
        _raise(exc)


@app.put("/api/reviewers/quota", tags=["admin"], summary="调整评阅人在本批的评阅限额")
def put_quota(body: QuotaIn) -> dict:
    try:
        return service.update_reviewer_quota(body.reviewer_id, body.quota)
    except (LookupError, ValueError) as exc:
        _raise(exc)


# ------------------------------------------------------- response sheets

@app.post("/api/response-sheets", tags=["response-sheet"],
          summary="编辑按稿号发答复单：有效且有文字的已交评阅从 1 编号")
def issue_response_sheet(body: SheetIssueIn) -> dict:
    try:
        return responses.issue_sheet(body.manuscript_id, body.editor_note)
    except (LookupError, ValueError) as exc:
        _raise(exc)


@app.get("/api/response-sheets", tags=["response-sheet"],
         summary="编辑侧答复单台账（含评阅人/派单号，可选 manuscript_id 过滤）")
def list_response_sheets(manuscript_id: str | None = None) -> dict:
    try:
        return responses.list_sheets(manuscript_id)
    except LookupError as exc:
        _raise(exc)


@app.get("/api/response-sheets/{sheet_no}", tags=["response-sheet"],
         summary="作者凭答复单号查意见（匿名：隐藏评阅人信息与派单号）")
def get_response_sheet(sheet_no: str) -> dict:
    try:
        return responses.get_sheet_for_author(sheet_no)
    except LookupError as exc:
        _raise(exc)


@app.post("/api/response-sheets/{sheet_no}/responses", tags=["response-sheet"],
          summary="作者一次提交多条逐条答复（撤回项拒收，逐条返回结果）")
def post_responses(sheet_no: str, body: ReplyBatchIn) -> dict:
    try:
        return responses.submit_responses(
            sheet_no, [r.model_dump() for r in body.replies]
        )
    except LookupError as exc:
        _raise(exc)


@app.post("/api/admin/reseed", tags=["admin"], summary="清空并重新灌入示例批次")
def reseed() -> dict:
    return service.reset_database()


@app.post("/api/admin/shutdown", tags=["admin"],
          summary="关停本进程（容器/测试环境用，宿主机进程管理器可据此重启）")
def shutdown(background: BackgroundTasks) -> dict:
    background.add_task(os._exit, 0)
    return {"status": "shutting down"}
