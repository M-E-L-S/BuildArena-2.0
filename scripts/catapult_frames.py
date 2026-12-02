"""Shared frame guidance for Besiege exploration slots."""

ELEVATED_FRAME_HEIGHT = 3.0
ELEVATED_JOINT_HEIGHT = 4.0
ELEVATED_BRIEF = (f"高架名额要求木框架高度跨度至少 {ELEVATED_FRAME_HEIGHT:g} 格。"
                  f"容器连接链上最近运动关节的建造位置须高于或等于固定底座最低块位置 {ELEVATED_JOINT_HEIGHT:g} 格。")
MULTI_BASE_BRIEF = "同一台游戏机器使用唯一的起始块，构建至少两个在底层彼此分开的支座，由上部框架连为一体。"
FRAME_BRIEFS = {"elevated": ELEVATED_BRIEF, "multi_base": MULTI_BASE_BRIEF,
                "elevated_multi_base": ELEVATED_BRIEF + MULTI_BASE_BRIEF,
                "h_frame": (
                    "本名额探索吊桥式双侧框架。选定世界 X 或 Z 轴作为左右方向，建造过程始终沿用该约定。"
                    "从上方沿 Y 轴俯视，底座应呈 H 形：两条分开的平行侧边在中段由横向部分连接。"
                    "从正面看，左右侧边各有一处支柱，两柱之间留出中央活动空间。"
                    "在建造总结中写出左右轴、两侧支柱和横向连接部分的实际方块 ID，以及能核对布局的视角。"
                    "如果成品是中央单柱、十字底盘或其他形态，如实说明与目标的差别。"
                ), "open": ""}
FRAME_CYCLE = tuple(FRAME_BRIEFS)
