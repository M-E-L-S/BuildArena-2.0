<div align="center">

<a href="https://build-arena.github.io/ConstructionChallenge/">
  <img src="./assets/challenge_title.svg" alt="BuildArena 2.0 — Construction Challenge" width="640" />
</a>

**从机器设计到自主执行。**

[Construction Challenge](https://build-arena.github.io/ConstructionChallenge/) · [BuildArena 1.0](https://build-arena.github.io/) · [English README](../README.md)

</div>

## 欢迎 User 与 Agent

BuildArena 2.0 是一个与 AI Agent 一起建造机器的工程竞技场，基于支持陆地、
海洋与太空机器的物理沙盒游戏 Besiege。它为 AI Agent 在
[Besiege](https://store.steampowered.com/app/346010/_/) 中提供端到端工程工作流：
**自动启动并运行游戏、机器建造、闭环控制、遥测与时间线回放**，并提供
Python 接口和 **MCP 工具**。借助
[BuildArena ToolKit](https://steamcommunity.com/sharedfiles/filedetails/?id=3795335349)
与 Besiege CLI，Agent 可以在仿真中建造机器、运行、观察行为并实施控制。

本项目需要连接**你本机安装的 Steam 正版游戏**，使用其中的方块几何数据、
DLC 内容和 ToolKit 来建造、运行机器。仓库不包含游戏、DLC 或 Workshop MOD。

- **[Construction Challenge](https://build-arena.github.io/ConstructionChallenge/)**：赛道、评分、规则与提交。
- **[BuildArena 1.0 (ICML 2026)](https://build-arena.github.io/)**：原始基准、论文与项目页面。
- **[控制指南](../control/README.md)**：运行命令、控制器、遥测与回放。
- [精细搜索接口与示例](fine-search.zh-CN.md)说明如何声明可调参数、提交 Agent 策略和续跑实验。

## 配置前：先完成前置准备工作

**必须按顺序进行：准备游戏和 MOD → 一键配置并通过验收 → 运行 example 复现。**
案例会在本机游戏中执行真实仿真；仅下载仓库或安装 Python 依赖，不能直接运行案例看效果。

“配置的前置准备工作完成”是指以下条件**全部满足**：

1. 使用 **Windows 10 或 11**、**Linux** 或 **macOS**，安装 Steam 并登录。
2. **拥有 Steam 正版 [Besiege](https://store.steampowered.com/app/346010/_/) 及两个 DLC**：
   [The Splintered Sea](https://store.steampowered.com/app/2165710/Besiege_The_Splintered_Sea/)
   和 [The Broken Beyond](https://store.steampowered.com/app/3639470/Besiege_The_Broken_Beyond/)。
   **游戏本体与两个 DLC 均已安装，Steam 下载和更新全部完成。** 只购买但未安装不算完成；
   水上与太空方块来自这些 DLC。
3. **订阅指定 Workshop MOD [BuildArena ToolKit](https://steamcommunity.com/sharedfiles/filedetails/?id=3795335349)**
   （条目 ID：**3795335349**），并**等待 Steam 下载完成**。只点订阅但未下载不算完成。
   关闭已退役的 Controller、Block Tracker、Collider Dumper、Block Inspector 模组，使用当前 ToolKit。
4. 确认可以从 Steam 正常启动 Besiege。新玩家建议先熟悉进入沙盒、加载机器、开始和停止仿真。

**以上全部完成后，才能进行一键配置。** 一键配置负责本机环境配置与验收，
不会替你购买、安装游戏或 DLC，也不会替你订阅 MOD。

## 一键配置

**只有完成上面的前置准备后**，才能在仓库根目录运行配置。Windows 10 或 11 使用 PowerShell：

```powershell
uv run python scripts/setup.py
```

**尚未安装 [uv](https://docs.astral.sh/uv/)？** 使用包装脚本，它会安装 `uv`、运行 `uv sync`，
并启动同一套配置脚本：

```powershell
powershell -ExecutionPolicy ByPass -File scripts\setup.ps1
```

macOS 或 Linux 在仓库根目录运行：

```bash
uv run python scripts/setup.py
```

Unix 包装脚本会在缺少 `uv` 时安装它，然后运行同一套配置：

```bash
bash scripts/setup.sh
```

脚本会配置本机路径、启用 ToolKit、采集或校验方块数据、生成控制通道目录，
并在游戏中运行全块遥测冒烟测试和火箭入轨返回任务，最后生成 `mcp.json`。
**只有命令成功退出，且 `.local/setup-report.json` 中记录 `status=passed`，
才算“一键配置完成”。** 如果状态为 `blocked` 或 `failed`，请按提示解决问题，
重新运行配置并通过验收后，再运行 example。

### 非默认游戏安装位置

若配置脚本找不到 Besiege，请提供游戏数据目录。Windows 和 Linux 上该目录是 **`Besiege_Data`**：

```powershell
uv run python scripts/setup.py --besiege-data "D:\SteamLibrary\steamapps\common\Besiege\Besiege_Data"
```

Windows 包装脚本传入 `-BesiegeData "D:\SteamLibrary\steamapps\common\Besiege\Besiege_Data"`。
Linux：

```bash
uv run python scripts/setup.py --besiege-data "$HOME/.local/share/Steam/steamapps/common/Besiege/Besiege_Data"
bash scripts/setup.sh --besiege-data "$HOME/.local/share/Steam/steamapps/common/Besiege/Besiege_Data"
```

macOS 的数据根目录是 **`Besiege.app/Contents`**（其中有 `Skins`，没有 `Besiege_Data`）：

```bash
uv run python scripts/setup.py --besiege-data "$HOME/Library/Application Support/Steam/steamapps/common/Besiege/Besiege.app/Contents"
bash scripts/setup.sh --besiege-data "$HOME/Library/Application Support/Steam/steamapps/common/Besiege/Besiege.app/Contents"
```

定位方法：**Steam → Besiege → Manage → Browse local files**。

补齐缺失前提后重新运行配置。脚本会在继续前检查真实产物。

## 四种自动控制案例

**只有[一键配置](#一键配置)通过验收后**（`.local/setup-report.json` 中
`status=passed`），才能在仓库根目录运行以下案例。**每次只运行一个，结束后再运行下一个**。
下面的 PowerShell 是 Windows 写法；macOS 和 Linux 在终端里运行同样的
`uv run python ...` 命令。

```powershell
# 重型火箭入轨、绕行一圈并返回着陆
uv run python control/examples/rocket_orbit_return/run.py
# 变形汽车行驶、起飞、空中特技和着陆续跑
uv run python control/examples/transforming_car_aerobatics/run.py
# 航天飞机轨道飞行、双助推器返回与滑翔回收
uv run python control/examples/shuttle_booster_recovery/run.py
# 星舰第 14 次试飞复刻：热分离、助推器返航、入轨、星链部署与飞船回收
uv run python control/examples/starship_flight14/run.py
```

每个目录只含一份 `machine.json` MCP 建造历史与 Python 启动/控制代码。
每次先从历史重建；航天飞机的限位和刀翼翻转在开始模拟前设置，不改变结构。
生成的 BSG、GUID 绑定和遥测等写入 `datacache/manual_cases/`，不会写进案例目录。
一键配置中的环绕任务也调用相同的 Python 准备和启动逻辑。
汽车脚本会先重新进入场景，清理残留的建造对象，再加载机器；此步骤在可选的 camera 编辑等待之前完成。

任一命令追加 `--edit-before-start --camera-bsg MyCameraMachine`，即可预载后添加 camera，
在游戏中另存为 `MyCameraMachine`，回到终端输入 `yes` 再自动运行。
下次去掉 `--edit-before-start`、保留 `--camera-bsg MyCameraMachine` 即可复用。
同一历史的重建 GUID 稳定，允许重复重建后复用 camera。用游戏镜头和 OBS 等自行录制，
不启用 CLI 屏幕录像或自动跟随。重建时显示 tqdm 进度条，完成后无倒计时或录制提示；控制器结束后留 20 个仿真秒。
可用 `--tail-seconds` 调整，或用 `--prepare-only` 仅离线重建。所有生成文件都保存在 Git 忽略的 `datacache` 内。

## 诊断

```powershell
uv run python -m buildarena.paths
```

该命令会报告已配置与缺失的路径、ToolKit 安装情况以及配置状态。
验证结果见 `.local/setup-report.json`；成功配置会记录
`status=passed`。

## 手动配置（后备）

需要自行配置路径或排查某一阶段时，使用以下步骤。
Inspector 初始化与游戏内验收仍由配置脚本完成。

1. **准备本机与 Steam。** 在 Windows 10 或 11、Linux 或 macOS 上安装上文列出的游戏、两个 DLC 以及 ToolKit
   Workshop 条目。移除或关闭已退役的 Controller、Block
   Tracker、Collider Dumper 和 Block Inspector 模组，确保仅当前 ToolKit
   处于启用状态。
2. **安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，然后**
   在仓库根目录 **准备环境**：

   ```powershell
   uv sync
   Copy-Item .env.example .env
   ```

   仅在 `.env` 尚不存在时复制模板。
3. **在 `.env` 中设置本机路径**，按实际游戏位置调整：

   ```dotenv
   BESIEGE_DATA_PATH=C:\Program Files (x86)\Steam\steamapps\common\Besiege\Besiege_Data
   SAVED_MACHINE_DIR=C:\Program Files (x86)\Steam\steamapps\common\Besiege\Besiege_Data\SavedMachines\BuildArena
   COLLIDER_DUMP_PATH=.local/collider_dump.toml
   ```

   如有需要，请创建 `SavedMachines\BuildArena` 文件夹。相对路径
   以仓库根目录解析；碰撞数据会在下一步生成。
   方块没有 `Skins/Template/<方块名>` OBJ 时仍可放置。Fuel Pump（103）就是这种情况：
   游戏更新有碰撞体，但没有导出皮肤。可贴面和建造描述仍来自碰撞体 dump，
   外形网格用该实心碰撞体，直到对应 OBJ 目录出现。
4. **在 Besiege 的 mod loader 中启用 ToolKit**，然后运行
   `uv run python scripts/setup.py` 以初始化 Inspector、采集产物，
   并验收控制链路。不要再使用已退役的点击方块流程或
   `block_preview.ipynb`。用上面的诊断命令进行验证。
5. **通过 MCP 连接 Agent**，配置见下文。

对于较旧的检出，配置脚本不会迁移遗留的生成配置。
重新运行前请清理过时的配置产物；保留 `datacache/` 以及
`.local/Machine/` 中的机器记录。

## 通过 MCP 连接

配置会生成带有本仓库绝对路径的 **`mcp.json`**。将其导入
Agent 的 MCP 配置，或使用 [`mcp.example.json`](../mcp.example.json)
并替换仓库路径：

```json
{
  "mcpServers": {
    "build-arena": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "C:\\Users\\you\\path\\to\\BuildArena-2-0",
        "python",
        "-m",
        "buildarena.mcp_server"
      ]
    }
  }
}
```

直接使用 CLI 及控制示例，见 [`control/README.md`](../control/README.md)：

```powershell
cd control
uv run python -m besiege_cli --help
```

### 验证百炼模型接入

从仓库根目录运行以下命令，检查项目配置的百炼工作空间能否通过 `qwen3.8-flash` 返回完整的流式回复。

```powershell
uv run --extra dashscope python scripts/check_dashscope.py
```

脚本使用当前进程的 `DASHSCOPE_API_KEY`。如果没有设置，会在交互式终端中提示隐藏输入。
输入的 Key 仅用于当次请求。看到 `DashScope OK` 表示模型已返回完整回复。此检查无需启动 Besiege。

### 让 DeepSeek 自主搭建一次

配置好 BuildArena 游戏路径和碰撞体数据后，从仓库根目录运行：

```powershell
uv run --extra dashscope python -m scripts.design_once
```

程序会创建一台只有起始方块的机器。模型通过 BuildArena MCP 查询和修改游戏方块，
最多发起 32 次 API 请求。运行目录位于 `datacache/agent_designs/`，其中有 `.bsg`、
两份建造历史、MCP 日志及 `design-run.json`。这个入口负责建造和导出，仿真使用单独的控制入口。

投石机候选使用固定方块白名单 `0、1、2、5、7、9、15、16、22、30、35、36、41、63`。
具体结构由模型选择。程序会在工具调用和最终 `.bsg` 导出后核对方块。
Brace（ID 7）和 Spring（ID 9，单数）通过 `connect_blocks` 安装。工具参数按白名单精确匹配，皮筋名称 `Springs` 会被拒绝。

在命令末尾加上 `--live-preview`，即可在 Besiege 的 `BARREN EXPANSE` 建造模式中
看到起始方块和后续每次成功的结构变更。开始前请保存游戏里正在编辑的机器，因为预览会加载当前候选。
预览失败时，终端会报告原因，设计流程仍会继续。

### 在同一地图批量测试候选

用一个 JSON 清单列出整组候选。每项包含 `bsg` 和 `controller`，路径相对于清单。
一组十台就列十项。整组统一使用 Python 控制器或 JSON 时间线。

```json
[
  {"bsg": "candidate_01.bsg", "controller": "candidate_01.json"},
  {"bsg": "candidate_02.bsg", "controller": "candidate_02.json"}
]
```

```powershell
uv run python -m scripts.run_machine_batch .\batch.json --spacing 100
```

BuildArena 把这一组放在同一张地图的网格上，同时运行各自的控制器，并把遥测拆回每台的输出目录。
任何一台在准备阶段不兼容时，整组在仿真开始前报告失败。`--spacing` 是水平间隔，
按候选的运动范围设置，避免不同候选互相干扰。输出保存在 `datacache/machine_batches/`。

### Agent 大搜索

在配置好 ToolKit 的 BuildArena 仓库根目录运行。没有设置 `DASHSCOPE_API_KEY` 时，终端会提示隐藏输入。

如果最后一轮已经建造完毕，但游戏仿真被中断，可运行 `python -m scripts.search_catapults --replay-final-round <已有搜索目录>`。补测命令直接读取已保存的机器和控制计划，仅为最后一轮缺分的候选补测，再按原搜索的入围规则做单台复测。补测保留旧试次，将新分数写入 `candidates.json`，并将三轮或多轮汇总写入 `replay_summary.json`。这个入口只运行游戏评测，跳过需要模型调用的新增修正。
默认使用 `qwen3.8-flash`，启用思考和流式输出，终端分别显示思考过程与完整回复。新实验默认采用 `interactive_mcp`，模型根据每批工具返回的建造状态继续搭建。显式选择 `--build-mode program` 时，模型生成 JSON 建造操作清单，本地执行器逐条校验并执行；首建失败时可再请求一次纠错。候选目录保存每次的 `program_attempt_*.json`，成功后保存 `build_program.json`、游戏存档和建造历史。修正沿用同一模式，从已有建造历史追加一次操作。控制计划单独生成或复用。
对照试验可通过 `--model kimi-k3.1-pro` 或 `--model deepseek-v4.1-flash-1017` 指定模型。

交互模式默认最多同时搭建五台机器。用 `--build-workers N` 调整并发数。每个候选有独立的 MCP 建造进程和目录。
名额按原顺序分配，同批的新构型撞型按名额顺序去重。使用 `--live-preview` 时每批首台占用游戏画面；
同轮建造结束后统一进入批量仿真。使用 `--build-workers 1` 可逐台预览或减少百炼并发。

完成搜索后，有入选者时会生成 `search_summary_handoff.zip`。已有实验也可以单独导出：

~~~powershell
.\.venv\Scripts\python.exe -m scripts.export_search_handoff 'datacache/catapult_search/<实验目录>/search_summary.json'
~~~

第二组先按 `manifest.json` 核对候选 ID、机器哈希和复测记录。每台目录内有存档、建造历史、控制器、事件清单和
`parameters.json`。参数按机器里的具体方块 GUID 或控制事件编号绑定，建议值是起始搜索范围；基线为
`game_default` 的字段应先用原存档复测。第二组在自己的搜索模板中绑定选用的参数。
每台的 `static_review.json` 初始为 `pending`。静态分析通过可记为 `accepted` 后开始小搜索；
需要修正时记为 `needs_revision`，填写 `cause`、`evidence`、`requested_change` 并连同候选 ID 和原存档哈希回传第一组。

```powershell
uv run --extra dashscope python -m scripts.search_catapults --rounds 1 --population 2 --live-preview
uv run --extra dashscope python -m scripts.search_catapults --live-preview
```

第一条命令用于试跑。第二条默认运行 4 轮，每轮 10 个候选名额。代码生成模式的 `--live-preview` 在清单通过后回放建造步骤。默认交互模式在建造过程中预览。终端启动时打印本次建造模式，`--resume` 读取已有实验的模式。新搜索在独立原生关卡 `control/flat_level/BuildArenaSuperflat.blv` 合批，修正和单台复测也加载此关卡。每台的 `flat_level.json` 记录实际场景、关卡文件哈希及本机坐标下的平台边界。

新搜索默认以 50 Hz 请求全机遥测，可用 `--recorder-hz` 选择 10、25、50 或 100。续跑沿用原记录频率，旧配置按原默认值 25 Hz 处理。每台实测机器的目录保留 `telemetry.csv`。`trajectory/analysis.json` 记录实测采样率、样本数、最大采样间隔、序号缺口和 PNG 帧索引。默认渲染记录开头、中点附近和结尾的实际样本。单机复测也会生成这些文件。

每轮修正结束后，脚本将每台候选所选版本的轨迹拼图、有效性、评分原因、距离和采样统计一并提交给当前模型。每个有图的轮次会额外发起一次多模态请求。`round_NN_visual_review.json` 保存候选 ID、发送的帧号、模型引用的帧号、证据判断和下轮取帧决定。下一轮建造提示会带上证据判断；如果模型要求加看记录两端，程序会在下一轮所有候选记录时长的 10% 或 90% 附近补图。端点拒绝图像或回复缺少合法帧号时，轮报记录失败原因，评分照常保存。相同输入已成功评审时，续跑复用轮报。

新建超平坦候选在控制计划确定后、批量仿真启动前进行一次方向盲测。每批有新候选的首建或修正增加一次模型请求，试次的 `motion_forecast.json` 保存世界 X/Z 坐标下的预测和依据。复测复用同一版本已有预测。模型可以填“不确定”。有效落地后，`trajectory/direction.png` 显示评分器采样的俯视路径，`initial.motion_check` 记录预测与实测是否相符。该方向取首帧至首次落地的净位移，可能包含随整机移动的部分。轮末视觉评审将此图与已冻结的预测对照，下一轮预测时读取前一轮的差异和可用的读图观察。评分器继续独立计分。

轮末评审还会收到 `trajectory/spatial_motion.png` 和带时间的三维坐标代表点。图上同时显示 X–Z 俯视、X–Y 和 Z–Y 两个侧视，以及世界高度 Y 随仿真时间的变化。`motion_check.vertical_observation` 记录起始、最高和末端高度与对应峰值、末端时刻。每个点取自评分器轨迹，另包含最高观测点及可用的落地估计点。未确认落地时只绘制有记录的区间，末端标为最后观测点。

历史试次可在仓库根目录离线补图，无需启动游戏或调用模型：

```powershell
python -m scripts.analyze_trial_recording "<搜索目录>\round_01\machine_01"
```

默认的 `--strategy diverse` 在首轮从空白独立建造。新探索名额依次分给高架、多支座、高架多支座、自由、自由，跨轮接续。以每轮 10 台为例，首轮按上述顺序循环两次。后续每轮最多用 5 个名额从已评分的不同构型各派生一个子代，其余名额继续探索。定向探索只参考既有候选的构型与观测摘要，自由探索和派生可以读取完整建造步骤。探索和派生按连接拓扑、框架高度（就近半格分档）和底层分组数识别重复。`--strategy independent` 和 `--strategy topk` 可用于无配额对照。所有策略共用方块白名单，并校验机器恰有一个 `Bomb Holder` 和一个 `Boulder`，且巨石直接安装在容器内部 `f2` 面的默认位置。

在 `candidate.json` 中，`frame_target` 是分配的方向，`boulder_support.frame_shape` 是存档几何测量结果。框架高度取起始块和木质框架方块（ID 0、1、15、41、63）的存档位置的最高与最低高度之差，高架指标为至少 3 个游戏单位。底层取最低位置上方半格以内的框架方块，通过这些方块之间的直接建造连接计算分组数，至少两组视为多支座的几何指标。真实接地与承重仍需在游戏中观察。搜索结束后，`search_summary.json` 的 `exploration_frame_coverage` 按方向统计新探索名额、可测量数、形态达标数以及同时通过游戏首测或修正测评的数量。

有可用按键通道时，控制计划至少要有一个 `value=1` 的激活事件。首次校验失败时，程序把失败原因交给模型并重新请求一次。两次都失败的候选会记为 `rejected`，原因见 `control_validation_errors`。只有缺少可用按键通道的构型可以使用空计划。

新生成的高架候选还要求容器连接链上最近的运动关节高出固定底座最低方块至少 4 格，实测字段为 `joint_origin_above_base`。容器原点的起始高度和首条控制指令前的最低高度可在 `observations.holder_origin_height` 中查看。固定木框架方块相对起始块的最大位移记录在 `fixed_frame_motion`，包含峰值时刻和建造 ID。位置测量本身无法区分碰撞、弹性变形和连接断裂。

交互建造时，`twist_block` 能改初始装配角，`set_mapper_speed` 能设置动力轮及旋转方块的游戏速度倍率。测得的首两帧相对角速度另记为 `initial_relative_rate_deg_per_s`。常规搜索在初测、修正复测和最终复测后请求简短的模型实验记录，同一批试次共用一次额外请求。每条记录随评分保存，并写到对应运行目录的 `reflection.json`；证据字段缺失或接口失败时记录 `reflection_status=unavailable`。纯存档补测模式无需模型。

首测未达到有效投掷标准的已评分候选，获得一次局部修正机会。程序从它自己的建造历史恢复机器，只执行一条模型生成的结构操作，把通过校验的修正版组到同一张地图上复测。按键计划仍适用时按建造 ID 复用，通道不匹配时重新生成。程序优先保留能达到有效标准的版本，其次比较上升幅度。两版持平时保留原版。

新搜索与小搜索的原生超平坦模板共用 `control.tasks.boulder_throw.score_controlled_run`。分数取巨石球心从首帧到首次落地点的水平位移，原始评分指标保存在试次的 `metrics`。控制器默认运行 8 个仿真秒，结束后继续观察 10 个仿真秒。检测到合格落地时记为有效；始终未离地的完整记录计零分，疑似漏采触地、出界或在首次计划输入时刻及之前已经落地的试次无分。没有计划输入的被动机器按观测到的落地结果评分。初筛最多取四个不同构型，各单台复测两次，再按有效率和有效距离中位数保留至多三个。既有观测字段继续用于诊断。旧实验通过 `--resume` 或 `--replay-final-round` 沿用原来的沙盒、评分器和观察时间；新口径使用新的搜索目录。

给下一轮的参考会带上 Boulder 的实测上升高度、首次接近地面的时刻和位移，以及计划的首个激活动作时间。遥测齐全时还会测量容器相对底座的总转角，分别报告首条指令前、首条指令到首次近地之间的变化。巨石在观测窗口内始终未接近地面时，总转角测到窗口结束。未达标的参考构型先比较上升幅度，持平时优先选巨石发生明显偏移前容器竖直平面转角较大的候选。模型用这些记录提出可以在下一次仿真中观察的结构变化。

修正时模型还会看到 Starting Block 在首次近地前的水平位移和倾斜、承托方块到 Starting Block 的建造连接，以及 Boulder 在承托方块局部坐标中的相对位移。这些观测用来定位底盘和随动问题。

每次搜索保存在 `datacache/catapult_search/`。`search_summary.json` 记录最后入选者，`candidates.json` 中每台的 `initial` 是首测，`repair` 保存修正版的构造及复测，`preferred_revision` 指明继续参加筛选的版本。入选者的 `.bsg` 指向实际通过复测的版本。`round_*`、`round_*_repair` 和 `verify_*` 分别保存同图首测、同图修正复测及单台复测的遥测。

## 挑战产物与提交

请保留以下三份必需的建造产物：

| 产物 | 用途 |
| --- | --- |
| 原始 `.bsg` 机器 | 可运行的机器。 |
| 有效操作历史 JSON | 产生有效结构更新的操作，用于重建机器。 |
| 全量操作历史 JSON | 完整历史，包含查询以及回滚/错误恢复轨迹。 |

游戏侧产物位于 `SAVED_MACHINE_DIR` 以及 `Besiege_Data/Mods/Data/` 下的
ToolKit 数据目录。建造记录也会保留在 `.local/Machine/`。

**请勿手动修改生成后的机器结构。** 结构改动会使
[Construction Challenge 提交](https://build-arena.github.io/ConstructionChallenge/)
失效。你可以载入、查看、驾驶机器，并调整控制参数。

若要恢复原始机器，从 `.local/Machine/` 还原记录，或从保存的操作历史重建：

```powershell
uv run python scripts/rebuild_from_record.py --record-json ".local/Machine/<machine>/<machine>.json"
```

重建会生成带新时间戳的机器输出。

## 查看机器结构图

在 BuildArena MCP 中调用 `render_machine_structure()`，Agent 会直接收到当前装配体的 1000 × 790 PNG。工具将各方块的外形网格放在建造坐标中，从固定斜视角正交投影。配置好 BuildArena 的方块资源后即可离线使用，无需启动游戏或安装 Blender。

要查看已有候选，可调用 `render_machine_structure(history_json="control/examples/transforming_car_aerobatics/machine.json")`。工具会单独重建这份历史，也可在尚未创建活动机器时调用。输入为以 `start` 开头的有效操作历史 JSON，路径可以是绝对路径或相对仓库根目录的路径。更新后重启已有的 BuildArena MCP 服务，即可在 `query` 工具组中发现新工具。

要将同一视图保存为文件，在仓库根目录运行：

```powershell
uv run python -m buildarena.rendering.structure control/examples/transforming_car_aerobatics/machine.json --output .local/car-structure.png
```

省略 `--output` 时会在输入文件旁生成 `<历史文件名去掉扩展名>.structure.png`。

### 查看仿真轨迹中的一帧

Agent 可以把试验结果中 `metrics.trajectory_file` 的实际路径传给 `render_trajectory_frame`。例如，要看估算落地时机器各方块的位置，可传入 `time_s=metrics.landing[0]`。工具会从记录范围内选时间最近的一帧。也可以传入精确的 `sample_sequence`，两种选择方式只用一种。

```python
render_trajectory_frame(trajectory_csv="experiment/trial-00001/simulation/telemetry.csv", time_s=0.76)
```

默认使用 CSV 旁的 `machine_prepared.bsg`，也可通过 `machine_bsg` 指定与轨迹 GUID 匹配的存档。批量试验使用候选自己的运行目录。每张图自动取景，标出实际帧号、仿真时间和有姿态记录的方块数。缺少姿态的方块会省略；柔性连接件使用初始外形，图像只能反映逐块的位置和朝向。

```powershell
uv run python -m buildarena.rendering.trajectory experiment/trial-00001/simulation/telemetry.csv --sample-sequence 37 --output .local/frame-37.png
```

## 按方块和物理量读取遥测

在新版运行目录的 `telemetry.csv` 中，`block_guid` 标识实例，`block_name` 是建造工具使用的标准方块名，`block_type_id` 是游戏方块类型编号。同型方块共享名称、各有 GUID。已有 CSV 也可以解析：将对应的 `*_prepared.bsg` 放在 CSV 旁，或传 `machine_bsg` 指定路径。

MCP 工具 `extract_telemetry_tracks` 接受一份“跟踪对象 → 物理量列表”。对象可以是标准名称，也可以是具体 GUID。批量试验传候选自己的 `metrics.trajectory_file`。下例用起始方块代表整机。

```python
extract_telemetry_tracks(
    trajectory_csv=metrics["trajectory_file"],
    tracks={"Starting Block": ["position", "direction"],
            "Boulder": ["position"],
            "Wheel": ["angular_velocity"],
            "Spinning Block": ["angular_velocity"]},
)
```

| 物理量 | 含义 |
| --- | --- |
| `position`、`velocity` | 方块原点的 XYZ 坐标、记录的线速度。批量拆分后，坐标已减去该机器的工位偏移。石头坐标覆盖整段记录，计分时使用的碰撞球心见评分器。 |
| `direction`、`rotation` | 方块本地 +Z 轴在世界坐标中的单位方向、原始四元数 `[x,y,z,w]`。 |
| `angular_velocity` | 该方块的遥测角速度向量 `[avx,avy,avz]`。判断是否发出了驱动指令需要另看控制记录。 |
| 数值列名 | 例如 `health`、`vx`。缺少有效值返回 `null`。 |

工具按实例返回首末样本、采样数、各物理量有效数、可用名称和未匹配目标。完整结果写到候选目录中的 `telemetry.tracks-*.json`，路径在 `tracks_file`。每个实例的 `samples` 行依次包含帧号、仿真秒数和 `quantities` 中各项的值。缺帧保留原始帧号；当某实例在 BSG 中存在但没有上报时，样本数为零。

要让每次仿真自动提取，给 `besiege_cli run` 或 `buildarena.search` 追加 `--track-spec <JSON 文件路径>`。JSON 内容与上例的 `tracks` 相同，可直接使用[示例配置](../control/examples/telemetry-tracks.json)。一次搜索传一次配置即可；分多次命令续跑时继续传同一参数，或设置环境变量 `BUILDARENA_TRACK_SPEC`。每个运行目录的 `summary.json` 和搜索试验的 `metrics.telemetry_tracks` 均含提取摘要。批量成员可使用不同配置。

也可以离线读取已经录好的数据：

```powershell
uv run python -m buildarena.telemetry_tracks experiment/trial-00001/simulation/telemetry.csv --track-spec control/examples/telemetry-tracks.json
```

## 渲染建造历史动画

以有效操作历史 JSON 为唯一必需输入，自动生成连续环绕的搭建动画、去除背景鬼影帧、同步步骤字幕，并验证 MP4：

```powershell
uv run --extra render python scripts/render_history.py control/examples/rocket_orbit_return/machine.json
```

默认 1080p、30 fps，支持中断续跑。请使用 **Blender 5.1.1** 和 **BesiegeCreationImporter 源码提交 `c2c2b8b5d1171c03aee05c2f888c394aa3775345`**，并配置好游戏资源。

**本仓库不包含 Blender、导入器源码或游戏素材。** Blender 需单独安装；导入器在首次渲染时自动下载到 Git 忽略的 `.local/` 缓存。详见[固定版本、安装及离线配置说明](rendering.md)。
