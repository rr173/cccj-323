# Open Kitchen API（开放厨房后端模拟）

Python + FastAPI + SQLite 的模拟后端。**只出具模拟回执（mock receipt），
不提供任何饮食安全建议**；系统只记录成分标签与顾客的排除标签，并按规则做
制备与交付校验。

## 运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
# 数据库文件位置可用环境变量 OPEN_KITCHEN_DB 覆盖，默认 open_kitchen.db
```

交互式文档：`http://127.0.0.1:8000/docs`

测试：

```bash
python -m pytest tests/ -q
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

> 注意：不能用 FastAPI 的同步生成器依赖来持锁——anyio 线程池可能在不同
> 工作线程进入/退出该依赖，而线程锁是线程绑定的，会导致释放失败并死锁。
> 因此这里用普通装饰器在同一线程内包住整个端点。

## 主要接口

### 目录
- `POST /prep-types` `GET /prep-types`
- `POST /menu-items` `GET /menu-items/{id}`

### 顾客
- `POST /orders`（返回模拟回执 `MOCK-RCP-xxxxxx` 与各餐缺份）
- `GET /orders/{id}`、`GET /meals/{id}`（缺份 `shortfall`、已装入份、预留、
  撤回标记、弃用记录）
- `PUT /meals/{id}/exclusions`
- `POST /meals/{id}/withdraw`、`POST /meals/{id}/rerequest`
- `POST /meals/{id}/load`（可指定 `portion_id`，或按类型自动选最早合规份）
- `POST /meals/{id}/deliver`（成功返回 `MOCK-DEL-xxxxxx`）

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
