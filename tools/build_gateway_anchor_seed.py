"""生成并校验免联网通用认知网关锚定基线集 `data/seed/gateway_anchor_cases.jsonl`（Spec S3 / 科目 1C）。

设计目标：
- 共 240 条零隐私合成样本，100% 复用 `server.thinking_graph` 训推共享常量与 `to_agentjev_case` 契约；
- 覆盖全部 3 类 workflow（`thinking_gate` 120 / `sidecar_rag` 72 / `graph_choice` 48）与全部 3 种题型（`noul` / `score` / `choice`）；
- 用于 3:1 锚定混训（防止小样本个人微调引发通用路由分布坍缩与灾难性遗忘），每条具备独立 `group_id` 且规范化 `state` 互不重复、候选路径严格 <= 2048 UTF-8 字节。

用法：
  .venv/bin/python tools/build_gateway_anchor_seed.py
  .venv/bin/python tools/build_gateway_anchor_seed.py --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.agentjev import to_agentjev_case
from server.routing_dataset import (
    GRAPH_CHOICE_INSTRUCTIONS,
    GRAPH_CHOICE_QUESTION_ID,
    compute_ibis_soft_probabilities,
    routing_case_input_fits,
    validate_routing_question_and_gold,
)
from server.thinking_graph import (
    build_agentjev_gate_question,
    build_agentjev_sidecar_rel_question,
    build_agentjev_sidecar_tag_question,
)

DEFAULT_OUTPUT = ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl"


def _make_score_probs(level: int) -> dict[str, float]:
    table = {
        0: {"0": 0.62, "1": 0.24, "2": 0.09, "3": 0.03, "4": 0.02},
        1: {"0": 0.16, "1": 0.56, "2": 0.18, "3": 0.07, "4": 0.03},
        2: {"0": 0.05, "1": 0.17, "2": 0.54, "3": 0.17, "4": 0.07},
        3: {"0": 0.03, "1": 0.08, "2": 0.20, "3": 0.49, "4": 0.20},
        4: {"0": 0.02, "1": 0.05, "2": 0.11, "3": 0.28, "4": 0.54},
    }
    return dict(table[level])


def _make_choice_probs(keys: tuple[str, ...], best: str, primary: float = 0.84) -> dict[str, float]:
    others = [k for k in keys if k != best]
    rem = round((1.0 - primary) / len(others), 6)
    probs = {k: rem for k in others}
    probs[best] = round(1.0 - sum(probs.values()), 6)
    return probs


def _build_case(
    *,
    case_id: str,
    group_id: str,
    workflow: str,
    state: dict[str, Any],
    questions: dict[str, Any],
    gold: dict[str, Any],
) -> dict[str, str]:
    validate_routing_question_and_gold(questions, gold, row_id=case_id)
    if not routing_case_input_fits(state, questions):
        raise ValueError(f"{case_id} 超过 2048 UTF-8 字节路径上限")
    return to_agentjev_case(
        {
            "id": case_id,
            "group_id": group_id,
            "workflow": workflow,
            "state": state,
            "questions": questions,
            "gold": gold,
        }
    )


def build_anchor_cases() -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []

    # ==================================================================
    # 1. thinking_gate (120 条)
    # ==================================================================

    # 1A) should_update (30 条: 15 正 + 15 负)
    upd_positives = [
        ("技术架构", "对比了事件总线与轮询任务队列，发现轮询更适配单机 SQLite 写锁约束。"),
        ("接口设计", "新增离线回退规则：当外部向量模型缺失时自动切回词法 2-gram 检索。"),
        ("排障结论", "定位到超时原因是本地环回请求被系统 SOCKS 代理拦截，改为内网直连即可。"),
        ("日程安排", "上午集中写完单测并跑通回归，下午整理演示脚本与核心指标对比表。"),
        ("学习规划", "本周重点拆解 Triton 分块矩阵乘法和 Softmax 在线归约的内存访问模式。"),
        ("项目取舍", "考虑到 5 天赛期有限，放弃重做新前端框架，专注优化现有画布交互与微调闭环。"),
        ("团队协作", "明确模块边界：后端核心保持零业务耦合，新增能力全部通过插件挂载。"),
        ("数据治理", "个人审阅状态与训练授权必须物理拆开，未显式勾选训练授权的记录绝不导出。"),
        ("性能预算", "把 12GB 显存静态配额下调至 0.62，给桌面合成器留出 1.8GB 安全缓冲。"),
        ("产品体验", "删废卡后若 30 秒内手动重建同议题节点，说明不是无需出卡而是模型写差了，应自动撤销误采样。"),
        ("出行方案", "高铁四小时车程稳定可办公，比转机航班少一次安检候机折腾，更适合赶稿。"),
        ("健康作息", "连续熬夜导致次日排障失误率升高，决定晚上十一点半强制结束编码。"),
        ("阅读笔记", "第 7 章指出乐观锁 CAS 比悲观锁更适合读多写少的本地离线同步场景。"),
        ("预算控制", "云端大卡按三场短专场执行，权重存入持久网盘，总消耗锁定在总预算 7% 内。"),
        ("测试策略", "将验证划分为静态契约、单测、Mock E2E、本地小卡和云端大卡五级递进门禁。"),
    ]
    upd_negatives = [
        ("停顿", "嗯，先想想。"),
        ("半句", "关于下一步优化，我想可以借助"),
        ("引导词", "首先，其次，然后"),
        ("措辞微调", "把刚才那句里的“大概”改成了“大约”。"),
        ("空白闲聊", "喝口热茶休息两分钟再继续写。"),
        ("未完从句", "如果我们在现有流水线里直接引入"),
        ("重复确认", "好的，记一下。"),
        ("标点修改", "把这段末尾的逗号改成了句号。"),
        ("未闭合条件", "考虑到目前剩余的显存空间以及"),
        ("感叹填充", "哇，这个现象挺有意思的。"),
        ("标题占位", "三、补充说明："),
        ("过渡口语", "怎么说呢，再稍微理一下思路。"),
        ("拼写修正", "修正了一个英文单词的拼写错误。"),
        ("未完动宾", "下午计划先调研一下关于"),
        ("语气词", "行吧，先这样放着。"),
    ]
    q_should_update = {"should_update": build_agentjev_gate_question("should_update")}
    for i, (topic, snippet) in enumerate(upd_positives, start=1):
        cid = f"anchor-gate-upd-pos-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-upd-pos-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "topic_hint": topic,
                    "body": snippet,
                    "added_text": snippet,
                    "graph_summary": '{"nodes":[],"edges":[]}',
                },
                questions=q_should_update,
                gold={"should_update": {"answer": True, "probabilities": {"false": 0.08, "true": 0.92}}},
            )
        )
    for i, (topic, snippet) in enumerate(upd_negatives, start=1):
        cid = f"anchor-gate-upd-neg-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-upd-neg-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "topic_hint": topic,
                    "body": f"已有草稿记录。\n{snippet}",
                    "added_text": snippet,
                    "graph_summary": '{"nodes":[{"id":"n1","kind":"issue","label":"已有草稿"}],"edges":[]}',
                },
                questions=q_should_update,
                gold={"should_update": {"answer": False, "probabilities": {"false": 0.91, "true": 0.09}}},
            )
        )

    # 1B) complexity (score 0..4) + thinking_move (choice 4) (30 条，每档 6 条)
    move_keys = ("framing", "branching", "weighing", "concluding")
    comp_specs: list[tuple[int, str, str]] = [
        # level 0 (6)
        (0, "framing", "今天天气晴朗，早上八点半准时到工位泡了杯咖啡。"),
        (0, "framing", "记录一下当前版本号为 0.1.0，分支状态干净。"),
        (0, "concluding", "顺手把桌面临时截图清掉了，整理完就去吃午饭。"),
        (0, "framing", "下午三点快递到了，是一根新的雷电数据线。"),
        (0, "concluding", "今天步数达标八千步，感觉状态还行。"),
        (0, "framing", "把会议室预订时间改到了明天上午十点。"),
        # level 1 (6)
        (1, "framing", "明确本周目标：补齐离线压测集与火焰图判读脚本。"),
        (1, "framing", "新增硬约束：单条训练路径 UTF-8 编码不能超过 2048 字节。"),
        (1, "branching", "除了命令行调用，也可以在数据页放一个导出预览按钮。"),
        (1, "concluding", "先跑通本地单元测试，再安排远程测试机联调。"),
        (1, "framing", "把默认学习率设在 1e-4，记录每次实验的随机种子。"),
        (1, "concluding", "决定今晚把文档索引表顺手更新完毕。"),
        # level 2 (6)
        (2, "branching", "缓存方案有两个方向：一是 SQLite 内存表快速查询，二是进程内 LRU 字典直存。"),
        (2, "weighing", "方案 A 实现简单零额外依赖，但大样本下检索耗时会线性上涨。"),
        (2, "branching", "移动端同步可以选择全量快照拉取，或者基于单调游标的增量事件流。"),
        (2, "weighing", "直接关闭思考模式能让提取提速三倍，但需要验证复杂长句的字段准确率。"),
        (2, "concluding", "综合开发周期与稳定性，这周先交付游标增量同步再优化压缩率。"),
        (2, "weighing", "自建 NAS 初期硬件支出高，但三年摊销成本明显低于商用大容量网盘。"),
        # level 3 (6)
        (3, "weighing", "48GB 单卡同时驻留主模型和网关时，既要保住 KV Cache 并发，又要为后台 LoRA 微调留出 8GB 显存，并且不能牺牲 XGrammar JSON 合法率。"),
        (3, "branching", "面对小样本微调过拟合，可以引入 3:1 通用锚定集混训、加温度校准，或者进一步限制 LoRA 秩并引入早停门禁。"),
        (3, "weighing", "开源仓库既要公开完整的复现实验工具链，又必须隔离私有内网配置、个人日记与本机路径，两者通过忽略目录和合成种子解耦。"),
        (3, "concluding", "权衡延迟、显存与准确性后，锁定 0.6B 零输出门控配 INT4 主模型，并要求每次热重载前后必须通过双门禁才放行。"),
        (3, "weighing", "扩编团队时，招资深 GPU 优化专家见效快但预算吃紧且招聘周期不可控；培养两名全栈新人梯队更稳但短期难以攻克底层算子瓶颈。"),
        (3, "branching", "排查并发吞吐下降时，需要同步设计三组对照实验：关 XGrammar、调 EAGLE 步数、拆离 Python 调度线程做火焰图对比。"),
        # level 4 (6)
        (4, "weighing", "公司产品正处于生死窗口期：继续深耕垂直本地离线隐私市场能建立高护城河但商业变现慢且现金流仅剩十个月；切入通用云端 SaaS 短期融资容易却会丢掉核心差异化并陷入巨头价格战，同时核心团队对两条路线存在尖锐价值分歧。"),
        (4, "weighing", "底层引擎大版本重构面临多重隐含冲突：线上移动同步协议已冻结不能破坏老客户端兼容，数据库迁移必须严格单调可恢复，而新引入的个人路由闭环又要和旧判断案例按同源组防泄漏合流，任何一环松动都会引发数据污染或静默回归。"),
        (4, "branching", "面对跨地域研发、合规数据驻留、零外网离线部署与端侧算力异构（NVIDIA CUDA 12GB vs AMD ROCm 48GB vs Mac CPU）四重矛盾，需要重构一套分层抽象：算子层按后端自动降级、契约层冻结边界、测试层五级递进且禁止低级跳级。"),
        (4, "concluding", "在全面权衡个人长期职业方向后，放弃高薪但方向同质化的短期外包，接受前期收入下降但保留完整开源知识产权与核心系统深耕时间的方案，并用六个月应急储备金和阶段性里程碑对冲不确定性。"),
        (4, "weighing", "实时推理系统同时要求首帧延迟低于 35ms、强结构化输出 100% 合规、长会话 KV Cache 高复用以及在线无感权重热更新，这四个目标在显存碎片、CUDA Graph 捕获和调度锁粒度上相互掣肘，必须逐层定量取舍。"),
        (4, "concluding", "综合医学风险、家庭照护资源、经济承受边界与老人主观意愿四维冲突，决定暂不安排跨省高风险手术，改为本地多学科保守治疗配每周复查指标阈值触发机制。"),
    ]
    q_comp_move = {
        "complexity": build_agentjev_gate_question("complexity"),
        "thinking_move": build_agentjev_gate_question("thinking_move"),
    }
    for i, (lvl, move, text) in enumerate(comp_specs, start=1):
        cid = f"anchor-gate-cm-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-cm-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "body": text,
                    "added_text": text,
                    "graph_summary": '{"nodes":[],"edges":[]}',
                },
                questions=q_comp_move,
                gold={
                    "complexity": {"answer": lvl, "probabilities": _make_score_probs(lvl)},
                    "thinking_move": {"answer": move, "probabilities": _make_choice_probs(move_keys, move, 0.82)},
                },
            )
        )

    # 1C) need_rag (30 条: 15 正 + 15 负)
    rag_pos_texts = [
        "照我以前在 12GB 显卡上踩过的显存坑，这次主模型显存比例是不是不能超过 0.62？",
        "回想半年前的架构笔记，我当时反对拆双进程，现在看法好像彻底反转了。",
        "上次跑云端 GPU 演练额度烧得太快，这次对照那次复盘教训提前把权重存网盘。",
        "记得之前试过直接对大模型做 LoRA 微调，后来因为什么原因放弃归档来着？",
        "按我以往高效写长文档的习惯，应该选独立会议室还是工位戴降噪耳机？",
        "翻看上个月的作息记录，连续两天晚睡后我的排障出错率是不是明显上升？",
        "之前收藏的那篇关于 RadixAttention 前缀树复用的技术资料里提到过什么限制？",
        "去年冬天跑半马前的配速训练计划是怎么安排的，这次想参考一下。",
        "以前用 SQLite 做全量备份恢复时遇到过旧版本兼容问题，具体怎么规避的？",
        "三个月前整理过一份开源发布隐私清单，提交前需要对照核对一遍。",
        "之前评估过本地向量检索模型，bge-small-zh 的量化推理耗时实测是多少？",
        "上季度复盘里我对并行推进多个需求定过一条红线，现在这个决定违背了吗？",
        "曾经尝试过用全局布局动画做画布节点过渡，当时为什么会出现缩放抖动？",
        "过去几次出差选高铁还是飞机的体验记录里，哪条路线最不影响当天工作？",
        "之前记录的个人饮食偏好和咖啡因截止时间是什么，晚上几点后喝咖啡会失眠？",
    ]
    rag_neg_texts = [
        "帮我理一下 HTTP 409 Conflict 和 422 Unprocessable Entity 的语义区别。",
        "把当前函数里的嵌套 if 提前 return 改平，提升代码可读性。",
        "今天下午两点到三点把单元测试里的 mock 数据整理干净。",
        "分析一下二分查找在已排序数组中的最坏时间复杂度和边界条件。",
        "今晚晚饭想在番茄炒蛋和清炒西兰花之间加一道冬瓜汤。",
        "给这个表单按钮加上禁用态和加载中文案，避免重复提交。",
        "快速对比 JSONL 与 Parquet 在流式逐行追加场景下的文件结构差异。",
        "明天上午要给新同事讲解仓库目录结构和本地启动命令。",
        "检查当前脚本在空目录输入下会不会抛出未捕获的索引越界异常。",
        "把 README 里的安装步骤按 macOS、Linux、Windows 分栏排版。",
        "整理一下 Python dataclass frozen=True 与普通 dict 的序列化差异。",
        "下午去楼下取个快递顺便买两瓶矿泉水。",
        "计算一下 240 条锚定样本按 80/10/10 切分后每个分区的样本数量。",
        "确认一下 FastAPI Pydantic v2 里 Literal 枚举字段的校验报错格式。",
        "给这条 SQL 查询的 diary_id 和 status 组合列加上复合索引。",
    ]
    q_need_rag = {"need_rag": build_agentjev_gate_question("need_rag")}
    for i, text in enumerate(rag_pos_texts, start=1):
        cid = f"anchor-gate-rag-pos-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-rag-pos-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_need_rag,
                gold={"need_rag": {"answer": True, "probabilities": {"false": 0.08, "true": 0.92}}},
            )
        )
    for i, text in enumerate(rag_neg_texts, start=1):
        cid = f"anchor-gate-rag-neg-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-rag-neg-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_need_rag,
                gold={"need_rag": {"answer": False, "probabilities": {"false": 0.92, "true": 0.08}}},
            )
        )

    # 1D) entry_mode (30 条: daily_plan 10 / decision 10 / reflection 10)
    entry_keys = ("daily_plan", "decision", "reflection")
    entry_specs: list[tuple[str, str]] = [
        ("daily_plan", "今天上午先把数据备份单测跑通，午饭后清理未使用的样式类，晚上去健身房练背。"),
        ("daily_plan", "明早九点先核对 PR 审阅意见，十一点更新接口类型定义，下午准备周会演示。"),
        ("daily_plan", "今晚打算精读一章操作系统虚拟内存章节，顺手做完课后三道习题。"),
        ("daily_plan", "上午已完成日志模块重构，接下来准备把健康检查超时从 2 秒调到 5 秒。"),
        ("daily_plan", "周末计划：周六上午大扫除和洗床单，下午采购下周食材，周日去公园慢跑。"),
        ("daily_plan", "今日开发清单：1. 补齐命令行参数校验；2. 修正进度条文案；3. 提交原子 commit。"),
        ("daily_plan", "下午先回完收件箱里积压的五封邮件，再花九十分钟推进前端抽屉组件。"),
        ("daily_plan", "今天状态平稳，按既定节奏推进第二阶段联调任务，五点半准时收尾。"),
        ("daily_plan", "晚上回去先把旅行箱打包好，顺便确认明天高铁车次和检票口信息。"),
        ("daily_plan", "本周学习打卡：每天早上背三十分钟专业词汇，晚间刷两道图论算法题。"),
        ("decision", "选型权衡：方案 A 用纯 PyTorch 内置 LoRA 零外部依赖，方案 B 引入 peft 库省代码但离线环境易缺包。"),
        ("decision", "数据库索引在单列索引与覆盖复合索引之间取舍，前者写放大更小，后者查询快三倍。"),
        ("decision", "在继续自研轻量图表组件和引入成熟可视化库之间犹豫，要对比包体积和维护成本。"),
        ("decision", "前端状态管理选轻量 Context 还是 Zustand？Context 零依赖但易触发子树重渲染，Zustand 粒度更细。"),
        ("decision", "买新显示器纠结 27 寸 4K 还是 32 寸带鱼屏：前者文字锐利适合编码，后者并排窗口更宽裕。"),
        ("decision", "离线评测主模型选 27B 稠密还是 35B MoE？MoE 激活参数小生成更快，稠密模型指令跟随更稳。"),
        ("decision", "出差住会场隔壁高价酒店省通勤时间，还是住三站地铁外安静民宿节省一半预算？"),
        ("decision", "接口鉴权选短有效期 Cookie 会话还是签名 Bearer Token？桌面端本地环回更适合单次启动令牌。"),
        ("decision", "周末活动在参加技术沙龙和留家补觉之间权衡，目前精力偏低但沙龙主题很契合。"),
        ("decision", "模型热更新优先走原地权重重载接口，还是安全重启子进程？前者零停机但依赖新版本端点。"),
        ("reflection", "复盘本周调试过程：之所以耗了两小时查代理报错，是因为没有第一时间检查环境变量直连策略。"),
        ("reflection", "会议纪要梳理：大家对前端交互的共识是零弹窗不打断写作心流，把确认动作统一收敛到整理抽屉。"),
        ("reflection", "整理了对 RadixAttention 的理解：只要系统提示词和已固化检查点前缀字节不变，多分支回退就能复用 KV 缓存。"),
        ("reflection", "回顾过去一个月的写作习惯，发现在脑子最乱的时候先画因果树比直接写长段落更容易理清矛盾。"),
        ("reflection", "总结本次性能压测发现：并发升高后真正拖慢吞吐的不是 GPU 算力，而是 Python 调度层的串行空泡。"),
        ("reflection", "读完分布式系统一致性章节后的思考：强一致性和低延迟离线可用本质上是 CAP 边界上的显式选择。"),
        ("reflection", "回顾上次发布演练的教训：只看静态类型通过就宣布完成，结果在真实断网环境下暴露了隐藏依赖。"),
        ("reflection", "梳理项目术语体系：把草稿、修订、检查点、候选和正式条目严格区分开后，团队沟通少了很多歧义。"),
        ("reflection", "复盘这次健身受伤原因：热身不足加上盲目加重量，提醒自己循序渐进比单次冲刺更重要。"),
        ("reflection", "整理今晚讨论的核心洞察：轻量门控模型微调不是为了替代大模型写作，而是学懂个人专属的注意力路由。"),
    ]
    q_entry = {"entry_mode": build_agentjev_gate_question("entry_mode")}
    for i, (mode, text) in enumerate(entry_specs, start=1):
        cid = f"anchor-gate-entry-{i:02d}"
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-entry-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_entry,
                gold={"entry_mode": {"answer": mode, "probabilities": _make_choice_probs(entry_keys, mode, 0.85)}},
            )
        )

    # ==================================================================
    # 2. sidecar_rag (72 条: 48 正样本 rel+tag [16/16/16] + 24 困难负样本 rel=false)
    # ==================================================================
    tag_keys = ("similar_case", "view_shift", "archived_attempt")
    sidecar_pos: list[tuple[str, str, str, str]] = [
        # similar_case (16)
        ("similar_case", "在 12GB 显卡上配置双模型显存比例避免 OOM。", "4070S 显存配额复盘", "实测主模型 0.62 加决策网关 0.15 最稳，0.65 容易与桌面抢显存。"),
        ("similar_case", "准备写一篇复杂架构设计文档，想选一个不被打扰的工作环境。", "深度写作环境偏好", "写架构长文时去安静的独立空间屏蔽即时消息效率最高。"),
        ("similar_case", "规划下周云端 A100 演练，避免额度浪费。", "Colab 额度控制复盘", "本地全绿再开卡、权重存 Drive、用完立刻销毁实例。"),
        ("similar_case", "优化 SQLite 多线程并发写入防止锁超时。", "SQLite WAL 事务规范", "开启 WAL 并统一走单写事务门禁可消除大部分并发写冲突。"),
        ("similar_case", "设计离线工具时要兼容宿主机全局 SOCKS 代理。", "内网直连排障记录", "对环回、RFC1918 和 100.64 网段显式关闭 trust_env 绕过代理。"),
        ("similar_case", "开源项目提交前核对是否误带私密路径和密钥。", "开源防泄密检查表", "提交前逐行核对 git status 与 diff，隔离 .env 和本地数据库。"),
        ("similar_case", "安排下周出差行程，对比高铁和早班机。", "过往差旅交通偏好", "四小时内车程优先选高铁，网络稳定可直接处理工作。"),
        ("similar_case", "制定下月 10 公里耐力跑训练计划。", "去年秋季跑步复盘", "每周三次有氧配一次间歇跑，跑前必须做十分钟动态热身。"),
        ("similar_case", "为思考画布节点位移实现 60fps 平滑过渡动画。", "React Flow 动效规范", "外框禁开 layout 动画，位移用 rAF 阻尼插值防止与缩放冲突。"),
        ("similar_case", "给新表编写数据库迁移脚本和完整备份逻辑。", "迁移与备份守则", "迁移只能单调追加，同步升级备份版本号并保留历史版本空库恢复。"),
        ("similar_case", "评估本地 CPU 向量检索模型的回退策略。", "旁路检索降级规范", "缺 ONNX 模型文件时静默退回中文 2-gram 词法检索不抛错。"),
        ("similar_case", "安排紧张发布周的每日睡眠与编码收尾时间。", "作息与效率观察", "十一点半前结束编码保证七小时睡眠，次日排障速度更稳定。"),
        ("similar_case", "设计个人数据训练导出时的防跨区泄漏切分。", "AgentJev 分组切分准则", "同篇日记样本统一共享 diary-id 来源组并叠加状态哈希去重。"),
        ("similar_case", "调试 Qwen3 结构化 JSON 提取接口耗时偏高问题。", "Qwen3 提取提速记录", "结构化抽取默认关闭 enable_thinking，延迟从 7 秒降至 2 秒。"),
        ("similar_case", "规划桌面端密钥存储方案确保不落明文。", "桌面安全边界文档", "模型 API 密钥经系统 safeStorage 加密保存，禁止写进业务备份。"),
        ("similar_case", "为新后端路由补充契约同步和覆盖率分类。", "OpenAPI 同步清单", "改动路由后必须重跑 openapi 生成并在写覆盖测试里具名归类。"),
        # view_shift (16)
        ("view_shift", "以前坚持所有项目都用单进程单模型，现在觉得双端口门控加主模型反而更稳更快。", "半年前单体架构原则", "个人应用必须保持单进程单模型，绝不拆分多个本地服务端口。"),
        ("view_shift", "过去习惯临近截止日通宵冲刺，现在发现保住睡眠第二天效率反而高一倍。", "旧工作习惯记录", "项目冲刺期就应该连续熬夜到凌晨两点一口气把需求写完。"),
        ("view_shift", "以前觉得训练模型必须凑齐几千条纯硬标签，现在更认可小样本软概率加通用锚定混训。", "早期标注策略笔记", "只收集 0/1 明确单选硬标签，犹豫不决的样本应该直接丢弃。"),
        ("view_shift", "之前认为本地应用没必要做端到端动效优化，现在体会到 60fps 反馈直接影响思考意愿。", "早期界面取舍记录", "工具软件只要功能正确就行，动效和微交互纯属锦上添花可不做。"),
        ("view_shift", "早先打算让 AI 在后台自动把阅读文献记进个人记忆库，现在坚定要求严格隔离外部文献。", "初版知识库设想", "把所有导入的 PDF 文献和摘要自动合并进个人偏好库以扩大召回。"),
        ("view_shift", "以前偏向每次迭代都重写重构旧协议，现在明白冻结契约保持稳定比洁癖更重要。", "早期重构观", "发现旧接口字段不优雅就立刻推翻重写，不必背历史包袱。"),
        ("view_shift", "曾经以为参数越大越好、只看单题精度，现在更看重端到端 TTFT 和 JSON 100% 合规。", "模型选型旧标准", "选模型只看公开榜单最高分，推理速度和格式稳定性可以后面再说。"),
        ("view_shift", "以前写日记必须填满严格模板才肯动笔，现在发现自由书写加实时图谱更无负担。", "旧日记写作规定", "每天记录必须严格套用固定七段反思模板，缺一段都不算完成。"),
        ("view_shift", "过去总想靠手工写正则兜底模型输出，现在倾向用 XGrammar 语法级约束从源头保合规。", "旧解析方案记录", "模型自由输出后再写十几条正则修复 JSON 格式错误。"),
        ("view_shift", "曾经觉得多花时间调 NVIDIA 专属算子很划算，现在意识到跨卡通用调度优化迁移价值更高。", "硬件优化旧笔记", "优先深挖特定显卡专属闭源算子库，不用考虑换卡迁移成本。"),
        ("view_shift", "以前习惯事后集中做大批量标注问卷，现在发现画布随手交互伴随采样摩擦低得多。", "旧数据收集思路", "每周日晚上固定花一小时集中刷一百道事后问卷攒训练数据。"),
        ("view_shift", "早先觉得开源项目文档写一份 README 就够了，现在发现词表和 ADR 决策记录能省大量沟通。", "初版文档原则", "文档越少越好，代码本身就是最好的注释和规范。"),
        ("view_shift", "以前总喜欢一口气开五个并行需求同时写，现在坚定一次只推进一个可验收结果。", "旧开发节奏记录", "多开几个分支并行开发能最大化时间利用率。"),
        ("view_shift", "过去觉得小模型 0.6B 能力太弱用处不大，现在发现做零输出概率门控简直恰到好处。", "早期小模型评价", "1B 以下的小模型智商不够，在真实产品里几乎没有实用价值。"),
        ("view_shift", "以前排障喜欢凭直觉猜瓶颈改代码，现在养成先抓 Profiler 火焰图拿证据再动手的习惯。", "旧性能调优习惯", "凭经验直接改并发数和缓存大小，不用费事搭火焰图抓包工具。"),
        ("view_shift", "早先认为默认开启最深思考模式质量最高，现在明白按复杂度动态分级路由才兼顾体验与深度。", "旧推理参数习惯", "所有请求一律把思考强度拉满，避免模型偷懒。"),
        # archived_attempt (16)
        ("archived_attempt", "考虑要不要直接对 35B 主模型做全量 LoRA 微调来适配个人偏好。", "已归档尝试：直训大模型 LoRA", "曾尝试直接微调大主模型，显存吃紧且破坏 JSON Schema 稳定性，已归档放弃。"),
        ("archived_attempt", "讨论是否把独立 Milvus 向量数据库打包进桌面端安装包。", "已归档尝试：内置重型向量库", "此前测试打包独立向量库服务，安装包超 1GB 且常驻内存过高，最终放弃。"),
        ("archived_attempt", "设想在画布每个节点卡片上叠加多层毛玻璃模糊滤镜。", "已归档尝试：多层 backdrop-filter", "实测缩放 30 个节点时帧率骤降至 18fps，该视觉方案已归档废弃。"),
        ("archived_attempt", "考虑让决策网关直接开启思维链推理输出文字再正则提取答案。", "已归档尝试：网关输出文本解释", "此前让 0.6B 输出自然语言再解析，延迟飙到 400ms 以上，已改用零输出 /v1/decisions。"),
        ("archived_attempt", "讨论是否用浏览器自动化脚本强行绕过登录做数据同步。", "已归档尝试：无契约抓取同步", "旧脚本维护脆弱且破坏鉴权边界，已彻底废弃并改为正规同步协议。"),
        ("archived_attempt", "考虑把旁路 RAG 召回的五篇历史日记直接塞进主模型系统提示词。", "已归档尝试：旁路无条件拼接主 Prompt", "曾把未确认检索结果直接拼进主 Prompt，导致 RadixAttention 缓存全失效且污染思考，已废弃。"),
        ("archived_attempt", "设想在 12GB 显卡上直接无量化加载 FP16 14B 模型加 0.6B。", "已归档尝试：12GB 加载 FP16 14B", "实测加载即触发 CUDA OOM，该配置已归档并改为 4B-FP8 轻量档。"),
        ("archived_attempt", "考虑用轮询睡眠脚本替代系统任务事件流监听后台提取状态。", "已归档尝试：高频轮询替代 SSE", "每秒轮询接口造成大量无效 SQLite 读锁，已废弃并升级为 SSE 事件总线。"),
        ("archived_attempt", "讨论是否直接修改已发布的旧数据库迁移脚本来加新列。", "已归档尝试：原地改写历史迁移", "曾原地改旧迁移导致老库升级失败，已确立严禁修改历史迁移红线。"),
        ("archived_attempt", "设想把微调脚本硬编码依赖 peft 和 bitsandbytes 第三方包。", "已归档尝试：强依赖 peft/bnb", "在离线 ROCm 和新版 PyTorch 环境频繁编不过，已归档改为纯 PyTorch 内置 LoRA。"),
        ("archived_attempt", "考虑在用户每敲一个字后 200ms 就立刻调用主模型重绘整张图谱。", "已归档尝试：超短防抖全量重绘", "实测半句残片反复抢跑出废卡且界面狂闪，已归档改为门控过滤加增量合流。"),
        ("archived_attempt", "讨论是否把本机绝对权重路径直接存进 SQLite 备份包方便跨机恢复。", "已归档尝试：备份包写入绝对路径", "跨机器恢复时路径全部失效且暴露用户名，已归档改为运行日志外置。"),
        ("archived_attempt", "设想把所有历史日记正文拼接进单条训练 state 里喂给 0.6B。", "已归档尝试：超长正文塞入 state", "远超 2048 字节候选路径上限导致训练截断，已归档改为预算裁剪摘要。"),
        ("archived_attempt", "考虑在 WSL2 内直接用后台 tmux 不附着宿主进程常驻跑模型。", "已归档尝试：纯 WSL 后台 tmux 常驻", "Windows 空闲回收机制几分钟后自动杀掉 WSL，已改用 WMI 持久化进程。"),
        ("archived_attempt", "讨论是否把 Qwen4 思考强度默认设为 medium 档作为折中。", "已归档尝试：传入 medium 档位", "实测 Qwen4 仅支持 off/low/high/xhigh，传 medium 会报参数非法，已废除。"),
        ("archived_attempt", "设想通过放宽测试断言阈值来让离线回归套件快速变绿。", "已归档尝试：放宽验收门槛", "掩盖真实回归风险违背工程守则，已明确禁止并回退。"),
    ]
    for i, (tag, query, title, snippet) in enumerate(sidecar_pos, start=1):
        cid = f"anchor-rag-pos-{i:02d}"
        q_rel = build_agentjev_sidecar_rel_question(title, snippet)
        q_tag = build_agentjev_sidecar_tag_question(title)
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-spos-{i:02d}",
                workflow="sidecar_rag",
                state={
                    "task": "sidecar_rag",
                    "query": query,
                    "candidate": {"ref_id": f"anchor_ref_{i:02d}", "title": title, "snippet": snippet},
                },
                questions={"rel": q_rel, "tag": q_tag},
                gold={
                    "rel": {"answer": True, "probabilities": {"false": 0.06, "true": 0.94}},
                    "tag": {"answer": tag, "probabilities": _make_choice_probs(tag_keys, tag, 0.88)},
                },
            )
        )

    # 2B) sidecar_rag 困难负样本 (24 条: 含部分共同关键词但语义无关 -> rel=false)
    sidecar_neg: list[tuple[str, str, str]] = [
        ("调试 SGLang 显存静态分配比例防止推理 OOM。", "笔记本内存条选购记录", "给家里旧笔记本加装 16GB 内存条用来看高清电影和修图。"),
        ("排查本地环回请求被 SOCKS 代理拦截的报错。", "家装全屋代理品牌对比", "对比了两家瓷砖区域总代理的客厅地砖报价和送货周期。"),
        ("优化 SQLite 备份恢复与迁移版本号兼容。", "相册云端备份清理", "把手机里去年旅游拍的重复照片从云端备份里删掉了三百张。"),
        ("评估 0.6B 决策网关的温度校准与软交叉熵损失。", "烘焙烤箱温度校准笔记", "家用烤箱实测偏高 15 度，烤戚风蛋糕需要调低到 145 度。"),
        ("设计 React Flow 画布 60fps 阻尼平滑位移。", "自行车变速器阻尼保养", "周末给山地车后拨链器上了润滑油，换挡顺滑很多。"),
        ("对比 INT4 AWQ 与 FP8 量化在 RDNA3 上的吞吐。", "量化健身饮食记录", "本周严格量化记录每日蛋白质和碳水克数，体脂略有下降。"),
        ("规划 Colab A100 三场短专场云端演练预算。", "周末露营装备预算清单", "帐篷、睡袋和卡式炉总预算控制在一千五百元以内。"),
        ("编写 PyTorch Profiler 火焰图 CPU 空泡分析器。", "厨房燃气灶火焰发黄排查", "清理了炉头火孔里的油垢后，火焰恢复正常蓝色。"),
        ("处理 Markdown 代码围栏与思考标签的 JSON 容错。", "阳台木质围栏防潮刷漆", "给阳台的防腐木围栏刷了第二遍清漆防雨淋。"),
        ("梳理开源基线 Tag v0.1.0 之后的增量 Commit 规范。", "吉他谱版本整理", "把练习用的指弹吉他谱按难度分了初阶和进阶两个文件夹。"),
        ("校验 Unicode code point 原文证据切片区间。", "厨房切片刀磨刀记录", "用一千目油石把切片刀重新开刃，切番茄顺手多了。"),
        ("验证外部 PDF 文献源节点不能污染个人数据集。", "小区水源滤芯更换提醒", "厨房净水器复合滤芯满一年，下周预约师傅上门更换。"),
        ("对比 EAGLE 投机解码不同草稿步数下的接受率。", "手绘建筑草稿本整理", "整理了去年去苏州园林写生画的十二张铅笔草稿。"),
        ("设计思考检查点分支树回退与旧分支折叠归档。", "冬装羽绒服真空压缩归档", "立春后把厚羽绒服洗净抽真空放进衣柜顶层。"),
        ("配置桌面端 Electron 沙箱与本地随机空闲端口。", "港口海鲜市场攻略", "周末去海边港口买活虾，下午四点渔船靠岸最新鲜。"),
        ("排查并发 XGrammar 语法状态机位掩码构造耗时。", "英语语法虚拟语气笔记", "复习了非真实条件句中过去完成时的倒装用法。"),
        ("制定 3:1 通用锚定集混训比例防止模型遗忘。", "咖啡豆拼配比例尝试", "尝试了深烘与浅烘豆三比一拼配手冲，风味更均衡。"),
        ("测试 /update_weights_from_disk 零停机热重载。", "冬季热水器恒温检修", "把燃气热水器水压阀调小后，洗澡水温不再忽冷忽热。"),
        ("优化双模型协同下的首节点首帧渲染延迟。", "投影仪客厅帧率设置", "看足球赛时打开电视的运动补偿模式，画面拖影少了不少。"),
        ("核对个人认知画像在长会话中的前缀缓存命中。", "客厅玄关挂画尺寸测量", "量了一下玄关墙面宽度，选 60x90 厘米的画框最合适。"),
        ("规划 90 秒黑客松路演实测演示脚本节奏。", "钢琴曲九十秒片段练习", "重点练熟副歌转调那四小节的左手伴奏节奏。"),
        ("校验批量审核时删废卡默认不参与一键全选。", "旧书架闲置书籍清理", "把三年没翻过的过期考试真题打包送去废品回收站。"),
        ("为本地向量模型下载脚本增加国内镜像回退。", "浴室防雾镜子选购", "对比了两款带背光和除雾功能的卫生间镜柜。"),
        ("分析多主题切换时新建独立根议题节点的触发条件。", "植物根系换盆修剪记录", "给绿萝换了透气陶盆，剪掉了底部发黑的老根。"),
    ]
    for i, (query, title, snippet) in enumerate(sidecar_neg, start=1):
        cid = f"anchor-rag-neg-{i:02d}"
        q_rel = build_agentjev_sidecar_rel_question(title, snippet)
        rows.append(
            _build_case(
                case_id=cid,
                group_id=f"anchor-grp-sneg-{i:02d}",
                workflow="sidecar_rag",
                state={
                    "task": "sidecar_rag",
                    "query": query,
                    "candidate": {"ref_id": f"anchor_neg_{i:02d}", "title": title, "snippet": snippet},
                },
                questions={"rel": q_rel},
                gold={"rel": {"answer": False, "probabilities": {"false": 0.92, "true": 0.08}}},
            )
        )

    # ==================================================================
    # 3. graph_choice (48 条: 多方案软概率权衡，覆盖 2/3/4 选项与 4 档置信度)
    # ==================================================================
    tiers = ("close_call", "slight", "clear", "decisive")
    choice_templates: list[tuple[str, list[str], list[tuple[str, str, list[str], list[str], int, int]], str]] = [
        (
            "本地 0.6B 决策网关微调路线",
            ["单卡显存有限", "需保留通用能力"],
            [
                ("opt_a", "内置纯 PyTorch LoRA 混训并热重载", ["零外部依赖", "热切换快"], ["需维护少量矩阵代码"], 2, 1),
                ("opt_b", "直接微调 35B 主生成模型", ["生成文案也可改"], ["显存爆表", "易破坏 JSON 合规"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "离线检索模块架构选型",
            ["零显存占用", "无外网可用"],
            [
                ("opt_a", "SQLite 词法 2-gram 加可选 CPU ONNX 融合", ["零依赖可降级", "单文件便携"], ["语义精度弱于大模型"], 2, 1),
                ("opt_b", "部署独立 GPU 向量数据库服务", ["召回维度高"], ["挤占显存", "运维复杂"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "SGLang 12GB 显存静态比例设置",
            ["需兼顾 Windows DWM 桌面", "同时跑双模型"],
            [
                ("opt_a", "主模型 0.62 加决策模型 0.15", ["实测稳态 10.75G 无 OOM"], ["并发缓存略保守"], 2, 1),
                ("opt_b", "主模型 0.72 加决策模型 0.18", ["KV Cache 更大"], ["极易触发显存 OOM"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "结构化 JSON 输出保障方案",
            ["流式首卡低延迟", "100% 合法率"],
            [
                ("opt_a", "XGrammar json_schema 强约束配合容错降级", ["合规率 100%", "支持不兼容端点降级"], ["需关注位掩码 CPU 开销"], 2, 1),
                ("opt_b", "仅靠提示词约束加正则修复", ["无需引擎支持"], ["长文本经常格式漂移"], 1, 2),
                ("opt_c", "等整段生成完再多轮重试修复", ["逻辑简单"], ["首卡延迟翻倍"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "云端 Colab 大显存演练策略",
            ["赛前预算控制在 150 CU 内"],
            [
                ("opt_a", "本地全绿后分 3 场短专场执行并缓存权重到 Drive", ["零空烧额度", "产物可复现"], ["需提前打磨本地脚本"], 2, 1),
                ("opt_b", "长期挂载 A100 在线边改代码边调参", ["交互直接"], ["空闲计费极快烧光额度"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "思考画布 60fps 节点位移动效",
            ["不能与画布缩放矩阵冲突"],
            [
                ("opt_a", "外框走 rAF 阻尼插值、内部微动效走 Motion v12", ["缩放丝滑不抖动", "尊重减弱动效偏好"], ["需手写插值循环"], 2, 1),
                ("opt_b", "节点外框直接开启全量 layout 动画", ["代码最少"], ["画布缩放时严重错位掉帧"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "删废卡样本防误训策略",
            ["开发期使用 4B 轻量弱模型"],
            [
                ("opt_a", "30s 交互自抵消加抽屉默认不参与一键全选二选一", ["防止弱模型写差误伤网关"], ["审核多一次点击"], 2, 1),
                ("opt_b", "用户一删卡就直接入训 should_update=false", ["样本涨得快"], ["严重污染导致网关漏触发"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "数据库迁移与备份兼容方案",
            ["必须兼容历史 v2-v13 备份恢复"],
            [
                ("opt_a", "末尾单调追加新迁移并升级备份白名单版本", ["老库零破坏", "可逆可审计"], ["需补充版本恢复用例"], 2, 1),
                ("opt_b", "复用旧迁移文件原地修改建表语句", ["文件数少"], ["破坏既有安装库升级"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "跨机内网直连与系统代理兼容",
            ["宿主机常开 SOCKS 代理"],
            [
                ("opt_a", "本机与内网网段统一关闭 trust_env 直连", ["离线和代理环境零报错"], ["需统一收口 HTTP 客户端"], 2, 1),
                ("opt_b", "要求用户每次启动前手动关闭全局代理", ["无需改代码"], ["日常使用体验极差"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "热重载失败时的线上容错",
            ["严禁损坏 :30001 线上服务"],
            [
                ("opt_a", "双门禁加协议自检不通过即原子回退基线权重", ["线上零宕机", "错误可诊断"], ["增加约 2 秒自检耗时"], 2, 1),
                ("opt_b", "训练完直接覆盖原始权重目录", ["省去回退逻辑"], ["一旦退化无法恢复"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "工作日深度写作时段安排",
            ["上午精力最充沛", "下午会议多"],
            [
                ("opt_a", "上午前两小时封闭攻克核心方案设计", ["产出质量高", "少被打断"], ["延迟回复普通消息"], 2, 1),
                ("opt_b", "先清零所有杂事邮件再开始深度写作", ["收件箱清爽"], ["注意力碎片化"], 1, 2),
                ("opt_c", "等晚上加班再写核心文档", ["白天更自由"], ["熬夜损害次日状态"], 1, 2),
            ],
            "opt_a",
        ),
        (
            "团队技术方案评审方式",
            ["需沉淀长期架构依据"],
            [
                ("opt_a", "先写一页轻量 Spec 明确不变量与验证再编码", ["减少返工", "方便异步评审"], ["动笔多花半小时"], 2, 1),
                ("opt_b", "口头对齐后直接改代码边写边看", ["启动快"], ["容易破坏隐藏契约"], 1, 2),
            ],
            "opt_a",
        ),
    ]

    energies = ("专注", "平稳", "略感疲惫", "充沛")
    slot_ids = ("opt_a", "opt_b", "opt_c", "opt_d")
    for repeat_idx in range(4):
        tier = tiers[repeat_idx]
        energy = energies[repeat_idx]
        for base_idx, (goal, constraints, opt_defs, orig_selected_id) in enumerate(choice_templates, start=1):
            seq = repeat_idx * len(choice_templates) + base_idx
            cid = f"anchor-choice-{seq:02d}"
            # 按样本序号循环旋转选项位置并重排 opt_a/opt_b/opt_c，彻底消除首选项位置偏置
            k_opts = len(opt_defs)
            shift = (base_idx + repeat_idx) % k_opts
            rotated = opt_defs[shift:] + opt_defs[:shift]
            selected_id = slot_ids[0]
            opts_for_prob = []
            for pos_idx, (orig_oid, text, pros, cons, pc, cc) in enumerate(rotated):
                new_oid = slot_ids[pos_idx]
                if orig_oid == orig_selected_id:
                    selected_id = new_oid
                opts_for_prob.append(
                    {
                        "option_id": new_oid,
                        "text": text,
                        "pros_summary": pros,
                        "cons_summary": cons,
                        "pro_count": pc,
                        "con_count": cc,
                        "archived": (repeat_idx == 3 and orig_oid != orig_selected_id),
                    }
                )
            probs = compute_ibis_soft_probabilities(opts_for_prob, selected_id, confidence_tier=tier)
            state_obj = {
                "task": "predict_endorsed_action",
                "context": {
                    "energy": energy,
                    "goal": f"{goal}（场景档位：{tier}）",
                    "constraints": list(constraints),
                },
                "options": [
                    {
                        "option_id": o["option_id"],
                        "text": o["text"],
                        "pros_summary": o["pros_summary"],
                        "cons_summary": o["cons_summary"],
                    }
                    for o in opts_for_prob
                ],
            }
            questions = {
                GRAPH_CHOICE_QUESTION_ID: {
                    "type": "choice",
                    "instructions": GRAPH_CHOICE_INSTRUCTIONS,
                    "criteria": {o["option_id"]: o["text"] for o in opts_for_prob},
                }
            }
            gold = {GRAPH_CHOICE_QUESTION_ID: {"answer": selected_id, "probabilities": probs}}
            rows.append(
                _build_case(
                    case_id=cid,
                    # 同模板 4 档变体共享同一 group_id，严防同场景跨 anchor_train / anchor_dev 内部泄漏
                    group_id=f"anchor-grp-choice-tpl-{base_idx:02d}",
                    workflow="graph_choice",
                    state=state_obj,
                    questions=questions,
                    gold=gold,
                )
            )

    return rows


def validate_anchor_cases(rows: list[dict[str, str]]) -> dict[str, Any]:
    if len(rows) < 200:
        raise ValueError(f"锚定集条数不足 200，当前 {len(rows)}")
    seen_ids: set[str] = set()
    seen_groups: set[str] = set()
    seen_states: set[str] = set()
    wf_counts: Counter[str] = Counter()
    qtype_counts: Counter[str] = Counter()
    choice_answer_slots: Counter[str] = Counter()
    for row in rows:
        cid = row["id"]
        gid = row["group_id"]
        if cid in seen_ids:
            raise ValueError(f"重复 id: {cid}")
        seen_ids.add(cid)
        seen_groups.add(gid)
        state_obj = json.loads(row["state"])
        questions = json.loads(row["questions"])
        gold = json.loads(row["gold"])
        shash = hashlib.sha256(json.dumps(state_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if shash in seen_states:
            raise ValueError(f"重复 state: {cid}")
        seen_states.add(shash)
        validate_routing_question_and_gold(questions, gold, row_id=cid)
        if not routing_case_input_fits(state_obj, questions):
            raise ValueError(f"{cid} 超出 2048 字节上限")
        wf_counts[row["workflow"]] += 1
        if row["workflow"] == "graph_choice":
            ans = str(gold[GRAPH_CHOICE_QUESTION_ID]["answer"])
            choice_answer_slots[ans] += 1
        for q in questions.values():
            qtype_counts[q["type"]] += 1
    if len(seen_groups) < 180:
        raise ValueError(f"锚定集独立来源组数不足 180，当前 {len(seen_groups)}")
    if wf_counts["graph_choice"] > 0:
        top_slot_ratio = max(choice_answer_slots.values()) / wf_counts["graph_choice"]
        if top_slot_ratio > 0.60:
            raise ValueError(f"graph_choice 存在选项位置偏置：{dict(choice_answer_slots)}")
    return {
        "total_cases": len(rows),
        "unique_groups": len(seen_groups),
        "workflows": dict(wf_counts),
        "question_types": dict(qtype_counts),
        "choice_answer_slots": dict(choice_answer_slots),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="生成或校验通用认知网关锚定基线集")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    rows = build_anchor_cases()
    stats = validate_anchor_cases(rows)
    serialized = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)

    if args.check:
        if not args.output.is_file():
            raise SystemExit(f"缺少锚定基线集：{args.output}")
        if args.output.read_text(encoding="utf-8") != serialized:
            raise SystemExit(f"锚定基线集与生成器不一致：{args.output}")
        print(f"✓ 校验通过：{args.output} | {json.dumps(stats, ensure_ascii=False)}")
        return

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(serialized, encoding="utf-8")
    print(f"✓ 已生成锚定基线集：{args.output} | {json.dumps(stats, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
