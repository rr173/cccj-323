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
| 份（portion） | `portions`，锅开工时按实际份数生成，状态 `container / loaded / discarded` |
| 预留（reservation） | `reservations`，对未开工锅容量的需求认领；一份/一份容量同一时刻只属于一道餐 |
| 弃用登记 | `discards`，不可删除、不可回退 |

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
- `POST /pots/{id}/start`、`POST /pots/{id}/complete`
- `GET /pots`、`GET /pots/{id}`、`GET /pots/{id}/unallocated`（未分配份/容量）
- `POST /portions/{id}/discard`（手工弃用，必须给原因）

## 餐详情里的两种“缺份”口径

- `missing`：交付口径，只统计还没**装入**本餐的份数（锅没完成或没装都算缺）；
- `unallocated`：分配口径，连预留都没拿到的份数（拿到预留但未装入时为 0）。

## 冒烟示例

见 `tests/test_kitchen.py`，覆盖：完整流程、开工锁定/固定标签校验、改排除
标签后预留释放与跨餐再分配、装入份弃用且不可放回、撤回与重新请求、交付
完备性校验、固定标签天然冲突、接受先后竞争、多线程并发、合规装入份保留。
