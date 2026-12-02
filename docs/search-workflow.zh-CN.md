# 大搜索与小搜索

从仓库根目录运行。轮组示例使用本机已经配置的方块注册表、碰撞体和游戏资源，评分读取导出的两轮间距和控制时间，无需启动 Besiege。两种构造方式分别使用 Python Template 和 Builder 可生成的 JSON 建造历史。

~~~powershell
..\.venv\Scripts\python.exe -m buildarena.search.workflow control/examples/wheel_fixture/workflow.json --out .local/wheel-workflow --adapter control.examples.wheel_fixture.workflow_roles:answer --workers 2
~~~

把适配器换成 `scripts.workflow_roles:answer` 即使用项目现有的 DashScope 客户端。该模式使用已有的 dashscope 可选依赖和 `DASHSCOPE_API_KEY`，会向配置的模型发送任务、角色上下文、测量结果和已开启的渲染帧。任务可用 `model` 指定模型。模型生成机器历史和控制事件 JSON，由仓库代码解释执行。轮组示例的评分器要求两只轮子，正式任务应提供自己的评分函数和方块表。

省略 `--adapter` 时可以由当前 Agent 回答角色请求。命令打印 `awaiting_reply` 和所有待答的 `request.json` 路径。在对应目录写入 `reply.json`，内容为 `{"request_id":"请求里的编号","answer":{...}}`，再执行原命令。多个 Builder 可同时领取各自的请求。已有分数和已完成的候选会从实验目录恢复。

## 一代怎么运行

1. Planner 接收任务和往代反馈，返回 `{"slots":[{"brief":"设计要求","checks":[],"parent":null}]}`。首代全探索。后续每代有 `population // 2` 个名额指定父代，其余探索新机。给父代槽位加 `"action":"repair"` 可直接交 Fixer。
2. Builder 返回 `{"template":"模块:TEMPLATE","params":{...}}`，也可以给出声明式 JSON 模板的绝对路径。Python 模板通过 `build` 和 `control` 返回 BSG 和控制器文件。所有候选共用任务指定的 `scorer(machine, controller, folder) -> Evaluation`；关卡、运行设置和评分规则由该函数管理。需要游戏仿真的评分器沿用 `buildarena.search.runner.simulate`。
3. 框架按最终 BSG 检查 `allowed_blocks`。静态规则有 `tipping`、`initial_intersections`、`first_obstruction` 和 `over_limit`。槽位的 `checks` 指定必须修复的项目；任务的 `observe` 可以额外点名只记录的检查。物理设置可通过 `physics` 提供 `ground_y`、`duration_s` 等参数。运动预测支持的控制输入是 v2 时间线；使用 Python 控制器时只应用检查器支持的自动运动和初始姿态。完整覆盖情况保存在 `static.json`。修正次数由 `max_repairs` 限制，超限也会向 Planner 回传反馈。
4. 新机首次有效评估写入 `handoff.json`。已有测量可由 Builder 在答复中给出 `handoff` 路径和匹配的模板参数。协议绑定任务摘要、模板标识、全部有效参数、机器与控制器的路径和 SHA-256，以及有限分数和 metrics。复用时检查文件、参数和当前 Planner 的静态要求，直接导入已有分数。模板或评分语义变化时更新模板 key 或任务的评估版本字段，并另建实验目录。
5. Improver 先读基线，再逐代裁决。一轮 CMA 代际完成后，候选参数、评分、遥测指标、错误、静态报告和剩余代数都会回传，包括全部试验失败的批次。返回 `{"vary":["control.pulse_s"],"reason":"..."}` 选择下一批参数。维度相同则延续协方差和步长；换维度则从历史最高有效分的完整参数启动新阶段，其余参数冻结在该点。两种选择都共享最初的代数上限，每代内部的仿真合批由 `simulation_batch_size` 控制。
6. 每个候选的 `best.json` 可原样用作下一代的交接文件。`feedback.json` 包含基线增益、最佳指标、静态报告、小搜索明细路径和修复次数。任务的 `tracks` 可按现有遥测格式选取方块轨迹，`render: true` 可开启关键帧；两者使用当前候选 `simulation/` 下的遥测和匹配的 prepared BSG。模型版 Planner 可读取最近一代的检查摘要并对照关键帧。最终 `summary.json` 收录全部候选和历代最高实测分数。

`--workers` 控制并行处理的候选数，`cma.simulation_batch_size` 控制单个候选小搜索的一批评估数。运行中的实验目录只允许一个外层调度器写入。启动命令可重复执行。

## Improver 的实测复核与反馈清单

Planner 下发名额前须逐条核对 `checks`，并在该名额的 brief 中说明为何值得在仿真前拦截。静态命中的基线进入限次修复，命中的 CMA 变体记为 `build_rejected`。本次被拦截的修订没有新的仿真成绩、损坏观测、轨迹或关键帧。若某种接触可能正是设计目的，或需要实测才能判断，Planner 可将它从该名额的 `checks` 中省略；任务 `observe` 已列出的检查仍会留报告。

Improver 在基线后和每代采样后都可以用下节的 `inspect` 协议，查看本候选任意全局试验编号的轨迹、姿态帧或 `static` 报告。换参阶段之间共享试验编号。同一修订的 `improver/trials.json` 记录参数切换、锚点、CMA 阶段、试验目录和当时的分数。实测记录和静态预测按试验编号配对。

提前停止或耗尽预算时返回 `{"vary":[],"report":{...}}`。报告包含 `finding`、`evidence_quality`（consistent、conflict 或 insufficient）、`evidence`、`next_check` 与 `assessments`。例如，确认在观测时间窗内没有倾倒后，可以提交以下逐项意见；示例中的指标名必须存在于对应评分器的实际输出。

~~~json
{"trial":3,"rule":"tipping","observation":"not_observed","effect":"unknown","finding":"在 0 至 2 秒记录内底座倾角保持在 1 度内。","evidence":["trial-3:peak_base_tilt_deg"]}
~~~

`observation` 记录发生、观测窗内未发生或证据不足；`effect` 记录故障、设计预期、有益效果或未知。最终报告须覆盖最佳试验上所有要求检查和观察的规则，也可补充其他试验。引用使用请求提供的试验指标 ID 或工具回执的 `evidence_id`。有结论的物理判断须有同试验的仿真指标或有数据的帧、轨迹支撑；证据不足可明确标为 insufficient / unknown。意外收益应写明比较对象、量化指标和作用时间。引用核验并不能自动证明因果关系。

报告进入候选及轮级反馈清单；`improver-report.json` 保留意见和取证索引供 Planner 复查。静态原报告、有效分数、方块限制和 Planner 指定的送修规则继续独立记录。基线仿真失败时只进行诊断并回传无分报告，不以假分数启动 CMA。纯建造或静态拒绝会沿 Fixer 路径处理。

## Planner 收到反馈后如何查证

Planner 在提交下一代名额前可多次返回 `inspect`。例如，下面的答复要求核对同一次小搜索试验的轮子角速度和一个姿态帧。

~~~json
{"inspect":[
  {"candidate":"r001-001","trial":3,"tool":"tracks","tracks":{"Wheel":["angular_velocity"]},"start_s":0.2,"end_s":0.4},
  {"candidate":"r001-001","trial":3,"tool":"frame","time_s":0.3}
]}
~~~

用 `trials` 查试验编号、参数、状态和分数，用 `inventory` 查方块 GUID、类型编号、遥测列及首末样本。省略 `trial` 时查看该候选的最佳机器，也可指定 `baseline`。按名称选轨迹时每个实例分别返回，按 GUID 可锁定一个实例。轨迹返回全量文件和时间窗内最多 16 个实际样本，可缩小窗口继续查。渲染可指定仿真秒或精确样本序号；模型适配器会把生成的 PNG 作为图片送回 Planner。

每次查证读取原试验保留的遥测与配套 prepared BSG。缺文件或请求不适用时将原因返回 Planner。续跑复用已记录的查证结果。Planner 可以继续取证，也可以直接提交 `slots`。任务级 `tracks` 和 `render` 仍可用于每次评估都需要的固定反馈，两者都关闭时也能按需查证。最后一代结束后直接汇总成绩。

[任务示例](../control/examples/wheel_fixture/workflow.json) · [声明式机器和调参表](../control/examples/wheel_fixture/workflow_template.json) · [小搜索策略](fine-search.zh-CN.md)
