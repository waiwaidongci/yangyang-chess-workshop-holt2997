# 社区棋课到课量预测

栖浦社区棋艺学堂的周课志愿者的纯后端工作流。两个棋课班每周合并签到。初学班增减会改变接下来几周的趋势，按上周签到准备经常漏掉缓慢变化，按短期增幅直推则容易多留一间教室。给会议室排程交接未来六周的到课量和棋盘数，遇社区例会占用隔断，按当周可用座位筛出需要加开教室的场次。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18282/healthz
curl --fail http://127.0.0.1:18282/api/workflow
```

直接访问 API 使用端口 19282，通过网关使用 18282，PostgreSQL 映射至 17782。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `chess-saturdays-S9.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-chess-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/chess-class-attendance` 定位 `chess-saturdays-S9.csv`。自有批次通过 `POST /api/chess-class-attendance` 以名称和 JSON 行导入。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。该结果的 `handoff.review_ids` 列出待复核项。
5. 审核员检查 阻尼 Holt 趋势模型 指标 `holdout_attendance_mae`。门槛为 ≤ 8，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18282/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-chess-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 业务发布接口

审批通过后，`GET /api/runs/{id}/release/session-seat-counts` 发布社区棋课到课量预测的交接结果，主字段为 `expected_attendance`。
参数 `mode=all|routine|review` 用于筛选，`limit` 和 `offset` 用于分页。
按 `classroom` 返回分组数量和复核数，可把 `group_totals` 中的键传给 `group` 取得组内分页。各组同时汇总 `reserved_boards`。
响应包含原始观测批次 SHA-256，便于下游追踪。

## 两班分班备课与签收

在获批运行（`run`）之上，把合班预测拆成初学班和进阶班两份备课单，两班分开签收。合班预测只作总数，各班按自己的签到记录单独拟合。

- **总数取合班预测**：六周窗口直接取获批运行已发布的 `expected_attendance`（四舍五入为整数），不另行加宽。
- **回测上下界**：每班用同一阻尼 Holt 参数做三次六周留出回测，取全部带符号残差（实际减拟合）的最小值和最大值作为该班的回测误差下界与上界；回测平均绝对误差记为 `backtest_mae`。
- **按总数凑班**：未签班的人数只能落在 `floor(预测+下界)` 与 `ceil(预测+上界)` 之间，且始终包含该班的点预测取整值。某周两班人数之和必须等于当周总数。
- **凑法优先**：若有多种凑法，先让回测更准（`backtest_mae` 更小）的班少挪，再依次比较其余班的人数移动量，最后取较小人数，故回测更准的班被调整得最少。
- **换版沿用**：同一周次链（`chain_id`）可重算新版本（`version` +1）。新版沿用链上已签班的人数（`source=signed`），只重排未签班；就绪的新版把上一版置为 `superseded`，已签班的回执不变，仍指向最初确认的版本。
- **凑不齐即暂停**：任一周无法在上下界内凑出新总数，或两班都已签但和数与新总数不符，该周记 `paused`，整版 `state=paused`。暂停版不替换在用版本，故在用版的签收仍有效；签收暂停版返回 `409 handoff_paused`。退回签收或重算出就绪版本后再安排。
- **分开签收**：`POST /api/split-plans/{id}/signoffs` 每次只签一个班（`class_key`）。同一班在整条链上至多一条回执；重试用同一 `Idempotency-Key` 或换 key 均返回原回执，不会重复签收。
- **换版与签收并发**：建版与签收在同一把事务级咨询锁（`SPLIT_LOCK`）上串行。签收在确认时重读链内在用版本，只对确认时生效的版本签收；若期间已出新版则返回 `409 plan_superseded`，重试仍拿原回执。
- **按周回读**：`GET /api/split-plans/{id}/weeks` 逐周回读两班人数、点预测、回测上下界与 `backtest_mae`、班级批次 SHA-256、`source` 与签收状态；`signoffs` 列出整条链上各版回执及其确认版本。

| 方法 | 路径 | 权限 | 作用 |
|---|---|---|---|
| POST | `/api/split-plans` | analyst | 建分班方案（带 `Idempotency-Key`，可传 `chain_id` 出下一版） |
| GET | `/api/split-plans` | 登录 | 分页列出（可按 `chain_id` 筛） |
| GET | `/api/split-plans/{id}` | 登录 | 方案详情，含六周明细、`paused_slots` 与链上签收 |
| GET | `/api/split-plans/{id}/weeks` | 登录 | 按周回读分班人数、回测与签收依据 |
| POST | `/api/split-plans/{id}/signoffs` | reviewer | 按班签收，重试返回原回执 |

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `slot` | 0–10000 |
| `attendance` | 0–150 |

调优字段为 `damping`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。两班分班备课与签收的纯计算在 `backend/src/domain/split.py`。

纯领域测试无需数据库：`cd backend && python -m pytest tests/test_split_domain.py`。含存储层的工作流、并发与按周回读测试需可用的 PostgreSQL，并把 `SPLIT_TEST_DATABASE_URL` 指向一次性数据库（测试会重建 `public` schema）：

```bash
cd backend
SPLIT_TEST_DATABASE_URL=postgresql://lab:lab@127.0.0.1:17782/lab python -m pytest tests/ -q
```

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
