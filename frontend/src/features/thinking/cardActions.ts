import { isPersonalEligibleNode } from './routingSampling.ts';
import type { CardKind, DivergeMode, ThinkingNode } from './types.ts';

export type CandidateActionIntent =
  | { type: 'adopt_only' }
  | {
      type: 'adopt_and_diverge';
      mode: DivergeMode;
    }
  | { type: 'adopt_and_prefer_option' }
  | { type: 'adopt_and_insert_body' }
  | { type: 'open_reference' };

export type CandidateButtonVariant = 'adopt' | 'primary' | 'utility';

export interface CandidateActionDescriptor {
  id: string;
  label: string;
  title: string;
  variant: CandidateButtonVariant;
  accentVar: string;
  intent: CandidateActionIntent;
}

export interface CandidateActionContext {
  canOpenReference?: boolean;
  canPreferOption?: boolean;
  canInsertToBody?: boolean;
}

export type KindWheelDivergeId =
  | 'diverge_drill'
  | 'diverge_challenge'
  | 'diverge_action'
  | 'diverge_explore';

export interface KindWheelDivergePreset {
  id: KindWheelDivergeId;
  mode: DivergeMode;
  label: string;
  shortHint: string;
  effectDesc: string;
  icon: string;
  colorVar: string;
}

export type KindWheelAddId =
  | 'add_fact'
  | 'add_conclusion'
  | 'add_formula'
  | 'add_issue'
  | 'add_action'
  | 'add_option'
  | 'add_pro'
  | 'add_con';

export interface KindWheelAddPreset {
  id: KindWheelAddId;
  kind: CardKind;
  label: string;
  shortHint: string;
  effectDesc: string;
  icon: string;
  colorVar: string;
}

export interface FocusModeChipPreset {
  mode: DivergeMode;
  label: string;
  hint: string;
}

export interface FocusNodeKindConfig {
  defaultMode: DivergeMode;
  placeholder: string;
  refPlaceholder: string;
  submitLabel: string;
  modeChips: readonly FocusModeChipPreset[];
}

/**
 * 判断候选 option 在采纳转为 committed 后是否满足个人偏好标记资格：
 * 严格排除外部 source、未授权 reference 文献派生卡及显式标记 personal_eligible === false 的卡片（Spec v2 不变量 #5）。
 */
export function canCandidateOptionBePreferred(node: ThinkingNode): boolean {
  if (node.kind !== 'option') return false;
  return isPersonalEligibleNode({ ...node, stage: 'committed' });
}

/**
 * 根据卡片类型（CardKind）与节点上下文生成差异化的候选卡片底部选项，
 * 替代原先所有卡片千篇一律的「✓ 采纳 + ✦ 继续深挖」。
 */
export function resolveCandidateCardActions(
  node: ThinkingNode,
  ctx: CandidateActionContext = {},
): CandidateActionDescriptor[] {
  const canOpenRef = Boolean(ctx.canOpenReference);
  const canPrefer = ctx.canPreferOption !== false && canCandidateOptionBePreferred(node);
  const canInsert = ctx.canInsertToBody !== false;

  switch (node.kind) {
    case 'issue':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳为正式议题节点',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        {
          id: 'explore_options',
          label: '🔀 探方案',
          title: '采纳议题并展开对比备选方案',
          variant: 'primary',
          accentVar: '--tg-option',
          intent: { type: 'adopt_and_diverge', mode: 'broad_explore' },
        },
        {
          id: 'drill_subissues',
          label: '↘ 拆问题',
          title: '采纳议题并拆解关键子问题与前置条件',
          variant: 'utility',
          accentVar: '--tg-issue',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
      ];

    case 'option':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该备选方案',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        canPrefer
          ? {
              id: 'prefer_option',
              label: '★ 设为倾向',
              title: '采纳该方案并标记为当前议题的主选倾向',
              variant: 'utility',
              accentVar: '--tg-option',
              intent: { type: 'adopt_and_prefer_option' },
            }
          : {
              id: 'actionize_option',
              label: '▸ 拆步骤',
              title: '采纳该方案并拆解最小落地验证步骤',
              variant: 'utility',
              accentVar: '--tg-action',
              intent: { type: 'adopt_and_diverge', mode: 'actionize' },
            },
        {
          id: 'challenge_option',
          label: '⚡ 挑刺',
          title: '采纳该方案并反向挑刺排查隐含风险',
          variant: 'primary',
          accentVar: '--tg-con',
          intent: { type: 'adopt_and_diverge', mode: 'challenge' },
        },
      ];

    case 'con':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该潜在顾虑',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        {
          id: 'mitigate_con',
          label: '🛡 找预案',
          title: '采纳顾虑并推导规避措施与兜底预案',
          variant: 'primary',
          accentVar: '--tg-action',
          intent: { type: 'adopt_and_diverge', mode: 'actionize' },
        },
        {
          id: 'drill_con_boundary',
          label: '🔍 查边界',
          title: '采纳顾虑并拆解具体触发条件与影响边界',
          variant: 'utility',
          accentVar: '--tg-fact',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
      ];

    case 'pro':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该支撑论据',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        {
          id: 'challenge_pro',
          label: '⚡ 找反例',
          title: '采纳论据并检验成立前提与反例场景',
          variant: 'primary',
          accentVar: '--tg-con',
          intent: { type: 'adopt_and_diverge', mode: 'challenge' },
        },
        {
          id: 'drill_pro_evidence',
          label: '📌 补依据',
          title: '采纳论据并补充底层机制或事实支撑',
          variant: 'utility',
          accentVar: '--tg-fact',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
      ];

    case 'action':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该行动计划',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        ...(canInsert
          ? [
              {
                id: 'insert_action_body',
                label: '📝 入正文',
                title: '采纳行动并作为待办项写入日记正文（支持一键撤销）',
                variant: 'utility' as const,
                accentVar: '--tg-action',
                intent: { type: 'adopt_and_insert_body' } as const,
              },
            ]
          : []),
        {
          id: 'split_action_steps',
          label: '▸ 拆步骤',
          title: '采纳行动并细化执行子步骤与验收标准',
          variant: 'primary',
          accentVar: '--tg-action',
          intent: { type: 'adopt_and_diverge', mode: 'actionize' },
        },
      ];

    case 'source':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '保留该文献源卡片',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        ...(canOpenRef
          ? [
              {
                id: 'open_source_ref',
                label: '📖 读原文',
                title: '打开侧边文献阅读器查看原文并划词深挖',
                variant: 'utility' as const,
                accentVar: '--tg-source',
                intent: { type: 'open_reference' } as const,
              },
            ]
          : []),
        {
          id: 'extract_source_points',
          label: '📚 提要点',
          title: '保留文献源并开卷提炼核心论点与证据',
          variant: 'primary',
          accentVar: '--tg-source',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
      ];

    case 'fact':
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该事实约束',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        ...(canOpenRef
          ? [
              {
                id: 'open_fact_ref',
                label: '📖 读原文',
                title: '在侧边阅读器定位查看文献原文高亮出处',
                variant: 'utility' as const,
                accentVar: '--tg-source',
                intent: { type: 'open_reference' } as const,
              },
            ]
          : []),
        {
          id: 'drill_fact_mechanism',
          label: '↘ 挖机制',
          title: '采纳事实并深挖底层机制与技术细节',
          variant: 'primary',
          accentVar: '--tg-fact',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
        ...(!canOpenRef
          ? [
              {
                id: 'explore_fact_impact',
                label: '🔀 推影响',
                title: '采纳事实并推演其对方案选型的影响与机会',
                variant: 'utility' as const,
                accentVar: '--tg-option',
                intent: { type: 'adopt_and_diverge', mode: 'broad_explore' } as const,
              },
            ]
          : []),
      ];

    case 'conclusion':
      return [
        {
          id: 'adopt_conclusion',
          label: '✓ 采纳',
          title: '采纳为当前判断结论',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        {
          id: 'challenge_conclusion',
          label: '⚡ 审盲区',
          title: '采纳判断并反向挑刺审视隐含假设与反例边界',
          variant: 'primary',
          accentVar: '--tg-con',
          intent: { type: 'adopt_and_diverge', mode: 'challenge' },
        },
        {
          id: 'actionize_conclusion',
          label: '▸ 转验证',
          title: '采纳判断并拆解为最小验证行动步骤',
          variant: 'utility',
          accentVar: '--tg-action',
          intent: { type: 'adopt_and_diverge', mode: 'actionize' },
        },
      ];

    case 'formula':
      return [
        {
          id: 'adopt_formula',
          label: '✓ 采纳',
          title: '采纳为正式数学公式卡片',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
        {
          id: 'drill_formula',
          label: '↘ 推下步',
          title: '采纳公式并向下拆解推导步骤或等效变形',
          variant: 'primary',
          accentVar: '--tg-formula',
          intent: { type: 'adopt_and_diverge', mode: 'drill_down' },
        },
        {
          id: 'challenge_formula',
          label: '⚡ 查前提',
          title: '采纳公式并核验定义域、量纲与成立边界',
          variant: 'utility',
          accentVar: '--tg-con',
          intent: { type: 'adopt_and_diverge', mode: 'challenge' },
        },
      ];

    case 'ghost_question':
    default:
      return [
        {
          id: 'adopt',
          label: '✓ 采纳',
          title: '采纳该卡片',
          variant: 'adopt',
          accentVar: '--tg-pro',
          intent: { type: 'adopt_only' },
        },
      ];
  }
}

/**
 * 为已确认卡片的操作轮盘（NodeActionWheel）按卡片类型定制「AI 发散」外环的 3 项子动作。
 */
export function resolveWheelDivergePresets(kind: CardKind | undefined): readonly KindWheelDivergePreset[] {
  switch (kind) {
    case 'issue':
      return [
        {
          id: 'diverge_explore',
          mode: 'broad_explore',
          label: '展开方案',
          shortHint: '探方案',
          effectDesc: '围绕此议题生成 2–3 条方向互异的备选方案候选卡，供横向对比',
          icon: '🔀',
          colorVar: '--tg-option',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '拆子议题',
          shortHint: '拆议题',
          effectDesc: '将该议题拆解为关键子问题与必须先厘清的前置事实约束',
          icon: '↘',
          colorVar: '--tg-issue',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '审视前提',
          shortHint: '查前提',
          effectDesc: '排查该议题背后的隐含假设、伪问题风险与适用边界',
          icon: '⚡',
          colorVar: '--tg-con',
        },
      ];

    case 'option':
      return [
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '反向挑刺',
          shortHint: '挑刺',
          effectDesc: '深挖该方案的短板、隐性成本与失效边界，生成顾虑/事实候选卡',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '拆解落地',
          shortHint: '拆步骤',
          effectDesc: '将该方案拆为可验证的最小闭环行动步骤，生成行动候选卡',
          icon: '▸',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补齐利弊',
          shortHint: '补利弊',
          effectDesc: '为该方案均衡补充支撑论据、核心机制与潜在顾虑',
          icon: '⚖️',
          colorVar: '--tg-pro',
        },
      ];

    case 'con':
      return [
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '找应对预案',
          shortHint: '找预案',
          effectDesc: '针对此风险推导可落地的规避措施、兜底预案或缓解方案',
          icon: '🛡',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '查触发边界',
          shortHint: '查边界',
          effectDesc: '拆解该顾虑的具体触发条件、影响范围与底层根因',
          icon: '🔍',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '评估真实度',
          shortHint: '辨真伪',
          effectDesc: '审视该顾虑是否被高估，并找出反例条件或可承受边界',
          icon: '⚡',
          colorVar: '--tg-pro',
        },
      ];

    case 'pro':
      return [
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '找反例前提',
          shortHint: '找反例',
          effectDesc: '检验该论据成立的隐含前提、反例场景与收益上限',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补充依据',
          shortHint: '补依据',
          effectDesc: '为该论据补全底层机制、实证依据或衡量指标',
          icon: '📌',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '设计验证',
          shortHint: '验论据',
          effectDesc: '设计最小对照实验步骤，快速验证该优势是否真实成立',
          icon: '▸',
          colorVar: '--tg-action',
        },
      ];

    case 'action':
      return [
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '细化子步骤',
          shortHint: '拆步骤',
          effectDesc: '将该行动细化为按序执行的最小子步骤与明确验收标准',
          icon: '▸',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '预判卡点',
          shortHint: '查卡点',
          effectDesc: '预判执行阻力、潜在卡点与失败回退预案',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '明确验收',
          shortHint: '定验收',
          effectDesc: '梳理完成此行动的前置条件、资源依赖与量化验收指标',
          icon: '📌',
          colorVar: '--tg-fact',
        },
      ];

    case 'source':
      return [
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '提炼要点',
          shortHint: '提要点',
          effectDesc: '依据挂载文献原文抽取核心论点、证据与技术机制（可溯源定位）',
          icon: '📚',
          colorVar: '--tg-source',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '审视局限',
          shortHint: '审局限',
          effectDesc: '剖析文献方法的假设局限、未覆盖场景与迁移风险',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '迁移应用',
          shortHint: '转应用',
          effectDesc: '把这篇文献的思路转化为当前课题可落地的实验或行动步骤',
          icon: '▸',
          colorVar: '--tg-action',
        },
      ];

    case 'conclusion':
      return [
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '审视盲区',
          shortHint: '审盲区',
          effectDesc: '反向挑刺此判断，暴露隐含假设、逻辑漏洞与边界失效风险',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补齐依据',
          shortHint: '补依据',
          effectDesc: '补全支撑该判断所需的实证论据、底层机制与关键约束指标',
          icon: '⚖️',
          colorVar: '--tg-pro',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '验证行动',
          shortHint: '转验证',
          effectDesc: '设计最小成本的验证或证伪行动步骤，检验判断是否站得住',
          icon: '▸',
          colorVar: '--tg-action',
        },
      ];

    case 'formula':
      return [
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '推导下步',
          shortHint: '推下步',
          effectDesc: '向下拆解一步等效变形或推导公式子卡，并解释关键符号角色',
          icon: '↘',
          colorVar: '--tg-formula',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '成立边界',
          shortHint: '查边界',
          effectDesc: '核验公式的定义域、收敛条件、量纲隐患与数值溢出边界',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '算例验证',
          shortHint: '验算例',
          effectDesc: '生成具体手算代入算例、边界测试或代码数值验证步骤',
          icon: '▸',
          colorVar: '--tg-action',
        },
      ];

    case 'fact':
    case 'ghost_question':
    default:
      return [
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '深挖细化',
          shortHint: '深挖',
          effectDesc: '向下拆解该事实背后的底层机制、组成要素或文献技术细节',
          icon: '↘',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_explore',
          mode: 'broad_explore',
          label: '推演影响',
          shortHint: '推影响',
          effectDesc: '推演该约束对后续方案选型的限制、取舍与衍生机会',
          icon: '🔀',
          colorVar: '--tg-option',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '核验边界',
          shortHint: '核边界',
          effectDesc: '核查该事实的适用范围、时效边界与例外反例场景',
          icon: '⚡',
          colorVar: '--tg-con',
        },
      ];
  }
}

/**
 * 为已确认卡片的操作轮盘（NodeActionWheel）按父卡片类型定制「添加节点」的默认类型与外环 3 项推荐子类型。
 */
export function resolveWheelAddNodePresets(kind: CardKind | undefined): {
  defaultKind: CardKind;
  presets: readonly KindWheelAddPreset[];
} {
  switch (kind) {
    case 'issue':
      return {
        defaultKind: 'option',
        presets: [
          { id: 'add_option', kind: 'option', label: '备选方案', shortHint: '方案', effectDesc: '在此议题下手动新增一张「备选方案」子卡，供并排对比', icon: '❖', colorVar: '--tg-option' },
          { id: 'add_conclusion', kind: 'conclusion', label: '判断结论', shortHint: '判断', effectDesc: '在此议题下手动记录你的个人「判断结论」子卡', icon: '💡', colorVar: '--tg-conclusion' },
          { id: 'add_issue', kind: 'issue', label: '子问题', shortHint: '子议题', effectDesc: '将此议题细分为一个新的「核心议题」子问题节点', icon: '🎯', colorVar: '--tg-issue' },
        ],
      };

    case 'conclusion':
      return {
        defaultKind: 'con',
        presets: [
          { id: 'add_con', kind: 'con', label: '潜在顾虑', shortHint: '盲区', effectDesc: '在此判断下手动补充一条「潜在顾虑」或风险边界', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_pro', kind: 'pro', label: '支撑论据', shortHint: '论据', effectDesc: '在此判断下手动补充一条「支撑论据」子卡', icon: '⚖️', colorVar: '--tg-pro' },
          { id: 'add_action', kind: 'action', label: '验证动作', shortHint: '验证', effectDesc: '在此判断下新增一条用于检验结论的「行动计划」子卡', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'option':
      return {
        defaultKind: 'pro',
        presets: [
          { id: 'add_pro', kind: 'pro', label: '支撑论据', shortHint: '论据', effectDesc: '为此方案手动添加一条「支撑论据」，同步计入权衡计数', icon: '⚖️', colorVar: '--tg-pro' },
          { id: 'add_con', kind: 'con', label: '潜在顾虑', shortHint: '顾虑', effectDesc: '为此方案手动添加一条「潜在顾虑」，同步计入权衡计数', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_action', kind: 'action', label: '落地行动', shortHint: '行动', effectDesc: '为此方案新增一条具体落地的「行动计划」子卡', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'con':
      return {
        defaultKind: 'action',
        presets: [
          { id: 'add_action', kind: 'action', label: '应对行动', shortHint: '预案', effectDesc: '针对此顾虑手动添加一条规避或兜底「行动计划」', icon: '▸', colorVar: '--tg-action' },
          { id: 'add_option', kind: 'option', label: '替代方案', shortHint: '替代', effectDesc: '在此顾虑下新增一条绕开风险的「备选方案」', icon: '❖', colorVar: '--tg-option' },
          { id: 'add_fact', kind: 'fact', label: '边界事实', shortHint: '边界', effectDesc: '在此顾虑下补充一条触发条件或「事实约束」', icon: '◈', colorVar: '--tg-fact' },
        ],
      };

    case 'pro':
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '事实依据', shortHint: '依据', effectDesc: '为此论据补充一条客观「事实约束」作为依据', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_con', kind: 'con', label: '限定条件', shortHint: '限定', effectDesc: '为此论据补充一条成立前提或「潜在顾虑」', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_action', kind: 'action', label: '验证动作', shortHint: '验证', effectDesc: '为此论据新增一条验证性的「行动计划」子卡', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'action':
      return {
        defaultKind: 'action',
        presets: [
          { id: 'add_action', kind: 'action', label: '执行子步骤', shortHint: '子步骤', effectDesc: '在此行动下手动拆出一条更细粒度的「行动计划」子步骤', icon: '▸', colorVar: '--tg-action' },
          { id: 'add_con', kind: 'con', label: '执行卡点', shortHint: '卡点', effectDesc: '在此行动下记录一条执行阻力或「潜在顾虑」', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_fact', kind: 'fact', label: '验收标准', shortHint: '验收', effectDesc: '在此行动下补充一条客观「事实约束」作为验收标准', icon: '◈', colorVar: '--tg-fact' },
        ],
      };

    case 'source':
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '文献摘录', shortHint: '摘录', effectDesc: '在文献源下手动记录一条关键「事实约束」摘录', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_issue', kind: 'issue', label: '延伸问题', shortHint: '问题', effectDesc: '由这篇文献延伸出一个新的「核心议题」节点', icon: '🎯', colorVar: '--tg-issue' },
          { id: 'add_option', kind: 'option', label: '借鉴路线', shortHint: '路线', effectDesc: '基于这篇文献新增一条可借鉴的「备选方案」', icon: '❖', colorVar: '--tg-option' },
        ],
      };

    case 'formula':
      return {
        defaultKind: 'formula',
        presets: [
          { id: 'add_formula', kind: 'formula', label: '推导公式', shortHint: '公式', effectDesc: '在此公式下新增一步「数学公式」推导子卡，自动做代数恒等校验', icon: '∑', colorVar: '--tg-formula' },
          { id: 'add_fact', kind: 'fact', label: '符号释义', shortHint: '释义', effectDesc: '为此公式补充一条符号含义、量纲或前提「事实约束」', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_con', kind: 'con', label: '成立边界', shortHint: '边界', effectDesc: '为此公式记录一条适用限制、奇点或「潜在顾虑」', icon: '⚠️', colorVar: '--tg-con' },
        ],
      };

    case 'fact':
    case 'ghost_question':
    default:
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '事实·知识', shortHint: '事实', effectDesc: '在当前卡片下手动补充一条「事实约束」子卡', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_formula', kind: 'formula', label: '数学公式', shortHint: '公式', effectDesc: '在当前卡片下新增一张带 LaTeX 渲染与试算台的「数学公式」卡', icon: '∑', colorVar: '--tg-formula' },
          { id: 'add_option', kind: 'option', label: '衍生方案', shortHint: '方案', effectDesc: '基于当前事实新增一条衍生「备选方案」子卡', icon: '❖', colorVar: '--tg-option' },
        ],
      };
  }
}

/**
 * 为节点局部聚焦面板（NodeFocusBar）按卡片类型定制默认发散方向、胶囊排序、文案与输入提示。
 */
export function resolveFocusNodeKindConfig(kind: CardKind): FocusNodeKindConfig {
  switch (kind) {
    case 'issue':
      return {
        defaultMode: 'broad_explore',
        placeholder: '输入该议题的约束条件或偏好方向，为你展开对比备选方案或拆解子问题…',
        refPlaceholder: '结合挂载文献输入追问角度，为当前议题展开有据可依的备选方案…',
        submitLabel: '✦ 展开议题',
        modeChips: [
          { mode: 'broad_explore', label: '🔀 展开方案', hint: '围绕议题生成方向互异的备选路线' },
          { mode: 'drill_down', label: '↘ 拆解子问题', hint: '拆解核心症结与前置约束' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '审视议题隐含前提与真伪问题' },
          { mode: 'actionize', label: '▸ 拆解步骤', hint: '转化为可落地的调研或行动项' },
        ],
      };

    case 'option':
      return {
        defaultMode: 'challenge',
        placeholder: '输入该方案在成本、延迟、复杂度等方面的疑虑，AI 将针对性挑刺或拆解落地…',
        refPlaceholder: '结合挂载文献核验该备选方案的可行性、反例边界与实现细节…',
        submitLabel: '✦ 推演方案',
        modeChips: [
          { mode: 'challenge', label: '⚡ 反例边界', hint: '反向挑刺排查短板与失效条件' },
          { mode: 'actionize', label: '▸ 拆解落地', hint: '拆解最小闭环验证步骤' },
          { mode: 'drill_down', label: '⚖️ 补齐利弊', hint: '补充支撑论据与关键实现机制' },
          { mode: 'broad_explore', label: '🌐 替代路线', hint: '探索互补或跨领域替代方案' },
        ],
      };

    case 'con':
      return {
        defaultMode: 'actionize',
        placeholder: '补充最担心的失效场景或资源边界，AI 将推导规避预案与兜底措施…',
        refPlaceholder: '结合挂载文献寻找针对该潜在顾虑的缓解方案与工程预案…',
        submitLabel: '✦ 推导对策',
        modeChips: [
          { mode: 'actionize', label: '🛡 应对预案', hint: '推导规避措施、兜底方案与止损步骤' },
          { mode: 'drill_down', label: '🔍 触发边界', hint: '拆解风险触发条件与根因机制' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '审视该顾虑是否被高估及例外场景' },
          { mode: 'broad_explore', label: '🌐 绕行方案', hint: '寻找从根源规避该风险的替代路线' },
        ],
      };

    case 'pro':
      return {
        defaultMode: 'challenge',
        placeholder: '输入你想核验的假设条件，检验该支撑论据在什么边界下会失效…',
        refPlaceholder: '对照挂载文献核验该论据的实证支撑强度与适用范围…',
        submitLabel: '✦ 核验论据',
        modeChips: [
          { mode: 'challenge', label: '⚡ 反例边界', hint: '检验论据隐含前提与反例场景' },
          { mode: 'drill_down', label: '📌 补充依据', hint: '深挖机制细节与可验证事实' },
          { mode: 'actionize', label: '▸ 设计验证', hint: '设计快速对照实验验证该优势' },
          { mode: 'broad_explore', label: '🌐 延伸价值', hint: '探索该优势可复用的其他场景' },
        ],
      };

    case 'action':
      return {
        defaultMode: 'actionize',
        placeholder: '补充时间预算、工具环境或预期产出，一键细化执行步骤与验收指标…',
        refPlaceholder: '参照挂载文献中的方法流程，将该行动计划细化为可执行清单…',
        submitLabel: '✦ 细化行动',
        modeChips: [
          { mode: 'actionize', label: '▸ 拆解步骤', hint: '拆出按序执行的子步骤与验收标准' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '预判执行阻力、卡点与回退预案' },
          { mode: 'drill_down', label: '📌 前置依赖', hint: '梳理所需资源、接口与技术前提' },
          { mode: 'broad_explore', label: '🌐 提效做法', hint: '寻找更省力的工具或自动化替代路径' },
        ],
      };

    case 'source':
      return {
        defaultMode: 'drill_down',
        placeholder: '输入想从该文献中查证的问题、指标或章节焦点，开卷提炼带出处的要点…',
        refPlaceholder: '输入想从挂载文献中比对提炼的问题焦点，生成带精确引文的派生卡…',
        submitLabel: '✦ 开卷深挖',
        modeChips: [
          { mode: 'drill_down', label: '📚 提炼要点', hint: '基于文献原文拆解核心论点与证据' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '剖析文献方法的假设局限与边界' },
          { mode: 'actionize', label: '▸ 迁移应用', hint: '提取可落地到当前课题的实践步骤' },
          { mode: 'broad_explore', label: '🌐 广域探索', hint: '对照当前课题延伸跨视角思考' },
        ],
      };

    case 'conclusion':
      return {
        defaultMode: 'challenge',
        placeholder: '结合 AI 评价补充你想核验的假设或应用场景，反向挑刺或拆出验证步骤…',
        refPlaceholder: '结合挂载文献核验该判断结论的适用前提、反例边界与实证支撑…',
        submitLabel: '✦ 审视判断',
        modeChips: [
          { mode: 'challenge', label: '⚡ 反例边界', hint: '结合 AI 评价反向挑刺揭示隐含前提与失效边界' },
          { mode: 'drill_down', label: '⚖️ 补齐依据', hint: '补充支撑论据与关键约束指标' },
          { mode: 'actionize', label: '▸ 验证行动', hint: '设计最小成本验证或证伪步骤' },
          { mode: 'broad_explore', label: '🔀 替代方案', hint: '探索视角不同的备选路线' },
        ],
      };

    case 'formula':
      return {
        defaultMode: 'drill_down',
        placeholder: '输入想继续推导的变换方向、约束条件或代入场景（如「两边取对数」「求导找极值」）…',
        refPlaceholder: '结合挂载文献核验该公式的推导过程、符号约定与适用边界…',
        submitLabel: '✦ 推演公式',
        modeChips: [
          { mode: 'drill_down', label: '↘ 推导下步', hint: '拆解推导步骤、等效变形或关键子式' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '核验成立前提、定义域与数值溢出风险' },
          { mode: 'actionize', label: '▸ 算例验证', hint: '设计代入边界值的手算或代码验证步骤' },
          { mode: 'broad_explore', label: '🔀 推广形式', hint: '探索近似式、推广定理或同构公式' },
        ],
      };

    case 'fact':
    case 'ghost_question':
    default:
      return {
        defaultMode: 'drill_down',
        placeholder: '写下围绕该事实约束的追问方向，或直接输入一条子想法（⌘/Ctrl+Enter 快速发散）…',
        refPlaceholder: '结合挂载文献深挖该事实背后的技术原理、数据出处或影响边界…',
        submitLabel: '✦ 向外发散',
        modeChips: [
          { mode: 'drill_down', label: '↘ 深挖细化', hint: '拆解核心机制与文献细节' },
          { mode: 'broad_explore', label: '🔀 推演影响', hint: '推演该约束对决策选型的影响' },
          { mode: 'challenge', label: '⚡ 反例边界', hint: '检查该事实的适用范围与例外' },
          { mode: 'actionize', label: '▸ 拆解步骤', hint: '转化为可核验的验证动作' },
        ],
      };
  }
}

/**
 * 将图谱节点格式化为写入日记草稿的清晰文本行（行动计划自动转为 Markdown 待办项）。
 */
export function formatNodeForBodyInsertion(node: ThinkingNode): string {
  const cleanLabel = node.label.replace(/\s+/g, ' ').trim();
  if (!cleanLabel) return '';
  if (node.kind === 'action') {
    if (/^[-*]\s*\[[ xX]\]/.test(cleanLabel)) return cleanLabel;
    const stripped = cleanLabel.replace(/^[-*•]\s*/, '');
    return `- [ ] ${stripped}`;
  }
  if (node.kind === 'issue') {
    return `### ${cleanLabel}`;
  }
  if (node.kind === 'conclusion') {
    return `- 判断结论：${cleanLabel}`;
  }
  if (node.kind === 'formula') {
    const expr = (node.latex ?? '').trim();
    return expr ? `- ${cleanLabel}\n\n$$\n${expr}\n$$` : `- 公式：${cleanLabel}`;
  }
  if (node.kind === 'option') {
    return `- 备选方案：${cleanLabel}`;
  }
  if (node.kind === 'con') {
    return `- 待规避顾虑：${cleanLabel}`;
  }
  if (node.kind === 'pro') {
    return `- 支撑论据：${cleanLabel}`;
  }
  return `- ${cleanLabel}`;
}
