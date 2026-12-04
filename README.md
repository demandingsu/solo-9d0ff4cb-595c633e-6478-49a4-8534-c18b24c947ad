# 街道投递复核 + 换挂牌作业 API（FastAPI + SQLite）

本仓库在原「街道投递复核」服务上新增**门牌安装队换挂牌作业 API**（`/api/plate`）：
工长选一个**已生效的对照批次**开工，批次 `old` 版是各户**起初的实挂牌号**、`new` 版是**目标号**；
系统按「占住本户与目标号、冲突等待、互换环先摘牌、全街最多一户无牌、凭单号完工才改牌、未动工可撤单」
的现场规则管理工单与实挂牌状态。原投递复核接口（`/api/orders`、`/api/mappings` 等）保持不变。

---

# 第一部分：街道投递复核（原有能力）

街道改号后，旧信封上的 **18 号**可能挂在另一户门口。本服务对一条街的投递做复核：
门牌对照与投递单全部存入 SQLite，按信封门牌在新旧两版对照中解析，唯一命中才出单，
同号歧义列候选待核，整批更正重号即退回，确认时复核投递点与现门牌。

## 一、业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 录入邮件号、信封门牌、可选新旧标记 | `POST /api/orders`；`POST /api/resolve` 只解析不出单 |
| 带标记只查对应一版，缺标两版都查 | `services.resolve_envelope`：`version ∈ {old,new}` 时只查该版，否则两版并查 |
| 只对应一个投递点才出单，注明投递点和现门牌 | 解析结果 `unique` 才插入 `orders`，响应含 `point` 与 `current_house`（现门牌取新版，缺新版回退旧版） |
| 命中两处列候选待核 | 返回 `result=candidates` + `candidate_points`，出单接口返回 409 |
| 查不到则提示 | 返回 `result=not_found`，出单接口返回 404 与中文提示 |
| 整批更正，同版重号退回，继续用原表 | `POST /api/mappings/correction`：批次内/现表同版重号即整批拒绝，写入 `rejected` 审计批次，原表一行不动；通过则整批写入新 `applied` 批次 |
| 凭单号确认：仍唯一匹配原投递点且现门牌未变才可确认 | `POST /api/deliveries/confirm` 两条件同时校验，任一不满足把单据置 `returned` 并记 `return_reason` |
| 更正和确认同时提交，按生效先后办理 | `POST /api/process`：先 `apply_correction` 再 `confirm_delivery`，响应中保留两步明细与 `processing_order` |
| 重复确认同一邮件，返回首次投递记录 | 确认前先查该邮件最早 `confirmed` 单，命中即幂等返回（`idempotent=true`），不重复记账 |

### 数据模型（SQLite，`app/database.py`）

- `house_mapping`：门牌对照，按更正批次 `batch_id` 分版存储，`(batch_id, version, house_no)` 唯一索引兜底重号
- `mail_items`：邮件登记（邮件号 → 投递点）；出单时未登记邮件自动登记，登记点与解析点不一致拒绝出单
- `correction_batches`：更正批次审计，含 `applied` / `rejected` 及原因，退回批次可在 `/api/corrections` 追溯
- `orders`：投递单，状态机 `issued → confirmed / returned`，保留出单时的 `batch_id`、信封门牌与当时现门牌快照

更正采用**整批快照**而非就地改表：旧单永远指向出单时的批次快照，更正后旧单不删除、不篡改，
只在确认环节按现行表复核，满足"更正后旧单的去留"可审计。

## 二、启动方式（Docker Compose）

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs      # Linux: xdg-open http://localhost:8000/docs
```

- 容器内 SQLite 位于 `/data/delivery.db`，通过命名卷 `delivery-data` 持久化
- 首次启动自动建表并写入演示数据（旧 18→P-A、新 18→P-B，同号歧义场景；
  同时种子批次 1 也是换挂牌作业可用的链式对照：旧 A=18/B=20/C=22，新 A=24/B=18/C=20）
- `/` 自动跳转 `/docs`；健康检查 `GET /health`（现额外返回 `active_plate_job_no`）
- 容器内跑全部自测（`./tests` 只读挂入，含新增 `tests/conftest.py` 引导）：
  `docker compose exec delivery-review pytest tests/ -v`
- 换牌实测剧本（宿主机执行，纯标准库）：`python3 scripts/plate_demo.py`

不用 Docker 的本地启动（与 Dockerfile CMD 相同的入口）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或 python -m uvicorn app.main:app --reload
```

## 三、接口一览（投递复核，详见 /docs）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/resolve` | 信封门牌解析（unique / candidates / not_found） |
| POST | `/api/orders` | 录入邮件并出单（在途单幂等） |
| GET | `/api/orders`、`/api/orders/{order_no}` | 投递单查询 |
| POST | `/api/deliveries/confirm` | 凭单号确认 / 退回重领 / 幂等返回首条记录 |
| GET | `/api/mappings` | 现行对照查询，支持 `house_no`、`version` 过滤 |
| POST | `/api/mappings/correction` | 整批更正（重号 422 退回，原表保留） |
| GET | `/api/corrections` | 更正批次审计（含退回记录） |
| POST | `/api/process` | 更正+确认同时提交，先生效更正再确认 |
| POST/GET | `/api/mails` | 邮件登记（演示用） |

## 四、演示剧本（投递复核初始数据）

初始对照刻意制造同号歧义：旧版 18 号 = P-A 户，新版 18 号 = P-B 户；P-A 现门牌 24。

```bash
# 1. 缺标查 18 号 → 命中 P-A/P-B 两个候选，不出单
curl -s -X POST localhost:8000/api/resolve -H 'Content-Type: application/json' \
  -d '{"envelope_house":"18"}'
# 2. 带旧版标记 → 唯一 P-A（现门牌 24），出单
curl -s -X POST localhost:8000/api/orders -H 'Content-Type: application/json' \
  -d '{"mail_no":"M1001","envelope_house":"18","version":"old"}'
# 3. 整批更正（P-A 现门牌 24→26）后再确认旧单 → 现门牌已变，退回重领
# 4. 重新领单确认 → 成功；对同邮件再次确认 → 返回首次投递记录
```

---

# 第二部分：换挂牌作业 API（本次新增，`/api/plate`）

## 五、业务规则与实现对照

| 现场规则 | 实现 |
| --- | --- |
| 安装队按现场挂着的号码领工单；工长选一个**已生效对照批次**开工，旧版=起初实挂牌号、新版=目标 | `POST /api/plate/jobs`（`{batch_id, street?}`）：批次必须存在且 `status=applied`，否则 404/409；开工时把 `plate_state.current_house` 初始化为旧版号 |
| 只做一条街的一次作业；两版须覆盖**同一批投递点**，每点每版各有一号 | 开工事务内校验：新旧点集合相等（`coverage_mismatch` 422，回带 `only_in_old/only_in_new`）；同点在同一版出现两个号 → `point_multiple_numbers` 422；同一库同时只允许一个 `active` 作业（`job_already_active` 409），全部到位后 `POST /jobs/{id}/close` 关闭才能开下一个 |
| 工长能查各户实挂牌号和当前可领工单 | `GET /api/plate/jobs/{id}/board`：每户 `initial/target/current_house` 与 `plate_state`（hung / no_plate / at_target）、无牌名额、全部工单、每张可领单的 `claimable` 与 `blockers`、占用清单 `occupancy`、依赖环 `cycles` 与摘牌建议 `removal_suggestions`；另有 `/jobs/current`、`/jobs`、`/plates` 同看板 |
| 领换挂单时**占住本户和目标号** | `POST /api/plate/orders/{order_no}/claim` 在 `BEGIN IMMEDIATE` 写事务内校验并把单置 `claimed`，返回 `occupies={point,target_house}`；看板 `occupancy` 列出 `point:<户>`、`house:<目标号>` 锁 |
| 目标号仍在别户挂着、或已被别单占用就得等 | 领取前计算阻塞明细：`target_hung_elsewhere`（`plate_state` 中该号仍挂在别户）、`target_reserved`（别的 claimed 换挂单占同目标号，或进行中的摘牌单正占它要摘下的现挂号）、`point_occupied`（本户有进行中单）；有阻塞一律 **409 `not_claimable`** 且不改状态，`blockers` 说明等什么 |
| 几户目标号互相占着（成环）时，可选其中一户先领摘牌单 | 看板按「P 的目标号此刻挂在 Q」建图，DFS 枚举简单环并给出 `removal_suggestions`（环上字典序最小户）；`POST /api/plate/removals {job_id, point}` 即建即领摘牌单 |
| 全街最多允许一户暂时没挂牌 | 常量 `MAX_PLATELESS_HOUSEHOLDS=1`；名额占用者 = 有 `claimed` 摘牌单的户 **或** `current_house IS NULL` 的户；领第二户摘牌 → 409 `no_plate_quota_busy` 并回带当前 holders |
| 摘牌单一领就占名额，直到该户补挂完工，或未动工撤掉摘牌单 | 领摘牌即计名额；摘牌完工把该户 `current_house` 置 `NULL`（仍占名额）；该户换挂单完工把实挂改为目标号（名额自动释放）；摘牌单在 `claimed` 态撤单则状态 `cancelled`、名额立即释放且实挂从未改动 |
| 互不冲突的工单可以同时施工 | 占用全部由 `claimed` 工单派生、检查与落状态在同一 SQLite 写事务（`BEGIN IMMEDIATE`）内完成；不相交资源的多张单可同时处于 claimed（并发测试验证两单并行领取成功） |
| 凭单号报完工才改实挂牌号 | `POST /api/plate/orders/{order_no}/complete`：仅 `claimed` 单可完工；换挂完工写 `current_house=target_house`，摘牌完工写 `current_house=NULL` 并记 `removed_house`；领单/撤单均不改实挂；重复完工幂等返回 |
| 未动工可撤单，解除本单占用 | `POST /api/plate/orders/{order_no}/cancel`（可带 `reason`）：仅 `claimed` 可撤；撤后占用随状态自动解除；撤**换挂单**同时补发一张同户同目标的新 `available` 单（新单号，`reissue_of` 指旧单） |
| 撤过的单再报完工须拒绝 | 旧单永久保留为 `cancelled`；对其 `/complete` 返回 409 `order_cancelled`，对其 `/claim` 也 409 并回带 `reissued_order_no` 指向新单；重领请用新单号 |

### 数据模型新增（`app/database.py`，随 `init_db` 自动建表，旧卷启动也会补表）

- `plate_jobs`：换牌作业（`job_no=PJ-xxxxxx`、`batch_id` 外键、`active/closed`、街名、时间戳）
- `plate_state`：`(job_id, point)` 主键，`initial_house`（旧版起初实挂）、`target_house`（新版目标）、
  `current_house`（实挂牌号，NULL=暂时无牌）
- `plate_orders`：工单，`order_no` 按类型顺序编号（换挂 `HG-xxxxxx`、摘牌 `ZP-xxxxxx`），
  `kind=swap/removal`，状态机 `available → claimed → completed` 或 `claimed → cancelled`；
  换挂单开工时按变化点预生成；摘牌单领用时即建即领；`reissue_of` 记录撤单补发链。

### 接口一览（标签「换挂牌作业」，/docs 可见全部请求/响应模型）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/plate/jobs` | 选已生效批次开工（覆盖/每点一号校验），返回作业与首版看板 |
| GET | `/api/plate/jobs` | 作业列表（含进度计数） |
| GET | `/api/plate/jobs/current` | 当前 active 作业完整看板（无作业 404 `no_active_job`） |
| GET | `/api/plate/jobs/{job_id}` | 作业详情与进度 |
| GET | `/api/plate/jobs/{job_id}/board` | 实挂牌号/名额/工单/阻塞/换环分析看板 |
| POST | `/api/plate/jobs/{job_id}/close` | 全部到位且无进行中单时收尾关闭 |
| POST | `/api/plate/orders/{order_no}/claim` | 领换挂单（占用本户+目标号；冲突 409 + blockers） |
| POST | `/api/plate/removals` | 按户领摘牌单（即建即领，占唯一无牌名额） |
| POST | `/api/plate/orders/{order_no}/complete` | 凭单号报完工（唯一改实挂的动作；撤单 409） |
| POST | `/api/plate/orders/{order_no}/cancel` | 未动工撤单（解除占用；换挂单补发新单） |
| GET | `/api/plate/orders/{order_no}` | 查工单 |

错误响应统一为 `{"detail": {"error": "<code>", "message": "...", ...}}`，常用码：
`batch_not_found/batch_not_applied`、`coverage_mismatch/point_multiple_numbers/empty_mapping`(422)、
`job_already_active/job_closed/job_not_finished`、`not_claimable`（含 `blockers`）、
`point_occupied`、`no_plate_quota_busy`、`already_no_plate`、`order_not_claimed/already_claimed/
order_completed/order_cancelled`。

## 六、用 Docker Compose 启动并从 /docs 试换牌

```bash
docker compose up --build -d
# 浏览器打开 http://localhost:8000/docs ，分组「换挂牌作业」即可逐接口 Try it out
```

全新卷上的手工 curl 剧本（与 `scripts/plate_demo.py` 同剧本）：

```bash
B=http://localhost:8000

# 1) 录入一个纯互换对照批次（A 旧 18 目标 20；B 旧 20 目标 18）→ 批次 2 生效
curl -s -X POST $B/api/mappings/correction -H 'Content-Type: application/json' -d '{
  "reason":"互换批次",
  "entries":[
    {"version":"old","house_no":"18","point":"P-A"},
    {"version":"old","house_no":"20","point":"P-B"},
    {"version":"new","house_no":"20","point":"P-A"},
    {"version":"new","house_no":"18","point":"P-B"}]}'

# 2) 工长选批次 2 开工 → PJ-000001，预生成 HG-000001(P-A→20)、HG-000002(P-B→18)
curl -s -X POST $B/api/plate/jobs -H 'Content-Type: application/json' \
  -d '{"batch_id":2,"street":"环行路"}'

# 3) 看板：cycles=[["P-A","P-B","P-A"]]，两张换挂单 claimable=false
curl -s $B/api/plate/jobs/1/board

# 4) 先硬领 A 换挂 → 409：目标号 20 仍挂在 P-B
curl -s -w '\nHTTP %{http_code}\n' -X POST $B/api/plate/orders/HG-000001/claim

# 5) 选环上一户 A 领摘牌单 → ZP-000001，quota.used=1
curl -s -X POST $B/api/plate/removals -H 'Content-Type: application/json' \
  -d '{"job_id":1,"point":"P-A","reason":"互换环先摘 A"}'

# 6) 名额只有一个：再给 B 领摘牌 → 409 no_plate_quota_busy
curl -s -w '\nHTTP %{http_code}\n' -X POST $B/api/plate/removals \
  -H 'Content-Type: application/json' -d '{"job_id":1,"point":"P-B"}'

# 7) 摘牌完工 → P-A current_house=null（摘下 18），名额仍由 A 占着待补挂
curl -s -X POST $B/api/plate/orders/ZP-000001/complete

# 8) 环已解开：B 换挂领+完工（P-B 实挂 20→18）
curl -s -X POST $B/api/plate/orders/HG-000002/claim
curl -s -X POST $B/api/plate/orders/HG-000002/complete

# 9) A 补挂换挂领+完工（P-A 无牌→20），名额释放、环消失
curl -s -X POST $B/api/plate/orders/HG-000001/claim
curl -s -X POST $B/api/plate/orders/HG-000001/complete
curl -s $B/api/plate/jobs/1/board

# 10) 撤单后重领（另起批次/作业亦可）：领 HG-... 后未动工撤单，
#     响应 reissued.order_no 是补发新单；旧单 complete → 409 order_cancelled；
#     用新单号 claim + complete 即完成重领。完整可断言剧本：
python3 scripts/plate_demo.py
```

`scripts/plate_demo.py` 为纯标准库脚本，默认打 `http://127.0.0.1:8000`，可用
`BASE_URL=http://localhost:8000 python3 scripts/plate_demo.py` 指向 Compose 端口；
它内置 58 项断言，覆盖上述摘牌破环与撤单重领两条主线，全部通过退出码 0。
（脚本会自建两个批次与作业；若服务上已有 active 作业会提示先关闭或用全新卷。）

## 七、自测与实测结果

### 自动化测试

```text
$ pytest tests/ -q
.............................                                            [100%]
29 passed
```

- `tests/test_delivery.py`：原 14 个用例全部保持通过（投递复核无回归）。
- `tests/test_plate_swap.py`：新增 15 个端到端用例（TestClient + 每例独立临时库），覆盖：
  开工批次校验（不存在/未生效/覆盖不一致/同点双号/单 active 约束与关闭后再开）、
  种子链式占用的等待与完工改牌、未领/不存在单完工拒绝、
  **摘牌解开 18↔20 互换环（A 侧与对称的 B 侧两条路径）**、无牌名额互斥与摘牌后已无牌引导、
  **撤换挂单→旧单完工 409→补发新单→重领完工**、撤摘牌释放名额后重领、
  撤单规则（未领取/已完工）、**线程并发**（两张不相交单并行领取成功；同一新单 4 线程竞争恰好 1 成功 3 个 `already_claimed`）、
  作业/工单查询。
- 新增 `tests/conftest.py` 把仓库根（容器内 `/app`）加入 `sys.path`，
  使 README 记载的容器命令 `docker compose exec delivery-review pytest tests/ -v`
  与宿主机控制台脚本 `pytest tests/` 都能导入 `app`。

### 真实进程实测（本开发环境）

本沙箱**没有 Docker 守护进程/CLI**（无 `docker` 二进制、无 `/var/run/docker.sock`、非 root），
无法在此直接执行 `docker compose up`；改为用 `requirements.txt` 同版本依赖建虚拟环境，
以 **Dockerfile 中完全相同的 CMD 入口** `uvicorn app.main:app --host 0.0.0.0 --port 8000`
启动真实进程（并验证不带 `PYTHONPATH`、从工作目录启动同样 `Application startup complete`），
随后跑 curl 剧本与 `scripts/plate_demo.py`：

- `GET /docs` → 200；`/openapi.json` 含 10 个 `/api/plate` 路径；`/health` 正常。
- curl 全流程留档（`curl-demo.txt`）关键实测输出：
  - 领 `HG-000001`（P-A→20）→ **HTTP 409** `not_claimable`，
    blocker：`目标号 20 仍挂在 P-B 户门口（该户实挂牌号 20）`。
  - 领摘牌 `ZP-000001`（P-A）→ 200，`quota.used=1`；再领 P-B 摘牌 → **HTTP 409**
    `no_plate_quota_busy`，holders 指明 P-A（摘牌单已领，名额预留）。
  - `ZP-000001/complete` → 200：`removed_house="18"`、
    `point_state.current_house=null`、`plate_state="no_plate"`，名额仍由 P-A 占用（待补挂）。
  - `HG-000002` 领+完工 → P-B 实挂 `20 → 18`；`HG-000001` 领+完工 → P-A `无牌 → 20`；
    终态看板 `cycles=[]`、`quota.used=0`、两户均 `at_target`、`all_in_place=true`，作业关闭。
  - 撤单线：`HG-000003` 领取后 cancel → 旧单 `cancelled` 并补发 `HG-000004`（`reissue_of=HG-000003`）；
    对旧单 `complete` → **HTTP 409 `order_cancelled`（撤过的单不能再报完工）**；
    用 `HG-000004` 重领并完工 → P-D 实挂 `30 → 40`。
- `python3 scripts/plate_demo.py`（系统 Python 3.11 标准库）对真实 uvicorn 连续运行两次：
  **每次 58 项断言全部 PASS（PASS=58 FAIL=0）**；一次为全新库、一次为同栈复跑（动态作业 id）。

## 八、改动清单与余项

**改动文件**

- `app/database.py`：新增 `plate_jobs / plate_state / plate_orders` 三表与索引；
  新增 `write_transaction()`（`BEGIN IMMEDIATE` 串行化领单/完工/撤单）；连接 `timeout=20`。
- `app/plate_services.py`（新）：开工校验、看板/换环分析、领换挂单占用检查、领摘牌与名额、
  完工改牌、撤单与补发、关闭作业全部核心逻辑。
- `app/plate_router.py`（新）：10 个 `/api/plate` 端点与错误码→HTTP 映射。
- `app/schemas.py`：新增 `PlateJobStartRequest / PlateRemovalRequest / PlateCancelRequest`。
- `app/main.py`：挂载 plate 路由；应用标题/说明升级为「投递复核 + 换挂牌作业」；
  版本 1.1.0；`/health` 增加 `active_plate_job_no`。
- `tests/conftest.py`（新）：测试路径引导。
- `tests/test_plate_swap.py`（新）：15 个端到端用例。
- `scripts/plate_demo.py`（新）：58 断言的两主线实测剧本。
- `README.md`：本说明与实测记录。
- `docker-compose.yml`、`Dockerfile`、`requirements.txt` **未改**：新功能只用既有依赖与标准库，
  现有 `COPY app ./app` 会带上新模块，现有 `./tests` 挂载会带上新测试与 conftest。

**设计取舍 / 余项**

1. 阻塞领取采用「立即 409 + blockers 明细」而非服务端排队：工长按提示先办前置工单/摘牌后重试即可，
   与题面「就得等」一致；如后续需要自动排队/通知，可再加等待队列。
2. 按「一条街一次作业」约束同一库同时只有一个 `active` 作业；作业关闭后可开下一个，历史作业/工单全保留可查。
3. 「未动工」在当前接口中以 `claimed`（已领未报完工）为界——系统没有单独的开工打卡事件；
   若现场需要区分「已领未开工」与「施工中」，可再加 `start` 动作与状态。
4. 鉴权/工长角色、多街多作业并发、操作审计事件流未在本次范围内（与原服务一样为单机 SQLite、无认证）。
5. 本沙箱无法运行 Docker 守护进程，Compose 路径未在本机实跑；已用同一 Dockerfile CMD、
   同版本依赖、29 个 pytest 与真实 uvicorn HTTP 剧本完成等价验证。在有 Docker 的环境执行
   `docker compose up --build` 后，按第六节或 `python3 scripts/plate_demo.py` 可复现上述结果。
