# 设备运维协作台

巡检员、设备主管和维修班组协同制定巡检计划、记录巡检结果、上报设备故障并跟踪维修进度。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口 + 存储迁移回执接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架（幂等办理 + CAS 并发控制）
│   ├── app/persistence/      内存仓库 / SQLite 可重启仓库 / 迁移编排 / 数据指纹
│   ├── app/store.py          可切换后端的数据仓库门面
│   ├── scripts/              C-12 切换演练与 HTTP 冒烟脚本
│   └── tests/                既有跨模块测试 + 持久化迁移测试
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 设备台账 | `equipment` | 设备 | 设备编号、设备名称、规格型号 |
| 巡检计划 | `patrol_plan` | 计划单 | 巡检区域、巡检周期、负责班组 |
| 巡检任务 | `patrol_task` | 任务单 | 关联计划、巡检设备、任务日期 |
| 巡检记录 | `check_result` | 巡检记录 | 关联任务、巡检项目、检查结果 |
| 故障上报 | `fault_report` | 故障单 | 故障设备、故障现象、发现时间 |
| 维修派单 | `repair_order` | 维修单 | 关联故障、维修班组、维修人员 |
| 配件管理 | `spare_part` | 配件 | 配件编号、配件名称、适用设备 |
| 巡检路线 | `patrol_route` | 路线 | 路线名称、覆盖区域、巡检点位 |
| 仪表抄录 | `meter_reading` | 抄表单 | 仪表编号、安装位置、上次读数 |
| 设备校准 | `calibration` | 校准单 | 设备编号、校准项目、标准值 |
| 安全检查 | `safety_check` | 检查单 | 检查区域、检查项目、检查结果 |
| 能耗分析 | `energy_usage` | 能耗记录 | 设备编号、用电度数、用气立方 |
| 加班管理 | `overtime_work` | 加班单 | 申请人、加班事由、加班日期 |
| 工具借用 | `tools_borrow` | 借用单 | 工具名称、工具编号、借用人员 |
| 外委修理 | `external_repair` | 委外单 | 委外设备、故障描述、委外厂商 |
| 巡检标准 | `check_standard` | 标准单 | 标准名称、适用设备、检查项目 |
| 值班日志 | `patrol_log` | 日志 | 值班日期、值班人员、本班事项 |
| 人员培训 | `training` | 培训记录 | 培训主题、培训对象、培训日期 |
| 设备调拨 | `equip_transfer` | 调拨单 | 设备编号、调出部门、调入部门 |
| 保养记录 | `maintain_record` | 保养单 | 设备编号、保养类型、保养内容 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块在 `backend/app/services/<模块>.py` 中维护领域逻辑。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 可重启存储与保养迁移回执

保养记录默认仍跑在进程内内存账；需要可重启、可回滚的部署时，可在线切换到 SQLite，
数据访问层（`app/persistence/`）对领域服务透明，原保养单号与设备编号关系在迁移前后保持一致。

### 存储后端

- `MemoryRepository`：进程内内存账（默认），与改造前行为一致。
- `SqliteRepository`：WAL 模式的磁盘账，进程重启后数据仍在；动作办理与跨模块联动在同一事务提交。
- 两类仓库实现同一 `Repository` 协议，`app/store.py` 门面负责运行期切换。

### 办理回执与并发控制

- 每次动作办理写一条 `action_ledger`，带幂等 `request_id`、受理账本号、前后状态与下游联动。
- 首响应丢失后用**同一个 request_id 重试**，只回放首次受理回执，不产生第二次签字。
- 同一张单的并发写入用乐观并发控制（CAS）：进入办理前捕获状态，事务内重读若已被改写则冲突回滚，
  保证「班组确认保养」与「校准员标记过期」同时到达时只有一次落账，冲突方拿到带当前状态的回执。
- 已确认（办结）的保养单不会被校准过期联动覆盖；待处理过期仍从对应设备继续办理。

### 部署上线 / 回滚

```bash
cd backend
# 上线：内存账 -> SQLite，自动核对整库指纹与保养单号/设备关系，输出迁移回执
.venv/bin/python -m app.cli migrate --db var/ops.db
# 查看当前后端与历次回执
.venv/bin/python -m app.cli status
# 回滚：SQLite -> 内存账，保留切换后已确认保养结果与校准待办处理记录
.venv/bin/python -m app.cli rollback --reason "发布回滚"
```

也可通过 HTTP 接口办理：`POST /api/storage/migrate`、`POST /api/storage/rollback`、
`GET /api/storage/receipts`、`GET /api/storage/verify/{module}/{entry_id}`。
设置环境变量 `APP_SQLITE_PATH=var/ops.db` 后启动，进程会自动恢复到该 SQLite 账；
`APP_DATA_DIR` 可改迁移快照与回执 JSON 的输出目录（默认 `backend/var/`，已在 `.gitignore` 忽略）。

### C-12 切换演练

```bash
cd backend
.venv/bin/python scripts/c12_switch_drill.py   # 全链路：迁移→并发双写→重启回放→核对→回滚
.venv/bin/python scripts/http_smoke.py         # 需先起服务，验证全部 HTTP 接口
```

演练会给设备 C-12 准备一张待确认保养单和一张待确认校准单，覆盖迁移指纹核对、
切换瞬间两个写入、首个响应丢失后重启查两边办理回执、设备待办续办与回滚留痕。
