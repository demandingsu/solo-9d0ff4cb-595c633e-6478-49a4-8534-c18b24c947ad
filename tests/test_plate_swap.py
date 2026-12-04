"""换挂牌作业端到端自测：领单占用、换环摘牌破环、唯一无牌名额、撤单重领与完工拒绝。

运行：
    /tmp/plate-venv/bin/python -m pytest tests/test_plate_swap.py -v
（容器内为 pytest tests/ -v）
"""
from __future__ import annotations

import importlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def plate_env(tmp_path, monkeypatch):
    db_file = tmp_path / "plate.db"
    monkeypatch.setenv("DELIVERY_DB", str(db_file))

    import app.database as database
    import app.plate_services as plate_services
    import app.plate_router as plate_router
    import app.main as main

    importlib.reload(database)
    importlib.reload(plate_services)
    importlib.reload(plate_router)
    importlib.reload(main)
    database.init_db(seed=True)

    with TestClient(main.app) as c:
        yield c, plate_services


def create_batch(client, entries, reason="测试批次"):
    r = client.post("/api/mappings/correction",
                    json={"entries": entries, "reason": reason})
    assert r.status_code == 200, r.text
    return r.json()["batch_id"]


# 种子批次 1：old A=18 B=20 C=22；new A=24 B=18 C=20（链式占用）
SEED_CHAIN = [
    {"version": "old", "house_no": "18", "point": "P-A"},
    {"version": "old", "house_no": "20", "point": "P-B"},
    {"version": "old", "house_no": "22", "point": "P-C"},
    {"version": "new", "house_no": "24", "point": "P-A"},
    {"version": "new", "house_no": "18", "point": "P-B"},
    {"version": "new", "house_no": "20", "point": "P-C"},
]

# 纯互换环：A 旧 18 目标 20（现挂 B），B 旧 20 目标 18（现挂 A）
MUTUAL_SWAP = [
    {"version": "old", "house_no": "18", "point": "P-A"},
    {"version": "old", "house_no": "20", "point": "P-B"},
    {"version": "new", "house_no": "20", "point": "P-A"},
    {"version": "new", "house_no": "18", "point": "P-B"},
]

# 互不相交的两个单向改号（目标号都是旧表没有的新号）
DISJOINT = [
    {"version": "old", "house_no": "30", "point": "P-D"},
    {"version": "old", "house_no": "32", "point": "P-E"},
    {"version": "new", "house_no": "40", "point": "P-D"},
    {"version": "new", "house_no": "42", "point": "P-E"},
]


# ---------- 1. 开工校验 ----------

def test_start_job_on_seed_batch_builds_state_and_tickets(plate_env):
    client, _ = plate_env
    r = client.post("/api/plate/jobs", json={"batch_id": 1, "street": "幸福街"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job"]["job_no"] == "PJ-000001"
    assert body["job"]["status"] == "active"
    assert body["created_swap_orders"] == ["HG-000001", "HG-000002", "HG-000003"]

    board = body["board"]
    plates = {p["point"]: p for p in board["plates"]}
    # 旧版即起初实挂牌号
    assert plates["P-A"]["current_house"] == "18"
    assert plates["P-A"]["initial_house"] == "18"
    assert plates["P-A"]["target_house"] == "24"
    assert plates["P-B"]["current_house"] == "20"
    assert plates["P-C"]["current_house"] == "22"

    claimable = {c["order_no"]: c for c in board["claimable_orders"]}
    assert claimable["HG-000001"]["claimable"] is True        # A 目标 24 无人挂
    assert claimable["HG-000002"]["claimable"] is False       # B 目标 18 挂在 A
    codes_b = {b["code"] for b in claimable["HG-000002"]["blockers"]}
    assert "target_hung_elsewhere" in codes_b
    assert claimable["HG-000003"]["claimable"] is False       # C 目标 20 挂在 B

    # 健康检查带出当前作业
    assert client.get("/health").json()["active_plate_job_no"] == "PJ-000001"
    # 当前作业看板接口
    cur = client.get("/api/plate/jobs/current")
    assert cur.status_code == 200 and cur.json()["job"]["job_no"] == "PJ-000001"


def test_start_requires_existing_applied_batch(plate_env):
    client, _ = plate_env
    r = client.post("/api/plate/jobs", json={"batch_id": 999})
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "batch_not_found"

    # 重号更正产生 rejected 批次（更正接口对退回批次返回 422，审计批次仍落库），不能开工
    resp = client.post("/api/mappings/correction", json={"entries": [
        {"version": "old", "house_no": "1", "point": "P-A"},
        {"version": "old", "house_no": "1", "point": "P-X"},
    ]})
    assert resp.status_code == 422
    rejected = resp.json()["detail"]
    assert rejected["status"] == "rejected"
    r = client.post("/api/plate/jobs", json={"batch_id": rejected["batch_id"]})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "batch_not_applied"


def test_start_rejects_coverage_mismatch(plate_env):
    client, _ = plate_env
    bid = create_batch(client, [
        {"version": "old", "house_no": "1", "point": "P-A"},
        {"version": "old", "house_no": "2", "point": "P-B"},
        {"version": "new", "house_no": "10", "point": "P-A"},
        {"version": "new", "house_no": "11", "point": "P-C"},
    ])
    r = client.post("/api/plate/jobs", json={"batch_id": bid})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "coverage_mismatch"
    assert detail["only_in_old"] == ["P-B"]
    assert detail["only_in_new"] == ["P-C"]


def test_start_rejects_point_with_two_numbers_per_version(plate_env):
    client, _ = plate_env
    bid = create_batch(client, [
        {"version": "old", "house_no": "1", "point": "P-A"},
        {"version": "old", "house_no": "2", "point": "P-A"},  # 同点两号
        {"version": "new", "house_no": "10", "point": "P-A"},
    ])
    r = client.post("/api/plate/jobs", json={"batch_id": bid})
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "point_multiple_numbers"


def test_only_one_active_job_and_close_allows_next(plate_env):
    client, _ = plate_env
    r = client.post("/api/plate/jobs", json={"batch_id": 1})
    assert r.status_code == 200
    r2 = client.post("/api/plate/jobs", json={"batch_id": 1})
    assert r2.status_code == 409
    assert r2.json()["detail"]["error"] == "job_already_active"

    # 未完工不能关闭
    r = client.post("/api/plate/jobs/1/close")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "job_not_finished"

    # 按链顺序完工三张单
    for no in ("HG-000001", "HG-000002", "HG-000003"):
        assert client.post(f"/api/plate/orders/{no}/claim").status_code == 200
        assert client.post(f"/api/plate/orders/{no}/complete").status_code == 200

    r = client.post("/api/plate/jobs/1/close")
    assert r.status_code == 200, r.text
    assert r.json()["job"]["status"] == "closed"

    # 关闭后不能再领单
    r = client.post("/api/plate/orders/HG-000001/claim")  # 已完工单
    assert r.status_code == 409
    # 已关闭作业也不能领摘牌单
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "job_closed"

    # 关闭后允许开第二次作业（一次作业约束针对 active）
    r = client.post("/api/plate/jobs", json={"batch_id": 1})
    assert r.status_code == 200
    assert r.json()["job"]["job_no"] == "PJ-000002"


# ---------- 2. 链式占用：领单等待 + 完工才改实挂 ----------

def test_chain_claim_wait_and_completion_changes_plate(plate_env):
    client, _ = plate_env
    client.post("/api/plate/jobs", json={"batch_id": 1})

    # 领 A 的换挂单（目标 24 空闲）
    r = client.post("/api/plate/orders/HG-000001/claim")
    assert r.status_code == 200
    assert r.json()["status"] == "claimed"
    assert r.json()["occupies"] == {"point": "P-A", "target_house": "24"}

    # 已领未完工：实挂牌号不变
    board = client.get("/api/plate/jobs/1/board").json()
    pa = next(p for p in board["plates"] if p["point"] == "P-A")
    assert pa["current_house"] == "18"

    # A 未完工时 B 不能领：目标 18 仍挂在 A
    r = client.post("/api/plate/orders/HG-000002/claim")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "not_claimable"
    assert any(b["code"] == "target_hung_elsewhere" and b["point"] == "P-A"
               for b in detail["blockers"])

    # 重复领同一单 -> already_claimed
    r = client.post("/api/plate/orders/HG-000001/claim")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "already_claimed"

    # 报完工 A -> 实挂改为 24
    r = client.post("/api/plate/orders/HG-000001/complete")
    assert r.status_code == 200
    assert r.json()["status"] == "completed"
    assert r.json()["point_state"]["current_house"] == "24"

    # 重复完工幂等，不重复改牌
    r2 = client.post("/api/plate/orders/HG-000001/complete")
    assert r2.status_code == 200 and r2.json().get("idempotent") is True

    # 现在 B、C 依次可领可完工
    assert client.post("/api/plate/orders/HG-000002/claim").status_code == 200
    r = client.post("/api/plate/orders/HG-000002/complete")
    assert r.json()["point_state"]["current_house"] == "18"
    assert client.post("/api/plate/orders/HG-000003/claim").status_code == 200
    r = client.post("/api/plate/orders/HG-000003/complete")
    assert r.json()["point_state"]["current_house"] == "20"

    board = client.get("/api/plate/jobs/1/board").json()
    assert board["progress"]["all_in_place"] is True
    assert board["quota"]["used"] == 0
    assert board["cycles"] == []


def test_complete_unclaimed_and_unknown_order_rejected(plate_env):
    client, _ = plate_env
    client.post("/api/plate/jobs", json={"batch_id": 1})
    r = client.post("/api/plate/orders/HG-000001/complete")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "order_not_claimed"

    r = client.post("/api/plate/orders/HG-999999/complete")
    assert r.status_code == 404


# ---------- 3. 互换环：摘牌破环（核心实测项） ----------

def test_removal_breaks_mutual_swap_cycle(plate_env):
    client, _ = plate_env
    bid = create_batch(client, MUTUAL_SWAP)
    r = client.post("/api/plate/jobs", json={"batch_id": bid})
    assert r.status_code == 200, r.text
    # 新作业 id=1（本测试库只有这一个作业），工单 id 从 1 开始：HG-000001=P-A, HG-000002=P-B
    board = r.json()["board"]
    assert board["cycles"] == [["P-A", "P-B", "P-A"]]
    assert board["removal_suggestions"][0]["point"] == "P-A"

    # 两户的换挂单互相阻塞
    r_a = client.post("/api/plate/orders/HG-000001/claim")
    assert r_a.status_code == 409
    assert any(b["code"] == "target_hung_elsewhere" and b["point"] == "P-B"
               for b in r_a.json()["detail"]["blockers"])
    r_b = client.post("/api/plate/orders/HG-000002/claim")
    assert r_b.status_code == 409
    assert any(b["code"] == "target_hung_elsewhere" and b["point"] == "P-A"
               for b in r_b.json()["detail"]["blockers"])

    # 先给 A 领摘牌单 -> 占住唯一无牌名额
    r = client.post("/api/plate/removals",
                    json={"job_id": 1, "point": "P-A", "reason": "互换环先摘 A"})
    assert r.status_code == 200, r.text
    removal = r.json()
    assert removal["order_no"] == "ZP-000001"
    assert removal["kind"] == "removal" and removal["status"] == "claimed"
    assert removal["quota"]["used"] == 1
    assert removal["quota"]["holders"][0]["point"] == "P-A"

    # 名额已占：B 不能再领摘牌单
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-B"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "no_plate_quota_busy"

    # A 本户已有进行中单，不能重复领摘牌
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "point_occupied"

    # 摘牌单已领但未完工：A 的实挂仍是 18（完工才改牌）
    board = client.get("/api/plate/jobs/1/board").json()
    pa = next(p for p in board["plates"] if p["point"] == "P-A")
    assert pa["current_house"] == "18"
    assert pa["quota_holder"] is True
    occ = {(o["order_no"], tuple(o["held_resources"])) for o in board["occupancy"]}
    assert ("ZP-000001", ("point:P-A", "quota:no-plate", "house:18")) in occ

    # 摘牌完工：A 暂时无牌，摘下 18；名额仍由 A 占着（待补挂）
    r = client.post("/api/plate/orders/ZP-000001/complete")
    assert r.status_code == 200, r.text
    done = r.json()
    assert done["status"] == "completed"
    assert done["removed_house"] == "18"
    assert done["point_state"]["current_house"] is None
    assert done["quota"]["used"] == 1
    assert done["quota"]["holders"][0]["point"] == "P-A"

    # B 的目标 18 已不在任何户门口 -> B 换挂可领、可完工
    r = client.post("/api/plate/orders/HG-000002/claim")
    assert r.status_code == 200, r.text
    assert r.json()["occupies"]["target_house"] == "18"
    r = client.post("/api/plate/orders/HG-000002/complete")
    assert r.status_code == 200
    assert r.json()["point_state"]["current_house"] == "18"

    # B 完工后 20 从 B 门口释放 -> A 的换挂（补挂）可领可完工
    r = client.post("/api/plate/orders/HG-000001/claim")
    assert r.status_code == 200, r.text
    r = client.post("/api/plate/orders/HG-000001/complete")
    assert r.status_code == 200
    assert r.json()["point_state"]["current_house"] == "20"

    board = client.get("/api/plate/jobs/1/board").json()
    plates = {p["point"]: p for p in board["plates"]}
    assert plates["P-A"]["current_house"] == "20"   # A 达成目标
    assert plates["P-B"]["current_house"] == "18"   # B 达成目标
    assert board["quota"]["used"] == 0               # 补挂完工，名额释放
    assert board["cycles"] == []
    assert board["progress"]["all_in_place"] is True

    r = client.post("/api/plate/jobs/1/close")
    assert r.status_code == 200


def test_removal_break_cycle_from_other_side(plate_env):
    """对称地：环上选 B 先摘也能解开。"""
    client, _ = plate_env
    bid = create_batch(client, MUTUAL_SWAP)
    client.post("/api/plate/jobs", json={"batch_id": bid})

    assert client.post("/api/plate/removals",
                       json={"job_id": 1, "point": "P-B"}).status_code == 200
    assert client.post("/api/plate/orders/ZP-000001/complete").status_code == 200
    # A 目标 20：B 已无牌 -> A 先通
    assert client.post("/api/plate/orders/HG-000001/claim").status_code == 200
    assert client.post("/api/plate/orders/HG-000001/complete").json()["point_state"]["current_house"] == "20"
    # 再 B 补挂目标 18（此时 A 已是 20，18 空闲）
    assert client.post("/api/plate/orders/HG-000002/claim").status_code == 200
    assert client.post("/api/plate/orders/HG-000002/complete").json()["point_state"]["current_house"] == "18"
    board = client.get("/api/plate/jobs/1/board").json()
    assert board["progress"]["all_in_place"] is True


def test_removal_unknown_point_and_already_plateless(plate_env):
    client, _ = plate_env
    bid = create_batch(client, MUTUAL_SWAP)
    client.post("/api/plate/jobs", json={"batch_id": bid})

    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-Z"})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "point_not_in_job"

    client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    client.post("/api/plate/orders/ZP-000001/complete")
    # A 已无牌：再领摘牌单应引导去补挂换挂单
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "already_no_plate"


# ---------- 4. 撤单：解除占用 + 补发新单 + 旧单完工拒绝（核心实测项） ----------

def test_cancel_claimed_swap_releases_and_reissue_allows_reclaim(plate_env):
    client, _ = plate_env
    client.post("/api/plate/jobs", json={"batch_id": 1})

    # HG-000001（P-A -> 24）可领；领后占住本户
    assert client.post("/api/plate/orders/HG-000001/claim").status_code == 200
    # 本户被占：此时给 A 领摘牌单被拒
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "point_occupied"

    # 未动工撤单
    r = client.post("/api/plate/orders/HG-000001/cancel", json={"reason": "工长临时调人"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cancelled"]["order_no"] == "HG-000001"
    assert body["cancelled"]["status"] == "cancelled"
    new_no = body["reissued"]["order_no"]
    assert new_no == "HG-000004"          # 新行新单号，不复活旧单
    assert body["reissued"]["status"] == "available"
    assert body["reissued"]["reissue_of"] == "HG-000001"

    # 旧单再报完工 -> 拒绝
    r = client.post("/api/plate/orders/HG-000001/complete")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "order_cancelled"

    # 对旧单再领 -> 拒绝并提示新单号
    r = client.post("/api/plate/orders/HG-000001/claim")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "order_cancelled"
    assert r.json()["detail"]["reissued_order_no"] == "HG-000004"

    # 占用已解除：现在可以给 A 领摘牌单（说明本户锁释放）
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 200, r.text
    assert r.json()["order_no"] == "ZP-000001"
    # 撤掉这张摘牌单（未动工）-> 名额释放
    r = client.post("/api/plate/orders/ZP-000001/cancel", json={"reason": "不摘了"})
    assert r.status_code == 200
    assert r.json()["cancelled"]["kind"] == "removal"
    board = client.get("/api/plate/jobs/1/board").json()
    assert board["quota"]["used"] == 0

    # 撤单后重领换挂：领补发的新单并完工，A 改到目标 24
    r = client.post(f"/api/plate/orders/{new_no}/claim")
    assert r.status_code == 200, r.text
    assert r.json()["order_no"] == new_no and r.json()["status"] == "claimed"
    r = client.post(f"/api/plate/orders/{new_no}/complete")
    assert r.status_code == 200
    assert r.json()["point_state"]["current_house"] == "24"

    # 被撤旧单的状态在查询中仍可追溯
    old = client.get("/api/plate/orders/HG-000001").json()
    assert old["status"] == "cancelled" and old["cancel_reason"] == "工长临时调人"


def test_cancel_rules_available_and_completed(plate_env):
    client, _ = plate_env
    client.post("/api/plate/jobs", json={"batch_id": 1})

    # 未领取的单不占资源，不能撤
    r = client.post("/api/plate/orders/HG-000001/cancel", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "order_not_claimed"

    client.post("/api/plate/orders/HG-000001/claim")
    client.post("/api/plate/orders/HG-000001/complete")
    # 已完工不能撤
    r = client.post("/api/plate/orders/HG-000001/cancel", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "order_completed"

    r = client.post("/api/plate/orders/HG-424242/cancel", json={})
    assert r.status_code == 404


def test_cancel_removal_releases_quota_and_can_reclaim(plate_env):
    client, _ = plate_env
    bid = create_batch(client, MUTUAL_SWAP)
    client.post("/api/plate/jobs", json={"batch_id": bid})

    assert client.post("/api/plate/removals",
                       json={"job_id": 1, "point": "P-A"}).status_code == 200
    # 撤掉未动工摘牌单
    r = client.post("/api/plate/orders/ZP-000001/cancel", json={"reason": "改方案"})
    assert r.status_code == 200
    assert r.json()["reissued"] is None
    # 名额释放、实挂未动
    board = client.get("/api/plate/jobs/1/board").json()
    assert board["quota"]["used"] == 0
    pa = next(p for p in board["plates"] if p["point"] == "P-A")
    assert pa["current_house"] == "18"
    # 可以重新领摘牌单（新单号 ZP-000002）
    r = client.post("/api/plate/removals", json={"job_id": 1, "point": "P-A"})
    assert r.status_code == 200
    assert r.json()["order_no"] == "ZP-000002"
    # 旧摘牌单报完工被拒
    r = client.post("/api/plate/orders/ZP-000001/complete")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "order_cancelled"


# ---------- 5. 并发：互不冲突可同时领；同一单并发只成一个 ----------

def test_concurrent_claims_disjoint_and_same_ticket(plate_env):
    client, plate_services = plate_env
    bid = create_batch(client, DISJOINT)
    started = client.post("/api/plate/jobs", json={"batch_id": bid}).json()
    assert started["job"]["job_no"] == "PJ-000001"
    # 两张换挂单 HG-000001(P-D->40)、HG-000002(P-E->42) 均立即可领

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(plate_services.claim_order, "HG-000001")
        f2 = pool.submit(plate_services.claim_order, "HG-000002")
        r1, r2 = f1.result(), f2.result()
    assert "error" not in r1, r1
    assert "error" not in r2, r2
    assert r1["status"] == "claimed" and r2["status"] == "claimed"

    board = client.get("/api/plate/jobs/1/board").json()
    assert board["progress"]["order_status_counts"]["claimed"] == 2
    held = {o["order_no"]: o["held_resources"] for o in board["occupancy"]}
    assert "house:40" in held["HG-000001"]
    assert "house:42" in held["HG-000002"]

    # 同一单号并发领取：写锁串行化，恰好一个成功、一个 already_claimed
    # 先把 HG-000001 撤掉补发新单不合适；改为对 HG-000002 再并发抢（它已 claimed，
    # 两个新请求都会看到 claimed——这里改用一张全新库场景的同单竞争：
    # 撤掉 HG-000002 -> 补发 HG-000004(?) 序号取决于插入顺序，直接从看板取新单号）
    cancel = client.post("/api/plate/orders/HG-000002/cancel", json={}).json()
    new_no = cancel["reissued"]["order_no"]
    assert cancel["cancelled"]["status"] == "cancelled"

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(plate_services.claim_order, new_no) for _ in range(4)]
        results = [f.result() for f in futures]
    successes = [r for r in results if "error" not in r]
    conflicts = [r for r in results if r.get("error") == "already_claimed"]
    assert len(successes) == 1, results
    assert len(conflicts) == 3, results


# ---------- 6. 作业列表与工单查询 ----------

def test_jobs_list_and_order_get(plate_env):
    client, _ = plate_env
    client.post("/api/plate/jobs", json={"batch_id": 1, "street": "建设路"})
    jobs = client.get("/api/plate/jobs").json()["jobs"]
    assert len(jobs) == 1
    assert jobs[0]["street"] == "建设路"
    assert jobs[0]["progress"]["points_total"] == 3

    r = client.get("/api/plate/orders/HG-000002")
    assert r.status_code == 200
    assert r.json()["point"] == "P-B"
    assert r.json()["kind_cn"] == "换挂单"

    r = client.get("/api/plate/jobs/42/board")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "job_not_found"

    r = client.get("/api/plate/jobs/current")
    assert r.status_code == 200
