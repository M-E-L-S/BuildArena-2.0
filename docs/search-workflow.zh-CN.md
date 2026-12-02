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
5. Improver 返回 `{"vary":["control.pulse_s"]}` 来选择有序数值参数；空数组直接保留基线。CMA 使用任务 `cma` 里的代数、种群、种子和仿真批大小。每个变体在评分前检查实际 BSG。已知运行失败记录为无分试验，优化器将停止原因以及已有最佳交回外层。单次游戏合批仍受场景和控制器兼容条件约束。
6. 每个候选的 `best.json` 可原样用作下一代的交接文件。`feedback.json` 包含基线增益、最佳指标、静态报告、小搜索明细路径和修复次数。任务的 `tracks` 可按现有遥测格式选取方块轨迹，`render: true` 可开启关键帧；两者使用当前候选 `simulation/` 下的遥测和匹配的 prepared BSG。模型版 Planner 可读取最近一代的检查摘要并对照关键帧。最终 `summary.json` 收录全部候选和历代最高实测分数。

`--workers` 控制并行处理的候选数，`cma.simulation_batch_size` 控制单个候选小搜索的一批评估数。运行中的实验目录只允许一个外层调度器写入。启动命令可重复执行。

[任务示例](../control/examples/wheel_fixture/workflow.json) · [声明式机器和调参表](../control/examples/wheel_fixture/workflow_template.json) · [小搜索策略](fine-search.zh-CN.md)
