"""同文复核分歧与主管人工裁决的领域服务。

分拣台的每条反馈（triage.feedback）都是一条带稳定身份的证据；同文反馈即使文本
完全相同，也各自保留 feedback id 与每次复核产生的修订（feedback_revision）。

回流规则：
- 同文存在两个及以上不同的已确认结论、且没有当前有效裁决时，分类器不得按编号
  （id 大小）静默选一个主题改派，而是 abstain 并返回分歧证据与核对标记；
- 主管提交「人工分歧办理单」（裁决）立即得到受理编号，重复提交按内容幂等只生效一次；
- 裁决受理 / 样本发布 / 样本接收回执是三个分开的阶段，只有收到模型样本接收回执后
  裁决才成为「当前有效裁决」，作为后续同文判断的依据；
- 每次预测保存当时实际使用的样本与裁决影响快照（basis_json），裁决前保存的预测
  永远可以回查当时的样本；旧版只保存样本文字的记录标记为来历不可核实，不反推反馈编号。
"""
from __future__ import annotations

from contextlib import contextmanager
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterator


# 与分拣台内置类别保持一致；复核与裁决主题只能取自这些已知主题或证据已有的结论。
BUILTIN_SAMPLES: dict[str, list[str]] = {
    "播放体验": [
        "视频播放时画面卡顿没有声音",
        "暂停后重新播放音频会断断续续",
        "调整播放速度以后字幕不同步",
        "播放器一直缓冲，进度条无法拖动",
    ],
    "账户登录": [
        "换了手机号以后登录收不到验证码",
        "账户登录提示验证码过期",
        "找回密码后账号无法登录",
        "登录页面验证身份后又跳回登录页",
    ],
    "内容检索": [
        "搜索关键词没有对应结果",
        "搜索结果翻页后重复出现",
        "筛选日期以后找不到文章",
        "检索内容时建议词和标题不匹配",
    ],
    "支付退款": [
        "支付完成但订单显示未付款",
        "申请退款后一直处理中",
        "退款金额与实际支付不一致",
        "信用卡已经扣款但交易失败",
    ],
    "账户安全": [
        "账号疑似被盗异地登录提醒",
        "修改密码后绑定的设备全部掉线",
        "人脸识别认证通过后提示版本过低",
        "短信验证码被拦截仍未登录成功",
    ],
}

# 裁决阶段码 -> 中文状态
TICKET_STAGE_LABELS = {
    "accepted": "已受理",
    "released": "样本已发布",
    "effective": "裁决已生效（样本已接收）",
    "superseded": "已被新裁决替代",
    "invalid": "证据对不上·未生效",
}

PREDICTION_STATE_LABELS = {
    "adjudication_effective": "新裁决已进入模型",
    "ruling_pending": "裁决受理中·在途判断",
    "divergence_open": "同文分歧·待主管裁决",
    "tfidf": "相似度判断",
    "low_confidence": "低置信度·待人工复核",
}


class TriageError(Exception):
    """领域校验错误，status_code 对应 HTTP 状态。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def db_path() -> Path:
    return Path(os.environ.get("TRIAGE_DB", "runtime/triage.sqlite3"))


def now_text() -> str:
    # 微秒精度：同一秒内连续发生的预测与更正也要能在时间线里排出先后。
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


def display_time(value: str | None) -> str:
    """把存储时间（可能带微秒）渲染成秒级可读时间。"""
    if not value:
        return ""
    return str(value)[:19].replace("T", " ")


def normalize_text(text: str | None) -> str:
    """同文判定使用的键：去首尾空白并折叠内部空白。"""
    return re.sub(r"\s+", " ", str(text or "").strip())


def _tokens(text: str) -> Counter:
    chunks = re.findall(r"[㐀-鿿]+|[a-z0-9]+", text.lower())
    tokens: Counter = Counter()
    for chunk in chunks:
        if chunk.isascii() or len(chunk) == 1:
            tokens[chunk] += 1
        else:
            for i in range(len(chunk) - 1):
                tokens[chunk[i : i + 2]] += 1
    return tokens


def _tfidf_vector(counts: Counter, doc_count: int, freq: Counter) -> dict[str, float]:
    from math import log

    return {
        t: (1 + log(n)) * (1 + log((1 + doc_count) / (1 + freq[t])))
        for t, n in counts.items()
    }


def rank_examples(
    text: str, examples: list[tuple[str, str, dict[str, Any]]]
) -> list[tuple[str, tuple[float, str, dict[str, Any]]]]:
    """对带身份的样本做 TF-IDF 余弦排序，每个标签只保留最相似的样本。"""
    from math import sqrt

    documents = [_tokens(sample) for _, sample, _prov in examples]
    frequency: Counter = Counter()
    for doc in documents:
        frequency.update(doc)
    doc_count = len(documents)
    query = _tfidf_vector(_tokens(text), doc_count, frequency)
    query_norm = sqrt(sum(v * v for v in query.values()))
    scores: dict[str, tuple[float, str, dict[str, Any]]] = {}
    for (label, sample, prov), counts in zip(examples, documents):
        vec = _tfidf_vector(counts, doc_count, frequency)
        denom = query_norm * sqrt(sum(v * v for v in vec.values()))
        sim = sum(v * vec.get(t, 0) for t, v in query.items()) / denom if denom else 0.0
        if label not in scores or sim > scores[label][0]:
            scores[label] = (sim, sample, prov)
    return sorted(scores.items(), key=lambda kv: kv[1][0], reverse=True)


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class TriageService:
    """分拣台同文分歧 / 裁决 / 回流的全部领域逻辑。"""

    # ---------- 存储与 schema ----------

    def connect(self) -> sqlite3.Connection:
        path = db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path, timeout=10)
        db.row_factory = sqlite3.Row
        self._init_schema(db)
        return db

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        db = self.connect()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init_schema(self, db: sqlite3.Connection) -> None:
        # 旧版 feedback 表只有 (id,text,suggested,score,example,reviewed)，
        # 先按旧形状建表，再用 ALTER 补齐身份与快照列，保证旧库可升级。
        db.execute(
            "CREATE TABLE IF NOT EXISTS feedback ("
            "id INTEGER PRIMARY KEY, text TEXT NOT NULL, suggested TEXT, "
            "score REAL, example TEXT, reviewed TEXT)"
        )
        existing = {r["name"] for r in db.execute("PRAGMA table_info(feedback)")}
        for column, ddl in (
            ("text_key", "TEXT"),
            ("origin", "TEXT"),
            ("basis_json", "TEXT"),
            ("created_at", "TEXT"),
        ):
            if column not in existing:
                db.execute(f"ALTER TABLE feedback ADD COLUMN {column} {ddl}")

        db.execute(
            "CREATE TABLE IF NOT EXISTS feedback_revision ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, feedback_id INTEGER NOT NULL, "
            "revision_no INTEGER NOT NULL, label TEXT NOT NULL, reviewer TEXT DEFAULT '', "
            "note TEXT DEFAULT '', kind TEXT NOT NULL DEFAULT 'review', "
            "created_at TEXT NOT NULL, UNIQUE(feedback_id, revision_no))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS adjudication ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, acceptance_no TEXT UNIQUE NOT NULL, "
            "content_hash TEXT UNIQUE NOT NULL, idempotency_key TEXT, "
            "group_key TEXT NOT NULL, text TEXT NOT NULL, ruling_label TEXT NOT NULL, "
            "supervisor TEXT DEFAULT '', note TEXT DEFAULT '', "
            "status TEXT NOT NULL DEFAULT 'accepted', evidence_aligned INTEGER NOT NULL DEFAULT 1, "
            "created_at TEXT NOT NULL, submitted_at TEXT NOT NULL, "
            "released_at TEXT, received_at TEXT, effective_at TEXT, "
            "release_receipt_no TEXT, sample_receipt_no TEXT, "
            "repeat_count INTEGER NOT NULL DEFAULT 0, last_repeat_at TEXT, payload_json TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS adjudication_item ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, acceptance_no TEXT NOT NULL, "
            "feedback_id INTEGER NOT NULL, revision_id INTEGER NOT NULL, "
            "revision_no INTEGER, label TEXT NOT NULL, reviewer TEXT DEFAULT '', "
            "text_snapshot TEXT, created_at TEXT NOT NULL, "
            "UNIQUE(acceptance_no, feedback_id, revision_id))"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS handoff_event ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, acceptance_no TEXT NOT NULL, "
            "stage TEXT NOT NULL, receipt_no TEXT, actor TEXT DEFAULT '', "
            "note TEXT DEFAULT '', created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS prediction_recheck ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, prediction_id INTEGER NOT NULL, "
            "suggested TEXT, score REAL, basis_json TEXT, created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS audit_event ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ref TEXT DEFAULT '', "
            "actor TEXT DEFAULT '', detail_json TEXT, created_at TEXT NOT NULL)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_revision_feedback "
            "ON feedback_revision(feedback_id)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_adjudication_key "
            "ON adjudication(group_key, status)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_item_ticket ON adjudication_item(acceptance_no)"
        )
        db.commit()
        self._backfill_keys(db)

    @staticmethod
    def _backfill_keys(db: sqlite3.Connection) -> None:
        for row in db.execute("SELECT id, text, text_key FROM feedback").fetchall():
            key = normalize_text(row["text"])
            if row["text_key"] != key:
                db.execute(
                    "UPDATE feedback SET text_key=? WHERE id=?", (key, row["id"])
                )
        db.commit()

    def _audit(
        self,
        db: sqlite3.Connection,
        kind: str,
        ref: str = "",
        actor: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        db.execute(
            "INSERT INTO audit_event(kind, ref, actor, detail_json, created_at) "
            "VALUES(?,?,?,?,?)",
            (kind, ref, actor, json.dumps(detail or {}, ensure_ascii=False), now_text()),
        )

    # ---------- 证据与修订 ----------

    def _latest_revision(self, db: sqlite3.Connection, feedback_id: int) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM feedback_revision WHERE feedback_id=? ORDER BY id DESC LIMIT 1",
            (feedback_id,),
        ).fetchone()

    def _revision_view(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "revision_id": row["id"],
            "id": row["id"],
            "feedback_id": row["feedback_id"],
            "revision_no": row["revision_no"],
            "label": row["label"],
            "人工判定": row["label"],
            "reviewer": row["reviewer"] or "",
            "复核人": row["reviewer"] or "",
            "note": row["note"] or "",
            "kind": row["kind"],
            "created_at": row["created_at"],
            "修订时间": row["created_at"],
        }

    def feedback_detail(self, feedback_id: int) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.execute(
                "SELECT * FROM feedback WHERE id=?", (feedback_id,)
            ).fetchone()
            if row is None:
                return None
            return self._row_view(db, row, full=True)

    def review(
        self,
        feedback_id: int,
        label: str,
        reviewer: str = "",
        note: str = "",
        kind: str = "review",
    ) -> dict[str, Any]:
        """保存一次人工判定：追加一条不可变修订，并把当前结论同步到 feedback.reviewed。"""
        label = str(label or "").strip()
        if not label:
            raise TriageError("请选择确认的主题", 422)
        if label not in BUILTIN_SAMPLES:
            raise TriageError(f"未知主题：{label}", 422)
        with self.session() as db:
            row = db.execute("SELECT * FROM feedback WHERE id=?", (feedback_id,)).fetchone()
            if row is None:
                raise TriageError("反馈不存在", 404)
            now = now_text()
            rev_no = db.execute(
                "SELECT COALESCE(MAX(revision_no), 0) + 1 FROM feedback_revision "
                "WHERE feedback_id=?",
                (feedback_id,),
            ).fetchone()[0]
            cur = db.execute(
                "INSERT INTO feedback_revision"
                "(feedback_id, revision_no, label, reviewer, note, kind, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (feedback_id, rev_no, label, reviewer or "", note or "", kind, now),
            )
            revision_id = cur.lastrowid
            db.execute(
                "UPDATE feedback SET reviewed=?, text_key=?,"
                " origin=COALESCE(origin, 'predict') WHERE id=?",
                (label, normalize_text(row["text"]), feedback_id),
            )
            self._audit(
                db,
                "feedback_review",
                ref=f"feedback:{feedback_id}",
                actor=reviewer or "",
                detail={"feedback_id": feedback_id, "revision_id": revision_id,
                        "revision_no": rev_no, "label": label, "kind": kind},
            )
            view = self._row_view(db, db.execute(
                "SELECT * FROM feedback WHERE id=?", (feedback_id,)
            ).fetchone(), full=True)
            return {
                "ok": True,
                "id": feedback_id,
                "feedback_id": feedback_id,
                "reviewed": label,
                "label": label,
                "revision_id": revision_id,
                "revision_no": rev_no,
                "revision": view.get("revision"),
                "feedback": view,
                "message": f"复核已保存（修订 #{revision_id}），后续判断将按证据身份回流",
            }

    def correct_feedback(
        self,
        feedback_id: int,
        label: str | None = None,
        text: str | None = None,
        reviewer: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """反馈更正：可更正判定主题或原文；总是追加新修订，旧修订保留可核对。"""
        with self.session() as db:
            row = db.execute("SELECT * FROM feedback WHERE id=?", (feedback_id,)).fetchone()
            if row is None:
                raise TriageError("反馈不存在", 404)
            new_text = normalize_text(text) if text is not None else normalize_text(row["text"])
            if len(new_text) < 2:
                raise TriageError("更正后的原文至少两个字符", 422)
            current_label = row["reviewed"] or ""
            new_label = str(label).strip() if label is not None else current_label
            if not new_label:
                raise TriageError("更正需要给出有效的判定主题", 422)
            if new_label not in BUILTIN_SAMPLES:
                raise TriageError(f"未知主题：{new_label}", 422)
            now = now_text()
            rev_no = db.execute(
                "SELECT COALESCE(MAX(revision_no), 0) + 1 FROM feedback_revision "
                "WHERE feedback_id=?",
                (feedback_id,),
            ).fetchone()[0]
            cur = db.execute(
                "INSERT INTO feedback_revision"
                "(feedback_id, revision_no, label, reviewer, note, kind, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (feedback_id, rev_no, new_label, reviewer or "", note or "反馈更正",
                 "correction", now),
            )
            revision_id = cur.lastrowid
            db.execute(
                "UPDATE feedback SET text=?, text_key=?, reviewed=?, "
                "origin=COALESCE(origin, 'predict') WHERE id=?",
                (new_text, new_text, new_label, feedback_id),
            )
            self._audit(
                db,
                "feedback_correction",
                ref=f"feedback:{feedback_id}",
                actor=reviewer or "",
                detail={"feedback_id": feedback_id, "revision_id": revision_id,
                        "revision_no": rev_no, "label": new_label,
                        "text_changed": normalize_text(row["text"]) != new_text},
            )
            view = self._row_view(db, db.execute(
                "SELECT * FROM feedback WHERE id=?", (feedback_id,)
            ).fetchone(), full=True)
            return {
                "ok": True,
                "id": feedback_id,
                "feedback_id": feedback_id,
                "corrected": True,
                "reviewed": new_label,
                "revision_id": revision_id,
                "revision_no": rev_no,
                "revision": view.get("revision"),
                "feedback": view,
                "message": f"反馈 {feedback_id} 的更正已保存为修订 #{revision_id}，"
                           "裁决单引用的旧修订仍可核对",
            }

    # ---------- 分歧分组 ----------

    def _group_evidence(self, db: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
        """同一 text_key 下每条反馈当前生效的那条修订（保留反馈身份）。"""
        evidence: list[dict[str, Any]] = []
        rows = db.execute(
            "SELECT * FROM feedback WHERE text_key=? ORDER BY id", (key,)
        ).fetchall()
        for f in rows:
            rev = self._latest_revision(db, f["id"])
            if rev is not None:
                view = self._revision_view(rev)
                view.update({
                    "text": f["text"],
                    "text_key": key,
                    "origin": f["origin"] or "predict",
                    "legacy": False,
                })
                evidence.append(view)
            elif f["reviewed"]:
                # 旧版只在 feedback.reviewed 保存了判样文字，没有修订身份：
                # 标明旧来历不可核实，不据文本反推任何反馈/修订编号。
                evidence.append({
                    "revision_id": None,
                    "id": None,
                    "feedback_id": f["id"],
                    "revision_no": None,
                    "label": f["reviewed"],
                    "人工判定": f["reviewed"],
                    "reviewer": "",
                    "复核人": "",
                    "note": "旧版仅保存判样文字，修订来历不可核实",
                    "kind": "legacy",
                    "created_at": f["created_at"] or "",
                    "修订时间": f["created_at"] or "",
                    "text": f["text"],
                    "text_key": key,
                    "origin": "legacy_text_only",
                    "legacy": True,
                    "verifiable": False,
                })
        return evidence

    def _group_for_key(self, db: sqlite3.Connection, key: str) -> dict[str, Any] | None:
        evidence = self._group_evidence(db, key)
        confirmed = [e for e in evidence if e.get("label")]
        labels = sorted({e["label"] for e in confirmed})
        conflict = len({e["feedback_id"] for e in confirmed}) >= 2 and len(labels) >= 2
        tickets = self._tickets_for_key(db, key)
        current = next((t for t in tickets if t["status"] == "effective"), None)
        pending = [t for t in tickets if t["status"] in ("accepted", "released")]
        if not evidence and not tickets:
            return None
        aligned = all(e.get("verifiable", True) for e in evidence if e["revision_id"])
        return {
            "group_key": key,
            "key": key,
            "text": evidence[0]["text"] if evidence else (tickets[0]["text"] if tickets else key),
            "evidence": evidence,
            "证据": evidence,
            "labels": labels,
            "分歧标签": labels,
            "conflict": conflict,
            "has_divergence": conflict,
            "evidence_aligned": aligned,
            "aligned": aligned,
            # 两条同文证据给出的结论不一致，即“所用分歧证据对不上”。
            "mismatch": conflict,
            "evidence_mismatch": conflict,
            "最新人工判定": self._latest_human_label(evidence),
            "current_adjudication": current,
            "current_adjudication_no": current["acceptance_no"] if current else None,
            "pending_adjudications": [t["acceptance_no"] for t in pending],
            "tickets": tickets,
        }

    @staticmethod
    def _latest_human_label(evidence: list[dict[str, Any]]) -> str | None:
        dated = [e for e in evidence if e.get("created_at")]
        if not dated:
            return None
        return max(dated, key=lambda e: (e["created_at"], e.get("revision_id") or 0)).get("label")

    def list_divergences(self) -> list[dict[str, Any]]:
        with self.session() as db:
            keys = [
                r["text_key"]
                for r in db.execute(
                    "SELECT DISTINCT text_key FROM feedback WHERE text_key IS NOT NULL"
                ).fetchall()
            ]
            keys += [
                r["group_key"]
                for r in db.execute(
                    "SELECT DISTINCT group_key FROM adjudication"
                ).fetchall()
            ]
            groups = []
            for key in dict.fromkeys(keys):
                group = self._group_for_key(db, key)
                if group and (group["conflict"] or group["tickets"]):
                    groups.append(group)
            groups.sort(key=lambda g: (not g["conflict"], g["text"]))
            return groups

    def divergence_detail(self, key: str) -> dict[str, Any] | None:
        key = normalize_text(key)
        with self.session() as db:
            return self._group_for_key(db, key)

    # ---------- 裁决办理单 ----------

    def _tickets_for_key(self, db: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM adjudication WHERE group_key=? ORDER BY id DESC", (key,)
        ).fetchall()
        return [self._ticket_view(db, r) for r in rows]

    def list_adjudications(self) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.execute("SELECT * FROM adjudication ORDER BY id DESC").fetchall()
            return [self._ticket_view(db, r) for r in rows]

    def get_adjudication(self, acceptance_no: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.execute(
                "SELECT * FROM adjudication WHERE acceptance_no=?", (acceptance_no,)
            ).fetchone()
            return self._ticket_view(db, row) if row else None

    def _verify_items(self, db: sqlite3.Connection, ticket: sqlite3.Row) -> list[dict[str, Any]]:
        items = db.execute(
            "SELECT * FROM adjudication_item WHERE acceptance_no=? ORDER BY id",
            (ticket["acceptance_no"],),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for it in items:
            feedback = db.execute(
                "SELECT * FROM feedback WHERE id=?", (it["feedback_id"],)
            ).fetchone()
            revision = db.execute(
                "SELECT * FROM feedback_revision WHERE id=?", (it["revision_id"],)
            ).fetchone()
            current_rev = None
            superseded_by = None
            is_current = False
            if feedback is not None:
                current_rev = self._latest_revision(db, feedback["id"])
                if revision is not None and current_rev is not None:
                    is_current = revision["id"] == current_rev["id"]
                    if not is_current:
                        superseded_by = current_rev["id"]
            feedback_exists = feedback is not None
            revision_exists = revision is not None
            belongs = revision is not None and revision["feedback_id"] == it["feedback_id"]
            label_matches = revision is not None and revision["label"] == it["label"]
            snapshot_key = normalize_text(it["text_snapshot"])
            group_matches = snapshot_key == ticket["group_key"]
            text_now_matches = (
                feedback is not None and normalize_text(feedback["text"]) == ticket["group_key"]
            )
            identity_ok = feedback_exists and revision_exists and belongs and label_matches and group_matches
            issues: list[str] = []
            if not feedback_exists:
                issues.append(f"反馈 {it['feedback_id']} 不存在")
            if not revision_exists:
                issues.append(f"修订 #{it['revision_id']} 不存在")
            elif not belongs:
                issues.append(f"修订 #{it['revision_id']} 不属于反馈 {it['feedback_id']}")
            if revision_exists and not label_matches:
                issues.append("修订标签与裁决引用的标签不一致")
            if not group_matches:
                issues.append("引用原文与分歧文本对不上")
            if revision_exists and not is_current:
                issues.append(
                    f"该修订已被反馈 {it['feedback_id']} 的更新修订 #{superseded_by} 替代（历史修订仍可核对）"
                )
            if feedback_exists and not text_now_matches:
                issues.append("反馈原文之后发生过更正，当前文本与裁决时不同")
            result.append({
                "feedback_id": it["feedback_id"],
                "反馈编号": it["feedback_id"],
                "revision_id": it["revision_id"],
                "修订编号": it["revision_id"],
                "revision_no": it["revision_no"],
                "label": it["label"],
                "裁决引用主题": it["label"],
                "reviewer": it["reviewer"] or "",
                "text_snapshot": it["text_snapshot"],
                "feedback_exists": feedback_exists,
                "revision_exists": revision_exists,
                "belongs": belongs,
                "label_matches": label_matches,
                "group_matches": group_matches,
                "text_now_matches": text_now_matches,
                "is_current_revision": is_current,
                "superseded_by": superseded_by,
                "aligned": identity_ok,
                "issues": issues,
                "核对结果": "一致" if identity_ok else "对不上",
            })
        return result

    def _ticket_view(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        ticket = dict(row)
        ticket["受理编号"] = row["acceptance_no"]
        ticket["status_label"] = TICKET_STAGE_LABELS.get(row["status"], row["status"])
        ticket["裁决主题"] = row["ruling_label"]
        ticket["主管"] = row["supervisor"]
        items = self._verify_items(db, row)
        aligned = bool(items) and all(i["aligned"] for i in items)
        ticket["items"] = items
        ticket["参与修订"] = [
            {
                "feedback_id": i["feedback_id"],
                "revision_id": i["revision_id"],
                "revision_no": i["revision_no"],
                "label": i["label"],
                "is_current_revision": i["is_current_revision"],
            }
            for i in items
        ]
        ticket["verification"] = {
            "aligned": aligned,
            "证据核对": "一致" if aligned else "对不上",
            "checked_at": now_text(),
            "issues": [issue for i in items for issue in i["issues"]],
            "item_count": len(items),
        }
        ticket["证据核对"] = ticket["verification"]["证据核对"]
        events = db.execute(
            "SELECT * FROM handoff_event WHERE acceptance_no=? ORDER BY id",
            (row["acceptance_no"],),
        ).fetchall()
        ticket["handoffs"] = [dict(e) for e in events]
        ticket["样本交接"] = [dict(e) for e in events]
        try:
            ticket["payload"] = json.loads(row["payload_json"]) if row["payload_json"] else None
        except json.JSONDecodeError:
            ticket["payload"] = None
        return ticket

    @staticmethod
    def _extract_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
        raw_items = (
            payload.get("items")
            or payload.get("参与修订")
            or payload.get("evidence")
            or payload.get("revisions")
            or []
        )
        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            fid = raw.get("feedback_id", raw.get("反馈编号", raw.get("feedback")))
            rid = raw.get("revision_id", raw.get("修订编号", raw.get("revision")))
            rno = raw.get("revision_no", raw.get("修订序号"))
            items.append({"feedback_id": fid, "revision_id": rid, "revision_no": rno})
        return items

    def submit_adjudication(self, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """提交裁决办理单。返回 (ticket, duplicate)；同一裁决重复提交只生效一次。"""
        text = payload.get("text") or payload.get("原文") or payload.get("咨询内容")
        group_key = normalize_text(text) if text else normalize_text(
            payload.get("group_key") or payload.get("分歧键") or ""
        )
        ruling_label = str(
            payload.get("ruling_label")
            or payload.get("裁决主题")
            or payload.get("label")
            or payload.get("主题")
            or ""
        ).strip()
        supervisor = str(payload.get("supervisor") or payload.get("主管") or "主管").strip()
        note = str(payload.get("note") or payload.get("备注") or "").strip()
        idem_key = payload.get("idempotency_key") or payload.get("幂等键")
        idem_key = str(idem_key).strip() if idem_key else None

        if len(group_key) < 2:
            raise TriageError("裁决必须指定同文原文或分歧键", 422)
        if not ruling_label:
            raise TriageError("裁决必须给出当前有效的裁决主题", 422)
        if ruling_label not in BUILTIN_SAMPLES:
            raise TriageError(f"裁决主题未知：{ruling_label}", 422)

        requested = self._extract_items(payload)
        with self.session() as db:
            # 未显式给修订时，取该分歧组每条反馈的当前修订（办理单表单通常会显式带）。
            if not requested:
                group = self._group_for_key(db, group_key)
                if group:
                    requested = [
                        {"feedback_id": e["feedback_id"], "revision_id": e["revision_id"],
                         "revision_no": e.get("revision_no")}
                        for e in group["evidence"] if e.get("revision_id")
                    ]
            if not requested:
                raise TriageError(
                    "裁决必须按反馈编号和参与裁决的修订提交（缺少 items）", 422
                )

            resolved: list[dict[str, Any]] = []
            canonical: list[tuple[int, int]] = []
            for item in requested:
                fid = int(item["feedback_id"]) if item.get("feedback_id") is not None else None
                rid = item.get("revision_id")
                rno = item.get("revision_no")
                if rid is None and rno is not None:
                    rev_row = db.execute(
                        "SELECT id FROM feedback_revision WHERE feedback_id=? AND revision_no=?",
                        (fid, int(rno)),
                    ).fetchone()
                    rid = rev_row["id"] if rev_row else None
                if fid is None or rid is None:
                    raise TriageError("裁决条目必须包含 feedback_id 与 revision_id", 422)
                feedback = db.execute(
                    "SELECT * FROM feedback WHERE id=?", (fid,)
                ).fetchone()
                revision = db.execute(
                    "SELECT * FROM feedback_revision WHERE id=?", (rid,)
                ).fetchone()
                if feedback is None:
                    raise TriageError(f"反馈 {fid} 不存在，不能作为裁决证据", 422)
                if revision is None or revision["feedback_id"] != fid:
                    raise TriageError(
                        f"修订 #{rid} 不属于反馈 {fid}，分歧证据对不上", 422
                    )
                if normalize_text(feedback["text"]) != group_key:
                    raise TriageError(
                        f"反馈 {fid} 的原文与裁决分歧文本不一致，所用分歧证据对不上", 422
                    )
                resolved.append({
                    "feedback_id": fid,
                    "revision_id": rid,
                    "revision_no": revision["revision_no"],
                    "label": revision["label"],
                    "reviewer": revision["reviewer"] or "",
                    "text_snapshot": feedback["text"],
                })
                canonical.append((fid, rid))

            canonical.sort()
            content_hash = hashlib.sha256(json.dumps(
                {
                    "group_key": group_key,
                    "ruling_label": ruling_label,
                    "supervisor": supervisor,
                    "items": canonical,
                }, ensure_ascii=False, sort_keys=True,
            ).encode("utf-8")).hexdigest()

            existing = None
            if idem_key:
                existing = db.execute(
                    "SELECT * FROM adjudication WHERE idempotency_key=?", (idem_key,)
                ).fetchone()
            if existing is None:
                existing = db.execute(
                    "SELECT * FROM adjudication WHERE content_hash=?", (content_hash,)
                ).fetchone()
            if existing is not None:
                now = now_text()
                db.execute(
                    "UPDATE adjudication SET repeat_count=repeat_count+1, last_repeat_at=? "
                    "WHERE acceptance_no=?",
                    (now, existing["acceptance_no"]),
                )
                self._audit(
                    db, "adjudication_repeat", ref=existing["acceptance_no"],
                    actor=supervisor,
                    detail={"content_hash": content_hash, "repeat_at": now},
                )
                ticket = self._ticket_view(
                    db, db.execute(
                        "SELECT * FROM adjudication WHERE acceptance_no=?",
                        (existing["acceptance_no"],),
                    ).fetchone()
                )
                ticket["duplicate"] = True
                ticket["message"] = "同一次裁决重复提交，只生效一次，仍为原受理编号"
                return ticket, True

            seq_row = db.execute("SELECT COUNT(*) AS c FROM adjudication").fetchone()
            seq = int(seq_row["c"]) + 1
            acceptance_no = f"ADJ-{datetime.now():%Y%m%d}-{seq:04d}"
            now = now_text()
            payload_json = json.dumps(
                {"text": group_key, "ruling_label": ruling_label, "supervisor": supervisor,
                 "note": note, "items": resolved, "idempotency_key": idem_key},
                ensure_ascii=False,
            )
            cur = db.execute(
                "INSERT INTO adjudication"
                "(acceptance_no, content_hash, idempotency_key, group_key, text, "
                " ruling_label, supervisor, note, status, evidence_aligned, "
                " created_at, submitted_at, payload_json) "
                "VALUES(?,?,?,?,?,?,?,?, 'accepted', 1, ?, ?, ?)",
                (acceptance_no, content_hash, idem_key, group_key, group_key,
                 ruling_label, supervisor, note, now, now, payload_json),
            )
            ticket_pk = cur.lastrowid
            for item in resolved:
                db.execute(
                    "INSERT INTO adjudication_item"
                    "(acceptance_no, feedback_id, revision_id, revision_no, label, "
                    " reviewer, text_snapshot, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (acceptance_no, item["feedback_id"], item["revision_id"],
                     item["revision_no"], item["label"], item["reviewer"],
                     item["text_snapshot"], now),
                )
            self._audit(
                db, "adjudication_submitted", ref=acceptance_no, actor=supervisor,
                detail={"ticket_id": ticket_pk, "group_key": group_key,
                        "ruling_label": ruling_label,
                        "items": [{"feedback_id": f, "revision_id": r} for f, r in canonical]},
            )
            ticket = self._ticket_view(db, db.execute(
                "SELECT * FROM adjudication WHERE acceptance_no=?", (acceptance_no,)
            ).fetchone())
            ticket["duplicate"] = False
            ticket["message"] = f"裁决已受理，受理编号 {acceptance_no}；样本发布与接收回执待办理"
            return ticket, False

    def record_handoff(
        self,
        acceptance_no: str,
        stage: str,
        receipt_no: str | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """登记样本发布(release)或模型样本接收回执(receipt)；回执后裁决才进入模型。"""
        stage = stage.strip().lower()
        if stage not in ("release", "receipt"):
            raise TriageError("交接阶段只能是 release（样本发布）或 receipt（接收回执）", 422)
        with self.session() as db:
            ticket_row = db.execute(
                "SELECT * FROM adjudication WHERE acceptance_no=?", (acceptance_no,)
            ).fetchone()
            if ticket_row is None:
                raise TriageError(f"受理单 {acceptance_no} 不存在", 404)
            now = now_text()
            existing_event = db.execute(
                "SELECT * FROM handoff_event WHERE acceptance_no=? AND stage=? "
                "ORDER BY id DESC LIMIT 1",
                (acceptance_no, stage),
            ).fetchone()
            duplicate = existing_event is not None
            if not receipt_no:
                prefix = "REL" if stage == "release" else "RCV"
                count = db.execute(
                    "SELECT COUNT(*) AS c FROM handoff_event WHERE stage=?", (stage,)
                ).fetchone()["c"]
                receipt_no = f"{prefix}-{datetime.now():%Y%m%d}-{int(count) + 1:04d}"

            if stage == "release":
                if ticket_row["status"] == "accepted":
                    db.execute(
                        "UPDATE adjudication SET status='released', released_at=?, "
                        "release_receipt_no=? WHERE acceptance_no=?",
                        (now, receipt_no, acceptance_no),
                    )
            else:
                if ticket_row["status"] != "effective":
                    # 收到接收回执：裁决样本进入模型，成为当前有效裁决。
                    if ticket_row["status"] == "accepted":
                        db.execute(
                            "UPDATE adjudication SET status='released', released_at=?, "
                            "release_receipt_no=COALESCE(release_receipt_no, ?) "
                            "WHERE acceptance_no=?",
                            (now, f"REL-AUTO-{acceptance_no}", acceptance_no),
                        )
                    db.execute(
                        "UPDATE adjudication SET status='effective', received_at=?, "
                        "effective_at=?, sample_receipt_no=? WHERE acceptance_no=?",
                        (now, now, receipt_no, acceptance_no),
                    )
                    # 同文组此前生效的裁决标记为被替代（历史快照仍保留影响记录）。
                    db.execute(
                        "UPDATE adjudication SET status='superseded' "
                        "WHERE group_key=? AND status='effective' AND acceptance_no<>?",
                        (ticket_row["group_key"], acceptance_no),
                    )
            db.execute(
                "INSERT INTO handoff_event(acceptance_no, stage, receipt_no, actor, note, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (acceptance_no, stage, receipt_no, actor or "样本交接", note, now),
            )
            self._audit(
                db, f"sample_{stage}", ref=acceptance_no, actor=actor,
                detail={"stage": stage, "receipt_no": receipt_no, "duplicate": duplicate},
            )
            ticket = self._ticket_view(db, db.execute(
                "SELECT * FROM adjudication WHERE acceptance_no=?", (acceptance_no,)
            ).fetchone())
            ticket["duplicate"] = duplicate
            ticket["message"] = (
                "样本接收回执已登记，裁决已进入模型，后续同文判断以该有效裁决为依据"
                if stage == "receipt"
                else "样本发布已登记，等待模型样本接收回执"
            )
            return ticket

    # ---------- 预测与当时样本快照 ----------

    def _build_corpus(
        self, db: sqlite3.Connection
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], list[dict[str, Any]]]:
        examples: list[tuple[str, str, dict[str, Any]]] = []
        basis_samples: list[dict[str, Any]] = []

        for label, samples in BUILTIN_SAMPLES.items():
            for sample in samples:
                prov = {"source": "builtin", "label": label, "text": sample, "verifiable": True}
                examples.append((label, sample, prov))
                basis_samples.append(prov)

        # 每条反馈的当前修订：证据带 feedback_id / revision_id 身份，同文不塌缩。
        for f in db.execute("SELECT * FROM feedback ORDER BY id").fetchall():
            rev = self._latest_revision(db, f["id"])
            if rev is not None and rev["label"]:
                prov = {
                    "source": "revision",
                    "label": rev["label"],
                    "text": f["text"],
                    "feedback_id": f["id"],
                    "revision_id": rev["id"],
                    "revision_no": rev["revision_no"],
                    "kind": rev["kind"],
                    "verifiable": True,
                }
                examples.append((rev["label"], f["text"], prov))
                basis_samples.append(prov)
            elif f["reviewed"]:
                # 旧版只在 feedback.reviewed 保存了判样文字、没有修订身份：
                # 行自身的 feedback id 是事实（不是按文本猜的），但修订来历不可核实。
                prov = {
                    "source": "legacy_text_only",
                    "label": f["reviewed"],
                    "text": f["text"],
                    "feedback_id": f["id"],
                    "revision_id": None,
                    "verifiable": False,
                    "note": "以往只保存样本文字的判断，旧来历不可核实，不推猜反馈编号",
                }
                examples.append((f["reviewed"], f["text"], prov))
                basis_samples.append(prov)

        # 当前有效裁决（每组最新一张 effective 单）作为权威样本。
        effective_rows = db.execute(
            "SELECT a.* FROM adjudication a JOIN ("
            "SELECT group_key, MAX(id) AS mid FROM adjudication "
            "WHERE status='effective' GROUP BY group_key"
            ") m ON a.id = m.mid"
        ).fetchall()
        for t in effective_rows:
            prov = {
                "source": "adjudication",
                "label": t["ruling_label"],
                "text": t["text"],
                "acceptance_no": t["acceptance_no"],
                "verifiable": True,
            }
            examples.append((t["ruling_label"], t["text"], prov))
            basis_samples.append(prov)

        return examples, basis_samples

    def _current_ruling(self, db: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM adjudication WHERE group_key=? AND status='effective' "
            "ORDER BY id DESC LIMIT 1",
            (key,),
        ).fetchone()

    def _pending_tickets(self, db: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
        return db.execute(
            "SELECT * FROM adjudication WHERE group_key=? AND status IN ('accepted','released') "
            "ORDER BY id DESC",
            (key,),
        ).fetchall()

    def _evaluate(self, db: sqlite3.Connection, text: str) -> dict[str, Any]:
        key = normalize_text(text)
        examples, basis_samples = self._build_corpus(db)
        ranked = rank_examples(text, examples) if examples else []
        top_label, top_pack = ranked[0] if ranked else (None, (0.0, None, {}))
        top_sim, top_sample, top_prov = top_pack
        runner_sim = ranked[1][1][0] if len(ranked) > 1 else 0.0

        ruling = self._current_ruling(db, key)
        pending = self._pending_tickets(db, key)
        group = self._group_for_key(db, key)

        effective_nos = [
            r["acceptance_no"]
            for r in db.execute(
                "SELECT acceptance_no FROM adjudication WHERE group_key=? AND status='effective' "
                "ORDER BY id",
                (key,),
            ).fetchall()
        ]
        basis = {
            "version": 2,
            "text_key": key,
            "samples": basis_samples,
            "effective_adjudications": effective_nos,
            "current_adjudication": ruling["acceptance_no"] if ruling else None,
            "pending_adjudications": [t["acceptance_no"] for t in pending],
            "resolution": "tfidf",
        }

        if ruling is not None:
            ruling_label = ruling["ruling_label"]
            ruling_score = next(
                (sim for lbl, (sim, _s, _p) in ranked if lbl == ruling_label), top_sim
            )
            basis["resolution"] = "adjudication"
            basis["authority"] = {
                "acceptance_no": ruling["acceptance_no"],
                "ruling_label": ruling_label,
                "effective_at": ruling["effective_at"],
            }
            return {
                "suggested": ruling_label,
                "预测分类": ruling_label,
                "score": round(float(ruling_score or 1.0), 4),
                "置信度分数": round(float(ruling_score or 1.0), 4),
                "example": ruling["text"],
                "参考样本": ruling["text"],
                "need_review": False,
                "需人工复核": False,
                "resolution": "adjudication",
                "state": "adjudication_effective",
                "state_label": PREDICTION_STATE_LABELS["adjudication_effective"],
                "divergence": group,
                "basis": basis,
                "certain": True,
            }

        if group is not None and group["conflict"]:
            # 无有效裁决：禁止按编号顺序挑主题，明确返回分歧证据对不上。
            basis["resolution"] = "divergence_unresolved"
            return {
                "suggested": None,
                "预测分类": None,
                "score": round(float(top_sim), 4),
                "置信度分数": round(float(top_sim), 4),
                "example": top_sample,
                "参考样本": top_sample,
                "need_review": True,
                "需人工复核": True,
                "resolution": "divergence_unresolved",
                "state": "divergence_open" if not pending else "ruling_pending",
                "state_label": PREDICTION_STATE_LABELS[
                    "ruling_pending" if pending else "divergence_open"
                ],
                "divergence": group,
                "basis": basis,
                "certain": False,
                "message": "同文反馈存在互相冲突的已确认判定，且暂无有效裁决；"
                           "不按编号顺序自动改派，请主管出具人工分歧裁决",
            }

        certain = (
            top_label is not None
            and top_sim >= 0.18
            and top_sim - runner_sim >= 0.055
        )
        if certain:
            basis["resolution"] = "tfidf"
            return {
                "suggested": top_label,
                "预测分类": top_label,
                "score": round(float(top_sim), 4),
                "置信度分数": round(float(top_sim), 4),
                "example": top_sample,
                "参考样本": top_sample,
                "need_review": False,
                "需人工复核": False,
                "resolution": "tfidf",
                "state": "ruling_pending" if pending else "tfidf",
                "state_label": PREDICTION_STATE_LABELS["ruling_pending"] if pending
                else PREDICTION_STATE_LABELS["tfidf"],
                "divergence": group if group and group.get("tickets") else None,
                "basis": basis,
                "certain": True,
            }

        basis["resolution"] = "low_confidence"
        return {
            "suggested": None,
            "预测分类": None,
            "score": round(float(top_sim), 4),
            "置信度分数": round(float(top_sim), 4),
            "example": top_sample if top_sim else None,
            "参考样本": top_sample if top_sim else None,
            "need_review": True,
            "需人工复核": True,
            "resolution": "low_confidence",
            "state": "ruling_pending" if pending else "low_confidence",
            "state_label": PREDICTION_STATE_LABELS["ruling_pending"] if pending
            else PREDICTION_STATE_LABELS["low_confidence"],
            "divergence": group if group and group.get("tickets") else None,
            "basis": basis,
            "certain": False,
        }

    def predict(self, text: str, actor: str = "") -> dict[str, Any]:
        text = normalize_text(text)
        if len(text) < 2:
            raise TriageError("请至少输入两个字符", 422)
        with self.session() as db:
            evaluation = self._evaluate(db, text)
            now = now_text()
            cur = db.execute(
                "INSERT INTO feedback"
                "(text, suggested, score, example, reviewed, text_key, origin, basis_json, created_at) "
                "VALUES(?,?,?,?,NULL,?,?,?,?)",
                (
                    text,
                    evaluation["suggested"],
                    evaluation["score"],
                    evaluation["example"],
                    text,
                    "predict",
                    json.dumps(evaluation["basis"], ensure_ascii=False),
                    now,
                ),
            )
            pid = cur.lastrowid
            self._audit(
                db, "prediction_created", ref=f"prediction:{pid}", actor=actor,
                detail={"prediction_id": pid, "text_key": text,
                        "resolution": evaluation["resolution"],
                        "suggested": evaluation["suggested"],
                        "effective_adjudications":
                            evaluation["basis"]["effective_adjudications"]},
            )
            row = db.execute("SELECT * FROM feedback WHERE id=?", (pid,)).fetchone()
            view = self._row_view(db, row, full=True)
            result = dict(evaluation)
            result.update(view)
            result["id"] = pid
            result["code"] = f"P{pid}"
            result["prediction_code"] = f"P{pid}"
            result["reviewed"] = None
            result["in_flight"] = self._in_flight(db, text, pid)
            result["judgment"] = {
                "state": evaluation["state"],
                "state_label": evaluation["state_label"],
                "resolution": evaluation["resolution"],
                "effective_adjudications": evaluation["basis"]["effective_adjudications"],
                "pending_adjudications": evaluation["basis"]["pending_adjudications"],
                "in_flight_count": len(result["in_flight"]),
            }
            return result

    def _in_flight(
        self, db: sqlite3.Connection, key: str, exclude_id: int | None = None
    ) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM feedback WHERE text_key=? AND reviewed IS NULL "
            "ORDER BY id DESC LIMIT 10",
            (key,),
        ).fetchall()
        out = []
        for r in rows:
            if exclude_id is not None and r["id"] == exclude_id:
                continue
            basis = json.loads(r["basis_json"]) if r["basis_json"] else None
            out.append({
                "id": r["id"],
                "code": f"P{r['id']}",
                "prediction_code": f"P{r['id']}",
                "text": r["text"],
                "suggested": r["suggested"],
                "score": r["score"],
                "created_at": r["created_at"],
                "unconfirmed": True,
                "resolution": (basis or {}).get("resolution"),
                "effective_adjudications": (basis or {}).get("effective_adjudications", []),
                "stale": self._is_stale(db, r, basis),
            })
        return out

    def _is_stale(
        self, db: sqlite3.Connection, row: sqlite3.Row, basis: dict[str, Any] | None
    ) -> bool:
        if row["reviewed"]:
            return False
        key = row["text_key"] or normalize_text(row["text"])
        ruling = self._current_ruling(db, key)
        if ruling is None:
            return False
        if basis and basis.get("effective_adjudications"):
            return False
        return True

    # ---------- 列表 / 详情序列化 ----------

    def _row_view(self, db: sqlite3.Connection, row: sqlite3.Row, full: bool = False) -> dict[str, Any]:
        data = dict(row)
        data["code"] = f"P{row['id']}"
        data["prediction_code"] = f"P{row['id']}"
        data["反馈编号"] = row["id"]
        data["origin"] = row["origin"] or (
            "predict" if row["basis_json"] else "legacy_text_only"
        )
        data["provenance_verifiable"] = bool(row["basis_json"])
        revisions = [
            self._revision_view(r)
            for r in db.execute(
                "SELECT * FROM feedback_revision WHERE feedback_id=? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        data["revisions"] = revisions if full else revisions[-3:]
        data["revision"] = revisions[-1] if revisions else None
        basis = json.loads(row["basis_json"]) if row["basis_json"] else None
        if full:
            data["basis"] = basis
        else:
            data["basis_summary"] = {
                "resolution": (basis or {}).get("resolution"),
                "effective_adjudications": (basis or {}).get("effective_adjudications", []),
                "pending_adjudications": (basis or {}).get("pending_adjudications", []),
                "sample_count": len((basis or {}).get("samples", [])),
            }
        ticket_rows = db.execute(
            "SELECT a.* FROM adjudication a JOIN adjudication_item i "
            "ON i.acceptance_no=a.acceptance_no WHERE i.feedback_id=? "
            "GROUP BY a.id ORDER BY a.id DESC",
            (row["id"],),
        ).fetchall()
        data["related_tickets"] = [
            {
                "acceptance_no": t["acceptance_no"],
                "受理编号": t["acceptance_no"],
                "status": t["status"],
                "status_label": TICKET_STAGE_LABELS.get(t["status"], t["status"]),
                "ruling_label": t["ruling_label"],
                "created_at": t["created_at"],
            }
            for t in ticket_rows
        ]
        data["stale"] = self._is_stale(db, row, basis)
        data["stale_reason"] = (
            "该预测保存时裁决尚未进入模型；当前已有有效裁决，可核对后重新建议"
            if data["stale"] else None
        )
        return data

    def recent(self, limit: int = 25) -> dict[str, Any]:
        with self.session() as db:
            rows = db.execute(
                "SELECT * FROM feedback ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            items = [self._row_view(db, r) for r in rows]
            groups = self.list_divergences()
            tickets = [self._ticket_view(db, r) for r in db.execute(
                "SELECT * FROM adjudication ORDER BY id DESC LIMIT 20"
            ).fetchall()]
        return {
            "labels": list(BUILTIN_SAMPLES.keys()),
            "items": items,
            "divergences": groups,
            "groups": groups,
            "tickets": tickets,
            "adjudications": tickets,
        }

    # ---------- 回查与重新建议 ----------

    def prediction_trace(self, prediction_id: int) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.execute(
                "SELECT * FROM feedback WHERE id=?", (prediction_id,)
            ).fetchone()
            if row is None:
                return None
            view = self._row_view(db, row, full=True)
            basis = view.get("basis")
            key = row["text_key"] or normalize_text(row["text"])
            group = self._group_for_key(db, key)
            tickets = self._tickets_for_key(db, key)

            # 时间线：同文证据反馈的全部修订（含预测之后到达的更正）。
            timeline: list[dict[str, Any]] = []
            for f in db.execute("SELECT * FROM feedback WHERE text_key=? ORDER BY id", (key,)):
                for r in db.execute(
                    "SELECT * FROM feedback_revision WHERE feedback_id=? ORDER BY id",
                    (f["id"],),
                ):
                    timeline.append({
                        "at": r["created_at"],
                        "kind": r["kind"],
                        "feedback_id": f["id"],
                        "revision_id": r["id"],
                        "revision_no": r["revision_no"],
                        "label": r["label"],
                        "reviewer": r["reviewer"],
                        "after_prediction": bool(
                            row["created_at"] and r["created_at"] > row["created_at"]
                        ),
                        "note": r["note"],
                    })
            timeline.sort(key=lambda e: (e["at"], e["revision_id"] or 0))

            snapshot_effective = list((basis or {}).get("effective_adjudications", []))
            influenced_by = []
            for no in snapshot_effective:
                t = next((x for x in tickets if x["acceptance_no"] == no), None)
                if t:
                    influenced_by.append({
                        "acceptance_no": no,
                        "受理编号": no,
                        "ruling_label": t["ruling_label"],
                        "effective_at": t.get("effective_at"),
                        "status": t["status"],
                    })
            pending_at_time = list((basis or {}).get("pending_adjudications", []))
            if influenced_by:
                conclusion = (
                    f"预测 P{prediction_id} 生成时，受理单 {', '.join(snapshot_effective)} "
                    f"的有效裁决已进入模型，本次判断受该裁决影响。"
                )
            else:
                pending_text = f"（当时在途受理单：{', '.join(pending_at_time)}）" if pending_at_time else ""
                conclusion = (
                    f"预测 P{prediction_id} 生成时没有任何有效裁决进入模型{pending_text}；"
                    "它依据的是同文分歧修订与既有样本，不受尚未收到回执的裁决影响。"
                )
            return {
                "prediction": view,
                "prediction_id": prediction_id,
                "code": f"P{prediction_id}",
                "basis": basis,
                "group": group,
                "tickets": tickets,
                "timeline": timeline,
                "influenced_by": influenced_by,
                "effective_adjudications": snapshot_effective,
                "pending_adjudications_at_prediction": pending_at_time,
                "conclusion": conclusion,
                "回查结论": conclusion,
            }

    def ticket_impact(self, acceptance_no: str) -> dict[str, Any] | None:
        ticket = self.get_adjudication(acceptance_no)
        if ticket is None:
            return None
        key = ticket["group_key"]
        with self.session() as db:
            predictions = [
                self._row_view(db, r, full=True)
                for r in db.execute(
                    "SELECT * FROM feedback WHERE text_key=? ORDER BY id DESC", (key,)
                ).fetchall()
            ]
        affected = []
        window = []
        for p in predictions:
            basis = p.get("basis") or {}
            if acceptance_no in basis.get("effective_adjudications", []):
                affected.append({
                    "prediction_id": p["id"], "code": p["code"],
                    "created_at": p["created_at"], "suggested": p["suggested"],
                    "how": "basis 快照记录该裁决在预测时已生效",
                })
            elif acceptance_no in basis.get("pending_adjudications", []):
                window.append({
                    "prediction_id": p["id"], "code": p["code"],
                    "created_at": p["created_at"], "suggested": p["suggested"],
                    "how": "预测发生在裁决受理后、回执生效前，未受该裁决影响",
                })
        return {
            "ticket": ticket,
            "acceptance_no": acceptance_no,
            "affected_predictions": affected,
            "window_predictions": window,
            "predictions": predictions,
            "conclusion": (
                f"受理单 {acceptance_no} 实际生效后影响的预测："
                f"{[p['code'] for p in affected] or '无'}；"
                f"回包到达前的同文在途预测：{[p['code'] for p in window] or '无'}。"
            ),
        }

    def recheck_prediction(self, prediction_id: int) -> dict[str, Any] | None:
        """按当前实际生效的裁决重新评估，但不改写原预测保存的分数与样本。"""
        with self.session() as db:
            row = db.execute(
                "SELECT * FROM feedback WHERE id=?", (prediction_id,)
            ).fetchone()
            if row is None:
                return None
            evaluation = self._evaluate(db, row["text"])
            now = now_text()
            db.execute(
                "INSERT INTO prediction_recheck"
                "(prediction_id, suggested, score, basis_json, created_at) VALUES(?,?,?,?,?)",
                (prediction_id, evaluation["suggested"], evaluation["score"],
                 json.dumps(evaluation["basis"], ensure_ascii=False), now),
            )
            self._audit(
                db, "prediction_recheck", ref=f"prediction:{prediction_id}",
                detail={"prediction_id": prediction_id,
                        "new_suggested": evaluation["suggested"],
                        "resolution": evaluation["resolution"],
                        "effective": evaluation["basis"]["effective_adjudications"]},
            )
            original = self._row_view(db, row, full=True)
            return {
                "ok": True,
                "prediction_id": prediction_id,
                "code": f"P{prediction_id}",
                "original": {
                    "id": prediction_id,
                    "code": f"P{prediction_id}",
                    "suggested": original["suggested"],
                    "score": original["score"],
                    "example": original["example"],
                    "created_at": original["created_at"],
                    "basis": original.get("basis"),
                    "note": "裁决前保存的当时样本与分数保持不变",
                },
                "recheck": {
                    "suggested": evaluation["suggested"],
                    "预测分类": evaluation["suggested"],
                    "score": evaluation["score"],
                    "example": evaluation["example"],
                    "state": evaluation["state"],
                    "state_label": evaluation["state_label"],
                    "resolution": evaluation["resolution"],
                    "effective_adjudications":
                        evaluation["basis"]["effective_adjudications"],
                    "divergence": evaluation.get("divergence"),
                    "evaluated_at": now,
                },
                "changed": original["suggested"] != evaluation["suggested"],
                "message": (
                    "已按当前实际生效的裁决核对并给出新建议"
                    if evaluation["resolution"] == "adjudication"
                    else "当前仍无有效裁决，继续未决分拣并展示分歧证据"
                ),
            }


# 模块级单例：不持有连接或路径缓存，TRIAGE_DB 在每次连接时读取，
# 以便测试在导入后切换临时数据库。
triage = TriageService()
