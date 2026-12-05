# AGC controller

独立的自动发电控制（AGC）程序，支持交流侧、直流侧及交直流混合场景中的风电、光伏、储能、燃料电池、制氢负荷和柴发协同控制。

## 控制策略

- 决策只使用实时采集量，不依赖 p_fur 预测值。
- 新能源优先：先计算新能源接纳空间（含储能 SOC 约束），再进行小步试探调节。
- SCADA 入口实测平衡。新能源上涨是未确认的试探指令，不能作为柴发或构网储能降功率的依据；平衡电源被动承担功率变化，后续由遥测观察。
- 代码保留传统缺额/盈余调节辅助函数，默认实测平衡策略不调用这些主动平衡分支。
- 受控设备支持 p_step/p_dead（以及兼容别名）控制步长和死区，减少频繁调节。

## 文件

- agc_ctrl.py：AGC 控制器及命令行入口。
- efile_read.py：E-file 读取和写回支持。
- paths.py：独立仓库路径解析。
- model_real.e：可直接运行的 AC/DC 混合示例模型。

## 运行

在本目录执行：

    python agc_ctrl.py --help
    python agc_ctrl.py --model model_real.e --step

控制器默认从模型文件所在目录读取模型；可通过 --model 指定其他 E-file。运行前请确保实时测量源可用；model_real.e 仅用于接口和策略验证。

## Web 人机界面

在本目录执行：

    python web/server.py

浏览器打开 `http://127.0.0.1:8765/`。Web HMI 提供系统总览、实时监视、参数配置、日志查询和历史查询，并支持启动/停止、开环/闭环切换。

实时监视页面可逐台设置“远方 · 自动”或“本地 · 曲线”。远方设备参与闭环自动决策；本地设备跳过自动决策，使用保存的默认功率曲线。每台设备的默认曲线为 96 点，按 15 分钟覆盖 00:00—23:45，可在“96点曲线”编辑器中保存。

实时监视中的“设备控制详情”可选择任意设备，修改受控状态、运行状态、控制步长、控制死区、功率上下限和默认功率；右侧可编辑 96 点曲线。详情面板同时显示该设备的实时功率曲线、AGC 指令曲线、默认曲线，以及每个控制时刻的实时值、指令值、默认值和参数。

实时监视已按“实时总览、设备列表、设备详情、控制指令”拆分为分页标签；设备、日志、历史和控制指令表均采用分页显示，页面保持在当前视口内，不产生横向或纵向滚动条。

Web 配置、曲线和历史数据保存在下述 SQLite 数据库，`web/data/` 仅用于日志、控制输出和旧 JSON 配置迁移，不修改原始 `model_real.e`。Web 在检测到新周期后同步计算后台写入的设备采样、指令和环境量；历史周期中的模式与受控状态不覆盖当前配置。

实时轮询使用 `/api/state?lite=1&history_since=<上次周期>`，首次及出现新周期时返回最近 240 个周期的历史，省略 96 点曲线。设备详情按需读取，后台标签页暂停轮询。设备列表可搜索、勾选和批量切换本地/远方，接口逐台返回结果。遥调 YT 仅在同一采集周期内去重，失败或进入新周期会清除缓存；遥控 YK 每次显式操作均独立下发。接口接受指令不等于现场已执行。

设备列表支持按名称或 ID 快速检索；默认功率、曲线功率必须处于设备上下限内，运行状态只接受 0/1。SCADA 采集失败仍会逐周期更新状态计数，但相同点位的重复日志按时间限频，避免通信故障时拖慢计算和 SQLite 写入。

## AGC SQLite 数据库

Web 服务和 AGC 计算后台共用 `D:\\codex\\sqldb\\realtime\\agc\\agc.db` 作为运行数据库，建表脚本为 `web/agc_schema.sql`。也可以通过 `AGC_DB` 环境变量覆盖数据库文件路径。计算后台启动时读取数据库中的系统配置、设备受控状态、控制参数和 96 点默认曲线；每个控制周期完成后写入系统周期、设备实时采样和 AGC 指令，供 Web 界面实时展示、日志查询和历史查询。

- `system_settings`：控制周期、步长和开环/闭环模式
- `devices`：设备受控状态、运行状态、功率上下限、步长、死区和默认功率
- `device_curves`：每台设备 96 个 15 分钟默认曲线点
- `control_cycles`：各控制周期的系统功率、环境量和 AGC 平衡
- `device_samples`：各设备在每个控制时刻的实时功率与指令功率
- `event_logs`：控制启动、模式切换、设备指令和运行日志

服务首次启动时会把旧版 `web/data/settings.json`、`device_modes.json`、`history.json` 和 `command_history.json` 自动迁移到 SQLite；之后界面查询直接读取数据库。SQLite 文件及运行时数据库文件已加入 Git 忽略规则。

AGC Web 和计算后台打开数据库时，会从实际 SQLite 表同步 RTDB 内置结构，已有数据库原地补齐定义。RTDB 使用原生 SQLite 只读模式浏览原表，需要支持该模式的 RTDB 版本。新增表须声明主键，修改已有表时使用明确的迁移 SQL，通过 `agc_schema.apply_schema(connection, database_name, script)` 提交物理表和结构定义。迁移脚本不要自行开始或提交事务。

## 依赖与 Python 版本

- **Python 版本**：`Python >= 3.11`（推荐 `3.11`，项目根目录提供 `.python-version`、`pyproject.toml` 与 `requirements.txt`）。
- **核心第三方依赖**：优化求解模块（`agc_engine/renewable_optimization.py`）依赖 `numpy>=1.26.0,<3` 与 `scipy>=1.11.4,<2`，其余全部模块（含 Web HMI 与 Streamable HTTP MCP 服务）仅使用 Python 标准库。

```powershell
# 推荐使用 Python 3.11 创建虚拟环境并安装依赖
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## SCADA 四遥联动

计算周期先通过 SCADA 遥测（YC）和遥信（YX）刷新模型；YX 可通过设备的
`run_yx_id`/`status_yx_id`/`yx_id` 映射同步设备运行状态。闭环模式下，自动决策和
本地默认曲线才会通过遥调（YT）下发有功指令；设备运行状态的界面操作通过遥控（YK）
下发。开环模式仍采集 YC/YX，但不会发送自动 YK/YT 指令。指令接口返回失败或超时
时，内存中的控制值回滚，失败原因写入日志和 `command_results`，下一周期可重试。

现场可以任选一种适配方式：

- Python FES 模块：设置 `AGC_FES_MODULE`（默认 `fes_interface`），提供
  `get_yc_value`、`get_yx_value`、`send_yk_value`、`send_yt_value`；兼容 4/5 参数
 旧接口以及 2/3 参数简化接口。
- HTTP：设置 `AGC_SCADA_API_URL`，读取使用
  `/api/points/yc|yx?rtu_id=&pnt_no=&limit=1`，写入默认使用
  `/api/points/{kind}/{rtu}/{pnt}`。若现场命令路由不同，可用
  `AGC_SCADA_COMMAND_URL` 覆盖，其中支持 `{kind}`、`{rtu}`、`{pnt}` 占位符；
  `AGC_SCADA_TOKEN` 和 `AGC_SCADA_TIMEOUT` 分别配置认证和超时。
- `scdfe_c` 指令服务：设置 `AGC_SCADA_COMMAND_ENDPOINT` 指向认证端点 JSON；若
  设置 `AGC_SCADA_DB`，程序也会自动查找同名 `.scdfe_command.json` 端点文件。

设备到现场控制点的映射写在模型设备行的元数据中：有功遥调支持
`p_yt_id`/`yt_id`/`control_yt_id`/`power_yt_id`，或 `p_yt_rtu`+`p_yt_pnt`；启停
遥控支持 `run_yk_id`/`status_yk_id`/`yk_id`/`control_yk_id`，或
`run_yk_rtu`+`run_yk_pnt`。没有映射的设备仍可运行仿真和界面逻辑，但不会伪造现场
指令成功；接入真实设备前必须按现场点表补齐映射并验证权限。

## 操作与效率改进（2026-11-18）

- 设备详情按实时曲线、控制参数、控制时刻指令分标签。未保存编辑保留在本次页面会话中，支持撤销，保存仅提交改动字段；修改步长不会抹平已保存的 96 点曲线。
- 曲线支持全天填充、本组 24 点线性生成、翻页保留输入和恢复已保存值。储能曲线可为负值；功率边界由模型的充放电额定值确定。实际执行受启停、SOC、步长、死区约束，预设值与受限指令分别记录。
- 主页面、历史查询、系统参数和仿真输入拆分标签；表格按可用高度分页。修复高 DPI 屏幕上画布高度随刷新增长的问题。
- 多参数先完整校验，再在同一 SQLite 事务保存；仅更新目标设备，曲线未变化时不重写 96 行。系统周期与设备采样一起提交，两个写入进程不再覆盖同一个周期号。
- 同周期快照复用已加载历史，最新设备采样按设备/周期索引查询。指令记录设备分类从重复扫描改为直接映射；SCADA 函数签名适配使用有界缓存，指令审计保留最近 1000 条。
- Web 使用排他监听，端口绑定成功后才创建运行状态；`/api/health` 返回 PID 和启动时间，便于确认重启后的唯一实例。

### 验证

```powershell
python -m unittest discover -s tests -v
python tools/agc_stress_test.py --cases 100000 --output output/agc_optimization_20261118.html
python tools/agc_optimization_benchmark.py
```

回归测试使用临时 SQLite 和 fake SCADA；压力测试出现安全/策略失败或异常时返回非零状态码。性能对比采用基线 `8db7b2d`、9 轮交替执行、300 个相同场景决策等价检查，原始耗时保存在 JSON 中。微基准不能代表真实网络延迟或现场控制周期耗时。

浏览器验证只对隔离服务运行：先启动 `python tests/serve_fixture.py`（18766 端口，临时数据库），再用 Playwright CLI 加载 `tests/browser_layout.js` 和 `tests/browser_operations.js`。不要对现场服务运行写入测试。所有模型级结果不能替代真实 SCADA、设备联锁与保护配合验收。


## 操作与展示增强（2026-11-18 第二轮）

- “实时监视”新增“运行分析”标签：展示实测负荷、新能源、储能吸收余量和新能源新增接纳空间，并逐台说明停运、本地曲线、被动平衡、功率上限、死区或可试探原因。该页面只读，不下发指令；新能源上涨仍是未确认试探，不能据此降低柴发或构网储能功率。
- “历史查询”支持开始时间（含）、结束时间（不含）、按周期游标分页、较新/更早一批、范围统计和 JSON 导出。查询锚定首次最新周期，后台新增周期不会改变正在翻阅的历史窗口。
- 96 点曲线编辑器增加“全天预览”和“导入导出”标签。预览显示最小/最大功率和正负向电量；导出格式为 `agc-curve/1`，导入后只进入编辑区，经过范围校验并点击保存才写入数据库。
- `/api/analysis` 为只读运行解释接口；`/api/history-query` 支持 `start`、`end`、`anchor`、`before`、`limit`，返回统计、游标和是否还有更早数据。
- 默认控制路径复用已读取的步长值，跳过本地新能源设备的自动试探；1000 个相同模型场景的决策输出与基线 `c8f32ce` 完全一致，11 轮配对中位耗时下降约 8.68%。

第二轮验证命令：

```powershell
python -m unittest discover -s tests -v
python tools/agc_round2_benchmark.py
python tools/agc_stress_test.py --cases 100000 --output output/agc_round2_stress_20261118.html
```

## 操作与展示增强（2026-11-18 第三轮）

- 设备列表补充实时功率、当前指令、指令差、指令来源和未配置 SCADA 映射提示；批量工具支持受控状态和默认功率，并逐台显示成功/失败明细。
- 运行分析增加可试探新能源容量、受限容量、未确认试探容量和被动平衡电源汇总，并给出当前周期策略说明；新能源试探仍不会触发柴发或构网储能反向降功率。
- Web 轮询按当前标签页裁剪设备和曲线载荷：总览/配置/日志/历史页只取轻量状态，设备列表和设备详情打开时才请求设备数据；页面隐藏时暂停轮询。
- 继续保持所有功能通过标签和分页组织，桌面 1366×768、1920×1080、1024×768 布局检查无横向或纵向溢出。

第三轮验证结果保存在 `output/agc_round3_validation_20261118.html`、`output/agc_round3_stress_20261118.html` 和 `output/agc_round3_benchmark_20261118.json`。

## 多页面 Web HMI（2026-11-18）

Web HMI 已拆分为独立 HTML 页面，根路径 `/` 只负责跳转到 `/overview.html`：

- `/overview.html`：系统总览
- `/monitor.html`：实时监视（设备列表、设备详情、控制指令和运行分析标签）
- `/config.html`：参数配置
- `/logs.html`：日志查询
- `/history.html`：历史查询

每个页面只加载自己的功能区，共享导航、控制栏和接口脚本；页面之间通过导航跳转，不再把所有主功能视图堆在同一个 HTML 文档中。页面级联动检查脚本为 `output/playwright/multipage_check.py` 和 `output/playwright/multipage_console_check.py`。

页面采用紧凑布局：删除说明段落、辅助提示和冗余小字，压缩标题、卡片、查询区和表格行高，把可用空间优先分配给实时曲线、历史曲线、设备表和控制指令表。

浏览器验证仍使用隔离的 `tests/serve_fixture.py`（18766 端口），覆盖运行分析筛选、历史范围与游标分页、历史导出、曲线预览和导入导出入口；不对生产数据库进行写入测试。

## MCP 服务（AI 智能体调用 · Streamable HTTP）

系统现已内置标准 **MCP（Model Context Protocol）** 服务封装（[agc_mcp.py](agc_mcp.py)），支持 AI 智能体按统一协议安全调用全部监测、评价、四方案比选、极地气象推演、参数整定与四遥控机功能。

### 1. 接入地址与传输协议

- **推荐方式（随主 Web 服务自动暴露，零额外进程）**：启动 `python -X utf8 run_agc.py` 后，直接通过标准 **Streamable HTTP** 访问：
  - `POST http://127.0.0.1:8765/mcp`（别名 `POST http://127.0.0.1:8765/api/mcp`）
  - 同时支持 `GET /mcp`（能力探活）、`DELETE /mcp`（注销 `Mcp-Session-Id` 会话）与 `OPTIONS /mcp`（CORS 预检）。
- **独立启动模式**（可选独立端口或 `stdio`）：
  ```powershell
  # 独立 Streamable HTTP 端口（默认代理到 8765，不可达时自动回退内嵌模式）
  python -X utf8 run_agc_mcp.py --transport streamable-http --port 8766

  # 本地 stdio 兼容模式
  python -X utf8 run_agc_mcp.py --transport stdio --mode auto
  ```
- 客户端配置模板见 [mcp_config.example.json](mcp_config.example.json)。

### 2. 标准协议能力

- 协议版本：`2025-03-26`（向下兼容 `2024-11-05`），兼容 JSON 与 `text/event-stream` 响应协商及 JSON-RPC Batch。
- 完整支持：`initialize`、`ping`、`notifications/initialized`、`tools/list`、`tools/call`、`resources/list`、`resources/read`、`prompts/list`、`prompts/get`。
- 只读资源 URI：`agc://health`、`agc://snapshot/summary`、`agc://control/latest`、`agc://device-configs`、`agc://presets`。

### 3. 模块前缀命名与高危安全分级

全部 28 个工具由统一适配层按 `agc_<module>_<action>` 自动命名（支持 `--prefix` 自定义总前缀），并在 `description`、`annotations` 与 `_meta` 中显式标注风险等级：

| 模块前缀 | 涵盖能力 | 典型工具示例 | 安全标注与门控 |
| --- | --- | --- | --- |
| `agc_monitor_*` | 实时态势、静态模型、SCADA 量测/异常点、五维评价、周期回放、三线审计 | `agc_monitor_get_snapshot`、`agc_monitor_get_agc_status`、`agc_monitor_get_device_tracking` | `[只读]`（`readOnlyHint=true`） |
| `agc_sim_*` | 预设查询、纯内存零副作用预演、同断面四方案对比、南极极端气象沙盘 | `agc_sim_preview_strategy`、`agc_sim_compare_scenarios`、`agc_sim_antarctic_environment` | `[沙盘推演·零下发]` / `[配置写入]` |
| `agc_ctrl_*` | 单次计算、开闭环/自动循环切换、参数整定、紧急停控、模型重载 | `agc_ctrl_run_cycle`、`agc_ctrl_set_mode_and_auto`、`agc_ctrl_emergency_stop` | 闭环下发/投入闭环为 `[高危·写库/控机·需confirm=true]`；急停随时立即生效 |
| `agc_dev_*` | 29 台设备三态配置、96 点计划曲线读写/模板/复制、整站 JSON 导出导入、重置 | `agc_dev_save_configs`、`agc_dev_manage_curve`、`agc_dev_reset_configs` | 导入覆盖与重置为 `[高危·写库/控机·需confirm=true]` |
| `agc_cmd_*` | YT/YK 指令台账、轨迹追踪与人工遥控/遥调下发 | `agc_cmd_list_commands`、`agc_cmd_execute_manual` | 人工下发为 `[高危·写库/控机·需confirm=true]` |
| `agc_sys_*` | 控制/运行告警日志检索、系统运行参数、历史留存清理与日志清空 | `agc_sys_query_logs`、`agc_sys_runtime_settings`、`agc_sys_maintain_history` | 清理历史与清空日志为 `[高危·写库/控机·需confirm=true]` |

## AI 助手弹窗（DeepSeek + Agent Harness · 50+ 并发隔离）

Web HMI 顶栏已内置实用化、非阻塞的 **AI 助手工作台弹窗**（快捷键 `Ctrl+K` 呼出），由纯标准库引擎 [agc_ai_harness.py](agc_ai_harness.py) 与前端 [08-ai-assistant.js](web/hmi/js/08-ai-assistant.js) 驱动：

- **窗口自由调节与主题实时同步**：支持 8 方向边缘/四角自由缩放、顶栏拖拽移动、双击复位、一键最大化与尺寸记忆（`localStorage`）；样式 100% 跟随主画面 16 套深浅主题，结果页内嵌 HTML 报告 iframe 通过 `postMessage` 实时同步主题配色。
- **历史指令管理与独立结果页**：内置左侧历史指令栏（展开/收起、右缘调宽、关键词高亮、时间与状态筛选、悬停删除、右键填入重发/批量删除/清空，运行中任务自动受保护）与底部 `↑/↓` 历史翻阅；单行分页切换 **`日志` / `结果` / `分屏`**（`Alt+1/2/S`），独立结果页支持上一份/下一份（`Alt+←/→`）、原文/HTML 切换、复制、导出与打印/另存 PDF。
- **指令排队、运行中热插入（Steer）与优雅中止**：任务执行中发出的新指令自动进入底部可折叠「等候序列」托盘，支持拖拽及上下移调序、撤回编辑、单条删除、点击「↳ 插入当前」实时热注入运行中任务（DeepSeek 下一轮直接吸收调整决策），以及优雅中止当前任务并自动出队续跑。
- **模型接入与 Agent Harness 闭环**：支持环境变量 `DEEPSEEK_API_KEY`（可选 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`）或弹窗内配置 `deepseek-chat` / `deepseek-reasoner` / 自定义 OpenAI 兼容网关并一键测试连通性；未配置 Key 时自动回退本地规则编排模式。自动注入当前页与实时态势上下文，支持最多 8 步多轮 MCP 工具调用；对 6 类高危控机/写库操作强制剥离模型 `confirm` 参数并弹出 **Human-in-the-Loop 高危审批卡**，经值班员二次确认后方可执行并自动刷新 HMI 主画面。
- **50+ 人独立并发零冲突后端**：按 `session_id` 全链路隔离会话上下文、独立会话锁、活跃任务、热插入、中止与高危审批归属校验；历史持久化采用独立 **SQLite WAL 并发库**（`agc_ai_history.db`，与 `agc.db` 隔离，启用 `WAL`、`busy_timeout=10000` 与 `(session_id, created_at DESC)` 复合索引），HTTP 监听队列扩容至 `256`，实测 55 名用户同时并发交互与历史读写零冲突、零串台。
- **接口端点**：`GET/POST /api/ai/config`、`POST /api/ai/test`、`GET /api/ai/presets`、`POST /api/ai/chat`（SSE）、`POST /api/ai/approve`（SSE）、`POST /api/ai/steer`、`POST /api/ai/cancel`、`GET /api/ai/history`、`POST /api/ai/history/delete`、`POST /api/ai/history/clear`、`POST /api/ai/sessions/reset`。
- **高性能低延迟传输**：主服务监听 `127.0.0.1` 时自动伴生 IPv6 `::1` 同端口监听，彻底消除 Windows 下访问 `localhost` 的 2 秒 IPv6 SYN 超时；启用 `TCP_NODELAY` 与 `/mcp` 响应 `gzip` 协商压缩；默认精简底层调试矩阵/冗余 `raw` 字典与超长日志/采样点（可按需参数展开）；独立 `run_agc_mcp.py` 延迟加载重型计算依赖并通过 Keep-Alive 复用连接；`agc.db` 新增联合索引与四方案同参数去重缓存。
- **单测验证**：`.\.venv\Scripts\python.exe -X utf8 -m unittest tests/test_agc_mcp.py tests/test_agc_ai_harness.py -v`（7 组 MCP 单测 + 6 组 AI 专项单测含 55 人并发压测；全量 78 项测试在 Python 3.11.9 下全部通过）。

