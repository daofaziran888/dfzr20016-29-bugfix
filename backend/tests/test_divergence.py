"""同文复核分歧回流与主管人工分歧办理单的端到端场景测试。

覆盖任务描述中的关键验收点：
- 同文反馈按登记反序复核后，不得用高编号旧决定覆盖新判定；
- 两条原证据各自保留 feedback/revision 身份；
- 无有效裁决时 abstain 并标明分歧证据对不上；
- 裁决受理编号、重复提交幂等、按反馈编号+确切修订核对；
- 受理 / 样本发布 / 接收回执三阶段分离，回执后裁决才进入模型；
- 裁决前预测保留当时样本快照，可回查受哪项有效裁决影响；
- 反馈 12 更正后办理单仍可核对旧修订并看到替代关系；
- P42 未确认且裁决生效后可重新建议，原记录不变；
- 旧版只保存样本文字的判断标记不可核实、不推猜反馈编号；
- 近期列表可按 8/12 反查办理单，别名路由可用。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TEXT = "换了手机号登录收不到验证码，账号一直提示登录异常"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    triage_db = tmp_path / "triage.sqlite3"
    workbench_db = tmp_path / "workbench.sqlite3"
    monkeypatch.setenv("TRIAGE_DB", str(triage_db))
    monkeypatch.setenv("WORKBENCH_DB", str(workbench_db))
    for mod in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
        del sys.modules[mod]
    from fastapi.testclient import TestClient
    from app.main import app

    tc = TestClient(app)
    tc.get("/api/triage/recent")  # 触发 schema 初始化
    yield tc
    for mod in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
        del sys.modules[mod]


def _raw_insert_feedback(db_path: Path, fid: int, text: str, **cols):
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            "INSERT INTO feedback(id,text,suggested,score,example,reviewed,text_key,"
            "origin,basis_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                fid, text, cols.get("suggested"), cols.get("score"), cols.get("example"),
                cols.get("reviewed"), text, cols.get("origin", "predict"),
                cols.get("basis_json"), cols.get("created_at", "2026-12-01 09:00:00"),
            ),
        )
        db.commit()
    finally:
        db.close()


def _seed_eight_and_twelve(client, tmp_path):
    _raw_insert_feedback(tmp_path / "triage.sqlite3", 8, TEXT,
                          created_at="2026-12-01 09:00:00")
    _raw_insert_feedback(tmp_path / "triage.sqlite3", 12, TEXT,
                         created_at="2026-12-02 09:00:00")
    r12 = client.post("/api/triage/12/review",
                      json={"label": "账户安全", "reviewer": "坐席甲"})
    assert r12.status_code == 200, r12.text
    r8 = client.post("/api/triage/8/review",
                     json={"label": "账户登录", "reviewer": "坐席乙"})
    assert r8.status_code == 200, r8.text
    return r12.json(), r8.json()


def _submit_ticket(client, rid8, rid12, ruling="账户登录", **over):
    payload = {
        "text": TEXT,
        "ruling_label": ruling,
        "supervisor": "王主管",
        "note": "按 8 和 12 的特定修订提交裁决",
        "items": [
            {"feedback_id": 8, "revision_id": rid8},
            {"feedback_id": 12, "revision_id": rid12},
        ],
    }
    payload.update(over)
    return client.post("/api/triage/adjudications", json=payload)


class TestSameTextDivergence:

    def test_reverse_order_reviews_do_not_let_high_id_win(self, client, tmp_path):
        _seed_eight_and_twelve(client, tmp_path)
        resp = client.post("/api/triage/predict", json={"text": TEXT})
        assert resp.status_code == 200
        body = resp.json()
        # 旧缺陷：编号较高的 12 的旧决定（账户安全）覆盖 8 的新判定（账户登录）。
        assert body["suggested"] is None
        assert body["state"] == "divergence_open"
        assert body["需人工复核"] is True
        group = body["divergence"]
        assert group["conflict"] is True
        assert group["evidence_mismatch"] is True
        by_feedback = {e["feedback_id"]: e for e in group["evidence"]}
        assert set(by_feedback) == {8, 12}
        assert by_feedback[12]["label"] == "账户安全"
        assert by_feedback[8]["label"] == "账户登录"
        assert by_feedback[8]["revision_id"] is not None
        assert by_feedback[12]["revision_id"] is not None
        # 最新人工判定（复核完成更晚的 8 -> 账户登录）作为信息保留，不被覆盖丢失。
        assert group["最新人工判定"] == "账户登录"

    def test_recent_lists_carry_exact_revisions(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        recent = client.get("/api/triage/recent").json()
        rows = {it["id"]: it for it in recent["items"]}
        assert rows[8]["revision"]["revision_id"] == r8["revision_id"]
        assert rows[12]["revision"]["revision_id"] == r12["revision_id"]
        assert rows[8]["revision"]["label"] == "账户登录"
        assert rows[12]["revision"]["label"] == "账户安全"
        detail8 = client.get("/api/triage/feedback/8").json()
        assert [r["revision_id"] for r in detail8["revisions"]] == [r8["revision_id"]]

    def test_unknown_label_rejected(self, client, tmp_path):
        _seed_eight_and_twelve(client, tmp_path)
        resp = client.post("/api/triage/8/review", json={"label": "不存在的主题"})
        assert resp.status_code == 422


class TestAdjudicationTicket:

    def test_submit_returns_acceptance_and_verifies_revisions(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        resp = _submit_ticket(client, r8["revision_id"], r12["revision_id"])
        assert resp.status_code == 200, resp.text
        ticket = resp.json()
        no = ticket["acceptance_no"]
        assert no and no.startswith("ADJ-")
        assert ticket["受理编号"] == no
        assert ticket["status"] == "accepted"
        assert ticket["verification"]["aligned"] is True
        ids = {(i["feedback_id"], i["revision_id"]) for i in ticket["items"]}
        assert (8, r8["revision_id"]) in ids
        assert (12, r12["revision_id"]) in ids

        fetched = client.get(f"/api/triage/adjudications/{no}").json()
        assert fetched["verification"]["证据核对"] == "一致"
        by_evidence = client.get(
            "/api/triage/adjudications/by-evidence?feedback_ids=8,12"
        ).json()
        assert by_evidence["total"] == 1
        assert by_evidence["items"][0]["acceptance_no"] == no

    def test_same_adjudication_repeated_submits_once(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        first = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()
        second = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()
        assert second["duplicate"] is True
        assert second["acceptance_no"] == first["acceptance_no"]
        listing = client.get("/api/triage/adjudications").json()
        assert listing["total"] == 1
        assert listing["items"][0]["repeat_count"] >= 1

        # 带相同幂等键但内容不同的重复也回到同一单
        payload = {"text": TEXT, "ruling_label": "账户登录",
                   "items": [{"feedback_id": 8, "revision_id": r8["revision_id"]},
                             {"feedback_id": 12, "revision_id": r12["revision_id"]}],
                   "idempotency_key": "KEY-1"}
        a = client.post("/api/triage/adjudications", json=payload).json()
        b = client.post("/api/triage/adjudications", json=payload).json()
        assert a["acceptance_no"] == b["acceptance_no"]
        assert b["duplicate"] is True

    def test_mismatched_evidence_rejected(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        # 把 8 的修订挂到 12 上提交 -> 修订不属于该反馈
        bad = _submit_ticket(client, r12["revision_id"], r12["revision_id"])
        assert bad.status_code == 422
        # 引用不存在的修订
        bad2 = _submit_ticket(client, 99999, r12["revision_id"])
        assert bad2.status_code == 422

    def test_correction_on_12_keeps_ticket_verifiable_with_supersession(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        no = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()["acceptance_no"]
        corr = client.post("/api/triage/12/correction", json={
            "label": "账户登录", "reviewer": "更正员", "note": "反馈12收到更正"})
        assert corr.status_code == 200, corr.text
        new_rid = corr.json()["revision_id"]
        assert new_rid != r12["revision_id"]

        ticket = client.get(f"/api/triage/adjudications/{no}").json()
        item12 = next(i for i in ticket["items"] if i["feedback_id"] == 12)
        assert item12["revision_id"] == r12["revision_id"]  # 仍核对参与裁决的特定修订
        assert item12["aligned"] is True
        assert item12["is_current_revision"] is False
        assert item12["superseded_by"] == new_rid
        assert any("替代" in issue for issue in item12["issues"])

    def test_alias_routes_work(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        no = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()["acceptance_no"]
        assert client.get(f"/api/divergence/tickets/{no}").json()["acceptance_no"] == no
        assert client.get(f"/api/adjudications/{no}").json()["acceptance_no"] == no
        assert client.get("/api/divergence/groups").json()["total"] >= 1


class TestStagesAndModelInfluence:

    def test_acceptance_release_receipt_separated_and_ruling_takes_effect(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        no = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()["acceptance_no"]

        # 受理后、回执前：同文预测是在途判断，不受裁决影响
        window = client.post("/api/triage/predict", json={"text": TEXT}).json()
        assert window["suggested"] is None
        assert window["resolution"] == "divergence_unresolved"
        assert window["state"] == "ruling_pending"
        assert window["state_label"] == "裁决受理中·在途判断"
        assert window["judgment"]["effective_adjudications"] == []
        assert no in window["judgment"]["pending_adjudications"]
        window_id = window["id"]

        # 只有受理没有回执时，裁决不能作为依据
        another = client.post("/api/triage/predict", json={"text": TEXT}).json()
        assert another["suggested"] is None
        assert another["state"] == "ruling_pending"

        rel = client.post(f"/api/triage/adjudications/{no}/release", json={"actor": "发布岗"})
        assert rel.status_code == 200 and rel.json()["status"] == "released"
        rcp = client.post(f"/api/triage/adjudications/{no}/receipt",
                          json={"receipt_no": "RCV-1", "actor": "样本接收"})
        assert rcp.status_code == 200
        effective = rcp.json()
        assert effective["status"] == "effective"
        assert effective["sample_receipt_no"] == "RCV-1"
        # 回执重复登记只生效一次
        again = client.post(f"/api/triage/adjudications/{no}/sample-receipt", json={}).json()
        assert again["duplicate"] is True

        after = client.post("/api/triage/predict", json={"text": TEXT}).json()
        assert after["suggested"] == "账户登录"
        assert after["state"] == "adjudication_effective"
        assert no in after["judgment"]["effective_adjudications"]
        assert after["basis"]["authority"]["acceptance_no"] == no

        # 窗口预测的回查：证明它没受到该有效裁决影响，且能看到 12 的更正时间线
        client.post("/api/triage/12/correction", json={"label": "账户登录"})
        trace = client.get(f"/api/triage/predictions/{window_id}/trace").json()
        assert trace["influenced_by"] == []
        assert no in trace["pending_adjudications_at_prediction"]
        assert any(e["feedback_id"] == 12 and e["after_prediction"] for e in trace["timeline"])
        impact = client.get(f"/api/triage/adjudications/{no}/trace").json()
        assert any(p["prediction_id"] == after["id"] for p in impact["affected_predictions"])

    def test_p42_saved_sample_remains_and_recheck_uses_effective_ruling(self, client, tmp_path):
        r12, r8 = _seed_eight_and_twelve(client, tmp_path)
        no = _submit_ticket(client, r8["revision_id"], r12["revision_id"]).json()["acceptance_no"]

        # P42：得分已出、客服未确认，且保存于裁决生效前（带当时依据快照）
        old_basis = {
            "version": 2, "text_key": TEXT, "resolution": "divergence_unresolved",
            "samples": [{"source": "builtin", "label": "账户登录", "text": "旧样本"}],
            "effective_adjudications": [], "current_adjudication": None,
            "pending_adjudications": [no],
        }
        _raw_insert_feedback(
            tmp_path / "triage.sqlite3", 42, TEXT, suggested=None, score=0.81,
            example="裁决前实际命中的旧样本文字", origin="predict",
            basis_json=json.dumps(old_basis, ensure_ascii=False),
            created_at="2026-12-03 10:00:00",
        )
        p42 = client.get("/api/triage/predictions/42").json()
        assert p42["code"] == "P42"
        assert p42["reviewed"] is None
        # 裁决尚未回执生效时还不算“落后于有效裁决”
        assert p42["stale"] is False

        # 样本交接恰好收到裁决
        client.post(f"/api/triage/adjudications/{no}/receipt", json={"receipt_no": "RCV-P42"})

        # 生效后再看 P42：它的依据快照里没有有效裁决，被标记为旧预测
        p42_after = client.get("/api/triage/predictions/42").json()
        assert p42_after["stale"] is True

        recheck = client.post("/api/triage/predictions/42/recheck").json()
        assert recheck["recheck"]["suggested"] == "账户登录"
        assert recheck["recheck"]["effective_adjudications"] == [no]
        # 原 P42 的分数与当时样本不被改写
        assert recheck["original"]["score"] == 0.81
        assert recheck["original"]["example"] == "裁决前实际命中的旧样本文字"
        unchanged = client.get("/api/triage/predictions/42").json()
        assert unchanged["score"] == 0.81
        assert unchanged["example"] == "裁决前实际命中的旧样本文字"

    def test_legacy_text_only_judgment_marked_unverifiable(self, client, tmp_path):
        _raw_insert_feedback(
            tmp_path / "triage.sqlite3", 77, "一条只有样本文字的旧判断",
            suggested="账户安全", score=0.5, example="某条旧样本文字", reviewed="账户安全",
            origin="legacy_text_only", basis_json=None, created_at="2026-11-01 00:00:00",
        )
        detail = client.get("/api/triage/feedback/77").json()
        assert detail["origin"] == "legacy_text_only"
        assert detail["provenance_verifiable"] is False
        assert detail["revision"] is None
        recent = client.get("/api/triage/recent").json()
        row77 = next(i for i in recent["items"] if i["id"] == 77)
        assert row77["origin"] == "legacy_text_only"
        assert row77["revision"] is None
        # 旧记录没有修订身份，系统不得为它伪造 feedback/revision 关联。
        assert detail["revisions"] == []
        # 带旧版文字结论的语料进入分类/重新建议时不得崩溃（sqlite Row 无 .get）。
        pred = client.post("/api/triage/predict", json={"text": "一条只有样本文字的旧判断"})
        assert pred.status_code == 200, pred.text
        recheck = client.post("/api/triage/predictions/77/recheck")
        assert recheck.status_code == 200, recheck.text
        legacy_sample = [
            s for s in pred.json()["basis"]["samples"]
            if s["source"] == "legacy_text_only" and s["text"] == "一条只有样本文字的旧判断"
        ]
        assert legacy_sample and legacy_sample[0]["verifiable"] is False
        assert legacy_sample[0]["revision_id"] is None


class TestServiceLevel:

    def test_direct_service_flow(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TRIAGE_DB", str(tmp_path / "svc.sqlite3"))
        for mod in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
            del sys.modules[mod]
        from app.triage_domain import triage

        with triage.session() as db:
            db.execute(
                "INSERT INTO feedback(id,text,text_key,origin,created_at) VALUES(8,?,?, 'predict','t')",
                ("同文", "同文"),
            )
            db.execute(
                "INSERT INTO feedback(id,text,text_key,origin,created_at) VALUES(12,?,?, 'predict','t')",
                ("同文", "同文"),
            )
        r12 = triage.review(12, "账户安全", reviewer="甲")
        r8 = triage.review(8, "账户登录", reviewer="乙")
        before = triage.predict("同文")
        assert before["suggested"] is None
        assert before["resolution"] == "divergence_unresolved"
        ticket, dup = triage.submit_adjudication({
            "text": "同文", "ruling_label": "账户登录",
            "items": [{"feedback_id": 8, "revision_id": r8["revision_id"]},
                      {"feedback_id": 12, "revision_id": r12["revision_id"]}],
        })
        assert dup is False
        again, dup2 = triage.submit_adjudication({
            "text": "同文", "ruling_label": "账户登录",
            "items": [{"feedback_id": 8, "revision_id": r8["revision_id"]},
                      {"feedback_id": 12, "revision_id": r12["revision_id"]}],
        })
        assert dup2 is True and again["acceptance_no"] == ticket["acceptance_no"]
        triage.record_handoff(ticket["acceptance_no"], "receipt", receipt_no="R1")
        after = triage.predict("同文")
        assert after["suggested"] == "账户登录"
        assert after["state"] == "adjudication_effective"
