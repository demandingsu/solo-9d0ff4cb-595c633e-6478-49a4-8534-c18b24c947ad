#!/usr/bin/env python3
"""换挂牌作业实测剧本（标准库，无第三方依赖）。

对已经启动的服务跑两段端到端实测：
  场景一：两户目标号互换（18<->20），先领摘牌单破环，再依次换挂补挂；
  场景二：领换挂单后未动工撤单 -> 旧单再报完工被拒 -> 补发新单重领完工。

用法（先 `docker compose up --build`，或本地 `uvicorn app.main:app --port 8000`）：
    python3 scripts/plate_demo.py
    BASE_URL=http://localhost:8000 python3 scripts/plate_demo.py

脚本对每一步做断言，全部通过退出码 0，否则非 0；完整请求/响应打印到 stdout。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PASS = 0
FAIL = 0


def call(method, path, body=None, expect=None):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        status = e.code
        payload = json.loads(e.read().decode("utf-8"))
    print(f"\n--> {method} {path}")
    if body is not None:
        print("    req:", json.dumps(body, ensure_ascii=False))
    print(f"<-- {status}")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:2600])
    if expect is not None and status != expect:
        check(f"HTTP {status} == {expect} for {method} {path}", False,
              f"got {status}: {payload}")
    elif expect is not None:
        check(f"HTTP {status} for {method} {path}", True)
    return status, payload


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ✅ PASS: {name}")
    else:
        FAIL += 1
        print(f"  ❌ FAIL: {name} {detail}")


def detail_of(payload):
    return payload.get("detail", payload)


MUTUAL = [
    {"version": "old", "house_no": "18", "point": "P-A"},
    {"version": "old", "house_no": "20", "point": "P-B"},
    {"version": "new", "house_no": "20", "point": "P-A"},
    {"version": "new", "house_no": "18", "point": "P-B"},
]

CANCEL_BATCH = [
    {"version": "old", "house_no": "30", "point": "P-D"},
    {"version": "old", "house_no": "32", "point": "P-E"},
    {"version": "new", "house_no": "40", "point": "P-D"},
    {"version": "new", "house_no": "32", "point": "P-E"},
]


def main():
    print(f"目标服务：{BASE}")
    s, h = call("GET", "/health", expect=200)
    check("健康检查 200", h.get("status") == "ok", h)

    # 本剧本会新建两个作业；若栈里已有进行中作业，“一街一作业”约束会拒绝开工，
    # 给出明确提示而不是继续跑出误导性结果。
    s, jobs0 = call("GET", "/api/plate/jobs")
    active = [j for j in jobs0.get("jobs", []) if j["status"] == "active"]
    if active:
        print(f"\n⚠️  服务上已有进行中作业 {[j['job_no'] for j in active]}；"
              "请先在 /docs 收尾关闭，或用全新 Docker 卷后再跑本剧本。")
        sys.exit(2)

    # ---------- 场景一：摘牌解开互换 ----------
    print("\n" + "=" * 72 + "\n场景一：两户目标号互换，先摘一户破环\n" + "=" * 72)
    s, b = call("POST", "/api/mappings/correction",
                {"entries": MUTUAL, "reason": "实测-互换环批次"}, expect=200)
    mutual_batch = b["batch_id"]
    check("互换批次生效", b["status"] == "applied", b)

    s, j = call("POST", "/api/plate/jobs",
                {"batch_id": mutual_batch, "street": "环行路"}, expect=200)
    job1_id = j["job"]["job_id"]
    check("作业已创建且为 active",
          j["job"]["status"] == "active" and str(j["job"]["job_no"]).startswith("PJ-"), j["job"])
    board = j["board"]
    check("看板识别出 2 户互换环", board["cycles"] == [["P-A", "P-B", "P-A"]], board["cycles"])
    check("建议先摘 P-A", board["removal_suggestions"][0]["point"] == "P-A",
          board["removal_suggestions"])
    ca = next(c for c in board["claimable_orders"] if c["point"] == "P-A")
    cb = next(c for c in board["claimable_orders"] if c["point"] == "P-B")
    check("P-A 换挂单不可领", ca["claimable"] is False, ca)
    check("P-B 换挂单不可领", cb["claimable"] is False, cb)
    hg_a, hg_b = ca["order_no"], cb["order_no"]

    s, b = call("POST", f"/api/plate/orders/{hg_a}/claim", expect=409)
    d = detail_of(b)
    check("领 A 换挂被拒 not_claimable", d.get("error") == "not_claimable", d)
    check("阻塞原因：目标 20 挂在 P-B",
          any(x["code"] == "target_hung_elsewhere" and x["point"] == "P-B"
              for x in d.get("blockers", [])), d.get("blockers"))

    s, b = call("POST", f"/api/plate/orders/{hg_b}/claim", expect=409)
    d = detail_of(b)
    check("领 B 换挂被拒（目标 18 挂在 P-A）",
          any(x["code"] == "target_hung_elsewhere" and x["point"] == "P-A"
              for x in d.get("blockers", [])), d.get("blockers"))

    s, rm = call("POST", "/api/plate/removals",
                 {"job_id": job1_id, "point": "P-A", "reason": "互换环先摘 A"}, expect=200)
    zp_a = rm["order_no"]
    check("摘牌单号为 ZP- 前缀", str(zp_a).startswith("ZP-"), zp_a)
    check("摘牌单已领且占名额 used=1",
          rm["status"] == "claimed" and rm["quota"]["used"] == 1, rm)

    s, b = call("POST", "/api/plate/removals",
                {"job_id": job1_id, "point": "P-B"}, expect=409)
    d = detail_of(b)
    check("第二户摘牌被名额拒绝", d.get("error") == "no_plate_quota_busy", d)

    s, b = call("POST", f"/api/plate/orders/{zp_a}/complete", expect=200)
    check("摘牌完工：A 无牌、摘下 18",
          b["status"] == "completed" and b["removed_house"] == "18"
          and b["point_state"]["current_house"] is None, b)
    check("名额仍由 A 占用待补挂", b["quota"]["holders"][0]["point"] == "P-A", b["quota"])

    s, b = call("POST", f"/api/plate/orders/{hg_b}/claim", expect=200)
    check("破环后 B 换挂可领",
          b["status"] == "claimed" and b["occupies"]["target_house"] == "18", b)
    s, b = call("POST", f"/api/plate/orders/{hg_b}/complete", expect=200)
    check("B 完工实挂=18", b["point_state"]["current_house"] == "18", b)

    s, b = call("POST", f"/api/plate/orders/{hg_a}/claim", expect=200)
    check("A 补挂换挂可领", b["status"] == "claimed", b)
    s, b = call("POST", f"/api/plate/orders/{hg_a}/complete", expect=200)
    check("A 补挂完工实挂=20", b["point_state"]["current_house"] == "20", b)

    s, board2 = call("GET", f"/api/plate/jobs/{job1_id}/board", expect=200)
    pm = {p["point"]: p for p in board2["plates"]}
    check("两户均达目标 A=20 B=18",
          pm["P-A"]["current_house"] == "20" and pm["P-B"]["current_house"] == "18", pm)
    check("无牌名额释放 used=0", board2["quota"]["used"] == 0, board2["quota"])
    check("环消失且全部到位",
          board2["cycles"] == [] and board2["progress"]["all_in_place"], board2["progress"])

    s, b = call("POST", f"/api/plate/jobs/{job1_id}/close", expect=200)
    check("作业一收尾关闭", b["job"]["status"] == "closed", b)

    # ---------- 场景二：撤单后重领 ----------
    print("\n" + "=" * 72 + "\n场景二：领单后未动工撤单，旧单完工被拒，补发新单重领\n" + "=" * 72)
    s, b = call("POST", "/api/mappings/correction",
                {"entries": CANCEL_BATCH, "reason": "实测-撤单批次"}, expect=200)
    cancel_batch = b["batch_id"]
    s, j2 = call("POST", "/api/plate/jobs",
                 {"batch_id": cancel_batch, "street": "撤回街"}, expect=200)
    job2_id = j2["job"]["job_id"]
    check("作业二已创建且为 active", j2["job"]["status"] == "active", j2["job"])
    hg_d = j2["created_swap_orders"][0]
    check("D 户换挂单已生成（HG- 前缀）", str(hg_d).startswith("HG-"), hg_d)

    s, b = call("POST", f"/api/plate/orders/{hg_d}/claim", expect=200)
    check("领取 D 换挂单", b["status"] == "claimed", b)

    s, b = call("POST", f"/api/plate/orders/{hg_d}/cancel",
                {"reason": "队员未到场，未动工撤单"}, expect=200)
    new_hg = b["reissued"]["order_no"]
    check("旧单状态 cancelled", b["cancelled"]["status"] == "cancelled", b)
    check("补发新单且 reissue_of 指旧单",
          bool(new_hg) and new_hg != hg_d and b["reissued"]["reissue_of"] == hg_d,
          b["reissued"])

    s, b = call("POST", f"/api/plate/orders/{hg_d}/complete", expect=409)
    d = detail_of(b)
    check("撤过的旧单再报完工被拒绝", d.get("error") == "order_cancelled", d)

    s, b = call("POST", f"/api/plate/orders/{hg_d}/claim", expect=409)
    d = detail_of(b)
    check("旧单再领被拒并指向新单",
          d.get("error") == "order_cancelled" and d.get("reissued_order_no") == new_hg, d)

    s, b = call("POST", f"/api/plate/orders/{new_hg}/claim", expect=200)
    check("撤单后重领新单成功",
          b["status"] == "claimed" and b["order_no"] == new_hg, b)
    s, b = call("POST", f"/api/plate/orders/{new_hg}/complete", expect=200)
    check("新单完工后 D 户实挂改为 40",
          b["status"] == "completed" and b["point_state"]["current_house"] == "40", b)

    s, b = call("POST", f"/api/plate/jobs/{job2_id}/close", expect=200)
    check("作业二收尾关闭", b["job"]["status"] == "closed", b)

    s, jobs = call("GET", "/api/plate/jobs", expect=200)
    status_by_id = {j["job_id"]: j["status"] for j in jobs["jobs"]}
    check("本剧本两个作业均 closed",
          status_by_id.get(job1_id) == "closed" and status_by_id.get(job2_id) == "closed",
          jobs["jobs"])

    print("\n" + "=" * 72)
    print(f"实测断言汇总：PASS={PASS}  FAIL={FAIL}")
    print("=" * 72)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
