"""投递复核核心业务逻辑。

规则要点：
- 录入邮件号 + 信封门牌 + 可选新旧标记；带标记只查该版，缺标两版都查。
- 只对应一个投递点才出单，注明投递点与现门牌；命中两处列候选待核；查不到提示。
- 整批更正：同版重号即整批退回，沿用原表（原表保持不动）。
- 凭单号确认：仍唯一匹配原投递点、且现门牌未变才确认，否则退回重领。
- 更正与确认同时提交：先生效更正，再按新表办理确认。
- 重复确认同一邮件：返回首次投递记录（幂等）。
"""
from __future__ import annotations

from typing import Any, Optional

from .database import db_cursor

VERSIONS = ("old", "new")


# ---------- 对照查询 ----------

def active_batch_id(conn) -> int:
    row = conn.execute(
        "SELECT id FROM correction_batches WHERE status = 'applied' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise RuntimeError("没有任何生效中的门牌对照表")
    return row["id"]


def query_mapping(house_no: str, version: Optional[str]) -> list[dict[str, Any]]:
    """按门牌查对照。version 为 None 时两版都查。"""
    versions = (version,) if version in VERSIONS else VERSIONS
    with db_cursor() as conn:
        batch_id = active_batch_id(conn)
        placeholders = ",".join("?" for _ in versions)
        rows = conn.execute(
            f"""SELECT version, house_no, point
                  FROM house_mapping
                 WHERE batch_id = ? AND house_no = ? AND version IN ({placeholders})
              ORDER BY version""",
            (batch_id, str(house_no), *versions),
        ).fetchall()
        return [dict(r) for r in rows]


def current_house_no(conn, batch_id: int, point: str) -> Optional[str]:
    """取投递点在新版（现行）门牌。新版缺失时回退旧版。"""
    row = conn.execute(
        "SELECT house_no FROM house_mapping WHERE batch_id = ? AND point = ? AND version = 'new' LIMIT 1",
        (batch_id, point),
    ).fetchone()
    if row:
        return row["house_no"]
    row = conn.execute(
        "SELECT house_no FROM house_mapping WHERE batch_id = ? AND point = ? AND version = 'old' LIMIT 1",
        (batch_id, point),
    ).fetchone()
    return row["house_no"] if row else None


def resolve_envelope(house_no: str, version: Optional[str]) -> dict[str, Any]:
    """信封门牌解析：unique / candidates / not_found。"""
    matches = query_mapping(str(house_no), version)
    points = sorted({m["point"] for m in matches})
    versions_checked = (version,) if version in VERSIONS else list(VERSIONS)
    if not points:
        return {
            "result": "not_found",
            "envelope_house": str(house_no),
            "versions_checked": list(versions_checked),
            "matches": matches,
            "message": f"门牌 {house_no} 在所选版本中查不到，无法出单，请人工核对。",
        }
    if len(points) > 1:
        return {
            "result": "candidates",
            "envelope_house": str(house_no),
            "versions_checked": list(versions_checked),
            "matches": matches,
            "candidate_points": points,
            "message": f"门牌 {house_no} 命中 {len(points)} 个投递点，列为候选待人工核实，暂不出单。",
        }
    point = points[0]
    with db_cursor() as conn:
        batch_id = active_batch_id(conn)
        current = current_house_no(conn, batch_id, point)
    return {
        "result": "unique",
        "envelope_house": str(house_no),
        "versions_checked": list(versions_checked),
        "matches": matches,
        "point": point,
        "current_house": current,
        "message": f"唯一对应投递点 {point}，现门牌 {current} 号。",
    }


# ---------- 出单 ----------

def _order_to_dict(row) -> dict[str, Any]:
    return {
        "order_no": row["order_no"],
        "mail_no": row["mail_no"],
        "envelope_house": row["envelope_house"],
        "version_filter": row["version_filter"],
        "point": row["point"],
        "current_house": row["current_house"],
        "status": row["status"],
        "batch_id": row["batch_id"],
        "created_at": row["created_at"],
        "confirmed_at": row["confirmed_at"],
        "return_reason": row["return_reason"],
    }


def issue_order(mail_no: str, envelope_house: str, version: Optional[str],
                auto_register: bool = True) -> dict[str, Any]:
    """出单（含幂等：已出有效单则直接返回原单）。"""
    mail_no = str(mail_no).strip()
    envelope_house = str(envelope_house).strip()
    if version is not None and version not in VERSIONS:
        return {"error": "bad_version", "message": "新旧标记只接受 old 或 new。"}

    resolution = resolve_envelope(envelope_house, version)
    if resolution["result"] != "unique":
        return {"error": resolution["result"], **resolution}

    point = resolution["point"]
    current = resolution["current_house"]

    with db_cursor(commit=True) as conn:
        mail = conn.execute("SELECT * FROM mail_items WHERE mail_no = ?", (mail_no,)).fetchone()
        if mail is None:
            if not auto_register:
                return {"error": "mail_unknown", "message": f"邮件 {mail_no} 未登记，无法出单。"}
            conn.execute("INSERT INTO mail_items (mail_no, point) VALUES (?, ?)", (mail_no, point))
        elif mail["point"] != point:
            return {
                "error": "mail_point_mismatch",
                "message": f"邮件 {mail_no} 登记投递点为 {mail['point']}，与门牌解析结果 {point} 不一致，拒绝出单。",
                "mail_point": mail["point"],
                "resolved_point": point,
            }

        existing = conn.execute(
            "SELECT * FROM orders WHERE mail_no = ? AND status = 'issued' ORDER BY id LIMIT 1",
            (mail_no,),
        ).fetchone()
        if existing is not None:
            data = _order_to_dict(existing)
            data["idempotent"] = True
            data["message"] = "该邮件已有在途投递单，返回原单（不重复出单）。"
            return data

        # 已确认/已退回的历史单不阻拦重新领单；重复确认时仍返回首次投递记录
        batch_id = active_batch_id(conn)
        cur = conn.execute(
            """INSERT INTO orders
               (order_no, mail_no, envelope_house, version_filter, point,
                current_house, batch_id, status)
               VALUES ('PENDING', ?, ?, ?, ?, ?, ?, 'issued')""",
            (mail_no, envelope_house, version, point, current, batch_id),
        )
        row_id = cur.lastrowid
        order_no = f"DO-{row_id:06d}"
        conn.execute("UPDATE orders SET order_no = ? WHERE id = ?", (order_no, row_id))
        row = conn.execute("SELECT * FROM orders WHERE id = ?", (row_id,)).fetchone()
        data = _order_to_dict(row)
        data["message"] = f"已出单：投递点 {point}，现门牌 {current} 号。"
        return data


# ---------- 整批更正 ----------

def _validate_batch(entries: list[dict[str, str]]) -> Optional[str]:
    """同版重号校验（含批次内部重复）。返回错误原因，None 表示通过。"""
    seen: set[tuple[str, str]] = set()
    for e in entries:
        v, h = e.get("version"), str(e.get("house_no", "")).strip()
        p = str(e.get("point", "")).strip()
        if v not in VERSIONS:
            return f"版本非法：{v!r}，只接受 old / new。"
        if not h or not p:
            return "存在空的门牌或投递点。"
        key = (v, h)
        if key in seen:
            return f"批次内同版重号：{('旧版' if v == 'old' else '新版')} {h} 号重复。"
        seen.add(key)

    with db_cursor() as conn:
        batch_id = active_batch_id(conn)
        for v, h in seen:
            n = conn.execute(
                "SELECT COUNT(*) FROM house_mapping WHERE batch_id = ? AND version = ? AND house_no = ?",
                (batch_id, v, h),
            ).fetchone()[0]
            if n > 1:
                return f"现表同版重号：{('旧版' if v == 'old' else '新版')} {h} 号在对照中重复。"
    return None


def apply_correction(entries: list[dict[str, str]], reason: Optional[str]) -> dict[str, Any]:
    """整批更正对照；重号整批退回，原表不动。"""
    if not entries:
        return {"error": "empty_batch", "message": "更正批次为空，未受理。"}

    error = _validate_batch(entries)
    with db_cursor(commit=True) as conn:
        if error is not None:
            cur = conn.execute(
                "INSERT INTO correction_batches (status, reason) VALUES ('rejected', ?)",
                (f"退回：{error}",),
            )
            rejected_id = cur.lastrowid
            current_id = active_batch_id(conn)
            return {
                "error": "rejected",
                "batch_id": rejected_id,
                "status": "rejected",
                "active_batch_id": current_id,
                "message": f"整批更正退回，继续沿用原表（批次 {current_id}）。原因：{error}",
            }

        cur = conn.execute(
            "INSERT INTO correction_batches (status, reason) VALUES ('applied', ?)",
            (reason or "整批门牌对照更正",),
        )
        new_batch = cur.lastrowid
        conn.executemany(
            "INSERT INTO house_mapping (batch_id, version, house_no, point) VALUES (?, ?, ?, ?)",
            [(new_batch, e["version"], str(e["house_no"]).strip(), str(e["point"]).strip())
             for e in entries],
        )
        return {
            "batch_id": new_batch,
            "status": "applied",
            "entry_count": len(entries),
            "message": f"更正已生效（批次 {new_batch}），共 {len(entries)} 条对照。",
        }


# ---------- 凭单确认 ----------

def confirm_delivery(order_no: str) -> dict[str, Any]:
    """凭单号确认投递；条件不满足则退回重领。"""
    with db_cursor(commit=True) as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_no = ?", (order_no,)).fetchone()
        if row is None:
            return {"error": "order_not_found", "message": f"单号 {order_no} 不存在。"}

        # 重复确认同一邮件：返回首次投递记录
        prior = conn.execute(
            "SELECT * FROM orders WHERE mail_no = ? AND status = 'confirmed' ORDER BY id LIMIT 1",
            (row["mail_no"],),
        ).fetchone()
        if prior is not None:
            data = _order_to_dict(prior)
            data["idempotent"] = True
            data["message"] = "该邮件已确认投递，返回首次投递记录，不重复记账。"
            return data

        if row["status"] == "returned":
            return {
                "error": "already_returned",
                "order_no": order_no,
                "status": "returned",
                "message": f"该单已退回重领（原因：{row['return_reason']}），请重新出单。",
            }
        if row["status"] == "confirmed":
            data = _order_to_dict(row)
            data["idempotent"] = True
            data["message"] = "该单已确认，返回原投递记录。"
            return data

        batch_id = active_batch_id(conn)
        # 条件一：信封门牌仍唯一匹配原投递点
        versions = (row["version_filter"],) if row["version_filter"] in VERSIONS else VERSIONS
        placeholders = ",".join("?" for _ in versions)
        matches = conn.execute(
            f"""SELECT point FROM house_mapping
                 WHERE batch_id = ? AND house_no = ? AND version IN ({placeholders})""",
            (batch_id, row["envelope_house"], *versions),
        ).fetchall()
        points = {m["point"] for m in matches}

        # 条件二：现门牌未变
        current = current_house_no(conn, batch_id, row["point"])

        reasons = []
        if points != {row["point"]}:
            reasons.append(
                f"信封门牌 {row['envelope_house']} 在现行对照中不再唯一匹配原投递点 "
                f"{row['point']}（实际命中：{sorted(points) if points else '无'}）"
            )
        if current != row["current_house"]:
            reasons.append(
                f"投递点 {row['point']} 现门牌已由 {row['current_house']} 变为 {current}"
            )

        if reasons:
            reason = "；".join(reasons)
            conn.execute(
                "UPDATE orders SET status = 'returned', return_reason = ? WHERE id = ?",
                (reason, row["id"]),
            )
            return {
                "error": "returned",
                "order_no": order_no,
                "mail_no": row["mail_no"],
                "status": "returned",
                "return_reason": reason,
                "message": "确认不通过，投递单退回重领。",
            }

        conn.execute(
            "UPDATE orders SET status = 'confirmed', confirmed_at = datetime('now') WHERE id = ?",
            (row["id"],),
        )
        fresh = conn.execute("SELECT * FROM orders WHERE id = ?", (row["id"],)).fetchone()
        data = _order_to_dict(fresh)
        data["message"] = f"投递确认成功：{data['point']}（现门牌 {data['current_house']} 号）。"
        return data


# ---------- 更正 + 确认同时提交 ----------

def process_combined(entries: list[dict[str, str]], order_no: str,
                     reason: Optional[str]) -> dict[str, Any]:
    """按生效先后：先办理更正，再凭单确认。"""
    correction = apply_correction(entries, reason)
    confirmation = confirm_delivery(order_no)
    return {
        "processing_order": ["correction", "confirmation"],
        "correction": correction,
        "confirmation": confirmation,
        "message": "已按先生效更正、再办理确认的顺序处理。",
    }
