# Open Kitchen API（开放厨房后端模拟）

Python + FastAPI + SQLite 的模拟后端。**只出具模拟回执（mock receipt），
不提供任何饮食安全建议**；系统只记录成分标签与顾客的排除标签，并按规则做
制备与交付校验。

## 运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
# 厨房数据库文件位置可用环境变量 OPEN_KITCHEN_DB 覆盖，默认 open_kitchen.db
```

### 模拟收银服务（独立运行、独立持久化）

收费取餐所需的本地模拟收银是**另一个进程、另一份 SQLite 文件**，只模拟
按取餐单号幂等扣款、查单、原路全退，不接真实支付：

```bash
OPEN_KITCHEN_CASHIER_DB=/tmp/open_kitchen_cashier.db \
  uvicorn app.cashier_main:app --port 8100
# 厨房侧用 OPEN_KITCHEN_CASHIER_URL 指向它（默认 http://127.0.0.1:8100）
```

交互式文档：厨房 `http://127.0.0.1:8000/docs`，收银
`http://127.0.0.1:8100/docs`。

测试：

```bash
python -m pytest tests/ -q
```

本地端到端验证（会同时起两个服务、用临时数据库，覆盖扣款 / 幂等重发 /
回包丢失后恢复 / 全退 / 拒付）：

```bash
bash scripts/verify_pickups.sh
```

## 领域模型与规则映射

| 概念 | 实现 |
| --- | --- |
| 制备品类型（prep type） | `prep_types`，带**固定成分标签** `fixed_labels` |
| 菜单项与配方 | `menu_items` + `recipe_lines`，每份类型需要固定份数；配方不可变 |
| 订单 / 餐（meal） | 一个订单含若干餐，每餐可声明并在交付前修改 `exclusions` 排除标签 |
| 锅（pot） | `pots`，状态 `planned → active → done`，只做一种制备品 |
| 份（portion） | `portions`，锅开工时按实际份数生成，状态 `container / loaded / discarded / invested` |
| 预留（reservation） | `reservations`，对未开工锅容量的需求认领；一份/一份容量同一时刻只属于一道餐 |
| 弃用登记 | `discards`，不可删除、不可回退 |
| 收货批次 | `batches`，唯一批次号 + 正整数入库量；开工按批次登记实际投入单位 |
| 来源登记 | `pot_batch_inputs`（批次单位）与 `pot_portion_inputs`（整份投入），开工即锁定 |
| 隔离单 | `quarantine_orders`，针对收货批次开单/单独解除；开单时的追溯结果冻结在 `quarantine_snapshot_*` |

关键规则：

1. **合锅**：厨房可建一口同类型的锅，多道餐的需求自动按接受先后（id 顺序）
   认领其容量/份。
2. **开工即锁定**：`POST /pots/{id}/start` 时校验实际标签包含该制备品的全部
   固定标签，并同时锁定 `actual_labels` 与 `actual_qty`，之后任何字段都不可
   追溯更改（重复开工返回 409）。
3. **完成后按份发出**：只有 `done` 锅的份才能被装入餐（`load`）；
   `active` 锅的份只能预留。
4. **交付前修改排除标签**（`PUT /meals/{id}/exclusions`）：
   - 未开工锅的需求可由 `POST /meals/{id}/withdraw` 撤回（引擎不会自动重新
     认领，可用 `/rerequest` 恢复）；
   - 已开工锅必须照实完成；不再合规的**预留份**自动释放，并按接受先后重新
     分配给标签相容、仍有需求的其他餐；
   - 已经从公共容器取出装入本餐的不合规份**只能登记弃用**（自动写入
     `discards` 并置 `discarded`），不能放回；本餐必须重新取得合规份；
   - 其他已合规的装入份原样保留。
5. **交付**（`POST /meals/{id}/deliver`）：每种制备品必须有足量、来自
   `done` 锅、标签与当前排除标签不相交的**已装入**份，否则 409 并列出缺什么。
   交付后状态置 `delivered`，不能再改排除标签或撤销。
6. **接受先后**：进程内 `RLock` 串行化全部写请求（装饰器 `@serialized`，
   见下“并发说明”），分配引擎永远按餐 id 升序决定赢家。
7. **收货与用料来源**：`POST /batches` 登记唯一批次号与正整数入库量。
   `POST /pots/{id}/start` 可在原有 `actual_labels/actual_qty` 之外申报实际
   用料：`batch_inputs`（每个收货批次投入多少**正整数**单位）与
   `portion_inputs`（从其他**已完成**锅取走的具体份号）。新锅的每份产出都
   继承全部实际来源；只有仍在公共容器、未为任何餐预留（`meal_id IS NULL`）
   的份才能投入别的锅，投入后份状态置 `invested`，不能再投或装餐。任一批次
   不存在/库存不足/处于隔离，或任一份不可用，**整次开工不生效**（保存点回滚，
   锅仍为 `planned`）。不带任何用料申报的开工（含旧数据）保留为**来源未登记**；
   同时含已知与未登记来源的锅两种事实都保留。
8. **隔离单**：`POST /batches/{id}/quarantine` 对任一已登记批次开单，
   `POST /quarantine-orders/{id}/lift` **只解除该单**；同一批次可有多张独立
   隔离单，一张未解除就足以禁止该批次及其直接/间接制成的份。隔离生效时：
   - 隔离中的锅可如实 `complete`，但其份不得再预留、装餐（`load`）、投入
     另一锅或列为可用库存（`unallocated` 不计隔离份）；
   - 仅**预留**的份自动释放回公共容器；已**装入**餐的份照实保留，但带着它
     `deliver` 会被 409 拒绝，不能交付；
   - 解除全部隔离单后，仍在公共容器的份按原接受先后规则重新参与分配。
9. **开单时冻结的追溯快照**：隔离单详情列出开单时追溯到的锅（`hit` =
   确定命中该批次；`unknown` = 含未登记来源、无法判断）以及此前**实际已交付**
   且含命中份的模拟交付回执，每张回执列出命中的份号；预留、弃用的份不算命中，
   继承自同类但未实际使用该批次的份也不算。未确认命中、但实际交付份含未登记
   来源的回执单独标 `unknown`（无法判断）。解除隔离或后续交付**不会改写**
   这份开单时的结果。
10. **收费取餐（可选）**：见下节。收费订单只能凭取餐单号整组交付，未选收费
    的订单沿用原来的 `/meals/{id}/deliver`。

> 注意：不能用 FastAPI 的同步生成器依赖来持锁——anyio 线程池可能在不同
> 工作线程进入/退出该依赖，而线程锁是线程绑定的，会导致释放失败并死锁。
> 因此这里用普通装饰器在同一线程内包住整个端点。`POST /pickups` 是唯一例外：
> 它只在本地阶段持锁，等待收银时主动释放。

## 收费取餐（模拟收银）

### 下单：收费模式与不可更改的登记价

`POST /orders` 增加两个可选字段：

```json
{
  "customer": "Ada",
  "items": [{"menu_item_id": 1}, {"menu_item_id": 1}],
  "charge_mode": "per_meal",        // 可选；不传即沿用原接口（不收费）
  "prices_fen": [1250, 800]         // 与 items 逐项对齐，正整数的“分”
}
```

- 选择收费时，每餐都必须登记一个**正整数的分价**；数量不足/多余、0、负数、
  布尔、小数都会被 422 拒绝；
- 登记价写在 `meal_prices`，**不可更改**；`GET /meals/{id}` 返回
  `registered_price_fen`；
- 未选择收费的订单可以事后由管理员调用
  `PUT /meals/{id}/price?price_fen=...` 一次性登记价格（已登记/已收费则 409），
  但仍沿用原交付接口，不能走取餐单；
- 收费订单里的每道餐**不能**用 `POST /meals/{id}/deliver` 直接交付（409），
  必须凭取餐单号整组取出。

### 取餐单：`POST /pickups`

```json
{
  "pickup_no": "P-1",
  "order_id": 1,
  "meal_ids": [3, 1],              // 顺序无关；必须是同一收费订单内的非空、不重复餐号
  // 以下为本地验证用的模拟开关（不接真实支付）：
  "charge_decline": false,
  "charge_drop_response": false,   // 收银已记账但回包丢失
  "charge_delay_seconds": 0,
  "refund_drop_response": false,
  "refund_delay_seconds": 0
}
```

规则与状态（`GET /pickups/{id}`、`GET /pickup-numbers/{pickup_no}`）：

| 状态 | 含义 |
| --- | --- |
| `intent` / `pending_charge` | 本地已登记；扣款结果**未知**（`processing=true`） |
| `held` | 收银已确认扣款，正在尝试整组交付 |
| `delivered` | 整组已交付，并生成模拟取餐回执 `MOCK-PICK-xxxxxx` |
| `refund_pending` | 已扣款但无法整组交付，等待全退确认 |
| `refunded` | 收银**已确认**原路全额退回；没有任何餐被交出 |
| `declined` | 收银明确拒付；没有扣款，也没有交出任何餐 |

- 仅按提交的这组餐收费：按每餐登记价求和扣一笔；未提交的餐不收费、不交付。
  回执列出取餐单号、金额、每餐的 `MOCK-DEL-xxxxxx` 交付回执号。
- `charge.confirmed` / `refund.confirmed` 只有在收银确认后才为真；
  “已记账但没回包”时状态保持 `pending_charge` / `refund_pending`，
  `processing=true`，绝不报成成功或已退款。
- **幂等**：同号同组重发返回同一结算单（200），不会二次扣款；同号改餐组
  返回 409；收银侧以取餐单号为幂等键，即使厨房重启后重发也能对账结清。
- **整组或零交付**：扣款确认后先检查这组餐是否都仍未交付且满足原有交付条件
  （`done` 锅、标签相容、无隔离）。满足则在一个本地事务里整组交付并写回执；
  任一不满足就一餐都不交，转 `refund_pending` 并全额原路退款。
  已交付的餐照常按原规则参与批次追溯；没交出的不算。
- **不共享事务**：厨房先提交本地 intent，再用另一份连接/进程调用收银；
  结果未知期间不持数据库锁，值班员仍可改排除标签、处理隔离、正常备餐。
- **重叠取餐单**：前面还有未结算单占用同一餐时，新单号直接被拒绝（409）；
  不同取餐单的并行请求由接受先后（`seq`）裁决，同一餐最多出现在一张成功
  回执中。拒付/全退的单不交餐，也不阻止这些餐以后用新取餐单号取走。

### 收银接口（独立服务 `app.cashier_main`）

- `POST /charges`：按 `idempotency_key`（= 取餐单号）幂等扣款；明确拒付返回
  402 并记账为 `declined`；`simulate.charge_drop_response` 时记账后丢回包；
- `GET /charges/{id}`、`GET /charges/by-key/{key}`：查单；
- `POST /refunds`：只按原 `charge_id` 全额退款，幂等；`GET /refunds/{id}`、
  `GET /refunds/by-charge/{charge_id}`。

## 如何用本地模拟服务验证扣款、退款及交付结果

```bash
# 终端 1：收银（独立持久化）
OPEN_KITCHEN_CASHIER_DB=/tmp/cashier.db uvicorn app.cashier_main:app --port 8100
# 终端 2：厨房
OPEN_KITCHEN_CASHIER_URL=http://127.0.0.1:8100 uvicorn app.main:app --port 8000

# 一键脚本（临时库、两进程、全流程断言）
bash scripts/verify_pickups.sh
```

脚本与 `tests/test_pickups.py` 覆盖的断言：

1. **扣款**：`GET :8100/charges/by-key/P-100` 里恰好一笔、金额等于所选餐
   登记价之和；`GET /pickup-numbers/P-100` 回执只含这组餐及其交付回执号；
2. **幂等**：换餐号顺序重发同一单号，返回同一结算单，收银仍只有一笔；
   同号改餐组返回 409；
3. **回包丢失**：带 `charge_drop_response` 提交 → 回包显示
   `pending_charge`；随后 `GET :8100/charges/by-key/P-101` 可见收银其实已
   记账；再用同号重发即结清（或重启厨房进程后重发同样有效）；
4. **退款**：让组内一餐不满足交付条件 → 回包显示 `refunded` 且
   `refund.confirmed=true`，`GET :8100/refunds/by-charge/{id}` 金额为全额；
   `refund_drop_response` 时回包停在 `refund_pending`（`processing=true`），
   再重发才变 `refunded`；
5. **拒付**：`charge_decline` → `declined`，没有回执、餐保持 `open`，换新
   取餐单号仍可取走；
6. **交付结果**：成功时各餐 `status=delivered`，未选中的餐保持 `open`；
   `/deliver` 对收费餐返回 409。

## 主要接口

### 目录
- `POST /prep-types` `GET /prep-types`
- `POST /menu-items` `GET /menu-items/{id}`

### 顾客
- `POST /orders`（返回模拟回执 `MOCK-RCP-xxxxxx` 与各餐缺份；可选
  `charge_mode` + `prices_fen` 开启收费取餐）
- `GET /orders/{id}`、`GET /meals/{id}`（缺份 `shortfall`、已装入份、预留、
  撤回标记、弃用记录、`registered_price_fen`）
- `PUT /meals/{id}/exclusions`
- `POST /meals/{id}/withdraw`、`POST /meals/{id}/rerequest`
- `POST /meals/{id}/load`（可指定 `portion_id`，或按类型自动选最早合规份）
- `POST /meals/{id}/deliver`（成功返回 `MOCK-DEL-xxxxxx`；收费订单的餐 409）

### 厨房
- `POST /pots`（计划锅，自动承接需求）
- `POST /pots/{id}/start`（可附 `batch_inputs` / `portion_inputs` 申报实际用料）、
  `POST /pots/{id}/complete`
- `GET /pots`、`GET /pots/{id}`、`GET /pots/{id}/unallocated`（未分配份/容量，
  隔离份不计入）
- `POST /portions/{id}/discard`（手工弃用，必须给原因）

### 收货批次与隔离
- `POST /batches`（唯一批次号 + 正整数入库量）、`GET /batches`、`GET /batches/{id}`
- `POST /batches/{id}/quarantine`（开隔离单，返回开单时冻结的追溯快照）
- `GET /quarantine-orders`、`GET /quarantine-orders/{id}`
- `POST /quarantine-orders/{id}/lift`（只解除这一张单）

### 收费取餐（厨房/值班员）
- `POST /pickups`（提交/继续一张取餐单；非阻塞等待收银）
- `GET /pickups`、`GET /pickups/{settlement_id}`、
  `GET /pickup-numbers/{pickup_no}`（按取餐单号查，含未知结果时的 `processing`）
- `PUT /meals/{id}/price?price_fen=...`（仅给未收费订单一次性登记价格）

## 餐详情里的两种“缺份”口径

- `missing`：交付口径，只统计还没**装入**本餐的份数（锅没完成或没装都算缺）；
- `unallocated`：分配口径，连预留都没拿到的份数（拿到预留但未装入时为 0）。

## 冒烟示例

见 `tests/test_kitchen.py`，覆盖：完整流程、开工锁定/固定标签校验、改排除
标签后预留释放与跨餐再分配、装入份弃用且不可放回、撤回与重新请求、交付
完备性校验、固定标签天然冲突、接受先后竞争、多线程并发、合规装入份保留。

`tests/test_quarantine.py` 覆盖：批次登记与唯一/正数校验、开工用料申报与
原子失败回滚、整份投入的公共容器/预留/一次性约束、来源未登记与已知+未登记
混合事实、隔离对直接/间接制成份的全面禁止（预留释放、装入保留但禁交付、
不可再投入、不计可用库存、隔离中仍可完成）、多张隔离单的独立解除、解除后
按原规则再分配，以及开单快照对命中锅/命中回执份号与“无法判断”回执的冻结。

`tests/test_pickups.py` 覆盖收费取餐：收费开关与不可改价、收费餐禁止直交、
按取餐单号幂等扣款与改单拒绝、仅按所选餐收费、未知回包时厨房继续工作、
厨房重启后重发结清、拒付不交餐、整组不可交则全退且未确认不报已退、
重叠取餐单拒绝与“同一餐只进一张成功回执”。
