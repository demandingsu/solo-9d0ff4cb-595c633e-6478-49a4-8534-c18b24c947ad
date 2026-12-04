"""端到端自测：通过 FastAPI TestClient 走全部业务规则。

运行：
    PYTHONPATH=/tmp/pylibs python -m pytest tests/ -v
（容器内为 pytest tests/ -v）
"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DELIVERY_DB", str(db_file))

    import app.database as database
    import app.services as services
    import app.main as main
    importlib.reload(database)
    importlib.reload(services)
    importlib.reload(main)
    database.init_db(seed=True)

    with TestClient(main.app) as c:
        yield c


# ---------- 1. 同号歧义：缺标两版都查，18 号命中两户 ----------

def test_ambiguous_18_without_version_returns_candidates(client):
    r = client.post("/api/resolve", json={"envelope_house": "18"})
    assert r.status_code == 200
    body = r.json()
    assert body["result"] == "candidates"
    assert body["candidate_points"] == ["P-A", "P-B"]
    assert body["versions_checked"] == ["old", "new"]

    # 歧义状态出单应被拒（409），候选待核
    r = client.post("/api/orders", json={"mail_no": "M1001", "envelope_house": "18"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "candidates"


def test_version_filter_pins_single_delivery_point(client):
    # 带旧版标记：18 号只查旧版 -> 唯一 P-A，现门牌 24
    r = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "old"})
    assert r.status_code == 200
    body = r.json()
    assert body["point"] == "P-A"
    assert body["current_house"] == "24"
    assert body["order_no"].startswith("DO-")

    # 带新版标记：18 号 -> P-B，现门牌 18
    r = client.post("/api/orders", json={
        "mail_no": "M1002", "envelope_house": "18", "version": "new"})
    assert r.status_code == 200
    body = r.json()
    assert body["point"] == "P-B"
    assert body["current_house"] == "18"


def test_not_found_house(client):
    r = client.post("/api/resolve", json={"envelope_house": "99"})
    assert r.status_code == 200
    assert r.json()["result"] == "not_found"

    r = client.post("/api/orders", json={"mail_no": "M1001", "envelope_house": "99"})
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "not_found"


# ---------- 2. 正常确认 + 重复确认幂等 ----------

def test_confirm_success_and_idempotent_repeat(client):
    r = client.post("/api/orders", json={
        "mail_no": "M1002", "envelope_house": "18", "version": "new"})
    order_no = r.json()["order_no"]

    r = client.post("/api/deliveries/confirm", json={"order_no": order_no})
    assert r.status_code == 200
    assert r.json()["status"] == "confirmed"
    first = r.json()

    # 再次确认同一邮件（即使换了新单号）：返回首次投递记录
    client.post("/api/orders", json={
        "mail_no": "M1002", "envelope_house": "20", "version": "old"})
    orders = client.get("/api/orders", params={"mail_no": "M1002"}).json()
    second_order = next(o for o in orders if o["status"] == "issued")
    assert second_order["point"] == "P-B"   # 旧 20 号同样解析到 P-B，出单成功
    r = client.post("/api/deliveries/confirm", json={"order_no": second_order["order_no"]})
    assert r.status_code == 200
    body = r.json()
    assert body["idempotent"] is True
    assert body["order_no"] == first["order_no"]


# ---------- 3. 整批更正：同版重号退回，原表不动 ----------

def test_correction_with_duplicate_is_rejected_and_old_table_kept(client):
    bad_batch = [
        {"version": "old", "house_no": "18", "point": "P-A"},
        {"version": "old", "house_no": "18", "point": "P-X"},  # 同版重号
        {"version": "new", "house_no": "18", "point": "P-B"},
    ]
    r = client.post("/api/mappings/correction", json={"entries": bad_batch})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["status"] == "rejected"
    assert "重号" in detail["message"]

    # 原表继续生效：旧版 18 仍解析到 P-A
    r = client.post("/api/resolve", json={"envelope_house": "18", "version": "old"})
    assert r.json()["point"] == "P-A"
    assert client.get("/health").json()["active_batch_id"] == 1

    # 退回批次留有审计记录
    batches = client.get("/api/corrections").json()
    assert [b["status"] for b in batches] == ["applied", "rejected"]


def test_valid_correction_takes_effect(client):
    good_batch = [
        {"version": "old", "house_no": "18", "point": "P-A"},
        {"version": "old", "house_no": "20", "point": "P-B"},
        {"version": "new", "house_no": "26", "point": "P-A"},  # A 户现门牌 24 -> 26
        {"version": "new", "house_no": "18", "point": "P-B"},
    ]
    r = client.post("/api/mappings/correction",
                    json={"entries": good_batch, "reason": "路段再次调整"})
    assert r.status_code == 200
    assert r.json()["status"] == "applied"

    r = client.post("/api/resolve", json={"envelope_house": "18", "version": "old"})
    body = r.json()
    assert body["point"] == "P-A"
    assert body["current_house"] == "26"   # 现门牌跟随新表


# ---------- 4. 更正后旧单的去留 ----------

def test_old_order_after_correction_returned_when_current_house_changes(client):
    # 更正前出单：P-A，现门牌 24
    r = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "old"})
    order = r.json()
    assert order["current_house"] == "24"

    # 整批更正：A 户现门牌改为 26，信封 18 旧版仍指向 P-A
    client.post("/api/mappings/correction", json={"entries": [
        {"version": "old", "house_no": "18", "point": "P-A"},
        {"version": "old", "house_no": "20", "point": "P-B"},
        {"version": "new", "house_no": "26", "point": "P-A"},
        {"version": "new", "house_no": "18", "point": "P-B"},
    ]})

    # 旧单仍在（不删除），但确认被退回重领
    r = client.post("/api/deliveries/confirm", json={"order_no": order["order_no"]})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["status"] == "returned"
    assert "现门牌" in detail["return_reason"]

    stored = client.get(f"/api/orders/{order['order_no']}").json()
    assert stored["status"] == "returned"
    assert stored["return_reason"]


def test_old_order_survives_correction_when_mapping_unchanged(client):
    # 更正内容不改变 P-B 的解析与现门牌
    r = client.post("/api/orders", json={
        "mail_no": "M1002", "envelope_house": "18", "version": "new"})
    order = r.json()

    client.post("/api/mappings/correction", json={"entries": [
        {"version": "old", "house_no": "18", "point": "P-A"},
        {"version": "old", "house_no": "20", "point": "P-B"},
        {"version": "new", "house_no": "24", "point": "P-A"},
        {"version": "new", "house_no": "18", "point": "P-B"},   # P-B 现门牌仍是 18
    ]})

    r = client.post("/api/deliveries/confirm", json={"order_no": order["order_no"]})
    assert r.status_code == 200
    assert r.json()["status"] == "confirmed"


def test_old_order_returned_when_envelope_becomes_ambiguous(client):
    # 更正让旧版 18 同时指向两个投递点 -> 不再唯一匹配原投递点
    r = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "old"})
    order = r.json()

    client.post("/api/mappings/correction", json={"entries": [
        {"version": "old", "house_no": "18", "point": "P-A"},
        {"version": "old", "house_no": "20", "point": "P-B"},
        {"version": "new", "house_no": "24", "point": "P-A"},
        {"version": "new", "house_no": "18", "point": "P-B"},
        {"version": "new", "house_no": "30", "point": "P-D"},
        {"version": "new", "house_no": "32", "point": "P-E"},
    ]})
    # 再造同版重号场景通过“有效更正”无法实现（重号会被退回），
    # 改为让旧 18 的指向改户：P-A -> P-B，原投递点不再匹配
    client.post("/api/mappings/correction", json={"entries": [
        {"version": "old", "house_no": "18", "point": "P-B"},
        {"version": "old", "house_no": "20", "point": "P-C"},
        {"version": "new", "house_no": "24", "point": "P-A"},
        {"version": "new", "house_no": "18", "point": "P-B"},
    ]})

    r = client.post("/api/deliveries/confirm", json={"order_no": order["order_no"]})
    assert r.status_code == 409
    assert r.json()["detail"]["status"] == "returned"
    assert "不再唯一匹配" in r.json()["detail"]["return_reason"]


# ---------- 5. 更正 + 确认同时提交：先生效更正，再办理确认 ----------

def test_combined_submission_applies_correction_first(client):
    # 先出一张 P-A 的单（现门牌 24）
    order = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "old"}).json()

    payload = {
        "correction": {"entries": [
            {"version": "old", "house_no": "18", "point": "P-A"},
            {"version": "old", "house_no": "20", "point": "P-B"},
            {"version": "new", "house_no": "24", "point": "P-A"},   # 现门牌不变
            {"version": "new", "house_no": "18", "point": "P-B"},
        ]},
        "confirmation": {"order_no": order["order_no"]},
    }
    r = client.post("/api/process", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["processing_order"] == ["correction", "confirmation"]
    assert body["correction"]["status"] == "applied"
    assert body["confirmation"]["status"] == "confirmed"


def test_combined_submission_rejected_correction_then_old_table_confirm(client):
    order = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "old"}).json()

    payload = {
        "correction": {"entries": [
            {"version": "old", "house_no": "18", "point": "P-A"},
            {"version": "old", "house_no": "18", "point": "P-X"},   # 重号退回
        ]},
        "confirmation": {"order_no": order["order_no"]},
    }
    r = client.post("/api/process", json=payload)
    assert r.status_code == 409
    body = r.json()["detail"]
    assert body["processing_order"] == ["correction", "confirmation"]
    assert body["correction"]["status"] == "rejected"
    # 更正退回 -> 沿用原表 -> 原单条件仍满足 -> 确认成功
    assert body["confirmation"]["status"] == "confirmed"


# ---------- 6. 出单幂等与邮件登记校验 ----------

def test_duplicate_issue_returns_same_order(client):
    payload = {"mail_no": "M1002", "envelope_house": "18", "version": "new"}
    first = client.post("/api/orders", json=payload).json()
    second = client.post("/api/orders", json=payload).json()
    assert second["idempotent"] is True
    assert second["order_no"] == first["order_no"]


def test_mail_point_mismatch_rejected(client):
    # M1001 登记在 P-A，带新版标记的 18 号解析到 P-B
    r = client.post("/api/orders", json={
        "mail_no": "M1001", "envelope_house": "18", "version": "new"})
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "mail_point_mismatch"


def test_unknown_order_confirm(client):
    r = client.post("/api/deliveries/confirm", json={"order_no": "DO-999999"})
    assert r.status_code == 404
