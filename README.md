# 匿名审稿换审与答复单服务（FastAPI + SQLite）

评审人被作者认出后，编辑登记回避：该评阅人与该稿的派单立即作废（含已交回、
且不再计数），系统异步求解补派。每稿固定两人评阅，同一稿不重复派给同一人，
补派受评阅人在本批的评阅限额与禁配关系约束。

在此基础上，编辑还可按稿号向作者发出**答复单**：把当时有效且有文字的外审意见
匿名编号后发给作者，收回逐条答复；换审、回避后的编号与撤回规则见下。

## 一、做成的功能

### 数据模型（SQLite，WAL 模式）
- `manuscripts` 稿件（每稿 `reviews_needed = 2`）
- `reviewers` 评阅人（`quota` = 本批有效派单上限）
- `forbidden_pairs` 禁配关系（回避登记后写入，永久不再配对）
- `assignments` 带单号的派单：
  - 状态 `pending`（未领）/ `claimed`（已领）/ `submitted`（已交回）/ `void`（作废）
  - 类别 `original`（原派单）/ `replacement`（补派单）
  - 部分唯一索引保证同一稿对同一人至多一张有效单
- `order_numbers` 单号台账：`in_use` / `returned`（旧号退回、不再发用）
- `recusals` 回避登记及本次作废的单号
- `reassignment_jobs` 换审作业及求解报告
- `assignments.review_text` 交回时随单提交的评阅正文；只有 `submitted` 且
  文字非空的评阅才会进入答复单（旧库启动时自动加列）
- `response_sheets` 答复单：`RS-001` 起的单调高水位号，按稿号发出，可带一段
  编辑附言 `editor_note`
- `response_sheet_items` 发单瞬间的条目快照：单内 `item_no` 从 1 起，
  外键指向发单时那份评阅（`assignments.id`），并冻结评阅文字
- `author_responses` 作者逐条答复：`assignment_id` 上有唯一约束，一条有效
  评阅在全库只入账一份，无论从哪张答复单递交

### 业务规则落地
1. **回避即时生效**：登记 `(评阅人, 稿件)` 禁配，该对所有有效派单立即置
   `void`，单号退回；已交回的那份同步作废、不再计入该稿评阅份数。
2. **其余单保留**：已领/已交/未领的其他派单一律不动。
3. **补派目标（字典序）**：
   - 先使全批缺评总份数最少（最大流最大化有效派单）；
   - 再尽量保留未领的原派单——保留一张未领原单至多占用一个限额单位，
     弃用它至多换回一个补位，不可能提高总填充量，因此"全部保留 + 最大流补余"
     对两个目标同时最优（见 `app/solver.py` 顶部说明）。
4. **单号规则**：未改派的单沿用原号；换人补派发新号（`ORD-001` 起的单调
   高水位号），被作废的旧号标记 `returned` 永不复用。
5. **补不齐**：作业报告逐稿给出缺几份（`shortages`），回避照常生效；
   手工派单接口同样会被禁配/重复/限额拦截。
6. **求解与业务并行**：换审是异步作业（后台线程）。求解期间领取/交回接口
   正常服务；最终方案在应用事务内基于**当前**数据库状态重新计算，
   生效前新领的单必然保留。SQLite 全部写操作走 `BEGIN IMMEDIATE`，
   配合 WAL，领取/交回与作业应用串行化且不阻塞读。

### 答复单规则落地
1. **按稿号发单**：`POST /api/response-sheets` 取该稿**当前有效**（`submitted`、
   未作废）且**有非空文字**的评阅，按派单号排序后从 1 编号，逐行冻结快照；
   没有可发意见时返回 409，未知稿号 404。答复单号 `RS-001` 起单调递增、
   不复用。
2. **作者匿名视图**：凭答复单号 `GET /api/response-sheets/{sheet_no}` 查意见，
   响应中**不出现评阅人标识与派单号**（编辑侧台账接口才保留这些字段）。
3. **逐条答复、批量办理**：作者可一次交多条；每条独立返回
   `accepted` / `already_received` / `withdrawn` / `not_found` / `empty`，
   撤回项与空内容拒收，其余照常入账。
4. **同一意见只收一份**：答复按评阅（`assignment_id`）唯一，而不是按单。
   同一有效意见即使从不同答复单递交，也只有先入账的一份生效，再交返回
   `already_received` 并回显已收内容、入账时间与来源单号；并发首交由
   `BEGIN IMMEDIATE` + 唯一索引兜底，实测 8 并发仅 1 份入账。
5. **换审后可发新单**：新单按**当前**有效意见重新从 1 编号；已收答复随
   **原意见**自动带入新单（在旧单上也同样可见）。旧单的条目号是发单时的
   快照，始终指向发单时那份意见，不会因后续换审改指。
6. **回避即撤回**：回避一生效，相关评阅变 `void`，**所有**答复单上的对应
   条目立即标为 `withdrawn`，对作者和编辑都隐藏原文与已收答复（编辑台账
   仍保留条目号/派单号/评阅人以便追溯）；对撤回项交答复一律拒收。
7. **持久化与失效**：答复单、条目、答复都是普通表，进程重启后仍可查；
   `POST /api/admin/reseed` 清空全部表并重置自增序列，旧答复单号随即失效
   （查询/交答复均 404），新批次号段重新从 `RS-001` 起。

### 接口（启动后见 `/docs` 交互式试用）
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/batch` | 整批状态：逐稿有效单/缺评、各人限额占用、单号台账 |
| POST | `/api/recusals` | 登记回避并立即作废相关派单 |
| POST | `/api/reassignments` | 启动换审作业（`delay_ms` 可模拟求解耗时），202 返回作业号 |
| GET | `/api/reassignments/{id}` | 轮询作业：保留单号、新单、退回号、逐稿缺评 |
| POST | `/api/orders/claim` | 领取未领单（校验状态、限额） |
| POST | `/api/orders/submit` | 交回已领单，body 可选 `review_text` 带评阅正文（无文字的交回不进答复单） |
| POST | `/api/orders` | 手工加一条原派单（校验禁配/重复/限额） |
| PUT | `/api/reviewers/quota` | 调整评阅人本批限额（构造场景用） |
| POST | `/api/response-sheets` | 编辑按稿号发答复单（可带 `editor_note` 附言）；有效且有文字的已交评阅从 1 编号 |
| GET | `/api/response-sheets` | 编辑侧答复单台账（含评阅人/派单号，可选 `?manuscript_id=` 过滤） |
| GET | `/api/response-sheets/{sheet_no}` | 作者凭单号查意见（匿名：无评阅人信息、无派单号；撤回项只显示编号+状态） |
| POST | `/api/response-sheets/{sheet_no}/responses` | 作者批量提交逐条答复，逐条返回入账结果 |
| POST | `/api/admin/reseed` | 清空并重新灌入示例批次（旧答复单随之失效） |
| POST | `/api/admin/shutdown` | 关停本进程（无鉴权的内部/测试环境用） |

## 二、启动方式

### Docker Compose（要求方式）
```bash
docker compose up --build
# 打开 http://localhost:8000/docs 试用
```
SQLite 数据存放在命名卷 `review-data`（容器内 `/data/reviews.db`）。

### 本地直跑（本环境无 Docker 时的等价方式）
```bash
python3 -m venv --without-pip .venv   # 再装入 pip 后
.venv/bin/pip install -r requirements.txt
REVIEW_DB_PATH=./data/reviews.db .venv/bin/python -m uvicorn app.main:app --port 8000
```

## 三、/docs 试换审脚本（示例批次 B1）

种子数据：5 稿 × 2 单共 10 张；`ORD-001`（R1→M1）已交回、`ORD-002`/`ORD-003`
已领，其余未领；R1 与 M2 已有一条历史禁配。

1. `POST /api/recusals`，body：`{"reviewer_id": "R1", "manuscript_id": "M1", "reason": "身份暴露"}`
   → 返回 `voided_order_nos: ["ORD-001"]`；`GET /api/batch` 可见 M1 缺 1、旧号 returned。
2. `POST /api/reassignments`，body：`{"delay_ms": 0}` → 拿 `job_id`。
3. `GET /api/reassignments/{job_id}` → `new_orders` 为一张发往 M1 的新单
   （新号 `ORD-011`，评阅人不是 R1），`shortages` 为空，其余 9 个原号在
   `kept_order_nos` 中沿用。
4. 求解期间领单演示：换审时传 `{"delay_ms": 3000}`，作业运行期间调
   `/api/orders/claim` 与 `/api/orders/submit`，完成后确认这些单出现在
   `kept_order_nos` 且状态不变。
5. 补不齐演示：先 `PUT /api/reviewers/quota` 收紧限额，或对 M1 登记多条回避，
   再跑换审，报告里会出现 `"shortages": {"M1": 1}`。

## 三·补、/docs 试答复单脚本（发单 → 回避 → 旧单迟交）

种子里 `ORD-001`（R1→M1）已交回且带评阅文字，可直接发单。

1. `POST /api/response-sheets`，body：`{"manuscript_id": "M1", "editor_note": "请逐条答复"}`
   → 返回 `sheet_no: "RS-001"`，`items` 从 1 编号（编辑侧可见派单号/评阅人）。
2. `GET /api/response-sheets/RS-001` → 作者视图：只有条目号、意见正文、附言，
   响应里搜不到 `ORD-` / `R1`。
3. `POST /api/response-sheets/RS-001/responses`，body：
   `{"replies": [{"item_no": 1, "content": "已补充对比实验"}]}` → `accepted`；
   再发一次同样请求 → `already_received` 并回显第一次的内容与来源单。
4. 演示回避撤回：`POST /api/recusals`，body：
   `{"reviewer_id": "R1", "manuscript_id": "M1", "reason": "身份暴露"}`，
   再 `GET /api/response-sheets/RS-001` → 条目 1 只剩
   `{"item_no": 1, "status": "withdrawn"}`，原文和已收答复都不可见；
   此时对条目 1 交答复返回 `withdrawn` 拒收。
5. 演示换审后新单与旧单迟交：`POST /api/reassignments`（`delay_ms: 0`），
   补派单（`ORD-011`）先 `claim` 再带文字 `submit`；然后再次
   `POST /api/response-sheets` 发 `RS-002`，条目按当前有效意见重新编号；
   在**旧单 RS-001** 上对仍有效条目迟交答复，会得到 `already_received`
   （若已在新单交过）或正常 `accepted`，答复在新旧单上随意见同步可见。
6. `POST /api/admin/reseed` 后再访问 `RS-001` → 404，旧单失效。

## 四、测试与实测结果

- 求解器单测（纯函数，8 个用例）：
  `python -I tests/test_solver.py` —— **8/8 通过**，覆盖禁配不配对、
  同人不重派、限额约束、逐稿缺评、未领原单保留、双稿缺评同时补齐、作废单忽略。
- 端到端场景（需先起服务）：
  `python -I tests/e2e_scenarios.py` —— **30/30 项检查通过**，四个场景：
  - A 回避即时作废（含已交回不计数）+ 成功补派 + 新旧单号规则（13 项）
  - B 1.5s 求解窗口内领取 `ORD-005`、交回 `ORD-003`，作业完成后两单保留、
    状态不变、全批零缺评（7 项）
  - C 全员禁配导致 M1 缺 1：报告逐稿缺评、不产生新单，手工派单仍被
    禁配/重复规则拦截（5 项）
  - D 限额拦截、重复领取 409、未知单号/评阅人 404（5 项）
- 答复单端到端场景（需先起服务）：
  `python -I tests/e2e_response_sheets.py` —— **49/49 项检查通过**，四个场景：
  - E 发单编号、作者匿名视图（无评阅人/派单号）、批量逐条答复、
    空内容/未知条目拒收、跨单重复交返回已收内容（21 项）
  - F 回避生效后各单对应条目标撤回、原文与已收答复隐藏、撤回项拒收、
    编辑台账同样隐藏正文但保留追溯字段（11 项）
  - G 换审后发新单按当前有效意见重新编号、已收答复随原意见带入、
    旧单条目号仍指发单时意见、旧单迟交返回已收内容、补派意见交回后再发单
    重新编号（12 项）
  - H reseed 后旧单 404、台账清空、号段重新从 RS-001 起（5 项）
- 额外手工实测：
  - **重启持久化**：同一 SQLite 文件起新进程，答复单与已收答复完整可查，
    再交仍判 `already_received`。
  - **旧库迁移**：用 v1.0 旧 schema 建库启动，自动补 `review_text` 列与三张
    新表，旧的无文字已交回单不会被发单（409）。
  - **并发首交**：8 线程同时对同一意见交答复，恰好 1 份 `accepted`，
    其余 7 份 `already_received`，库内仅 1 行。

## 五、余项与边界说明

- 单批次模型：库内只维护一个活动批次，换批次用 `/api/admin/reseed` 重置；
  多批次并行可在表上加 `batch_id` 扩展。
- 同一时刻只允许一个 `running` 换审作业（重复启动返回 409），避免两份补派方案竞争。
- 未实现身份认证/多用户权限，定位为编辑后台内部接口；作者端与编辑端的隔离
  目前只体现在响应字段上（作者接口不含评阅人/派单号，编辑台账接口含），
  上生产需加鉴权与审计日志。
- 答复单快照只冻结评阅文字；条目状态、撤回与否实时派生自当前 `assignments`
  状态，因此回避无需额外回填即对历史单即时生效。
- 求解器为内存最大流（Edmonds–Karp），面向单批几十到几百稿规模；更大规模可
  换 OR-Tools 最小费用流，接口与目标函数不变。
