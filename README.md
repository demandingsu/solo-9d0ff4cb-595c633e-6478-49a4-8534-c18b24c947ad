# 街道投递复核 API（FastAPI + SQLite）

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
- 首次启动自动建表并写入演示数据（旧 18→P-A、新 18→P-B，同号歧义场景）
- `/` 自动跳转 `/docs`；健康检查 `GET /health`
- 容器内跑自测：`docker compose exec delivery-review pytest tests/ -v`

不用 Docker 的本地启动：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## 三、接口一览（详见 /docs）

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

## 四、演示剧本（初始数据）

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

## 五、自测与实测结果

`tests/test_delivery.py` 共 14 个用例（TestClient 端到端，每例独立临时库）：

```text
$ pytest tests/ -q
14 passed
```

覆盖：缺标同号歧义、带标记唯一定点、查无门牌、出单幂等、邮件点不一致、
更正重号整批退回且原表不动、有效更正生效、更正后旧单因现门牌变化被退回（旧单保留可查）、
信封指向改户后不再唯一匹配而退回、对照未变时旧单照常确认、
更正+确认同时提交的先后顺序（含更正退回时沿用原表确认成功）、重复确认返回首条记录、
不存在单号 404。

另在真实 uvicorn 进程上跑过 12 步冒烟剧本（脚本未入库，位于开发机临时目录），关键实测：

- 缺标 `18` → `candidate_points=[P-A, P-B]`，出单 409
- 带 `old` 标记出单 `DO-000001`：`point=P-A, current_house=24`
- 含重号批次 → HTTP 422，`active_batch_id` 仍为 1，退回原因落审计表
- 有效更正（24→26）后确认 `DO-000001` → HTTP 409 退回，原因"现门牌已由 24 变为 26"，单据仍可 `GET` 到且状态 `returned`
- 重新领单 `DO-000002` 确认成功；再领 `DO-000003` 确认 → 幂等返回 `DO-000002`
- `/docs` 与 `/openapi.json` 均 HTTP 200

## 六、余项与边界说明

1. 本环境未安装 Docker，`docker compose` 未实机启动；已校验 compose 文件语法，
   容器构建/启动需在有 Docker 的机器上执行 `docker compose up --build` 复验。
2. SQLite 默认单文件、连接级锁，适合单容器演示与轻量生产；高并发多实例需换
   PostgreSQL 并把确认/更正的事务隔离上调。
3. 现门牌取新版对照、新版缺失时回退旧版；若一个投递点在同版出现多条门牌（数据异常），
   目前取第一条，建议在受理更正时增加"同版同点唯一"约束（当前只强制了同版同号唯一）。
4. 认证鉴权、操作人留痕未实现，审计表只记录批次与单据状态变化。
5. 邮件号/门牌号按字符串处理（保留 leading zero 等写法），数字排序仅用于列表展示。
