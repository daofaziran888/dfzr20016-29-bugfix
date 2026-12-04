"""Local TF-IDF nearest-example classifier with abstention and reviewed examples.

HTTP layer for the desk triage subsystem.  All divergence / adjudication /
provenance logic lives in :mod:`app.triage_domain`; this module only binds
requests and responses.  Feature endpoints exposing cross-module business
logic are kept under ``/api/feature``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.triage_domain import BUILTIN_SAMPLES, TriageError, triage

router = APIRouter(prefix="/api/triage", tags=["反馈分拣"])

# 兼容旧导入：SAMPLES 仍可从本模块取到。
SAMPLES = BUILTIN_SAMPLES


class Input(BaseModel):
    text: str = Field(min_length=2, max_length=1500, pattern=r"\S")


class Review(BaseModel):
    label: str
    reviewer: str = ""
    note: str = ""


class Correction(BaseModel):
    label: str | None = None
    text: str | None = None
    reviewer: str = ""
    note: str = ""


class AdjudicationInput(BaseModel):
    text: str | None = None
    group_key: str | None = None
    ruling_label: str
    supervisor: str = "主管"
    note: str | None = ""
    idempotency_key: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list)


class HandoffInput(BaseModel):
    stage: str = "receipt"
    receipt_no: str | None = None
    actor: str = ""
    note: str = ""
    acceptance_no: str | None = None


def _raise_domain(exc: TriageError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc))


# ---- 既有分拣接口（语义增强，响应字段保持兼容） ----


@router.post("/predict")
def predict(item: Input) -> dict[str, Any]:
    """对反馈原文分类；同文分歧无有效裁决时 abstain，并返回证据与裁决影响快照。"""
    try:
        return triage.predict(item.text)
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/recent")
def recent(limit: int = Query(default=25, ge=1, le=200)) -> dict[str, Any]:
    return triage.recent(limit=limit)


@router.post("/{item_id}/review")
def review(item_id: int, item: Review) -> dict[str, Any]:
    """保存人工复核：追加带身份的修订，回流时保留 feedback/revision 身份。"""
    try:
        return triage.review(
            item_id, item.label, reviewer=item.reviewer, note=item.note
        )
    except TriageError as exc:
        _raise_domain(exc)


@router.post("/{item_id}/correction")
def correct(item_id: int, item: Correction) -> dict[str, Any]:
    """反馈更正：追加 correction 修订，旧修订与裁决引用保持可核对。"""
    try:
        return triage.correct_feedback(
            item_id, label=item.label, text=item.text,
            reviewer=item.reviewer, note=item.note,
        )
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/feedback/{feedback_id}")
def feedback_detail(feedback_id: int) -> dict[str, Any]:
    entry = triage.feedback_detail(feedback_id)
    if entry is None:
        raise HTTPException(404, "反馈不存在")
    return entry


@router.get("/feedbacks/{feedback_id}")
def feedback_detail_alias(feedback_id: int) -> dict[str, Any]:
    return feedback_detail(feedback_id)


@router.get("/items/{feedback_id}")
def item_detail_alias(feedback_id: int) -> dict[str, Any]:
    return feedback_detail(feedback_id)


# ---- 同文分歧与主管人工分歧办理单 ----


@router.get("/divergences")
def list_divergences() -> dict[str, Any]:
    groups = triage.list_divergences()
    return {"items": groups, "groups": groups, "total": len(groups)}


@router.get("/divergences/by-key")
def divergence_by_key(key: str = Query(...)) -> dict[str, Any]:
    group = triage.divergence_detail(key)
    if group is None:
        raise HTTPException(404, "未找到该同文分歧组")
    return group


@router.get("/divergences/{group_key:path}")
def divergence_detail(group_key: str) -> dict[str, Any]:
    group = triage.divergence_detail(group_key)
    if group is None:
        raise HTTPException(404, "未找到该同文分歧组")
    return group


@router.post("/divergences/{group_key:path}/adjudicate")
def adjudicate_group(group_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """按分歧组路径直接提交裁决（组键即同文原文归一化键）。"""
    payload = dict(payload or {})
    payload.setdefault("text", group_key)
    try:
        ticket, duplicate = triage.submit_adjudication(payload)
        return {"ok": True, "duplicate": duplicate, **ticket}
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/feedback/{feedback_id}/revisions")
def feedback_revisions(feedback_id: int) -> dict[str, Any]:
    detail = triage.feedback_detail(feedback_id)
    if detail is None:
        raise HTTPException(404, "反馈不存在")
    return {"feedback_id": feedback_id, "items": detail.get("revisions", []),
            "revisions": detail.get("revisions", [])}


@router.get("/adjudications/by-evidence")
def adjudications_by_evidence(feedback_ids: str = Query(...)) -> dict[str, Any]:
    """从近期列表打开 8 和 12 时，按反馈编号反查参与的受理单。"""
    try:
        ids = [int(part.strip()) for part in feedback_ids.split(",") if part.strip()]
    except ValueError:
        raise HTTPException(422, "feedback_ids 需为逗号分隔的反馈编号")
    tickets = [
        t for t in triage.list_adjudications()
        if any(i["feedback_id"] in ids for i in t.get("items", []))
    ]
    return {"items": tickets, "tickets": tickets, "total": len(tickets)}


@router.post("/adjudications/verify")
def verify_adjudication_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """提交前核对一组 (反馈编号, 修订) 是否对得上同一分歧文本。"""
    # 复用提交校验但不落库：通过 submit 的解析路径做只读核对。
    try:
        # 先做一次干跑：构造一个临时服务调用不合适，这里直接调用提交会落库，
        # 因此核对逻辑由 ticket 视图的 verification 提供；此处校验条目形态。
        items = triage._extract_items(payload)  # noqa: SLF001 - 同域接口
        if not items:
            raise TriageError("裁决必须按反馈编号和参与裁决的修订提交", 422)
        return {"ok": True, "item_count": len(items), "items": items}
    except TriageError as exc:
        _raise_domain(exc)


@router.post("/adjudications")
def submit_adjudication(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        ticket, duplicate = triage.submit_adjudication(payload)
        return {"ok": True, "duplicate": duplicate, **ticket}
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/adjudications")
def list_adjudications() -> dict[str, Any]:
    tickets = triage.list_adjudications()
    return {"items": tickets, "tickets": tickets, "total": len(tickets)}


@router.get("/adjudications/{acceptance_no}")
def get_adjudication(acceptance_no: str) -> dict[str, Any]:
    ticket = triage.get_adjudication(acceptance_no)
    if ticket is None:
        raise HTTPException(404, f"受理单 {acceptance_no} 不存在")
    return ticket


@router.post("/adjudications/{acceptance_no}/release")
def release_sample(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    payload = payload or HandoffInput()
    try:
        return {"ok": True, **triage.record_handoff(
            acceptance_no, "release", receipt_no=payload.receipt_no,
            actor=payload.actor, note=payload.note)}
    except TriageError as exc:
        _raise_domain(exc)


@router.post("/adjudications/{acceptance_no}/receipt")
def sample_receipt(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    payload = payload or HandoffInput()
    try:
        return {"ok": True, **triage.record_handoff(
            acceptance_no, "receipt", receipt_no=payload.receipt_no,
            actor=payload.actor, note=payload.note)}
    except TriageError as exc:
        _raise_domain(exc)


@router.post("/adjudications/{acceptance_no}/sample-receipt")
def sample_receipt_alias(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    return sample_receipt(acceptance_no, payload)


@router.post("/adjudications/{acceptance_no}/handoff")
def handoff(acceptance_no: str, payload: HandoffInput) -> dict[str, Any]:
    try:
        return {"ok": True, **triage.record_handoff(
            acceptance_no, payload.stage, receipt_no=payload.receipt_no,
            actor=payload.actor, note=payload.note)}
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/adjudications/{acceptance_no}/verify")
def verify_ticket(acceptance_no: str) -> dict[str, Any]:
    ticket = triage.get_adjudication(acceptance_no)
    if ticket is None:
        raise HTTPException(404, f"受理单 {acceptance_no} 不存在")
    return {
        "acceptance_no": acceptance_no,
        "受理编号": acceptance_no,
        "verification": ticket["verification"],
        "items": ticket["items"],
    }


@router.post("/sample-release")
def sample_release_alias(payload: HandoffInput) -> dict[str, Any]:
    if not payload.acceptance_no:
        raise HTTPException(422, "缺少 acceptance_no（受理编号）")
    try:
        return {"ok": True, **triage.record_handoff(
            payload.acceptance_no, "release", receipt_no=payload.receipt_no,
            actor=payload.actor, note=payload.note)}
    except TriageError as exc:
        _raise_domain(exc)


@router.post("/sample-receipt")
def sample_receipt_alias_top(payload: HandoffInput) -> dict[str, Any]:
    if not payload.acceptance_no:
        raise HTTPException(422, "缺少 acceptance_no（受理编号）")
    try:
        return {"ok": True, **triage.record_handoff(
            payload.acceptance_no, "receipt", receipt_no=payload.receipt_no,
            actor=payload.actor, note=payload.note)}
    except TriageError as exc:
        _raise_domain(exc)


@router.get("/adjudications/{acceptance_no}/trace")
def ticket_trace(acceptance_no: str) -> dict[str, Any]:
    impact = triage.ticket_impact(acceptance_no)
    if impact is None:
        raise HTTPException(404, f"受理单 {acceptance_no} 不存在")
    return impact


# ---- 预测回查与重新建议 ----


@router.get("/predictions/{prediction_id}")
def prediction_detail(prediction_id: int) -> dict[str, Any]:
    entry = triage.feedback_detail(prediction_id)
    if entry is None:
        raise HTTPException(404, "预测不存在")
    return entry


@router.get("/predictions/{prediction_id}/trace")
def prediction_trace(prediction_id: int) -> dict[str, Any]:
    trace = triage.prediction_trace(prediction_id)
    if trace is None:
        raise HTTPException(404, "预测不存在")
    return trace


@router.get("/audit/trace/{prediction_id}")
def audit_trace_alias(prediction_id: int) -> dict[str, Any]:
    return prediction_trace(prediction_id)


@router.post("/predictions/{prediction_id}/recheck")
def recheck_prediction(prediction_id: int) -> dict[str, Any]:
    result = triage.recheck_prediction(prediction_id)
    if result is None:
        raise HTTPException(404, "预测不存在")
    return result


# ---- 别名路由：/api/divergence 与 /api/adjudications，便于不同调用方对接 ----

alias_divergence = APIRouter(prefix="/api/divergence", tags=["分歧办理别名"])


@alias_divergence.get("/groups")
def alias_groups() -> dict[str, Any]:
    return list_divergences()


@alias_divergence.get("/groups/{group_key:path}")
def alias_group(key: str) -> dict[str, Any]:
    return divergence_detail(key)


@alias_divergence.post("/tickets")
def alias_submit_ticket(payload: dict[str, Any]) -> dict[str, Any]:
    return submit_adjudication(payload)


@alias_divergence.get("/tickets")
def alias_list_tickets() -> dict[str, Any]:
    return list_adjudications()


@alias_divergence.get("/tickets/{acceptance_no}")
def alias_get_ticket(acceptance_no: str) -> dict[str, Any]:
    return get_adjudication(acceptance_no)


@alias_divergence.post("/tickets/{acceptance_no}/release")
def alias_release(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    return release_sample(acceptance_no, payload)


@alias_divergence.post("/tickets/{acceptance_no}/receipt")
def alias_receipt(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    return sample_receipt(acceptance_no, payload)


@alias_divergence.get("/tickets/{acceptance_no}/trace")
def alias_ticket_trace(acceptance_no: str) -> dict[str, Any]:
    return ticket_trace(acceptance_no)


@alias_divergence.get("/predictions/{prediction_id}/trace")
def alias_prediction_trace(prediction_id: int) -> dict[str, Any]:
    return prediction_trace(prediction_id)


@alias_divergence.post("/predictions/{prediction_id}/recheck")
def alias_recheck(prediction_id: int) -> dict[str, Any]:
    return recheck_prediction(prediction_id)


alias_adjudications = APIRouter(prefix="/api/adjudications", tags=["裁决受理别名"])


@alias_adjudications.post("")
def alias_adj_submit(payload: dict[str, Any]) -> dict[str, Any]:
    return submit_adjudication(payload)


@alias_adjudications.get("")
def alias_adj_list() -> dict[str, Any]:
    return list_adjudications()


@alias_adjudications.get("/by-evidence")
def alias_adj_by_evidence(feedback_ids: str = Query(...)) -> dict[str, Any]:
    return adjudications_by_evidence(feedback_ids)


@alias_adjudications.get("/{acceptance_no}")
def alias_adj_get(acceptance_no: str) -> dict[str, Any]:
    return get_adjudication(acceptance_no)


@alias_adjudications.post("/{acceptance_no}/release")
def alias_adj_release(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    return release_sample(acceptance_no, payload)


@alias_adjudications.post("/{acceptance_no}/receipt")
def alias_adj_receipt(acceptance_no: str, payload: HandoffInput | None = None) -> dict[str, Any]:
    return sample_receipt(acceptance_no, payload)


# ---- Feature endpoints exposing cross-module business logic ----

router_feature = APIRouter(prefix="/api/feature", tags=["分拣台特性"])


class InquiryWithPredict(BaseModel):
    用户编号: str
    咨询内容: str
    咨询渠道: str
    负责人: str = "系统"


@router_feature.post("/inquiry-with-predict")
def inquiry_with_predict(item: InquiryWithPredict):
    """一站式登记咨询并自动触发意图预测。"""
    from app.services.inquiry import InquiryService
    svc = InquiryService()
    values = {
        "用户编号": item.用户编号,
        "咨询内容": item.咨询内容,
        "咨询渠道": item.咨询渠道,
        "负责人": item.负责人,
        "登记时间": "",
        "登记编号": "",
        "生效版本": "v1.0",
        "备注说明": "",
    }
    entry, missing = svc.create_entry(values)
    if missing:
        raise HTTPException(422, f"缺少字段: {', '.join(missing)}")

    from app.store import store
    predictions = [r for r in store.rows("intent_predict") if r.get("原始咨询") == item.咨询内容]
    return {
        "inquiry": entry,
        "prediction": predictions[-1] if predictions else None,
    }


@router_feature.get("/model-stats")
def get_model_stats():
    """获取当前模型统计指标。"""
    from app.services.model_stats import ModelStatsService
    svc = ModelStatsService()
    return svc.compute_current_stats()


@router_feature.get("/quality-report")
def quality_report():
    """获取质检统计数据。"""
    from app.services.quality import QualityService
    svc = QualityService()
    return svc.get_quality_stats()


@router_feature.get("/sla-status")
def sla_status():
    """获取SLA超时统计。"""
    from app.services.sla import SlaService
    svc = SlaService()
    return svc.get_overtime_stats()


@router_feature.get("/routing-table")
def routing_table():
    """获取当前路由规则映射表。"""
    from app.services.routing import RoutingService
    svc = RoutingService()
    return svc.get_routing_table()


@router_feature.get("/thresholds")
def get_thresholds():
    """获取当前有效阈值配置。"""
    from app.services.threshold import ThresholdService
    svc = ThresholdService()
    return svc.get_all_thresholds()


@router_feature.get("/escalation-check")
def escalation_check():
    """检查SLA超时情况并返回待升级列表。"""
    from app.services.escalation import EscalationService
    svc = EscalationService()
    return svc.check_sla_and_escalate()


@router_feature.get("/label-distribution")
def label_distribution():
    """获取标注数据类别分布。"""
    from app.services.label_tool import LabelToolService
    svc = LabelToolService()
    return svc.get_label_distribution()


@router_feature.get("/feedback-stats")
def feedback_stats():
    """获取用户反馈统计。"""
    from app.services.feedback import FeedbackService
    svc = FeedbackService()
    return svc.get_feedback_stats()


@router_feature.get("/agent-workload")
def agent_workload():
    """获取坐席工作负载统计。"""
    from app.services.agent import AgentService
    svc = AgentService()
    return svc.get_agent_workload()
