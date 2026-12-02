# 精细搜索器

跨机器、跨代运行见[大搜索与小搜索](search-workflow.zh-CN.md)。

机器模板声明可调参数及其在建造或控制代码中的用途。Agent 提交一份策略 JSON，搜索器按策略生成具体参数，依次执行 `build → control → evaluate`，并最大化 `evaluate` 返回的分数。

## 运行第一个实验

在 `BuildArena-2.0` 根目录执行。以下命令使用当前工作区已有的 Python 环境。

~~~powershell
..\.venv\Scripts\python.exe -m buildarena.search control.examples.wheel_fixture.template --out .local/wheel-search --budget 12 --batch-size 3 --policy control/examples/wheel_fixture/sweep.json
..\.venv\Scripts\python.exe -m buildarena.search control.examples.wheel_fixture.template --out .local/wheel-search --budget 12 --batch-size 4
~~~

示例用两只轮子检查装配和控制规格。第一批包含默认机器及两个偏移候选。第二批续用同一策略，评估剩余两个偏移后返回 `scope_exhausted`。每个 `trial-00001` 这样的目录包含 `machine.json`、`machine.bsg` 和 `timeline.json`。离线评分器从导出的机器测量两轮间距，从时间线读取驱动持续时间，再计算到目标规格的偏差。此例的满分为 0。[模板源码](../control/examples/wheel_fixture/template.py) · [示例策略](../control/examples/wheel_fixture/sweep.json)

现在让 Agent 把下面的 JSON 保存为 `.local/wheel-control.json`，并用第一次的命令将 `--policy` 改为此文件。已有实验会继续编号。搜索器从当前最好设计出发，保留轮毂位置，只改变驱动时间。

~~~json
{
  "operator": "sweep_neighbors",
  "anchor": "best_valid",
  "vary": ["control.pulse_s"],
  "steps": [1],
  "reason": "安装间距已达标，测试延长一档驱动时间"
}
~~~

## 模板接口

Python 模块导出 `TEMPLATE = Template(key, space, build, control, evaluate)`。`key` 是实验兼容标识，例如 `wheel_fixture/v1`。修改机器含义、控制器行为、场景或评分方法后应更新标识，并使用新的实验目录。

| 接口 | 输入和返回值 |
|---|---|
| `space` | 从限定名到 `Parameter` 的字典。`design.*` 传给建造器，`control.*` 传给控制器。描述中写明含义、单位和联动关系。 |
| `build(design, folder)` | 收到去掉 `design.` 前缀的参数字典和本次试验的绝对目录，返回机器产物，例如 `.bsg` 路径。建造非法时抛 `BuildRejected`。 |
| `control(params, machine, folder)` | 收到去掉 `control.` 前缀的参数和本次机器，返回时间线、控制器路径或任务自定义对象。 |
| `evaluate(machine, controller, folder)` | 返回 `Evaluation(score, metrics)`。分数是有限实数，越大越好。`metrics` 是 JSON 字典，可存诊断指标与关键帧相对路径。已知的运行或遥测故障可抛 `RunFailed`。 |

第一版以有限精度搜索。数值用 `Parameter.grid(low, high, step, default, description)` 声明，包含上下界，默认值须落在网格上。类别用 `Parameter(("a", "b"), "a", "含义")` 声明。每次候选都含所有参数；未点名的参数继承锚点值。参数联动在模板中实现，例如 `design["hub_offset"]` 同时写入两条符号相反的 `shift_block` 操作。这是 Agent 的规则落实到具体建造步骤的位置。

`control/examples/` 下的模板都只是接口示例，不是大搜索组正式产出的机器或参数空间。实际流程中，大搜索应为每个候选固定模型提供自己的 `Template` 和 `space`；小搜索算法只消费该接口，不依赖任何示例里的参数名称或投石机结构。

## 固定模型的 CMA-ES 小搜索

当大搜索给出一个固定模型及参数表后，可用仓库级 CMA-ES 优化显式指定的有序数值参数。CMA-ES 不会自动选择参数：调用方必须通过 `vary` 或命令行 `--vary` 点名适合连续优化的参数。未点名的结构、类别和控制值保持参数表中的默认值。这样可避免把零件数量、安装面或控制模式误当成连续变量。

下面仍以轮组模板演示调用方式；它只演示接口，真实任务应替换成大搜索输出的模板模块和参数名。

~~~powershell
..\.venv\Scripts\python.exe -m buildarena.search control.examples.wheel_fixture.template `
  --out .local/wheel-cma --optimizer cma-es `
  --generations 10 --population 6 --simulation-batch-size 3 `
  --vary design.hub_offset control.pulse_s --seed 7
~~~

Python 接口为：

~~~python
from buildarena.search import run_cma_search

result = run_cma_search(
    TEMPLATE,
    ".local/fixed-model-cma",
    generations=10,
    population_size=8,
    simulation_batch_size=4,
    vary=["control.release_s", "control.motor_speed"],
    seed=7,
)
~~~

执行顺序与大搜索/小搜索分工一致：

1. 先用参数表默认值执行一次完整的 `build → control → evaluate` 验证。`build` 或 `control` 阶段抛出 `BuildRejected` 时不会启动该候选的物理仿真。
2. 默认方案成功后，CMA-ES 才生成第一代候选。每一代先吸附到 `Parameter` 声明的合法网格，再经过同一模板生命周期和评分器。
3. 成功候选用于更新均值、步长和完整协方差矩阵。矩阵维度等于 `vary` 中的参数数目，不限于二维。
4. `build_rejected`、`run_error` 和意外异常都保留在 `search.json` 及对应 `trial-*` 目录。出现已知失败时返回 `needs_agent=true`，把控制权交还给 Agent 检查模型、参数表、日志或遥测，而不是伪造一个正常分数继续搜索。
5. 相同模板标识、参数空间、种子和 CMA 配置可用同一输出目录续跑，也可提高 `generations` 上限追加代数。不同固定模型应使用不同目录，避免混合协方差状态和实验历史。

停止原因包括：

| `stop` | 含义 |
|---|---|
| `validation_failed` | 默认固定方案未通过建造、控制或运行验证，需要 Agent 处理。 |
| `generation_complete_with_failures` | 本代有成功候选，也有失败候选；已用成功数据更新，但暂停供 Agent 检查。 |
| `no_valid_candidates` | 本代没有有效评分；扩大下一代探测步长后暂停供 Agent 检查。 |
| `generations` | 已完成指定代数。 |

一次完整运行最多产生 `1 + generations × population` 次试验：前面的 `1` 是默认固定方案验证，不属于 CMA 代际。全部状态写入标准 `search.json`，无需投石机专用结果格式。

实际游戏任务可在 `evaluate` 内调用下列适配器。它使用当前 Python 的 `besiege_cli run`，为本次试验单独建立 `simulation` 目录并保存 `cli.log`。`options` 可传原有 CLI 参数，`env` 可传模板控制器读取的环境变量。模板按任务读取遥测、验证完整性并返回分数。游戏路径、模组和遥测配置沿用仓库现有要求。[控制与遥测接口](../control/README.md)

~~~python
from buildarena.search.runner import simulate

run_dir = simulate(machine, controller, folder, sandbox="BARREN EXPANSE")
# 在 evaluate 中读取 run_dir 下本任务产生的遥测，并返回 Evaluation。
~~~

## 让多个候选共用一次物理仿真

`batch_size` 是 Agent 每轮选出的候选上限，`simulation_batch_size` 是同时提交给 Besiege 的候选上限。例如，分别设为 8 和 4 时，同一策略最多评估 8 个候选，每次最多提交 4 个。默认的仿真批大小为 1。

下例在本机游戏中运行两辆轮组，分别从各自的 `telemetry.csv` 读取一秒后的轮毂间距并评分。它会重新进入 `BARREN EXPANSE` 沙盒。请在仓库根目录运行。[游戏评分示例](../control/examples/wheel_fixture/live.py)

~~~powershell
..\.venv\Scripts\python.exe -m buildarena.search control.examples.wheel_fixture.live --out .local/wheel-live --budget 2 --batch-size 2 --simulation-batch-size 2 --policy control/examples/wheel_fixture/sweep.json
~~~

搜索器按顺序建造并生成控制器，然后并发调用同组候选的 `evaluate`。模板可以沿用 `simulate(machine, controller, folder, ...)`。每个评估器应只写自己的 `folder`，控制参数通过 `simulate(env=...)` 显式传递。批模式会将这些显式传入的环境变量随对应成员入队。CLI 在场景及运行设置兼容时合并机器。若需要给运动留出更大间距，可在 `simulate` 的 `options` 传入 `["--batch-spacing", "200"]`。

建造失败或尾批不足时，搜索器按实际可评估数提交。只余一个候选时走单机流程。对于运行配置不同、提交前失败等情形，批队列默认在 10 秒后允许未满组启动；可用 `--batch-max-wait` 调整。需要独占游戏的功能及批运行的测量限制见[仓库批处理说明](../control/README.md#batch-independent-submissions)。

核验一次共享仿真时，比较各 `trial-*/simulation/batch_result.json` 的 `batch_id` 和 `request_id`。同批候选应有相同批次号、各自独立的请求号；`batch_placement.json` 记录实际组合存档中的位置和 GUID 映射。每个评分函数读取所属候选的运行目录。搜索记录按试验编号归档，允许各候选按不同顺序完成。

### 在超平坦场地合批

本仓库的 [BuildArenaSuperflat](../control/flat_level/BuildArenaSuperflat.blv) 是独立原生关卡。它使用游戏的空环境，唯一的关卡物件是一块 1600 × 1600 的静态碰撞地面，表面在世界坐标 `Y=0`。CLI 通过游戏原生关卡编辑器创建本地单玩家会话，加载 `.blv`，再用 ToolKit 装入机器并记录遥测。桥接模组通过游戏原生试玩接口开始和停止仿真。

Windows 首次使用时，可以从 [fork 的 GitHub Releases](https://github.com/M-E-L-S/BuildArena-2.0/releases) 下载 `BuildArenaFlatLevel-1.1.0.zip`。如要从源码构建，在仓库根目录执行下面的命令，并换成自己的游戏路径。构建使用系统自带的 C# 编译器和已安装游戏的程序集，产物位于 `datacache/flat-level-mod/BuildArenaFlatLevel`。

~~~powershell
./control/flat_level/build.ps1 -BesiegeData 'D:\Steam\steamapps\common\Besiege\Besiege_Data'
~~~

把 ZIP 解压或从构建产物取出 `BuildArenaFlatLevel` 目录，放到 `Besiege_Data/Mods/`，确认 `Mod.xml` 和 `BuildArenaFlatLevel.dll` 都在该目录下，再重启游戏。独立关卡需要桥接模组 1.1.0 或更新版本，普通 ToolKit 也需要启用。桥接模组在 `Besiege_Data/Mods/Data/BuildArenaFlatLevel_1f613b63-3feb-4fad-9627-7805f028f3d0/` 保存命令确认。

单次仿真在 `besiege_cli run` 中加 `--native-level <BuildArenaSuperflat.blv 的绝对路径>`。投石机搜索可直接使用内置模板，在新目录启动实验。

~~~powershell
uv run python -m buildarena.search control.examples.catapult_range.flat --out .local/catapult-flat --budget 6 --batch-size 6 --simulation-batch-size 6
~~~

每次运行会重新加载独立关卡。`flat_level.json` 随每个运行目录保存原生场景名、关卡名、地面高度、范围和关卡哈希。投石评分器按回执中的地面判定第一次落地，并将落地前飞出平台的轨迹标记为 `outside_flat_level`。同批候选须使用同一份关卡，且生成位置都在平台内。更换关卡时用新实验目录重新比较成绩。

`--native-level` 支持空环境中一块无旋转、关闭物理的 `Prefab 7000` 地面。此前的 `--flat-level` 仍对应在普通沙盒内临时加载地面的模式，旧实验可沿用该入口。

## Agent 策略

| `operator` | `vary` 和采样方式 |
|---|---|
| `sweep_neighbors` | 点名一个参数。有序参数按 `steps` 指定的有符号整数档位偏移依次枚举，默认 `[-1, 1]`。越界跳过。类别参数枚举锚点之外的其他类别。 |
| `sample_neighborhood` | 联合采样点名的参数。`radius` 在 `(0, 1]` 内，默认 0.2。有序参数的半径为参数总跨度乘此比例、向下取整到档位；类别参数可取任意声明值。 |
| `sample_global` | 在点名参数的完整合法域中无放回采样。省略 `vary` 时使用全部参数。这也是初始策略。 |
| `repeat` | 通过 `anchor` 指定一个已有试验编号，用相同参数再评一次，单独记录结果。省略 `vary`。这条指令只执行一次，下批续用此前的采样策略。 |

`anchor` 可以是 `"default"`、`"best_valid"` 或已有试验编号。每批开始时固定锚点；尚无成功试验时 `best_valid` 回落到默认值。`reason` 可记录选择该方向的依据。未知参数、未知策略字段和非法参数值会在启动试验前报错。

## 在当前 Codex 对话中决定策略

可以直接在对话中交代：“用对话模式搜索轮组模板，预算 12，每批 3 个。需要建议时读取请求，根据结果选择下一批策略，继续到预算或搜索空间用尽。” Codex 在本次任务中执行下面的交接循环，无需另设模型 API。普通终端运行同一命令也会输出请求路径，后续由调用者处理。

~~~powershell
..\.venv\Scripts\python.exe -m buildarena.search control.examples.wheel_fixture.template --out .local/wheel-chat --budget 12 --batch-size 3 --chat
~~~

1. 首批使用默认策略。返回 `stop="awaiting_advice"` 时，进程退出并释放实验目录的锁。Codex 读取输出的 `request_file`，结合本次对话的任务目标、参数空间、最佳成绩和最近 8 次试验进行判断。完整历史在请求的 `history_file`，按试验编号可读取轨迹和图像。
2. Codex 将回复写到实验目录，例如 `reply.json`。格式是 `{"request_id":"从请求复制的编号","policy":{"operator":"sample_global","vary":["control.pulse_s"],"anchor":"best_valid"}}`。也可传 `"policy":null` 续用当前策略。
3. 用原命令追加 `--reply .local/wheel-chat/reply.json` 续跑；如果初次指定了 `--policy`，续跑时去掉它。只在收到新请求时写新回复。重复运行等待中的命令会返回同一个请求；不匹配的编号和非法策略不会消耗试验预算。

命令行默认每批交接一次。若希望只在停滞时介入，Python 可调用 `run_search(..., chat=True, should_consult=stalled)`，其中 `stalled(ctx)` 见下节。对话模式在一批完成后检查该条件；当前策略候选用尽但全局尚有未尝试组合时也会请求建议。预算用完返回 `budget`，全域组合都已尝试且还有预算时返回 `space_exhausted`。续跑时仍传相同的触发条件并附上 `reply`。

## Python 调用与 Agent 介入

`run_batch` 运行一批。`run_search` 连续运行，直到预算用完或当前策略的候选用尽。两者使用相同的关键字参数。首次评估默认机器，占一个试验名额。`budget` 是整个实验的累计尝试上限，可在续跑时增大。

~~~python
from buildarena.search import run_search
from control.examples.wheel_fixture.template import TEMPLATE

def stalled(ctx):
    # 最近两个完整批次的历史最佳分数都只提升了很小的幅度。
    by_batch = {}
    for t in ctx["trials"]:
        if t["status"] == "ok":
            n = t["batch"]
            by_batch[n] = max(by_batch.get(n, float("-inf")), t["score"])
    last = max((t["batch"] for t in ctx["trials"]), default=0)
    if last < 3 or not all(n in by_batch for n in (last - 2, last - 1, last)):
        return False
    prev = max(v for n, v in by_batch.items() if n <= last - 2)
    return max(by_batch.values()) - prev < 0.01

def suggest(ctx):
    # 此处可调用你们现有的 Agent，并返回它生成的 JSON 对象。
    return {"operator": "sample_global", "vary": ["control.pulse_s"],
            "anchor": "best_valid", "reason": "检查最好结构上的其余控制取值"}

result = run_search(TEMPLATE, ".local/wheel-advisor", budget=12, batch_size=2,
                    seed=7, should_consult=stalled, suggest=suggest)
~~~

每批开始时，搜索器调用 `should_consult(ctx)`；条件成立时才调用 `suggest(ctx)`。返回 `None` 表示继续现有策略。显式传入 `policy` 的批次优先执行该策略。`ctx` 包含 `space`、`policy`、`trials`、`best` 和 `remaining`。每条记录含批次、试验编号、完整参数、使用的策略、状态和成功时的评分。可从试验编号定位原始日志和视觉资料。

## 结果与续跑

### 投石任务的评分与诊断

投石任务使用 `control.tasks.boulder_throw.evaluate`。模板的 `build` 返回含一块 Boulder（类型 36）的 BSG 路径，`control` 返回 JSON 时间线或 Python 控制器路径。如果已有模板，在其模块中替换评测函数，并使用新的模板标识和实验目录。

~~~python
from dataclasses import replace
from control.tasks.boulder_throw import evaluate

TEMPLATE = replace(TEMPLATE, key="boulder-first-landing/v1", evaluate=evaluate)
~~~

**分数**为巨石碰撞球心从首帧到首次落地点的 XZ 直线位移，单位为游戏长度单位。这个起点包含释放前随机器移动的距离。评分器按 BSG 的 GUID 找到巨石，用方块姿态、缩放和本机碰撞体导出还原球心与半径。独立超平坦关卡的地面由 `flat_level.json` 指定。直接在 `BARREN EXPANSE` 评测时，`Y=0` 只适用于已确认的平地区域。评测以 50 Hz 记录，控制器结束后继续观察 10 个仿真秒。

遥测没有触地或释放事件。球底离开地面容差带后，评分器取它首次下降回到带内的位置。两帧跨过名义地面时线性插值，只有近地样本时用该帧，默认容差为 0.02 游戏单位。落地后的弹跳、滚动都不计分。石头在支架上方静止也可能高于地面，因此该指标不能单独证明成功释放。在斜坡、台阶或障碍物上发生的碰撞也不能用这个平面判据确认。

命令行返回的 `trial_results` 包含本批每个新增候选的状态、分数和诊断。每次试验的 `metrics` 写入 `search.json`，也会随最近试验进入 Agent 的建议请求。

| 字段 | 含义 |
| --- | --- |
| `outcome`、`horizontal_displacement` | `landed` 表示检测到首次落地。有效连续记录始终处于地面容差带内时为 `no_airborne_sample`，计零分。轨迹中断、飞行尚未结束或疑似漏采第一次反弹时记录原因，试验无分数。 |
| `origin`、`apex`、`landing` | 首帧、已观察段的最高点、估算落地点，均为 `[仿真秒, 球心X, 球心Y, 球心Z]`。 |
| `path_samples`、`landing_bracket_s`、`landing_method` | 最多 12 个代表点、判定涉及的两帧时间以及插值或近地采样方式。 |
| `damage` | 检查整段记录，包括落地后。非巨石方块出现有效生命值低于上限或烧毁标记时为 `part_damage_observed`。方块停止上报、整机完整度或存活数下降时为 `possible_damage`。有可用健康或整机数据且未发现信号时为 `no_obvious_damage_observed`，缺乏证据时为 `unknown`。摘要含覆盖方块数及最多 12 条证据。 |
| `events`、`event_coverage` | 关键事件按时间排序，包含仿真秒数、涉及的 GUID 和方块名、判定区间和回看帧号。覆盖信息给出可观测容器数、结构件对数和省略的故障标签数。 |
| `payload_guid`、`trajectory_file` | 按 GUID 和时间定位完整 CSV，可复核个别方块和异常前后的轨迹。 |

每次投石评分都会生成以下标签。可把 `events[i].sample_sequence` 和 `trajectory_file` 传给 `render_trajectory_frame` 回看，或分别查看 `sample_bracket` 的两端。

- `payload_clear_of_holder`：首帧的球与唯一候选 Bomb Holder 包围盒相交，随后球面完全离开随容器旋转的碰撞包围盒，间隙超过 0.02 游戏单位并持续三帧。时间戳取首次越过阈值的帧；实际解除接触可能更早。自制容器和初始归属不清的巨石不会产生这个标签。
- `first_landing`：沿用评分器的球心、球半径、地面高度和既有首次落地判据。`time_s` 可能是两帧之间的插值，`sample_sequence` 指向后一帧。
- `part_health_depleted`：连续两帧的有效生命值从正值降到零或以下，记录该零件首次出现这一变化的时间。
- `possible_structure_detachment`：只比较起始方块、单双木块与原木之间的初始邻近对。用双方碰撞包围盒的各自轴向检查间隙，初始间隙至多 0.15，之后间隙大于 0.25 且持续三帧才标记。该事件只能证明两个原本邻近的部件拉开，无法证明它们曾有物理关节或关节何时断裂。

几何标签的 `time_bracket_s` 表示阈值穿越区间，`confirmed_sequence` 是确认持续性的第三帧。缺失帧不会用于跨帧确认。脱离和落地标签优先保留，零件故障最多返回最早的 16 条。空事件列表需结合 `event_coverage` 解读。

批量运行时，评分器读取各候选拆分后的 CSV。整机完整度和存活数属于合并场景，拆分后为空。各机器仍可使用自己的逐块生命值、烧毁标记和跟踪记录。关节断裂可能不会扣除生命值，故障摘要不能证明所有连接完好。损坏诊断不改变距离分数。

已有轨迹也可以离线重评，无需启动游戏。在仓库根目录运行下列命令，两个路径分别指向已有 BSG 和对应的逐块轨迹。可用 `--ground-y` 指定其他水平地面的高度。

~~~powershell
..\.venv\Scripts\python.exe -m control.tasks.boulder_throw machine.bsg simulation/telemetry.csv
~~~

### 搜索结果

返回值中的 `added` 是本批新增试验数。`stop` 为 `batch_complete` 表示本批已满，`budget` 表示累计预算用完，`scope_exhausted` 表示当前策略的候选已用尽。接到 `scope_exhausted` 时，Agent 可以对同一目录提交新策略。没有成功试验时 `best` 为 `None`。

`search.json` 在每次试验开始和结束时更新。搜索器自动跳过已尝试的参数组合，`repeat` 可显式复测。`build_rejected`、`run_error` 和 `interrupted` 都占用尝试预算，不参与最佳值计算。未预期的模板异常记录为 `error` 并中止当前调用，便于修复。进程中断后，下一次调用会保留原试验目录并标记中断的候选。一个目录同一时间由一个搜索进程写入，续跑会核对模板标识、参数空间和随机种子。采样序列取决于种子、批大小、策略和历史反馈。
