"""换挂牌（门牌更换施工）核心业务逻辑。

业务口径（来自现场作业规则）：
- 工长选一个「已生效」的对照批次开工：批次 old 版 = 各户起初实挂牌号，new 版 = 目标号。
- 一次作业只做一条街；开工校验两版覆盖同一批投递点，且每点在每版恰有一个号。
- ``plate_state.current_house`` 是各户「实挂牌号」，只有凭单号报完工才改：
  换挂完工 -> 新版目标号；摘牌完工 -> NULL（该户暂时无牌）。
- 工单两类：
  * swap 换挂单：开工时为每个新旧号不同的点预生成一张 ``available`` 单；
  * removal 摘牌单：工长选定一户「领摘牌单」时即建即领（``claimed``）。
- 领换挂单在同一写事务内占住「本户 point」与「目标号 house_no」：
  目标号仍在别户实挂、或已被别的进行中单占用 -> 拒绝并给出阻塞明细（需等待）。
- 若干户目标号互相占着（依赖成环）时，可对环上一户先领摘牌单破环。
- 全街最多 1 户暂时无牌：摘牌单一领即占用该名额，直到该户换挂补挂完工；
  摘牌单未动工（claimed 未完工）撤单则释放名额。
- 互不冲突的工单可同时被领/施工；撤单只允许 claimed 状态，撤单解除全部占用；
  撤换挂单同时补发一张新的可领单（新单号），被撤旧单再报完工一律拒绝。
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from .database import db_cursor, write_transaction

MAX_PLATELESS_HOUSEHOLDS = 1

KIND_CN = {"swap": "换挂单", "removal": "摘牌单"}
STATUS_CN = {
    "available": "可领取",
    "claimed": "已领取（未报完工）",
    "completed": "已完工",
    "cancelled": "已撤单",
}


# ---------- 序列化 ----------

def _job_to_dict(row) -> dict[str, Any]:
    return {
        "job_id": row["id"],
        "job_no": row["job_no"],
        "batch_id": row["batch_id"],
        "street": row["street"],
        "status": row["status"],
        "note": row["note"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "closed_at": row["closed_at"],
    }


def _order_to_dict(row) -> dict[str, Any]:
    return {
        "order_no": row["order_no"],
        "job_id": row["job_id"],
        "point": row["point"],
        "kind": row["kind"],
        "kind_cn": KIND_CN.get(row["kind"], row["kind"]),
        "initial_house": row["initial_house"],
        "target_house": row["target_house"],
        "removed_house": row["removed_house"],
        "status": row["status"],
        "status_cn": STATUS_CN.get(row["status"], row["status"]),
        "reissue_of": row["reissue_of"],
        "reason": row["reason"] if "reason" in row.keys() else None,
        "cancel_reason": row["cancel_reason"],
        "created_at": row["created_at"],
        "claimed_at": row["claimed_at"],
        "completed_at": row["completed_at"],
        "cancelled_at": row["cancelled_at"],
    }


def _state_to_dict(row) -> dict[str, Any]:
    current = row["current_house"]
    return {
        "job_id": row["job_id"],
        "point": row["point"],
        "initial_house": row["initial_house"],
        "target_house": row["target_house"],
        "current_house": current,
        "plate_state": "no_plate" if current is None
        else ("at_target" if current == row["target_house"] else "hung"),
        "updated_at": row["updated_at"],
    }


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


def _temp_no() -> str:
    return f"TMP-{uuid.uuid4().hex}"


def _next_order_no(conn, kind: str) -> str:
    """按工单类型各自顺序编号（HG=换挂，ZP=摘牌）。

    所有建单都在 BEGIN IMMEDIATE 写事务内，计数与插入串行，不会重号。
    """
    seq = conn.execute(
        "SELECT COUNT(*) FROM plate_orders WHERE kind = ?", (kind,)
    ).fetchone()[0] + 1
    prefix = "HG" if kind == "swap" else "ZP"
    return f"{prefix}-{seq:06d}"


# ---------- 开工 ----------

def start_job(batch_id: int, street: Optional[str] = None) -> dict[str, Any]:
    """工长选一个已生效对照批次开工；校验两版同点覆盖、每点每版一号。"""
    with write_transaction() as conn:
        batch = conn.execute(
            "SELECT id, status, reason FROM correction_batches WHERE id = ?",
            (batch_id,),
        ).fetchone()
        if batch is None:
            return _error("batch_not_found", f"对照批次 {batch_id} 不存在，无法开工。",
                          batch_id=batch_id)
        if batch["status"] != "applied":
            return _error(
                "batch_not_applied",
                f"批次 {batch_id} 当前为 {batch['status']}，只有已生效（applied）批次可开工。",
                batch_id=batch_id, batch_status=batch["status"],
            )

        active = conn.execute(
            "SELECT id, job_no FROM plate_jobs WHERE status = 'active' ORDER BY id LIMIT 1"
        ).fetchone()
        if active is not None:
            return _error(
                "job_already_active",
                f"当前已有进行中的换牌作业 {active['job_no']}（id={active['id']}）；"
                "一条街一次作业，请先收尾关闭后再开新作业。",
                active_job_id=active["id"], active_job_no=active["job_no"],
            )

        rows = conn.execute(
            "SELECT version, house_no, point FROM house_mapping "
            "WHERE batch_id = ? ORDER BY version, id",
            (batch_id,),
        ).fetchall()
        if not rows:
            return _error("empty_mapping", f"批次 {batch_id} 没有任何门牌对照，不能开工。",
                          batch_id=batch_id)

        old_map: dict[str, str] = {}
        new_map: dict[str, str] = {}
        for r in rows:
            version = r["version"]
            house = str(r["house_no"]).strip()
            point = str(r["point"]).strip()
            target = old_map if version == "old" else new_map
            version_cn = "旧版（起初实挂）" if version == "old" else "新版（目标）"
            if point in target and target[point] != house:
                return _error(
                    "point_multiple_numbers",
                    f"投递点 {point} 在{version_cn}中对应多个门牌 "
                    f"（{target[point]} 与 {house}），要求每点在每版各有一号。",
                    point=point, version=version,
                    numbers=sorted({target[point], house}),
                )
            target[point] = house

        old_points, new_points = set(old_map), set(new_map)
        if old_points != new_points:
            return _error(
                "coverage_mismatch",
                "新旧两版覆盖的投递点不是同一批，无法按“旧版起初实挂、新版目标”开工；"
                "请选择两版同点覆盖的对照批次。",
                only_in_old=sorted(old_points - new_points),
                only_in_new=sorted(new_points - old_points),
            )

        cur = conn.execute(
            "INSERT INTO plate_jobs (job_no, batch_id, street, status) "
            "VALUES (?, ?, ?, 'active')",
            (_temp_no(), batch_id, (street or None)),
        )
        job_id = cur.lastrowid
        job_no = f"PJ-{job_id:06d}"
        conn.execute("UPDATE plate_jobs SET job_no = ? WHERE id = ?", (job_no, job_id))

        for point in sorted(old_map):
            conn.execute(
                "INSERT INTO plate_state (job_id, point, initial_house, target_house, current_house) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, point, old_map[point], new_map[point], old_map[point]),
            )

        created: list[str] = []
        for point in sorted(old_map):
            if old_map[point] == new_map[point]:
                continue  # 新旧同号，无需换挂
            order_no = _next_order_no(conn, "swap")
            conn.execute(
                "INSERT INTO plate_orders "
                "(order_no, job_id, point, kind, initial_house, target_house, status) "
                "VALUES (?, ?, ?, 'swap', ?, ?, 'available')",
                (order_no, job_id, point, old_map[point], new_map[point]),
            )
            created.append(order_no)

        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        board = _board_from_conn(conn, job)
        return {
            "job": _job_to_dict(job),
            "board": board,
            "created_swap_orders": created,
            "message": (
                f"已按对照批次 {batch_id} 开工 {job_no}：覆盖 {len(old_map)} 个投递点，"
                f"生成 {len(created)} 张换挂单（新旧同号的户不建工单）。"
            ),
        }


# ---------- 查询 / 看板 ----------

def list_jobs() -> list[dict[str, Any]]:
    with db_cursor() as conn:
        jobs = conn.execute("SELECT * FROM plate_jobs ORDER BY id DESC").fetchall()
        result = []
        for j in jobs:
            d = _job_to_dict(j)
            d["progress"] = _progress(conn, j["id"])
            result.append(d)
        return result


def current_board() -> dict[str, Any]:
    with db_cursor() as conn:
        job = conn.execute(
            "SELECT * FROM plate_jobs WHERE status = 'active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if job is None:
            return _error("no_active_job",
                         "当前没有进行中的换牌作业；请先选一个已生效对照批次 POST /api/plate/jobs 开工。")
        return _board_from_conn(conn, job)


def get_job(job_id: int) -> dict[str, Any]:
    with db_cursor() as conn:
        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            return _error("job_not_found", f"换牌作业 {job_id} 不存在。", job_id=job_id)
        d = _job_to_dict(job)
        d["progress"] = _progress(conn, job_id)
        return d


def board(job_id: int) -> dict[str, Any]:
    with db_cursor() as conn:
        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            return _error("job_not_found", f"换牌作业 {job_id} 不存在。", job_id=job_id)
        return _board_from_conn(conn, job)


def get_order(order_no: str) -> dict[str, Any]:
    with db_cursor() as conn:
        row = conn.execute(
            "SELECT * FROM plate_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            return _error("order_not_found", f"换牌工单 {order_no} 不存在。", order_no=order_no)
        return _order_to_dict(row)


def _progress(conn, job_id: int) -> dict[str, Any]:
    total = conn.execute(
        "SELECT COUNT(*) FROM plate_state WHERE job_id = ?", (job_id,)
    ).fetchone()[0]
    at_target = conn.execute(
        "SELECT COUNT(*) FROM plate_state WHERE job_id = ? AND current_house = target_house",
        (job_id,),
    ).fetchone()[0]
    no_plate = conn.execute(
        "SELECT COUNT(*) FROM plate_state WHERE job_id = ? AND current_house IS NULL",
        (job_id,),
    ).fetchone()[0]
    status_counts = {
        s: conn.execute(
            "SELECT COUNT(*) FROM plate_orders WHERE job_id = ? AND status = ?",
            (job_id, s),
        ).fetchone()[0]
        for s in ("available", "claimed", "completed", "cancelled")
    }
    claimed = status_counts["claimed"]
    all_in_place = total > 0 and at_target == total and claimed == 0
    return {
        "points_total": total,
        "points_at_target": at_target,
        "points_no_plate": no_plate,
        "order_status_counts": status_counts,
        "all_in_place": all_in_place,
    }


def _quota_holders(conn, job_id: int) -> dict[str, list[str]]:
    """当前占用「全街唯一无牌名额」的户及原因。

    摘牌单 claimed 即预留名额（哪怕尚未完工摘牌）；
    摘牌完工后 plate_state.current_house IS NULL 继续占用，直到换挂补挂完工。
    """
    holders: dict[str, list[str]] = {}
    for r in conn.execute(
        "SELECT point, order_no FROM plate_orders "
        "WHERE job_id = ? AND kind = 'removal' AND status = 'claimed'",
        (job_id,),
    ).fetchall():
        holders.setdefault(r["point"], []).append(f"摘牌单 {r['order_no']} 已领，名额预留")
    for r in conn.execute(
        "SELECT point FROM plate_state WHERE job_id = ? AND current_house IS NULL",
        (job_id,),
    ).fetchall():
        holders.setdefault(r["point"], []).append("摘牌已完工，该户暂无实挂牌，待补挂")
    return holders


def _quota_summary(conn, job_id: int) -> dict[str, Any]:
    holders = _quota_holders(conn, job_id)
    return {
        "max": MAX_PLATELESS_HOUSEHOLDS,
        "used": len(holders),
        "available": max(0, MAX_PLATELESS_HOUSEHOLDS - len(holders)),
        "holders": [
            {"point": p, "reasons": reasons}
            for p, reasons in sorted(holders.items())
        ],
    }


def _blockers_for_swap(conn, job_id: int, order) -> list[dict[str, Any]]:
    """评估一张 available 换挂单此刻能否领取；返回阻塞明细（空=可领）。"""
    blockers: list[dict[str, Any]] = []
    point = order["point"]
    target = order["target_house"]

    # 1) 本户已被别的进行中单占住（任意类型）
    for o in conn.execute(
        "SELECT order_no, kind, point FROM plate_orders "
        "WHERE job_id = ? AND status = 'claimed' AND id <> ? AND point = ?",
        (job_id, order["id"], point),
    ).fetchall():
        blockers.append({
            "code": "point_occupied",
            "message": f"本户 {point} 已有进行中的{KIND_CN.get(o['kind'], o['kind'])} {o['order_no']}，"
                       "需先完工或撤单。",
            "order_no": o["order_no"], "kind": o["kind"], "point": point,
        })

    # 2) 目标号已被别的进行中换挂单占用（目标号唯一，主要兜住同资源重复领/并发）
    if target is not None:
        for o in conn.execute(
            "SELECT order_no, kind, point FROM plate_orders "
            "WHERE job_id = ? AND status = 'claimed' AND id <> ? AND kind = 'swap' "
            "AND target_house = ?",
            (job_id, order["id"], target),
        ).fetchall():
            blockers.append({
                "code": "target_reserved",
                "message": f"目标号 {target} 已被工单 {o['order_no']}（{o['point']} 户）占用。",
                "order_no": o["order_no"], "point": o["point"], "house_no": target,
            })

        # 2b) 进行中的摘牌单正占着它要摘下的那个现挂号码
        for r in conn.execute(
            "SELECT o.order_no, o.point, ps.current_house AS house "
            "FROM plate_orders o JOIN plate_state ps "
            "  ON ps.job_id = o.job_id AND ps.point = o.point "
            "WHERE o.job_id = ? AND o.status = 'claimed' AND o.kind = 'removal' "
            "AND ps.current_house = ?",
            (job_id, target),
        ).fetchall():
            blockers.append({
                "code": "target_reserved",
                "message": f"目标号 {target} 正是摘牌单 {r['order_no']}（{r['point']} 户）"
                           "待摘下的号牌，已被该摘牌单占用。",
                "order_no": r["order_no"], "point": r["point"], "house_no": target,
            })

        # 3) 目标号仍在别户门口实挂
        for h in conn.execute(
            "SELECT point, current_house FROM plate_state "
            "WHERE job_id = ? AND current_house = ?",
            (job_id, target),
        ).fetchall():
            if h["point"] == point:
                continue  # 目标号已在本户（理论上 available 单不会出现）
            blockers.append({
                "code": "target_hung_elsewhere",
                "message": f"目标号 {target} 仍挂在 {h['point']} 户门口（该户实挂牌号 "
                           f"{h['current_house']}），需等该户换挂/摘牌释放。",
                "point": h["point"], "house_no": target,
            })

    # 去重（同一 order_no+code 可能由 2/2b 重复）
    seen: set[tuple] = set()
    deduped = []
    for b in blockers:
        key = (b["code"], b.get("order_no"), b.get("point"), b.get("house_no"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(b)
    return deduped


def _find_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    """枚举有向图中的简单环；边 P->Q 表示 P 的目标号此刻挂在 Q 户。

    用“环上最小点作为起点且只走 >= 起点的节点”保证每个环只输出一次。
    """
    cycles: list[list[str]] = []
    for start in sorted(graph):
        stack: list[tuple[str, list[str], set[str]]] = [(start, [start], {start})]
        while stack:
            node, path, visited = stack.pop()
            for nxt in graph.get(node, []):
                if nxt == start and len(path) >= 2:
                    cycles.append(path[:])
                elif nxt not in visited and nxt >= start:
                    stack.append((nxt, path + [nxt], visited | {nxt}))
    return cycles


def _board_from_conn(conn, job) -> dict[str, Any]:
    job_id = job["id"]
    state_rows = conn.execute(
        "SELECT * FROM plate_state WHERE job_id = ? ORDER BY point", (job_id,)
    ).fetchall()
    order_rows = conn.execute(
        "SELECT * FROM plate_orders WHERE job_id = ? ORDER BY id", (job_id,)
    ).fetchall()

    quota = _quota_summary(conn, job_id)
    quota_holder_points = {h["point"] for h in quota["holders"]}
    quota_reasons = {h["point"]: h["reasons"] for h in quota["holders"]}

    latest_swap: dict[str, Any] = {}
    active_order: dict[str, Any] = {}
    for o in order_rows:
        if o["kind"] == "swap":
            latest_swap[o["point"]] = o  # 按 id 升序，后者覆盖即最新单
        if o["status"] == "claimed":
            active_order[o["point"]] = o

    plates = []
    for s in state_rows:
        d = _state_to_dict(s)
        ls = latest_swap.get(s["point"])
        ao = active_order.get(s["point"])
        d["quota_holder"] = s["point"] in quota_holder_points
        d["quota_reasons"] = quota_reasons.get(s["point"], [])
        d["latest_swap_order_no"] = ls["order_no"] if ls else None
        d["latest_swap_status"] = ls["status"] if ls else None
        d["active_order_no"] = ao["order_no"] if ao else None
        d["active_kind"] = ao["kind"] if ao else None
        plates.append(d)

    orders = [_order_to_dict(o) for o in order_rows]

    claimable = []
    for o in order_rows:
        if o["status"] != "available" or o["kind"] != "swap":
            continue
        blockers = _blockers_for_swap(conn, job_id, o)
        claimable.append({
            "order_no": o["order_no"],
            "point": o["point"],
            "kind": "swap",
            "initial_house": o["initial_house"],
            "target_house": o["target_house"],
            "claimable": not blockers,
            "blockers": blockers,
        })

    # 依赖环：仅统计尚未完工换挂的户
    targets = {s["point"]: s["target_house"] for s in state_rows}
    currents = {s["point"]: s["current_house"] for s in state_rows}
    graph: dict[str, list[str]] = {}
    for p, target in targets.items():
        ls = latest_swap.get(p)
        if ls is not None and ls["status"] == "completed":
            continue
        if not target:
            continue
        for q, cur in currents.items():
            if q != p and cur is not None and cur == target:
                graph.setdefault(p, []).append(q)
    cycles = _find_cycles(graph)

    suggestions = []
    suggested_points: set[str] = set()
    for cyc in cycles:
        candidate = cyc[0]  # 环按最小点起枚举，cyc[0] 即环上字典序最小户
        if candidate in suggested_points:
            continue
        suggested_points.add(candidate)
        cand_state = next((s for s in state_rows if s["point"] == candidate), None)
        suggestions.append({
            "point": candidate,
            "cycle": cyc,
            "reason": (
                f"环 {cyc + [cyc[0]]} 中各户目标号互相挂在对方门口；"
                f"可先对 {candidate} 户领摘牌单破环（全街仅 1 个无牌名额）。"
            ),
            "current_house": cand_state["current_house"] if cand_state else None,
            "quota_holder": candidate in quota_holder_points,
        })

    occupancy = []
    for o in order_rows:
        if o["status"] != "claimed":
            continue
        held = [f"point:{o['point']}"]
        if o["kind"] == "swap" and o["target_house"]:
            held.append(f"house:{o['target_house']}")
        if o["kind"] == "removal":
            held.append("quota:no-plate")
            st = next((s for s in state_rows if s["point"] == o["point"]), None)
            if st is not None and st["current_house"] is not None:
                held.append(f"house:{st['current_house']}")
        occupancy.append({
            "order_no": o["order_no"],
            "kind": o["kind"],
            "point": o["point"],
            "held_resources": held,
        })

    progress = _progress(conn, job_id)
    return {
        "job": _job_to_dict(job),
        "quota": quota,
        "plates": plates,
        "orders": orders,
        "claimable_orders": claimable,
        "occupancy": occupancy,
        "cycles": [c + [c[0]] for c in cycles],
        "removal_suggestions": suggestions,
        "progress": progress,
        "message": "看板：各户实挂牌号、工单占用与可领情况；blockers 为空的换挂单可领。",
    }


# ---------- 领单 ----------

def claim_order(order_no: str) -> dict[str, Any]:
    """领取一张 available 换挂单：原子占用本户与目标号，冲突则等待。"""
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT * FROM plate_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            return _error("order_not_found", f"换牌工单 {order_no} 不存在。", order_no=order_no)

        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (row["job_id"],)).fetchone()
        if job is None:
            return _error("job_not_found", f"作业 {row['job_id']} 不存在。", job_id=row["job_id"])
        if job["status"] != "active":
            return _error("job_closed", f"作业 {job['job_no']} 已收尾关闭，不能再领单。",
                         job_no=job["job_no"])

        if row["kind"] != "swap":
            return _error("bad_order_kind",
                          f"{order_no} 是摘牌单，摘牌单请通过 POST /api/plate/removals 按户领取。",
                          order_no=order_no, kind=row["kind"])

        if row["status"] == "claimed":
            return _error("already_claimed",
                          f"换挂单 {order_no} 已被领取（{row['point']}，目标号 {row['target_house']}）。",
                          order=_order_to_dict(row))
        if row["status"] == "completed":
            return _error("order_completed", f"换挂单 {order_no} 已完工。",
                          order=_order_to_dict(row))
        if row["status"] == "cancelled":
            reissue = conn.execute(
                "SELECT order_no FROM plate_orders WHERE reissue_of = ? "
                "ORDER BY id DESC LIMIT 1", (order_no,)
            ).fetchone()
            return _error(
                "order_cancelled",
                f"换挂单 {order_no} 已撤单，占用已解除；请领取撤单后补发的新单"
                f" {reissue['order_no'] if reissue else '（无补发单）'}。",
                order_no=order_no,
                reissued_order_no=reissue["order_no"] if reissue else None,
            )

        blockers = _blockers_for_swap(conn, row["job_id"], row)
        if blockers:
            return _error(
                "not_claimable",
                f"换挂单 {order_no}（{row['point']}→目标号 {row['target_house']}）"
                "当前资源未释放，需等待；请按 blockers 安排先完工的工单或先领摘牌单破环。",
                order_no=order_no, point=row["point"],
                target_house=row["target_house"], blockers=blockers,
            )

        conn.execute(
            "UPDATE plate_orders SET status = 'claimed', claimed_at = datetime('now') "
            "WHERE id = ?", (row["id"],),
        )
        fresh = conn.execute("SELECT * FROM plate_orders WHERE id = ?", (row["id"],)).fetchone()
        data = _order_to_dict(fresh)
        data["occupies"] = {"point": row["point"], "target_house": row["target_house"]}
        data["message"] = (
            f"已领换挂单 {order_no}：占住 {row['point']} 户与目标号 {row['target_house']}；"
            "互不冲突的工单可同时施工，完工后凭单号报完工。"
        )
        return data


def claim_removal(job_id: int, point: str, reason: Optional[str] = None) -> dict[str, Any]:
    """为指定户领取摘牌单（即建即领），同时占住全街唯一无牌名额。"""
    point = str(point).strip()
    with write_transaction() as conn:
        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            return _error("job_not_found", f"换牌作业 {job_id} 不存在。", job_id=job_id)
        if job["status"] != "active":
            return _error("job_closed", f"作业 {job['job_no']} 已收尾关闭，不能再领摘牌单。",
                         job_no=job["job_no"])

        state = conn.execute(
            "SELECT * FROM plate_state WHERE job_id = ? AND point = ?", (job_id, point)
        ).fetchone()
        if state is None:
            return _error("point_not_in_job",
                          f"投递点 {point} 不在作业 {job['job_no']} 的对照覆盖范围内。",
                          job_id=job_id, point=point)

        busy = conn.execute(
            "SELECT * FROM plate_orders WHERE job_id = ? AND point = ? AND status = 'claimed' "
            "ORDER BY id LIMIT 1",
            (job_id, point),
        ).fetchone()
        if busy is not None:
            return _error(
                "point_occupied",
                f"{point} 户已有进行中的{KIND_CN.get(busy['kind'], busy['kind'])} "
                f"{busy['order_no']}，不能重复领单。",
                active_order=_order_to_dict(busy),
            )

        latest_swap = conn.execute(
            "SELECT * FROM plate_orders WHERE job_id = ? AND point = ? AND kind = 'swap' "
            "ORDER BY id DESC LIMIT 1",
            (job_id, point),
        ).fetchone()
        if latest_swap is not None and latest_swap["status"] == "completed":
            return _error(
                "swap_already_completed",
                f"{point} 户换挂单 {latest_swap['order_no']} 已完工、实挂已是目标号 "
                f"{state['target_house']}，无需再摘牌。",
                order_no=latest_swap["order_no"],
            )

        if state["current_house"] is None:
            return _error(
                "already_no_plate",
                f"{point} 户已处于无牌状态（摘牌已完工）；请直接领取并完工其换挂补挂单 "
                f"{latest_swap['order_no'] if latest_swap else ''}。",
                point=point, swap_order_no=latest_swap["order_no"] if latest_swap else None,
            )

        holders = _quota_holders(conn, job_id)
        others = {p: rs for p, rs in holders.items() if p != point}
        if others:
            holder_point = sorted(others)[0]
            return _error(
                "no_plate_quota_busy",
                f"全街最多允许 {MAX_PLATELESS_HOUSEHOLDS} 户暂时无牌；当前名额已被 "
                f"{holder_point} 户占用（{ '；'.join(others[holder_point]) }），"
                "须等该户补挂完工，或撤掉其未动工的摘牌单。",
                max_plateless=MAX_PLATELESS_HOUSEHOLDS,
                holders=_quota_summary(conn, job_id)["holders"],
            )

        order_no = _next_order_no(conn, "removal")
        conn.execute(
            "INSERT INTO plate_orders "
            "(order_no, job_id, point, kind, initial_house, target_house, status, "
            " claimed_at, reason) "
            "VALUES (?, ?, ?, 'removal', ?, NULL, 'claimed', datetime('now'), ?)",
            (order_no, job_id, point, state["initial_house"], reason),
        )
        row = conn.execute(
            "SELECT * FROM plate_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        data = _order_to_dict(row)
        data["quota"] = _quota_summary(conn, job_id)
        data["message"] = (
            f"已领摘牌单 {order_no}：{point} 户现挂 {state['current_house']} 号旧牌将摘下；"
            f"本单即刻占住全街唯一无牌名额，直到该户换挂补挂完工；未动工可撤单释放名额。"
        )
        return data


# ---------- 完工 / 撤单 ----------

def complete_order(order_no: str) -> dict[str, Any]:
    """凭单号报完工：此时才改实挂牌号。撤过的单一律拒绝。"""
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT * FROM plate_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            return _error("order_not_found", f"换牌工单 {order_no} 不存在。", order_no=order_no)

        if row["status"] == "completed":
            state = conn.execute(
                "SELECT * FROM plate_state WHERE job_id = ? AND point = ?",
                (row["job_id"], row["point"]),
            ).fetchone()
            data = _order_to_dict(row)
            data["idempotent"] = True
            data["point_state"] = _state_to_dict(state) if state else None
            data["message"] = f"工单 {order_no} 已报过完工，返回原记录，不重复改牌。"
            return data

        if row["status"] == "cancelled":
            return _error(
                "order_cancelled",
                f"工单 {order_no} 已撤单，撤过的单不能再报完工；请使用撤单后补发的新单。",
                order_no=order_no, cancelled_at=row["cancelled_at"],
            )

        if row["status"] == "available":
            return _error(
                "order_not_claimed",
                f"工单 {order_no} 还是可领取状态，尚未领单，不能报完工。",
                order_no=order_no,
            )

        # status == claimed：落地状态变更
        if row["kind"] == "swap":
            conn.execute(
                "UPDATE plate_state SET current_house = ?, updated_at = datetime('now') "
                "WHERE job_id = ? AND point = ?",
                (row["target_house"], row["job_id"], row["point"]),
            )
            conn.execute(
                "UPDATE plate_orders SET status = 'completed', completed_at = datetime('now') "
                "WHERE id = ?", (row["id"],),
            )
            action = (f"换挂完工：{row['point']} 户实挂牌号 {row['initial_house']} → "
                      f"目标号 {row['target_house']}。")
        else:
            state = conn.execute(
                "SELECT current_house FROM plate_state WHERE job_id = ? AND point = ?",
                (row["job_id"], row["point"]),
            ).fetchone()
            removed = state["current_house"] if state is not None else None
            if removed is None:
                return _error(
                    "nothing_to_remove",
                    f"{row['point']} 户当前已无牌，摘牌单 {order_no} 无牌可摘，请核对。",
                    order_no=order_no,
                )
            conn.execute(
                "UPDATE plate_state SET current_house = NULL, updated_at = datetime('now') "
                "WHERE job_id = ? AND point = ?",
                (row["job_id"], row["point"]),
            )
            conn.execute(
                "UPDATE plate_orders SET status = 'completed', completed_at = datetime('now'), "
                "removed_house = ? WHERE id = ?",
                (removed, row["id"]),
            )
            action = (f"摘牌完工：{row['point']} 户 {removed} 号牌已摘下，该户暂时无牌；"
                      "无牌名额继续占用，待其换挂补挂完工。")

        fresh = conn.execute("SELECT * FROM plate_orders WHERE id = ?", (row["id"],)).fetchone()
        state = conn.execute(
            "SELECT * FROM plate_state WHERE job_id = ? AND point = ?",
            (row["job_id"], row["point"]),
        ).fetchone()
        data = _order_to_dict(fresh)
        data["point_state"] = _state_to_dict(state)
        data["quota"] = _quota_summary(conn, row["job_id"])
        data["progress"] = _progress(conn, row["job_id"])
        data["message"] = action
        return data


def cancel_order(order_no: str, reason: Optional[str] = None) -> dict[str, Any]:
    """未动工（claimed 未完工）撤单：解除本单占用；换挂单补发新可领单。"""
    with write_transaction() as conn:
        row = conn.execute(
            "SELECT * FROM plate_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            return _error("order_not_found", f"换牌工单 {order_no} 不存在。", order_no=order_no)

        if row["status"] == "cancelled":
            data = {
                "cancelled": _order_to_dict(row),
                "reissued": None,
                "idempotent": True,
                "message": f"工单 {order_no} 此前已撤单。",
            }
            reissue = conn.execute(
                "SELECT * FROM plate_orders WHERE reissue_of = ? ORDER BY id DESC LIMIT 1",
                (order_no,),
            ).fetchone()
            if reissue is not None:
                data["reissued"] = _order_to_dict(reissue)
            return data

        if row["status"] == "completed":
            return _error("order_completed",
                          f"工单 {order_no} 已完工，不能撤单。", order=_order_to_dict(row))

        if row["status"] == "available":
            return _error(
                "order_not_claimed",
                f"工单 {order_no} 尚未被领取、不占用任何资源；直接领取即可，无需撤单。",
                order_no=order_no,
            )

        conn.execute(
            "UPDATE plate_orders SET status = 'cancelled', cancelled_at = datetime('now'), "
            "cancel_reason = ? WHERE id = ?",
            (reason or None, row["id"]),
        )
        cancelled_row = conn.execute(
            "SELECT * FROM plate_orders WHERE id = ?", (row["id"],)
        ).fetchone()
        cancelled = _order_to_dict(cancelled_row)

        reissued = None
        if row["kind"] == "swap":
            new_no = _next_order_no(conn, "swap")
            conn.execute(
                "INSERT INTO plate_orders "
                "(order_no, job_id, point, kind, initial_house, target_house, status, reissue_of) "
                "VALUES (?, ?, ?, 'swap', ?, ?, 'available', ?)",
                (new_no, row["job_id"], row["point"], row["initial_house"],
                 row["target_house"], order_no),
            )
            new_row = conn.execute(
                "SELECT * FROM plate_orders WHERE order_no = ?", (new_no,)
            ).fetchone()
            reissued = _order_to_dict(new_row)
            message = (f"已撤换挂单 {order_no}，本户与目标号 {row['target_house']} 的占用已解除；"
                       f"已补发新单 {new_no}（仍为可领取），可重新领单；旧单 {order_no} "
                       "再报完工将被拒绝。")
        else:
            message = (f"已撤摘牌单 {order_no}：本户与全街唯一无牌名额的占用已解除，"
                       "实挂牌号未改动；需要时可重新领摘牌单。")

        return {"cancelled": cancelled, "reissued": reissued,
                "order_no": order_no, "message": message}


def close_job(job_id: int) -> dict[str, Any]:
    """全部换挂到位且无进行中单时，收尾关闭作业。"""
    with write_transaction() as conn:
        job = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            return _error("job_not_found", f"换牌作业 {job_id} 不存在。", job_id=job_id)
        if job["status"] == "closed":
            return {"job": _job_to_dict(job), "idempotent": True,
                    "message": f"作业 {job['job_no']} 已关闭。"}

        progress = _progress(conn, job_id)
        claimed = conn.execute(
            "SELECT COUNT(*) FROM plate_orders WHERE job_id = ? AND status = 'claimed'",
            (job_id,),
        ).fetchone()[0]
        unfinished = conn.execute(
            "SELECT point, current_house, target_house FROM plate_state "
            "WHERE job_id = ? AND (current_house IS NULL OR current_house <> target_house)",
            (job_id,),
        ).fetchall()
        if claimed or unfinished:
            return _error(
                "job_not_finished",
                "作业尚有未完成项：存在已领未完工工单或实挂牌未全部达到目标号，不能关闭。",
                progress=progress,
                unfinished_points=[dict(r) for r in unfinished],
            )

        conn.execute(
            "UPDATE plate_jobs SET status = 'closed', closed_at = datetime('now') WHERE id = ?",
            (job_id,),
        )
        fresh = conn.execute("SELECT * FROM plate_jobs WHERE id = ?", (job_id,)).fetchone()
        return {"job": _job_to_dict(fresh), "progress": progress,
                "message": f"作业 {fresh['job_no']} 全部 {progress['points_total']} 户"
                           "实挂牌均已达到目标号，收尾关闭。"}
