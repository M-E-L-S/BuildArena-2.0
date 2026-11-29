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

从仓库根目录运行以下命令，检查项目配置的百炼工作空间能否通过 `kimi-k3.1-pro` 返回完整的流式回复。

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
默认使用 `kimi-k3.1-pro`，推理强度设为 `low`。建造和结构修正通过流式工具调用完成，控制计划从流式回复正文读取 JSON。
对照试验可通过 `--model qwen4-max` 或 `--model deepseek-v4.1-flash-1017` 指定模型。

```powershell
uv run --extra dashscope python -m scripts.search_catapults --rounds 1 --population 2 --live-preview
uv run --extra dashscope python -m scripts.search_catapults --live-preview
```

第一条命令用于试跑。第二条默认运行 4 轮，每轮 10 个候选名额。模型逐轮调用 BuildArena 建造工具，并读取实际连接面和碰撞反馈。同一轮返回的多个操作按顺序执行，`--live-preview` 在这批操作结束后刷新一次游戏窗口。候选目录保留 `.bsg`、建造历史和 `mcp.log`。同一轮的合格候选会放在 `BARREN EXPANSE` 的同一张地图上仿真。每次仿真前重新进入沙盒，等控制器均就绪后才启动模拟。

默认的 `--strategy diverse` 在首轮从空白独立建造。新探索名额依次分给高架、多支座、高架多支座、自由、自由，跨轮接续。以每轮 10 台为例，首轮按上述顺序循环两次。后续每轮最多用 5 个名额从已评分的不同构型各派生一个子代，其余名额继续探索。定向探索只参考既有候选的构型与观测摘要，自由探索和派生可以读取完整建造步骤。探索和派生按连接拓扑、框架高度（就近半格分档）和底层分组数识别重复。`--strategy independent` 和 `--strategy topk` 可用于无配额对照。所有策略共用方块白名单，并校验机器恰有一个 `Bomb Holder` 和一个 `Boulder`，且巨石直接安装在容器内部 `f2` 面的默认位置。

在 `candidate.json` 中，`frame_target` 是分配的方向，`boulder_support.frame_shape` 是存档几何测量结果。框架高度取起始块和木质框架方块（ID 0、1、15、41、63）的存档位置的最高与最低高度之差，高架指标为至少 3 个游戏单位。底层取最低位置上方半格以内的框架方块，通过这些方块之间的直接建造连接计算分组数，至少两组视为多支座的几何指标。真实接地与承重仍需在游戏中观察。搜索结束后，`search_summary.json` 的 `exploration_frame_coverage` 按方向统计新探索名额、可测量数、形态达标数以及同时通过游戏首测或修正测评的数量。

有可用按键通道时，控制计划至少要有一个 `value=1` 的激活事件。首次校验失败时，程序把失败原因交给模型并重新请求一次。两次都失败的候选会记为 `rejected`，原因见 `control_validation_errors`。只有缺少可用按键通道的构型可以使用空计划。

新生成的高架候选还要求容器连接链上最近的运动关节高出固定底座最低方块至少 4 格，实测字段为 `joint_origin_above_base`。容器原点的起始高度和首条控制指令前的最低高度可在 `observations.holder_origin_height` 中查看。固定木框架方块相对起始块的最大位移记录在 `fixed_frame_motion`，包含峰值时刻和建造 ID。位置测量本身无法区分碰撞、弹性变形和连接断裂。

交互建造时，`twist_block` 能改初始装配角，`set_mapper_speed` 能设置动力轮及旋转方块的游戏速度倍率。测得的首两帧相对角速度另记为 `initial_relative_rate_deg_per_s`。常规搜索在初测、修正复测和最终复测后请求简短的模型实验记录，同一批试次共用一次额外请求。每条记录随评分保存，并写到对应运行目录的 `reflection.json`；证据字段缺失或接口失败时记录 `reflection_status=unavailable`。纯存档补测模式无需模型。

首测未达到有效投掷标准的已评分候选，获得一次局部修正机会。程序从它自己的建造历史恢复机器，只执行一条模型生成的结构操作，把通过校验的修正版组到同一张地图上复测。按键计划仍适用时按建造 ID 复用，通道不匹配时重新生成。程序优先保留能达到有效标准的版本，其次比较上升幅度。两版持平时保留原版。

有效试次须达到巨石上升、与机体分离及落地的标准，并观察到容器相对底盘在竖直平面内至少转过 5°。计算该转角时，遥测窗口截止于巨石首次近地或巨石在容器坐标中偏移达到自身半径，取先发生者。水平转向和底盘、容器一起倾倒不会计入该转角。初筛按有效试次的游戏内水平位移排序。最多四个不同构型入围，各单台复测两次。默认策略在入围去重时也会区分框架高度和底层分组。根据单台复测有效率和有效试次的距离中位数，最终保留至多三个框架。判定基于平坦沙盒遥测和默认 8 秒的观测窗口。运行对照策略时，应保持 `--rounds`、`--population`、`--spacing` 和 `--duration` 一致。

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

## 渲染建造历史动画

以有效操作历史 JSON 为唯一必需输入，自动生成连续环绕的搭建动画、去除背景鬼影帧、同步步骤字幕，并验证 MP4：

```powershell
uv run --extra render python scripts/render_history.py control/examples/rocket_orbit_return/machine.json
```

默认 1080p、30 fps，支持中断续跑。请使用 **Blender 5.1.1** 和 **BesiegeCreationImporter 源码提交 `c2c2b8b5d1171c03aee05c2f888c394aa3775345`**，并配置好游戏资源。

**本仓库不包含 Blender、导入器源码或游戏素材。** Blender 需单独安装；导入器在首次渲染时自动下载到 Git 忽略的 `.local/` 缓存。详见[固定版本、安装及离线配置说明](rendering.md)。
