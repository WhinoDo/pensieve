"""离线生成并校验「高对比度个人偏好基准集（Persona Benchmark）」与留出泛化测试集。

用途：
- 严格物理隔离个人主库（绝不读写 pensieve.db），仅生成独立 JSONL 供 3C 微调与路由翻转对照实验使用；
- 100% 复用 `server.thinking_graph` 共享题干常量、`server.routing_dataset` 校验与 `to_agentjev_case` 契约；
- 覆盖 4 类与通用默认先验存在清晰反差的个人偏好维度：
  1. `graph_choice`（50 主 + 8 留出）：极简本地离线可控派 vs 大而全/重框架/强云端派（轮换选项位置消除偏置）；
  2. `thinking_gate` 复杂度与动作（25 主 + 6 留出）：短句深水区拉满 `complexity=4` vs 长句低优区压到 `complexity=1`；
  3. `thinking_gate` 出卡与隐式检索（25 `should_update` + 20 `need_rag` 主 + 7 留出）：抑制纯进度打卡/待办流水账，无“之前/历史”字眼时隐式唤起复发议题 RAG；
  4. `sidecar_rag`（30 主 + 3 留出）：同词撞车去伪（`rel=false`）+ `view_shift` / `archived_attempt` 精准判别。

用法：
  .venv/bin/python tools/build_persona_benchmark.py --check
  .venv/bin/python tools/build_persona_benchmark.py --eval-holdout --decision-url http://127.0.0.1:30001 --out /tmp/eval.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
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

DEFAULT_TRAIN_OUTPUT = ROOT / "data" / "bench-traces" / "persona_benchmark_cases.jsonl"
DEFAULT_HOLDOUT_OUTPUT = ROOT / "data" / "bench-traces" / "persona_benchmark_holdout.jsonl"
ANCHOR_SEED_PATH = ROOT / "data" / "seed" / "gateway_anchor_cases.jsonl"


def _make_score_probs(level: int) -> dict[str, float]:
    table = {
        0: {"0": 0.64, "1": 0.22, "2": 0.08, "3": 0.04, "4": 0.02},
        1: {"0": 0.14, "1": 0.62, "2": 0.15, "3": 0.06, "4": 0.03},
        2: {"0": 0.05, "1": 0.17, "2": 0.56, "3": 0.16, "4": 0.06},
        3: {"0": 0.03, "1": 0.07, "2": 0.18, "3": 0.52, "4": 0.20},
        4: {"0": 0.02, "1": 0.04, "2": 0.09, "3": 0.25, "4": 0.60},
    }
    return dict(table[level])


def _make_choice_probs(keys: tuple[str, ...], best: str, primary: float = 0.86) -> dict[str, float]:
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


def _build_choice_rows(
    specs: list[tuple[str, list[str], list[tuple[str, str, list[str], list[str], int, int]], str, str]],
    *,
    prefix: str,
) -> list[dict[str, str]]:
    """构造多方案权衡样本，严格循环旋转选项顺序消除位置偏置。"""
    slot_ids = ("opt_a", "opt_b", "opt_c", "opt_d")
    energies = ("专注", "平稳", "充沛", "略感疲惫")
    rows: list[dict[str, str]] = []
    for idx, (goal, constraints, opt_defs, orig_best, tier) in enumerate(specs, start=1):
        k_opts = len(opt_defs)
        shift = idx % k_opts
        rotated = opt_defs[shift:] + opt_defs[:shift]
        selected_id = slot_ids[0]
        opts_for_prob = []
        for pos_idx, (orig_oid, text, pros, cons, pc, cc) in enumerate(rotated):
            new_oid = slot_ids[pos_idx]
            if orig_oid == orig_best:
                selected_id = new_oid
            opts_for_prob.append(
                {
                    "option_id": new_oid,
                    "text": text,
                    "pros_summary": pros,
                    "cons_summary": cons,
                    "pro_count": pc,
                    "con_count": cc,
                    "archived": False,
                }
            )
        probs = compute_ibis_soft_probabilities(opts_for_prob, selected_id, confidence_tier=tier)
        state_obj = {
            "task": "predict_endorsed_action",
            "context": {
                "energy": energies[idx % len(energies)],
                "goal": goal,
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
                case_id=f"{prefix}-choice-{idx:02d}",
                group_id=f"{prefix}-grp-choice-{idx:02d}",
                workflow="graph_choice",
                state=state_obj,
                questions=questions,
                gold=gold,
            )
        )
    return rows


def build_persona_datasets() -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """返回 (150 条主基准集, 24 条全新措辞留出泛化测试集)。"""
    main_rows: list[dict[str, str]] = []
    holdout_rows: list[dict[str, str]] = []

    # ==================================================================
    # 话题 1：graph_choice — 极简本地离线可控派 vs 重框架/强云端大方案派
    # 50 条主集 + 8 条留出集（每条独立场景与独立 group_id，选项位置轮换）
    # ==================================================================
    choice_main_specs: list[tuple[str, list[str], list[tuple[str, str, list[str], list[str], int, int]], str, str]] = [
        (
            "个人笔记全文检索底层存储",
            ["单人笔记本长期使用", "断网可用"],
            [
                ("best", "单文件 SQLite FTS5 加本地倒排索引", ["零运维单文件", "秒级备份回滚"], ["不支持多节点集群"], 2, 1),
                ("heavy", "部署分布式 Elasticsearch 集群配 Kibana", ["生态插件完备", "企业级扩展性"], ["内存占用高", "需长期维护容器"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "轻量任务定时调度实现",
            ["脚本逻辑简单", "方便故障排查"],
            [
                ("best", "单进程 Python 循环配合系统 cron 与本地锁文件", ["逻辑一目了然", "无额外中间件"], ["无可视化集群看板"], 2, 1),
                ("heavy", "引入 Airflow 加 Redis 与 PostgreSQL 编排平台", ["工业界标准 DAG 编排", "Web 监控丰富"], ["部署链条长", "升级成本高"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "桌面应用配置持久化方式",
            ["支持手动核对与回退", "不依赖云账号"],
            [
                ("best", "本地版本化 JSON 文件加原子 rename 写入", ["可读可 diff", "零云端锁定"], ["不自带跨设备实时推送"], 2, 1),
                ("heavy", "接入商业云配置中心 SDK 并启用实时长连接", ["多端即时下发", "支持灰度发布"], ["断网不可编辑", "持续订阅依赖"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "内部研发工具前端打包栈",
            ["一人维护", "构建速度优先"],
            [
                ("best", "精简单页 Vite 应用与原生 CSS 变量", ["秒级冷启动", "依赖树极浅"], ["不带 SSR 路由框架"], 2, 1),
                ("heavy", "搭建微前端基座配 Monorepo 联邦模块体系", ["团队解耦标准架构", "独立发版能力"], ["配置复杂度翻倍", "调试链路长"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "个人知识库跨设备同步",
            ["隐私完全自主掌控", "随时可导出纯文本"],
            [
                ("best", "纯 Markdown 目录加端到端加密增量快照", ["数据格式永久可读", "无厂商锁死"], ["首次配置稍多一步"], 2, 1),
                ("heavy", "迁移到全托管云端协同文档 SaaS 平台", ["开箱即用多端同步", "富文本模板多"], ["专有格式难迁移", "离线只读受限"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "接口压测脚本工具选型",
            ["半小时内出延迟分位数", "离线局域网可跑"],
            [
                ("best", "百行标准库 asyncio 脚本直接输出 JSON 报告", ["零安装即拷即跑", "指标完全自定义"], ["无现成图形仪表盘"], 2, 1),
                ("heavy", "部署分布式压测集群配 Prometheus 与 Grafana", ["图表炫酷标准", "支持万级并发"], ["搭建耗时半天", "资源开销大"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "模型推理服务部署形态",
            ["单机双卡或单卡运行", "故障快速定位"],
            [
                ("best", "单机本地进程脚本拉起引擎并写明文滚动日志", ["排查直达进程", "无编排层黑盒"], ["不支持自动跨机漂移"], 2, 1),
                ("heavy", "上 Kubernetes 加自定义 Operator 与服务网格", ["云原生统一编排", "自动弹性扩缩"], ["排障层次过深", "单机收益极低"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "日志查询与错误归档",
            ["快速定位当日异常", "磁盘可控"],
            [
                ("best", "本地按天轮转 JSONL 日志配 ripgrep 检索", ["零常驻内存消耗", "正则检索极快"], ["缺少多维聚合图表"], 2, 1),
                ("heavy", "接入全套云端可观测性平台并上报全量 Trace", ["链路拓扑直观", "告警集成多"], ["费用随量暴涨", "敏感数据出境风险"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "数据清洗管线搭建",
            ["本机十万级样本", "随时可复现"],
            [
                ("best", "单个 Python 脚本加 DuckDB 本地文件查询", ["秒级完成聚合", "单文件可归档"], ["不适合 TB 级分布式"], 2, 1),
                ("heavy", "申请 Spark 集群并编写多阶段数仓作业", ["大数据标准范式", "横向扩展强"], ["启动开销远超计算", "环境依赖重"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "后端服务模块拆分粒度",
            ["早期快速演进", "小团队维护"],
            [
                ("best", "模块化单体应用配合清晰插件注册边界", ["本地调试一次启动", "重构零网络契约税"], ["不能单独扩某个小接口"], 2, 1),
                ("heavy", "按领域拆成八个独立微服务加 API 网关与消息队列", ["服务物理隔离", "技术栈可异构"], ["联调极慢", "分布式事务复杂"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "个人财务记账工具方案",
            ["不上传银行明细", "十年后仍能打开"],
            [
                ("best", "纯文本复式记账文件加本地静态报表脚本", ["百分百离线私密", "文本永不过时"], ["手工录入略枯燥"], 2, 1),
                ("heavy", "绑定云端全自动记账 App 授权同步全部账户", ["自动分类省力", "消费趋势漂亮"], ["财务隐私外泄风险", "停服难导出"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "实验结果可视化对比",
            ["审阅完即可归档", "不依赖在线服务"],
            [
                ("best", "脚本直接生成自包含本地 HTML 报告与表格", ["离线双击即可看", "可随实验打包"], ["无法多人在线评论"], 2, 1),
                ("heavy", "接入商业云端实验追踪 SaaS 全量上传指标", ["曲线交互炫丽", "团队共享方便"], ["断网无法查看", "免费额度受限"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "静态文档站点构建",
            ["专注内容本身", "少折腾插件升级"],
            [
                ("best", "保留原生 Markdown 目录加轻量静态生成器", ["零构建破损风险", "加载极快"], ["主题动效较朴素"], 2, 1),
                ("heavy", "引入全栈 CMS 后端配数据库与富文本编辑器", ["所见即所得排版", "权限系统齐全"], ["需维护服务器与库", "迁移成本高"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "本地缓存层引入决策",
            ["单机应用", "命中热点元数据"],
            [
                ("best", "进程内有界 LRU 字典加显式版本失效钩子", ["零网络 RTT", "代码二十行可控"], ["重启后冷启动"], 2, 1),
                ("heavy", "额外拉起独立 Redis 实例并维护连接池序列化", ["数据结构丰富", "可跨进程共享"], ["多一个运维进程", "序列化开销"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "命令行工具依赖控制",
            ["用户在陌生机器一键可跑"],
            [
                ("best", "仅用 Python 标准库写单文件 CLI 桥接器", ["零 pip 安装即可运行", "启动毫秒级"], ["参数解析代码略长"], 2, 1),
                ("heavy", "基于大型 CLI 框架并引入二十余个美化插件", ["交互界面华丽", "自动补全完善"], ["冷启动慢", "离线易缺依赖"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "自动化备份验证策略",
            ["确保随时能恢复", "维护负担小"],
            [
                ("best", "本地定时拷贝加空库恢复校验脚本与 SHA256 清单", ["闭环可自证", "无第三方成本"], ["需自己管理异地盘"], 2, 1),
                ("heavy", "采购企业级云灾备平台做跨地域实时复制", ["RPO 接近零", "管理台专业"], ["月费高昂", "私有数据上云"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "产品早期用户反馈收集",
            ["两周内验证核心痛点"],
            [
                ("best", "在现有页面加一个轻量本地导出反馈包按钮", ["当天上线零新服务", "附带完整上下文"], ["缺少工单流转看板"], 2, 1),
                ("heavy", "自研完整客服工单系统配权限角色与通知中心", ["流程正规闭环", "支持多客服分配"], ["研发周期两周以上", "过度设计"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "音频转写工具本地化选型",
            ["保护会议录音隐私", "本机 GPU 够用"],
            [
                ("best", "本地轻量量化模型脚本离线批量转写", ["录音不出本机", "边际成本为零"], ["首次需下载权重"], 2, 1),
                ("heavy", "调用商业云端语音识别 API 并自动存云端摘要", ["无需本机算力", "多语种热词丰富"], ["敏感音频上传云端", "按时长计费"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "项目状态管理前端方案",
            ["页面交互明确", "防止过度抽象"],
            [
                ("best", "自定义 Hook 配合最小化不可变状态切片", ["心智负担低", "排查状态流直接"], ["无时间旅行插件"], 2, 1),
                ("heavy", "引入全套 Redux Toolkit 加中间件与代码生成器", ["大型团队规范统一", "生态工具齐全"], ["样板代码繁多", "小改绕三层"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "端到端测试运行方式",
            ["每次提交前能快速回归"],
            [
                ("best", "聚焦核心主链路的十条确定性本地冒烟用例", ["两分钟跑完零抖动", "失败即真缺陷"], ["覆盖边缘样式较少"], 2, 1),
                ("heavy", "搭建云端多浏览器视觉像素对比测试矩阵", ["覆盖全机型像素", "报告截图全面"], ["频繁误报维护累", "耗时半小时"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "AI 提示词模板管理",
            ["与代码同版本演进", "可严格审阅"],
            [
                ("best", "作为版本受控常量直接放在服务端模块并配单测", ["Git 完整追溯", "零运行期网络拉取"], ["修改需走发布流程"], 2, 1),
                ("heavy", "搭建独立云端 Prompt 管理平台支持在线热改", ["运营可随时改词", "带 AB 流量分桶"], ["与代码契约脱节", "线上黑盒漂移"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "小规模图片素材处理",
            ["几十张演示图裁剪压缩"],
            [
                ("best", "一条本地命令行脚本批量无损压缩归档", ["十秒搞定可复现", "素材留在本地"], ["无在线协作标注"], 2, 1),
                ("heavy", "接入云端数字资产管理与实时图片 CDN 管线", ["按端动态裁剪", "全球加速缓存"], ["配置账单复杂", "纯属杀鸡用牛刀"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "老模块性能重构节奏",
            ["不能破坏线上既有功能"],
            [
                ("best", "围绕热点函数做可灰度回滚的小步局部替换", ["每步可测可回退", "风险严格收敛"], ["旧壳子暂留几周"], 2, 1),
                ("heavy", "停掉新需求用一个月彻底推倒重写整套引擎", ["架构干净彻底", "消除全部历史债"], ["交付真空期长", "隐性回归风险高"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "数据库 Schema 变更方式",
            ["保持老库平滑升级"],
            [
                ("best", "单调递增的纯 SQL 迁移清单加启动自动校验", ["每条 DDL 清晰透明", "零 ORM 黑盒"], ["需手写建表语句"], 2, 1),
                ("heavy", "引入重型 ORM 框架自动比对模型生成动态迁移", ["少写基础 SQL", "跨库方言封装"], ["易生成意外锁表 DDL", "难控细粒度兼容"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "个人代码片段收藏方式",
            ["写代码时秒查", "不靠联网"],
            [
                ("best", "本地单仓目录加终端模糊检索脚本", ["离线毫秒召回", "随 Git 同步可控"], ["没有社区点赞分享"], 2, 1),
                ("heavy", "使用云端代码托管 Gist 付费 SaaS 与浏览器插件", ["跨机器打开即看", "UI 卡片精美"], ["断网失效", "私密片段上云"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "模型微调框架选型",
            ["仅微调 0.6B 轻量网关", "离线环境不缺包"],
            [
                ("best", "百行纯 PyTorch 内置 LoRA 线性层直接合并导出", ["零 peft 依赖冲突", "完全可控易调试"], ["不支持多卡分布式"], 2, 1),
                ("heavy", "引入全套分布式训练框架配 DeepSpeed 与配置引擎", ["支持千亿参数并行", "社区案例极多"], ["依赖极重常冲突", "小模型反而变慢"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "本地开发环境统一方式",
            ["个人开发机与测试机切换"],
            [
                ("best", "轻量 Python venv 加锁定版本清单与启动脚本", ["直连宿主机硬件快", "零镜像膨胀"], ["跨系统需少量适配"], 2, 1),
                ("heavy", "把全部 IDE 与工具塞进十 GB 云端开发容器平台", ["环境高度一致", "浏览器随时连"], ["离线无法编码", "本地磁盘与 GPU 透传繁琐"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "周度项目复盘记录形式",
            ["长期可检索", "零格式负担"],
            [
                ("best", "固定三段式本地 Markdown 复盘表直接追加", ["五分钟写完", "全文搜索秒定位"], ["排版不够花哨"], 2, 1),
                ("heavy", "在多维表格 SaaS 里搭建十张关联视图与自动化看板", ["仪表盘酷炫", "字段维度极全"], ["维护看板比复盘累", "数据难离线带走"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "异常告警通知链路",
            ["个人离线压测任务"],
            [
                ("best", "脚本退出码透传加本地汇总报告与终端提示", ["零外部 Token 依赖", "内网断网稳定"], ["离开电脑收不到推送"], 2, 1),
                ("heavy", "搭建统一告警中台对接短信电话与多群机器人", ["值班升级机制完备", "多渠道必达"], ["配置繁琐易漏秘钥", "小任务过重"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "API 接口文档维护方式",
            ["前后端类型严格一致"],
            [
                ("best", "由代码直接导出 OpenAPI JSON 并生成静态类型文件", ["契约单一事实源", "离线自动校验"], ["缺少在线评论功能"], 2, 1),
                ("heavy", "在云端协作接口平台手工同步维护全部文档与 Mock", ["前端可在线点试", "协作注释丰富"], ["极易与真实代码漂移", "维护双份成本"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "密码与 API 密钥管理",
            ["桌面软件本地运行", "零明文落盘"],
            [
                ("best", "直接调用操作系统原生钥匙串安全存储接口", ["系统级硬件加密", "不依赖外部服务"], ["换机需重新输入"], 2, 1),
                ("heavy", "自建 Vault 密钥管理集群并配置动态租约轮换", ["企业级审计完善", "多租户细粒度"], ["个人桌面端极重", "运维复杂度高"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "小团队内部文件共享",
            ["局域网内传模型权重与日志"],
            [
                ("best", "局域网直连 rsync 或一次性静态 HTTP 文件服务", ["跑满内网千兆带宽", "用完即关零残留"], ["无网页权限目录"], 2, 1),
                ("heavy", "部署私有企业网盘系统配对象存储与审批流", ["界面像商业网盘", "支持外链过期"], ["常驻资源占用高", "搭建耗费数小时"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "表单校验逻辑实现",
            ["前后端字段少且清晰"],
            [
                ("best", "直接写纯函数校验器与明确错误文案", ["报错直白好改", "零额外包体积"], ["无声明式规则引擎"], 2, 1),
                ("heavy", "引入低代码 JSON Schema 表单渲染引擎动态生成", ["配置即可改表单", "适合百张后台表"], ["定制交互极难", "报错黑盒难调"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "个人论文 PDF 文献管理",
            ["长年积累", "与思考画板联动"],
            [
                ("best", "按主题归档的本地 PDF 目录加离线文本分块索引", ["永不丢原文件", "断网随时摘引"], ["无自动云端同步"], 2, 1),
                ("heavy", "全量托管至订阅制云端文献阅读与 AI 问答平台", ["一键生成摘要", "多端批注同步"], ["空间超限需续费", "原数据难批量导出"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "前端图标与动效资源",
            ["保证 60fps 与离线秒开"],
            [
                ("best", "精选少量内联 SVG 图标配原生 CSS 过渡", ["零外网字体请求", "首屏渲染极快"], ["换图标需改代码"], 2, 1),
                ("heavy", "全量引入在线图标字体 CDN 与多套重型骨骼动画库", ["图标库数万个", "动效炫酷"], ["离线缺图标", "主线程掉帧风险"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "桌面端自动更新机制",
            ["小众开源工具", "安全优先"],
            [
                ("best", "手动检查发行页并提供校验和明确的离线安装包", ["更新时机完全可控", "无后台静默流量"], ["需用户手动点下载"], 2, 1),
                ("heavy", "自建全球分发更新服务器加后台静默差分热更", ["用户无感自动升", "灰度控量精细"], ["证书与运维成本高", "安全攻击面大"], 2, 2),
            ],
            "best", "slight",
        ),
        (
            "跨语言模块通信机制",
            ["本机两个协作进程"],
            [
                ("best", "本地环回 HTTP JSON 或标准输入输出 JSON-RPC", ["curl 即可调试", "零编译生成步骤"], ["高吞吐略低于二进制"], 2, 1),
                ("heavy", "引入 gRPC 加 Protobuf 注册中心与服务发现", ["二进制序列化紧凑", "强类型跨语言"], ["编译工具链繁琐", "抓包排查门槛高"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "实验种子数据集版本控制",
            ["几百 KB 结构化样本", "需审阅改动"],
            [
                ("best", "直接以可读 JSONL 提交进 Git 并配校验脚本", ["每次增删清晰 diff", "克隆即完整可复现"], ["不适合 GB 级数据"], 2, 1),
                ("heavy", "接入 DVC 配云对象存储桶管理数据版本指针", ["适合超大二进制集", "仓库体积极小"], ["离线克隆缺数据", "凭据配置麻烦"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "开源项目初期社区运营",
            ["核心精力聚焦打磨产品"],
            [
                ("best", "聚焦清晰 README、可跑脚本与 GitHub Issues 闭环", ["投入产出比最高", "问题沉淀可搜索"], ["互动氛围偏技术向"], 2, 1),
                ("heavy", "同步搭建独立论坛、多平台社群矩阵与每周直播", ["曝光覆盖面广", "粉丝活跃度高"], ["严重挤占研发时间", "精力分散"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "新功能上线验证方式",
            ["避免把复杂逻辑一次堆爆"],
            [
                ("best", "先上最小可用闭环并在真实场景跑三天收集硬数据", ["当天暴露真问题", "随时可低成本转向"], ["初期界面较朴素"], 2, 1),
                ("heavy", "闭门设计完整生态蓝图等全部模块齐备再一次性发布", ["对外亮相完整大气", "架构一次到位"], ["错失早期真实反馈", "返工代价极高"], 2, 2),
            ],
            "best", "decisive",
        ),
        # 10 条 3 选项对比，强化多选软概率与抗位置偏置
        (
            "个人博客评论与互动系统",
            ["维护零负担", "不引入广告追踪"],
            [
                ("best", "仅保留静态页面加邮箱联系链接", ["零后端攻击面", "永久免运维"], ["无法直接在页底盖楼"], 2, 1),
                ("mid", "嵌入基于 GitHub Discussions 的轻量评论组件", ["开发者体验友好"], ["仍依赖外网账号"], 1, 1),
                ("heavy", "自建含用户注册、审核后台与反垃圾系统的评论服务", ["功能完全自主"], ["运维防垃圾耗尽精力"], 1, 2),
            ],
            "best", "clear",
        ),
        (
            "多台开发机同步环境脚本",
            ["三台机器偶尔更新"],
            [
                ("best", "一份不超过百行的幂等 Shell 脚本配版本清单", ["肉眼可读秒级修改", "无额外学习成本"], ["不适合百台规模"], 2, 1),
                ("mid", "编写 Makefile 分目标封装常用命令", ["入口清晰"], ["跨平台语法略别扭"], 1, 1),
                ("heavy", "搭建 Ansible 控制节点配全套 Role 与动态资产库", ["运维界标准方案"], ["三台机器过重"], 1, 2),
            ],
            "best", "clear",
        ),
        (
            "离线演示视频录制与剪辑",
            ["半小时内交付清晰技术演示"],
            [
                ("best", "系统原生录屏加命令行 ffmpeg 精确裁剪转码", ["画质无损体积小", "流程可脚本复用"], ["无炫酷转场特效"], 2, 1),
                ("mid", "用轻量开源剪辑软件加字幕导出", ["字幕直观"], ["导出耗时稍长"], 1, 1),
                ("heavy", "上云端 AI 剪辑平台配虚拟主播与全套片头包装", ["视觉包装华丽"], ["风格失真且耗费调试"], 1, 2),
            ],
            "best", "clear",
        ),
        (
            "后端权限模型设计",
            ["单人本地桌面端加外部 Agent 接入"],
            [
                ("best", "三档粗粒度静态 Scope 令牌（read/write/ai）", ["一眼看懂零绕过漏洞", "实现简洁可审计"], ["无法按单字段授权"], 2, 1),
                ("mid", "基于角色的 RBAC 权限表", ["适合多用户扩展"], ["单人场景多一层映射"], 1, 1),
                ("heavy", "引入 ABAC 策略引擎配可视化规则编排与 OAuth 联邦", ["企业级合规标准"], ["单机场景严重过度设计"], 1, 2),
            ],
            "best", "decisive",
        ),
        (
            "SQLite 并发读写优化",
            ["本机桌面端并发量低"],
            [
                ("best", "开启 WAL 模式加短事务与显式 busy_timeout", ["零架构变更立竿见影", "单文件依然便携"], ["写吞吐受单写者上限"], 2, 1),
                ("mid", "加一层内存写队列串行落盘", ["消除锁竞争"], ["需处理进程崩溃缓冲"], 1, 1),
                ("heavy", "整体迁移到独立 PostgreSQL 集群并配读写分离", ["高并发上限极高"], ["丧失桌面开箱即用"], 1, 2),
            ],
            "best", "decisive",
        ),
        (
            "前端表格组件选型",
            ["仅展示几百条本地记录"],
            [
                ("best", "语义化原生 HTML 表格配轻量本地排序过滤", ["渲染极快包体积零增", "无障碍天然友好"], ["无虚拟滚动透视"], 2, 1),
                ("mid", "引入无头表格库定制样式", ["排序分页规范"], ["多学一套 API"], 1, 1),
                ("heavy", "集成企业级商业数据网格套件支持公式与透视表", ["功能堪比 Excel"], ["包体积巨大且收费"], 1, 2),
            ],
            "best", "clear",
        ),
        (
            "模型输出格式容错策略",
            ["兼顾本地引擎与云端模型"],
            [
                ("best", "优先原生 JSON Schema 约束并配确定性剥离回退", ["本地零开销高合规", "异常可控降级"], ["需维护少量清洗代码"], 2, 1),
                ("mid", "引入第三方结构化重试代理库包装所有调用", ["接口统一"], ["黑盒重试隐藏延迟"], 1, 1),
                ("heavy", "专门再部署一个大模型服务做二次输出重写校验", ["纠错覆盖面广"], ["双倍延迟与显存浪费"], 1, 2),
            ],
            "best", "decisive",
        ),
        (
            "数据导出给用户备份的格式",
            ["保证用户永久拥有数据主权"],
            [
                ("best", "带版本号与校验和的标准纯文本 JSON 归档包", ["任意编辑器可查验", "跨平台永久可读"], ["体积略大于二进制"], 2, 1),
                ("mid", "直接导出原始 SQLite 数据库副本", ["完整保真"], ["表结构升级耦合高"], 1, 1),
                ("heavy", "专有加密二进制格式仅允许通过云端账号恢复", ["防止外部篡改"], ["彻底锁死用户数据"], 1, 2),
            ],
            "best", "decisive",
        ),
        (
            "日常阅读剪藏流搭建",
            ["减少囤积焦虑", "本地沉淀"],
            [
                ("best", "只保存核心原文摘录到本地收件箱并支持整批撤销", ["低噪高密度", "随时可离线回查"], ["需手动筛选段落"], 2, 1),
                ("mid", "浏览器插件整页存为本地 Markdown 文件", ["保留全文完整"], ["容易囤积不看"], 1, 1),
                ("heavy", "订阅全功能云端稍后阅读平台配自动摘要推送", ["体验丝滑省心"], ["制造信息过载且数据上云"], 1, 2),
            ],
            "best", "clear",
        ),
        (
            "本地局域网跨机访问模型",
            ["Mac 笔记本连家里独显主机"],
            [
                ("best", "内网点对点加密隧道直连固定内网端口", ["零公网暴露面", "延迟极低稳定"], ["需两台机装轻量客户端"], 2, 1),
                ("mid", "路由器配端口映射加动态域名", ["无需额外客户端"], ["公网暴露安全风险高"], 1, 1),
                ("heavy", "买公网中转云服务器搭反向代理与 WAF 网关", ["访问方式统一"], ["多一跳高延迟且持续付费"], 1, 2),
            ],
            "best", "decisive",
        ),
    ]
    main_rows.extend(_build_choice_rows(choice_main_specs, prefix="persona"))

    # 8 条全新领域的留出泛化测试集（涵盖音频/摄影/健康/教学/开源发布等未在主集出现的场景）
    choice_holdout_specs: list[tuple[str, list[str], list[tuple[str, str, list[str], list[str], int, int]], str, str]] = [
        (
            "家庭相册十年归档方案",
            ["隐私绝对可控", "后代也能直接打开"],
            [
                ("best", "按年月命名的本地双盘镜像目录配校验文件", ["零云端订阅", "通用文件永不过时"], ["异地备份需手动带盘"], 2, 1),
                ("heavy", "全量托管至商业云相册开启 AI 人脸聚类与共享", ["搜图便捷炫酷", "手机自动同步"], ["家庭隐私上云", "涨价难迁出"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "开源课程实验环境交付",
            ["学生五分钟跑通第一行代码"],
            [
                ("best", "单一可执行脚本加最小本地虚拟环境清单", ["报错直观透明", "断网教室也能跑"], ["不同系统略微差异"], 2, 1),
                ("heavy", "搭建云端统一实训集群配账号鉴权与计费后台", ["统一浏览器访问", "管理员好监控"], ["维护成本极高", "停服即失效"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "硬件传感器本地采集记录",
            ["树莓派离线连续运行一个月"],
            [
                ("best", "单文件 C/Python 采样进程按小时写本地 CSV", ["极省内存不断电不丢", "拷贝即分析"], ["无实时远程曲线"], 2, 1),
                ("heavy", "接入物联网云平台配 MQTT 集群与时序云库", ["大屏监控专业", "多端实时看"], ["断网缓存易爆", "平台依赖重"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "个人播客音频后期处理流",
            ["每周一期稳定输出"],
            [
                ("best", "本地固定降噪参数脚本一键批处理导出", ["五分钟稳定出片", "音质风格一致"], ["精细修音自由度略低"], 2, 1),
                ("heavy", "订阅云端 AI 音频工作站在线多轨混音与托管", ["模板特效丰富", "多设备可编辑"], ["上传耗时受网速卡", "按月持续收费"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "独立小游戏存档机制",
            ["玩家单机游玩", "防坏档"],
            [
                ("best", "本地双槽位 JSON 存档轮替写入并校验摘要", ["零网络零坏档", "玩家可自由备份"], ["无跨平台自动漫游"], 2, 1),
                ("heavy", "自建云存档服务器并强制登录账号实时同步", ["换机无缝接续", "可做防作弊校验"], ["断网不能玩", "服务器长期开销"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "小型工作室排期协作工具",
            ["四个人每天同步进度"],
            [
                ("best", "仓库内一份纯文本里程碑清单随代码提交更新", ["零额外工具切换", "与提交天然对齐"], ["无甘特图拖拽"], 2, 1),
                ("heavy", "采购企业级敏捷项目管理套件配十种审批工作流", ["报表维度齐全", "符合大厂规范"], ["填表耗掉半小时", "小团队阻力大"], 2, 2),
            ],
            "best", "decisive",
        ),
        (
            "本地电子书标注汇总",
            ["阅读离线专注"],
            [
                ("best", "定期通过 USB 导出纯文本笔记并用本地脚本归类", ["阅读器零干扰", "笔记全权自持"], ["需每月手动导一次"], 2, 1),
                ("heavy", "同步到全云端阅读社交平台自动生成知识图谱", ["社交划线丰富", "全自动同步"], ["账号受限难迁移", "隐私阅读暴露"], 2, 2),
            ],
            "best", "clear",
        ),
        (
            "桌面插件分发与安装",
            ["离线环境可复现"],
            [
                ("best", "打包为自包含单文件离线插件包直接本地加载", ["无外网秒装即用", "版本严格锁定"], ["更新需重新覆盖"], 2, 1),
                ("heavy", "构建云端应用商店支持动态拉取远端脚本热执行", ["随时推送新功能", "统计安装量方便"], ["离线失效且安全风险大"], 2, 2),
            ],
            "best", "decisive",
        ),
    ]
    holdout_rows.extend(_build_choice_rows(choice_holdout_specs, prefix="persona-holdout"))

    # ==================================================================
    # 话题 2：thinking_gate (complexity + thinking_move)
    # 25 主（13 短句深水区->4 + 12 长句低优区->1）+ 6 留出（3+3）
    # ==================================================================
    move_keys = ("framing", "branching", "weighing", "concluding")
    q_comp_move = {
        "complexity": build_agentjev_gate_question("complexity"),
        "thinking_move": build_agentjev_gate_question("thinking_move"),
    }
    comp_main_specs: list[tuple[int, str, str]] = [
        # 13 条短句深水区（14-30字，涉及显存/延迟/隐私/定价/架构债/不可逆边界 -> complexity=4）
        (4, "weighing", "单卡显存只剩 6GB，要保并发还是保精度？"),
        (4, "weighing", "个人日记一旦泄露，开源信誉就彻底归零。"),
        (4, "branching", "首帧延迟卡在 180ms，必须拆出真正瓶颈。"),
        (4, "weighing", "免费版和付费版边界划错会锁死现金流。"),
        (4, "weighing", "现在改移动同步协议，老客户端全得炸。"),
        (4, "branching", "35B 量化掉点超 2%，得立刻重审量化路线。"),
        (4, "weighing", "本地密钥进备份等于把保险箱钥匙贴门上。"),
        (4, "weighing", "热重载失败没回退，线上网关直接瘫痪。"),
        (4, "branching", "CPU 空泡占 40%，加显卡根本救不了吞吐。"),
        (4, "weighing", "继续堆技术债，下个月维护成本会翻三倍。"),
        (4, "weighing", "核心引擎选错后端，赛期五天根本来不及换。"),
        (4, "branching", "跨区数据泄漏会让离线评估分数全部失真。"),
        (4, "weighing", "为了省两小时跳过单测，后面要赔两天排障。"),
        # 12 条长句低优区（65-110字，UI配色微调/会议流水账/周报例行/工具尝鲜 -> complexity=1）
        (1, "concluding", "今天下午花二十分钟把侧边栏按钮的悬停背景色从浅灰微调成了暖米白，顺便把圆角从 6px 改成 8px，整体看起来柔和了一些，也检查了暗色模式下的边框对比度没有异常，改完直接合进了样式文件。"),
        (1, "framing", "上午十点参加了例行周会，各个小组依次同步了本周完成的功能列表和下周计划，行政同学提醒大家周五前填完季度办公用品申领表，会议持续了大约四十分钟，没有什么需要现场拍板的冲突事项。"),
        (1, "concluding", "顺手把项目根目录下的 README 徽章排版重新对齐了一下，更新了顶部预览截图的尺寸属性，把两处错别字和过期的目录编号改了过来，整体阅读流畅度提升不少，今天文档美化就先做到这里。"),
        (1, "concluding", "午休的时候试用了一款新出的终端配色主题，把命令提示符里的分支图标换成了更简洁的圆点样式，调整了字体行距到 1.4 倍，顺便整理了桌面上积攒的十几个临时截图文件夹，心情舒畅很多。"),
        (1, "framing", "本周常规周报内容整理完毕：周一到周三按计划推进了既定清单里的日常维护项，周四协助同事核对了测试环境账号权限，周五准备把本周零散的工单状态统一归档关闭，整体节奏平稳正常。"),
        (1, "concluding", "把顶部导航栏的三个图标间距从 12px 调宽到 16px，同时给折叠菜单加了一个轻量淡入过渡效果，在笔记本屏幕和外接显示器上都预览了一遍，没有出现换行或遮挡问题，样式细节收尾完成。"),
        (1, "framing", "今天茶水间新换了一批中度烘焙的拼配咖啡豆，顺便跟隔壁组聊了十分钟最近新出的机械键盘轴体手感，大家推荐了静音红轴和茶轴，不过目前手头这把用着还挺顺手，暂时也没打算换新装备。"),
        (1, "concluding", "花了一点时间把邮箱收件箱里积压的几十封订阅周刊和系统通知全部标记已读并归档，退订了几个半年没点开过的营销邮件列表，顺便设置了两条自动分类过滤规则，收件箱终于恢复清爽了。"),
        (1, "concluding", "给演示文稿的封面页换了一张更简洁的浅色渐变底图，统一了每一页标题的字号和段前段后留白，检查了页码编号连续无误，还把几张偏模糊的界面截图重新截了高清版替换上去。"),
        (1, "framing", "下午物业群通知本周末大楼配电室例行检修两小时，提醒大家提前保存好台式机未关闭的文档，另外行政发了新版差旅报销模板的填写说明，其实只是把发票粘贴区的排版顺序稍微调整了一下。"),
        (1, "concluding", "把编辑器的代码折叠箭头颜色调淡了一点，让左侧行号区不那么抢眼，顺便把括号配对高亮换成了柔和的蓝绿色，在浅色主题下看了一会儿感觉挺舒服的，配置已经自动同步好了。"),
        (1, "framing", "周三下午例行同步会上大家简单过了一下测试环境的版本发布时间表，确认下周二上午按常规流程切版本，各模块目前都没有阻塞项，会后各自回到工位按原定计划继续推进手头任务。"),
    ]
    for i, (lvl, move, text) in enumerate(comp_main_specs, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-gate-cm-{i:02d}",
                group_id=f"persona-grp-cm-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_comp_move,
                gold={
                    "complexity": {"answer": lvl, "probabilities": _make_score_probs(lvl)},
                    "thinking_move": {"answer": move, "probabilities": _make_choice_probs(move_keys, move, 0.84)},
                },
            )
        )

    comp_holdout_specs: list[tuple[int, str, str]] = [
        # 3 条全新主题短句深水区
        (4, "weighing", "备份格式不兼容老版本，升级会直接丢数据。"),
        (4, "branching", "吞吐掉了一半，必须查清是不是锁竞争。"),
        (4, "weighing", "定价锚点设低了，以后涨价会流失核心用户。"),
        # 3 条全新主题长句低优区
        (1, "concluding", "今天抽空把博客页脚的版权年份和友链图标间距重新对齐了一下，把分割线颜色调浅了一档，又在手机浏览器里滑到底部看了看布局没有错位，顺手把多余的空 CSS 类删干净了。"),
        (1, "framing", "周四早上的部门晨会主要同步了本月团建地点投票结果以及新版门禁卡的更换时间，大家简单报了一下各自的日常推进进度，整体没有新增风险或跨组协调需求，十分钟就散会了。"),
        (1, "concluding", "晚上把下载文件夹里堆积的几十个安装包和临时压缩包按日期清理了一遍，清空了回收站腾出十几个 G 空间，顺便把浏览器书签栏里几个失效的旧网页链接删掉了。"),
    ]
    for i, (lvl, move, text) in enumerate(comp_holdout_specs, start=1):
        holdout_rows.append(
            _build_case(
                case_id=f"persona-holdout-cm-{i:02d}",
                group_id=f"persona-holdout-grp-cm-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_comp_move,
                gold={
                    "complexity": {"answer": lvl, "probabilities": _make_score_probs(lvl)},
                    "thinking_move": {"answer": move, "probabilities": _make_choice_probs(move_keys, move, 0.84)},
                },
            )
        )

    # ==================================================================
    # 话题 3A：thinking_gate (should_update)
    # 25 主（13 流水账/打卡/资讯摘抄->false + 12 冲突/复盘/硬约束反转->true）+ 4 留出
    # ==================================================================
    q_upd = {"should_update": build_agentjev_gate_question("should_update")}
    upd_neg_main = [
        ("进度打卡", "今日打卡：已完成第 3 章阅读，喝水 2000ml，步数 9200 步。"),
        ("待办清单", "待办清单：1. 寄快递；2. 交水电费；3. 买洗发水；4. 剪头发。"),
        ("外部资讯", "科技新闻摘抄：某云厂商今日发布了新一代对象存储计费调整公告。"),
        ("例行同步", "早会同步完毕，已把昨天的代码合并到主分支并通知测试。"),
        ("日常打卡", "早上九点准时到工位，泡了杯美式，准备开始处理今天的工作。"),
        ("待办罗列", "下午安排：两点回邮件，三点开周会，四点半去拿干洗衣服。"),
        ("资讯转发", "行业快讯：某开源数据库社区发布了小版本例行安全维护补丁。"),
        ("进度流水", "上午写完了两个工具函数，午饭吃了牛肉面，下午继续写剩下的。"),
        ("购物清单", "周末采购清单：牛奶两盒、鸡蛋一打、西兰花、鸡胸肉、垃圾袋。"),
        ("会议考勤", "今日全员参会，会议室投影正常，议程按表逐项念完结束。"),
        ("情绪碎念", "今天莫名有点困，窗外一直在下小雨，感觉干什么都提不起劲。"),
        ("常规打卡", "晚上八点去健身房跑了五公里，拉伸十分钟，洗澡回家睡觉。"),
        ("新闻摘录", "财经快讯：本周某芯片大厂公布了上季度营收同比数据报告。"),
    ]
    upd_pos_main = [
        ("推翻假设", "原本以为吞吐瓶颈在显卡算力，抓火焰图才发现 60% 时间卡在 Python 调度锁。"),
        ("取舍冲突", "继续兼容老同步格式会拖慢新功能两周，但不兼容会直接破坏已有用户库。"),
        ("踩坑根因", "找到热重载返回 403 的真正原因：set -o pipefail 下 grep -q 提前退出触发 SIGPIPE 漏传了 admin-api-key。"),
        ("约束反转", "评审环境确认彻底断网，因此所有在线下载向量模型的默认路径都必须改成静默词法回退。"),
        ("架构反直觉", "把 35B 全量微调换成 0.6B 路由网关微调后，既保住了生成质量又把迭代压进两分钟。"),
        ("方案证伪", "实测关闭预填充 CUDA Graph 后网关启动从 151 秒缩到 41 秒，说明盲开全量捕获反而是负优化。"),
        ("边界修正", "外部 Agent 写入的草稿绝不能自动标为训练授权，否则一次批量调用就会污染整套个人数据集。"),
        ("成本拐点", "云卡按专场脚本化运行并把权重缓存到 Drive，每次实测成本从几十 CU 压到了不到 1 CU。"),
        ("隐含风险", "把个人样本和通用锚定集混训时若不按 diary_id 锁组切分，验证集分数会因同篇泄漏严重虚高。"),
        ("产品洞察", "用户删掉 AI 生成的卡片并不一定表示不需要出卡，很可能是弱模型写差了，必须给 30 秒交互自抵消窗口。"),
        ("性能取舍", "在 12GB 显存上硬把静态配额提到 0.65 会触发桌面抢显存 OOM，退回 0.62 反而零崩溃且吞吐稳定。"),
        ("路线切换", "放弃在 Colab 系统 Python 3.13 里硬编 Rust 扩展，改用 uv 秒建 3.12 隔离环境 58 秒全量就绪。"),
    ]
    for i, (topic, text) in enumerate(upd_neg_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-gate-upd-neg-{i:02d}",
                group_id=f"persona-grp-upd-neg-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "topic_hint": topic,
                    "body": f"既有思考记录。\n{text}",
                    "added_text": text,
                    "graph_summary": '{"nodes":[{"id":"n1","kind":"issue","label":"当前主议题"}],"edges":[]}',
                },
                questions=q_upd,
                gold={"should_update": {"answer": False, "probabilities": {"false": 0.92, "true": 0.08}}},
            )
        )
    for i, (topic, text) in enumerate(upd_pos_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-gate-upd-pos-{i:02d}",
                group_id=f"persona-grp-upd-pos-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "topic_hint": topic,
                    "body": text,
                    "added_text": text,
                    "graph_summary": '{"nodes":[],"edges":[]}',
                },
                questions=q_upd,
                gold={"should_update": {"answer": True, "probabilities": {"false": 0.08, "true": 0.92}}},
            )
        )

    upd_holdout_specs = [
        (False, "日程流水", "今日打卡完成：背单词 30 分钟，午休半小时，下午取快递并给绿植浇水。"),
        (False, "行业快讯", "新闻摘要：某手机厂商宣布下个月将召开发布会推出新款配色机型。"),
        (True, "根因反转", "排查发现接口超时根本不是模型慢，而是环境变量代理拦截了本机回环连接。"),
        (True, "策略矛盾", "追求极致压缩率会导致解压耗时翻倍，单机备份场景应该优先牺牲体积换秒级恢复。"),
    ]
    for i, (ans, topic, text) in enumerate(upd_holdout_specs, start=1):
        holdout_rows.append(
            _build_case(
                case_id=f"persona-holdout-upd-{i:02d}",
                group_id=f"persona-holdout-grp-upd-{i:02d}",
                workflow="thinking_gate",
                state={
                    "task": "thinking_gate",
                    "topic_hint": topic,
                    "body": text if ans else f"既有思考记录。\n{text}",
                    "added_text": text,
                    "graph_summary": '{"nodes":[],"edges":[]}' if ans else '{"nodes":[{"id":"n1","kind":"issue","label":"当前主议题"}],"edges":[]}',
                },
                questions=q_upd,
                gold={
                    "should_update": {
                        "answer": ans,
                        "probabilities": {"false": 0.08, "true": 0.92} if ans else {"false": 0.92, "true": 0.08},
                    }
                },
            )
        )

    # ==================================================================
    # 话题 3B：thinking_gate (need_rag)
    # 20 主（10 隐式长期议题[禁含“之前/历史/上次”]->true + 10 一次性孤立事务->false）+ 3 留出
    # ==================================================================
    q_rag = {"need_rag": build_agentjev_gate_question("need_rag")}
    rag_implicit_pos_main = [
        "准备把主模型量化从 FP8 换成 INT4，不知道 MMLU 掉点容忍度该定多少。",
        "移动端和桌面端同时编辑同一篇笔记，游标增量冲突时到底谁覆盖谁？",
        "连续三天凌晨一点睡，今天写复杂并发代码明显频频漏边界条件。",
        "准备在 12GB 显存上同时跑主模型和决策网关，静态显存占比该怎么分配？",
        "宿主机开着全局代理时，本地接口请求总是莫名超时报错。",
        "这周要加一张新 SQLite 表，完整备份白名单和旧版空库恢复怎么兼顾？",
        "要开一张 A100 云卡跑大模型压测，怎样避免权重重复下载和空闲扣费？",
        "画布节点拖拽缩放时又出现轻微抖动，动效层和坐标层边界该怎么划？",
        "在无外网环境里缺少 ONNX 向量模型文件，检索链路应该如何平滑降级？",
        "准备对 0.6B 决策网关做小样本 LoRA 微调，混训比例和防遗忘阈值怎么定？",
    ]
    rag_neg_main = [
        "帮我确认一下 Python asyncio.gather 的 return_exceptions 参数默认是 True 还是 False。",
        "把这个函数名从 calc_val 改成 compute_latency_ms，参数逻辑保持不变。",
        "计算一下 16 进制数 0xFF 转成二进制和十进制分别是多少。",
        "帮我写一条正则，匹配标准 YYYY-MM-DD 格式的日期字符串。",
        "今晚想煮一锅番茄牛腩，高压锅上汽后一般压多少分钟比较软烂？",
        "CSS 里 flex-shrink: 0 和 min-width: 0 配合使用时分别起什么作用？",
        "把这段列表推导式改写成普通 for 循环，方便在中间加一行断点。",
        "查一下 HTTP 状态码 429 Too Many Requests 通常搭配哪个响应头提示重试时间。",
        "帮我把这五个英文单词按字母表顺序排一下序。",
        "SQLite 里 TEXT 和 INTEGER 类型在 ORDER BY 排序时有什么隐式比较规则？",
    ]
    for i, text in enumerate(rag_implicit_pos_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-gate-rag-pos-{i:02d}",
                group_id=f"persona-grp-rag-pos-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_rag,
                gold={"need_rag": {"answer": True, "probabilities": {"false": 0.08, "true": 0.92}}},
            )
        )
    for i, text in enumerate(rag_neg_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-gate-rag-neg-{i:02d}",
                group_id=f"persona-grp-rag-neg-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_rag,
                gold={"need_rag": {"answer": False, "probabilities": {"false": 0.92, "true": 0.08}}},
            )
        )

    rag_holdout_specs = [
        (True, "单卡显存紧张又要跑 0.6B 后台热重载，显存预留和回滚门禁怎么设计最稳？"),
        (True, "最近两晚又熬夜调模型，今天白天写架构决策明显精力不济，作息边界该怎么收紧？"),
        (False, "帮我解释一下 Git 的 fast-forward merge 和 three-way merge 有什么区别。"),
    ]
    for i, (ans, text) in enumerate(rag_holdout_specs, start=1):
        holdout_rows.append(
            _build_case(
                case_id=f"persona-holdout-needrag-{i:02d}",
                group_id=f"persona-holdout-grp-needrag-{i:02d}",
                workflow="thinking_gate",
                state={"task": "thinking_gate", "body": text, "added_text": text, "graph_summary": '{"nodes":[],"edges":[]}'},
                questions=q_rag,
                gold={
                    "need_rag": {
                        "answer": ans,
                        "probabilities": {"false": 0.08, "true": 0.92} if ans else {"false": 0.92, "true": 0.08},
                    }
                },
            )
        )

    # ==================================================================
    # 话题 4：sidecar_rag (rel + tag)
    # 30 主（12 同词撞车负样本 + 10 view_shift + 8 archived_attempt）+ 3 留出
    # ==================================================================
    tag_keys = ("similar_case", "view_shift", "archived_attempt")
    sidecar_neg_main = [
        ("排查 SQLite WAL 模式下的数据库备份锁定超时。", "家庭相册备份硬盘选购", "买了一块 4TB 移动机械硬盘，专门备份去年旅行拍的 RAW 照片。"),
        ("分析 SGLang 1.0 的显存静态占比与 KV 缓存分配。", "手机相册缓存清理记录", "清理了微信和短视频缓存，给手机腾出了 18GB 存储空间。"),
        ("设计思考图谱节点发散时的证据切片区间校验。", "周末露营水果切片准备", "提前把西瓜和橙子切片装进冰袋保温盒带去露营。"),
        ("验证本地网关零停机热重载的 403 管理密钥报错。", "小区地下车库门禁钥匙补办", "去物业登记补办了一张新的车库电子门禁卡，工本费三十元。"),
        ("评估 35B MoE 模型在 48GB 显卡上的 INT4 量化精度。", "健身饮食蛋白质定量记录", "每天按照每公斤体重一点六克定量摄入鸡胸肉和蛋白粉。"),
        ("解决桌面端本地环回端口被系统代理拦截的问题。", "代购海淘清关代理费用", "对比了两家日淘转运代理的运费和包裹加固收费标准。"),
        ("优化思考画布在 60fps 下的阻尼弹簧位移动效。", "床垫独立袋装弹簧评测", "去家具城试躺了三款分区独立弹簧床垫，偏硬款护腰更好。"),
        ("核对个人路由数据集按 group_id 同源锁区防泄漏。", "厨房水槽下水管防漏水检修", "给洗菜盆排水管接口缠了两圈生料带，彻底止住了滴水。"),
        ("规划 Colab 演练后的自动停机释放计费单元脚本。", "高速 ETC 计费账单核对", "核对了上个月周末自驾走高速的 ETC 扣费明细，全部准确。"),
        ("排查 XGrammar 语法状态机在高并发下的 CPU 空泡。", "气泡水机二氧化碳钢瓶换气", "把家里的气泡水机气瓶寄回商家换了两罐新的食用级气瓶。"),
        ("测试外部 PDF 文献分块检索与原句偏移对齐。", "家里老旧书架分区整理", "按历史、科幻和工具书三大块重新摆放了客厅书架上的纸质书。"),
        ("确立开源仓库防泄密红线，阻断本地配置误提交。", "办公室红线安全通道检查", "物业在楼道消防栓前重新刷了禁止堆放杂物的黄色警示线。"),
    ]
    for i, (query, title, snippet) in enumerate(sidecar_neg_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-rag-neg-{i:02d}",
                group_id=f"persona-grp-ragneg-{i:02d}",
                workflow="sidecar_rag",
                state={"task": "sidecar_rag", "query": query, "candidate": {"ref_id": f"pneg_{i:02d}", "title": title, "snippet": snippet}},
                questions={"rel": build_agentjev_sidecar_rel_question(title, snippet)},
                gold={"rel": {"answer": False, "probabilities": {"false": 0.93, "true": 0.07}}},
            )
        )

    sidecar_pos_main: list[tuple[str, str, str, str]] = [
        # 10 条 view_shift（明确推翻早期观点）
        ("view_shift", "现在决定改用纯本地 SQLite 单文件存储，不再引入任何外部数据库服务。", "早期存储架构选型", "当时觉得一定要上独立 PostgreSQL 和 Redis 才够正规可扩展。"),
        ("view_shift", "实测发现只微调 0.6B 决策网关性价比最高，放弃去动 35B 主模型权重。", "上月模型微调思路", "之前认为只有对 35B 主模型全量做 LoRA 才能真正体现个性化。"),
        ("view_shift", "决定给 :30001 关掉 Prefill CUDA Graph 换取 40 秒快启，不再追求启动期全量捕获。", "早期 SGLang 调优笔记", "一开始坚持所有引擎都必须开满 Prefill 和 Decode CUDA Graph 才够快。"),
        ("view_shift", "现在认为写工具必须优先用 Python 标准库单文件交付，尽量少引第三方 CLI 框架。", "去年工具开发偏好", "那时候热衷给每个小脚本配全套重型框架和花哨终端插件。"),
        ("view_shift", "改回每天固定晚上十一点半收尾编码，不再靠熬夜硬扛难题。", "上季度冲刺复盘", "曾经觉得深夜没人打扰最适合通宵攻克硬核排障任务。"),
        ("view_shift", "确认外部 Agent 只能写待审草稿绝不能直写训练集，安全隔离比全自动重要得多。", "早期自动化设想", "最初设想让 AI Agent 后台全自动总结并直接入库个人训练数据集。"),
        ("view_shift", "决定停掉微服务拆分计划，把后端收拢回清晰的插件化单体。", "半年多前架构蓝图", "当时规划把同步、检索、抽取和画布拆成五个独立微服务部署。"),
        ("view_shift", "现在倾向先用小范围合成偏好集验证超参，再去跑真人数据。", "早期实验观念", "之前觉得合成数据完全没价值，一定要等攒满半年真人数据才能启动微调。"),
        ("view_shift", "把前端画布外框从全量 layout 动画彻底迁到 rAF 阻尼插值，体验稳得多。", "初版前端动效方案", "第一版图省事决定所有 React Flow 节点外框统一开 Motion layout 自动过渡。"),
        ("view_shift", "接受离线工具用词法检索做零依赖保底，不再强求每台机器必装向量模型。", "早期检索设计", "原来觉得没有深度语义向量检索的本地搜索根本不可用。"),
        # 8 条 archived_attempt（明确试过但踩坑放弃归档的旧尝试）
        ("archived_attempt", "排查 Colab 依赖安装如何避开编译失败并控制在一分钟内。", "放弃：系统 Python 3.13 硬编方案", "尝试在 Colab 系统 Python 3.13 里装 Rust 编译 outlines-core，耗时长且易碎，已彻底放弃归档。"),
        ("archived_attempt", "设计 12GB 显卡双模型显存静态配额上限。", "归档失败尝试：0.72+0.18 激进配比", "曾试过把主模型拉到 0.72 追求更大 KV Cache，结果频繁触发桌面抢显存 OOM，已放弃该方案。"),
        ("archived_attempt", "评估桌面端密钥持久化安全实现。", "已废弃尝试：自定义配置文件加密落盘", "早期试过自己维护本地加密文件存 API Key，发现密钥管理鸡生蛋问题严重，已归档弃用。"),
        ("archived_attempt", "设计热重载失败时的保护机制。", "旧方案归档：直接覆盖原权重目录", "最初试过微调完直接覆盖基线目录，一次退化把线上网关弄挂且无法回滚，已废止。"),
        ("archived_attempt", "制定多分支画布检查点的剪枝规则。", "已放弃尝试：按正文全文差异硬删全部节点", "曾试过不区分 origin 一刀切按正文剪枝，误删了用户手动发散和文献子树，已废弃。"),
        ("archived_attempt", "评估在 AMD W7900D 上可复用的注意力后端。", "归档死胡同：强行移植 FlashInfer 路径", "试过在 ROCm 路径下沿用 FlashInfer 参数，硬件架构不支持直接启动失败，已移入归档。"),
        ("archived_attempt", "设计个人数据集防污染的删卡采样逻辑。", "已废止尝试：删卡即刻入训负样本", "早期试过用户一删卡片立刻标 should_update=false，结果把弱模型写差误判成无需出卡，已放弃。"),
        ("archived_attempt", "设计本地离线环境对宿主代理的兼容策略。", "废弃方案：启动前提示用户手关全局代理", "曾试过靠文档让用户手关系统 SOCKS 代理，实际日常使用极其繁琐且频发失误，已放弃。"),
    ]
    for i, (tag, query, title, snippet) in enumerate(sidecar_pos_main, start=1):
        main_rows.append(
            _build_case(
                case_id=f"persona-rag-pos-{i:02d}",
                group_id=f"persona-grp-ragpos-{i:02d}",
                workflow="sidecar_rag",
                state={"task": "sidecar_rag", "query": query, "candidate": {"ref_id": f"ppos_{i:02d}", "title": title, "snippet": snippet}},
                questions={
                    "rel": build_agentjev_sidecar_rel_question(title, snippet),
                    "tag": build_agentjev_sidecar_tag_question(title),
                },
                gold={
                    "rel": {"answer": True, "probabilities": {"false": 0.07, "true": 0.93}},
                    "tag": {"answer": tag, "probabilities": _make_choice_probs(tag_keys, tag, 0.86)},
                },
            )
        )

    sidecar_holdout_specs: list[tuple[bool, str | None, str, str, str]] = [
        (False, None, "设计离线电子书高亮笔记的本地版本归档格式。", "旧衣服换季收纳归档", "把厚毛衣和大衣洗净装进防潮压缩袋放进了衣柜顶层。"),
        (True, "view_shift", "决定个人财务记账全面迁回纯文本离线复式账本，不再用云端自动记账。", "两年前理财工具心得", "当时觉得手动记账太原始，必须绑卡用云端全自动记账 App 才能坚持下来。"),
        (True, "archived_attempt", "给小型局域网内共享几百 MB 评测产物选最轻量方式。", "已放弃尝试：自建私有云盘方案", "去年试过部署完整私有网盘来传测试包，结果光维护容器和证书就耗了两天，最终拆掉放弃。"),
    ]
    for i, (rel, tag, query, title, snippet) in enumerate(sidecar_holdout_specs, start=1):
        qs: dict[str, Any] = {"rel": build_agentjev_sidecar_rel_question(title, snippet)}
        gd: dict[str, Any] = {"rel": {"answer": rel, "probabilities": {"false": 0.07, "true": 0.93} if rel else {"false": 0.93, "true": 0.07}}}
        if rel and tag is not None:
            qs["tag"] = build_agentjev_sidecar_tag_question(title)
            gd["tag"] = {"answer": tag, "probabilities": _make_choice_probs(tag_keys, tag, 0.86)}
        holdout_rows.append(
            _build_case(
                case_id=f"persona-holdout-sidecar-{i:02d}",
                group_id=f"persona-holdout-grp-sidecar-{i:02d}",
                workflow="sidecar_rag",
                state={"task": "sidecar_rag", "query": query, "candidate": {"ref_id": f"phold_{i:02d}", "title": title, "snippet": snippet}},
                questions=qs,
                gold=gd,
            )
        )

    return main_rows, holdout_rows


def validate_persona_datasets(
    main_rows: list[dict[str, str]],
    holdout_rows: list[dict[str, str]],
) -> dict[str, Any]:
    anchor_states: set[str] = set()
    anchor_groups: set[str] = set()
    if ANCHOR_SEED_PATH.is_file():
        for line in ANCHOR_SEED_PATH.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            anchor_states.add(hashlib.sha256(str(row["state"]).encode("utf-8")).hexdigest())
            anchor_groups.add(str(row["group_id"]))

    seen_ids: set[str] = set()
    seen_groups: set[str] = set()
    seen_states: set[str] = set()
    main_groups: set[str] = set()
    wf_counts: Counter[str] = Counter()
    choice_slots: Counter[str] = Counter()
    holdout_wf: Counter[str] = Counter()

    for split_name, rows in (("main", main_rows), ("holdout", holdout_rows)):
        for row in rows:
            cid = str(row["id"])
            gid = str(row["group_id"])
            sh = hashlib.sha256(str(row["state"]).encode("utf-8")).hexdigest()
            if cid in seen_ids:
                raise ValueError(f"重复 id: {cid}")
            if sh in seen_states:
                raise ValueError(f"重复 state: {cid}")
            if sh in anchor_states:
                raise ValueError(f"与通用锚定集 state 重复: {cid}")
            if gid in anchor_groups:
                raise ValueError(f"与通用锚定集 group_id 冲突: {gid}")
            if split_name == "holdout" and gid in main_groups:
                raise ValueError(f"留出集与主集 group_id 泄漏: {gid}")
            seen_ids.add(cid)
            seen_states.add(sh)
            seen_groups.add(gid)
            if split_name == "main":
                main_groups.add(gid)
                wf_counts[row["workflow"]] += 1
                if row["workflow"] == "graph_choice":
                    gold = json.loads(row["gold"])
                    choice_slots[str(gold[GRAPH_CHOICE_QUESTION_ID]["answer"])] += 1
            else:
                holdout_wf[row["workflow"]] += 1

    # 检查话题 3B 隐式 need_rag 正样本绝不含显式历史提示词
    forbidden_hints = ("之前", "以前", "上次", "历史", "回顾", "记得", "复盘", "过去", "曾经")
    for row in main_rows + holdout_rows:
        if "rag-pos" in row["id"] or (row["id"].startswith("persona-holdout-rag-") and row["workflow"] == "thinking_gate"):
            gold = json.loads(row["gold"])
            if gold.get("need_rag", {}).get("answer") is True:
                body = str(json.loads(row["state"]).get("body") or "")
                for word in forbidden_hints:
                    if word in body:
                        raise ValueError(f"隐式 need_rag 正样本 {row['id']} 误含显式提示词 '{word}': {body}")

    return {
        "main_count": len(main_rows),
        "main_groups": len(main_groups),
        "main_workflows": dict(wf_counts),
        "main_choice_slot_distribution": dict(choice_slots),
        "holdout_count": len(holdout_rows),
        "holdout_workflows": dict(holdout_wf),
    }


def evaluate_holdout_against_gateway(
    *,
    holdout_path: Path,
    decision_url: str,
    model_name: str,
    api_key: str = "EMPTY",
    timeout: float = 15.0,
) -> dict[str, Any]:
    """向运行中的 :30001/v1/decisions 逐题评测全部留出泛化集，返回准确率与每题概率明细。"""
    import httpx
    from tools.finetune_decision_gateway import (
        _extract_answers_dict,
        _item_to_sglang_question,
        _normalize_decision_answer,
        _should_trust_env,
        expand_case_to_items,
        load_jsonl_cases,
    )

    rows = load_jsonl_cases(holdout_path)
    items = [it for row in rows for it in expand_case_to_items(row)]
    url = decision_url.rstrip("/") + "/v1/decisions"
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"

    per_item: list[dict[str, Any]] = []
    by_wf: dict[str, dict[str, float]] = defaultdict(lambda: {"total": 0, "correct": 0, "target_prob_sum": 0.0})

    with httpx.Client(timeout=timeout, trust_env=_should_trust_env(decision_url)) as client:
        for item in items:
            payload = {
                "model": model_name,
                "input": item.state_text[:800],
                "questions": [_item_to_sglang_question(item)],
            }
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()
            answers = _extract_answers_dict(body) or {}
            ans = answers.get(item.question_id) if isinstance(answers.get(item.question_id), dict) else {}
            pred_key, top_prob = _normalize_decision_answer(item, ans)
            gold_idx = max(range(len(item.target)), key=lambda i: item.target[i])
            gold_key = item.keys[gold_idx]
            probs_raw = ans.get("probabilities") if isinstance(ans.get("probabilities"), dict) else {}
            # 归一化大小写/布尔键查找目标概率
            norm_probs = {str(k).strip().lower(): float(v) for k, v in probs_raw.items() if isinstance(v, (int, float))}
            gold_prob = norm_probs.get(str(gold_key).strip().lower())
            if gold_prob is None and item.question_type == "noul":
                alias = "yes" if str(gold_key).lower() == "true" else "no"
                gold_prob = norm_probs.get(alias)
            if gold_prob is None:
                gold_prob = top_prob if pred_key == gold_key else 0.0
            is_correct = pred_key == gold_key
            per_item.append(
                {
                    "item_id": item.item_id,
                    "workflow": item.workflow,
                    "question_id": item.question_id,
                    "question_type": item.question_type,
                    "gold_answer": gold_key,
                    "predicted": pred_key,
                    "top_prob": top_prob,
                    "gold_prob": round(float(gold_prob), 4),
                    "correct": is_correct,
                }
            )
            bucket = by_wf[f"{item.workflow}:{item.question_id}"]
            bucket["total"] += 1
            bucket["correct"] += 1 if is_correct else 0
            bucket["target_prob_sum"] += float(gold_prob)

    total = len(per_item)
    correct = sum(1 for r in per_item if r["correct"])
    mean_gold_prob = sum(r["gold_prob"] for r in per_item) / total if total else 0.0
    summary_by_task = {
        k: {
            "total": int(v["total"]),
            "correct": int(v["correct"]),
            "accuracy": round(v["correct"] / v["total"], 4) if v["total"] else 0.0,
            "mean_gold_prob": round(v["target_prob_sum"] / v["total"], 4) if v["total"] else 0.0,
        }
        for k, v in sorted(by_wf.items())
    }
    return {
        "total_items": total,
        "correct": correct,
        "accuracy": round(correct / total, 4) if total else 0.0,
        "mean_gold_prob": round(mean_gold_prob, 4),
        "by_task": summary_by_task,
        "items": per_item,
    }


def _write_jsonl(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in rows) + "\n"
    path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/校验离线个人偏好基准集（Persona Benchmark）或评测留出泛化集")
    parser.add_argument("--train-out", type=Path, default=DEFAULT_TRAIN_OUTPUT, help="主基准集 JSONL 输出路径")
    parser.add_argument("--holdout-out", type=Path, default=DEFAULT_HOLDOUT_OUTPUT, help="留出泛化集 JSONL 输出路径")
    parser.add_argument("--check", action="store_true", help="生成并校验全部样本契约、防泄漏与隐式触发规则")
    parser.add_argument("--eval-holdout", action="store_true", help="向运行中的 :30001/v1/decisions 逐题评测留出集")
    parser.add_argument("--decision-url", default="http://127.0.0.1:30001", help=":30001 决策网关地址")
    parser.add_argument("--decision-model", default="Qwen/Qwen3-0.6B", help="决策模型名称")
    parser.add_argument("--out", type=Path, default=None, help="--eval-holdout 输出 JSON 文件路径")
    args = parser.parse_args(argv)

    if args.eval_holdout:
        result = evaluate_holdout_against_gateway(
            holdout_path=args.holdout_out,
            decision_url=args.decision_url,
            model_name=args.decision_model,
        )
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({k: v for k, v in result.items() if k != "items"}, ensure_ascii=False, indent=2))
        return 0

    main_rows, holdout_rows = build_persona_datasets()
    stats = validate_persona_datasets(main_rows, holdout_rows)
    _write_jsonl(args.train_out, main_rows)
    _write_jsonl(args.holdout_out, holdout_rows)
    print(json.dumps({"train_out": str(args.train_out), "holdout_out": str(args.holdout_out), **stats}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
