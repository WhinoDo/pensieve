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
          icon: '🔀',
          colorVar: '--tg-option',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '拆子议题',
          shortHint: '拆议题',
          icon: '↘',
          colorVar: '--tg-issue',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '审视前提',
          shortHint: '查前提',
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
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '拆解落地',
          shortHint: '拆步骤',
          icon: '▸',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补齐利弊',
          shortHint: '补利弊',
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
          icon: '🛡',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '查触发边界',
          shortHint: '查边界',
          icon: '🔍',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '评估真实度',
          shortHint: '辨真伪',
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
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补充依据',
          shortHint: '补依据',
          icon: '📌',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '设计验证',
          shortHint: '验论据',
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
          icon: '▸',
          colorVar: '--tg-action',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '预判卡点',
          shortHint: '查卡点',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '明确验收',
          shortHint: '定验收',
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
          icon: '📚',
          colorVar: '--tg-source',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '审视局限',
          shortHint: '审局限',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '迁移应用',
          shortHint: '转应用',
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
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_drill',
          mode: 'drill_down',
          label: '补齐依据',
          shortHint: '补依据',
          icon: '⚖️',
          colorVar: '--tg-pro',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '验证行动',
          shortHint: '转验证',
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
          icon: '↘',
          colorVar: '--tg-formula',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '成立边界',
          shortHint: '查边界',
          icon: '⚡',
          colorVar: '--tg-con',
        },
        {
          id: 'diverge_action',
          mode: 'actionize',
          label: '算例验证',
          shortHint: '验算例',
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
          icon: '↘',
          colorVar: '--tg-fact',
        },
        {
          id: 'diverge_explore',
          mode: 'broad_explore',
          label: '推演影响',
          shortHint: '推影响',
          icon: '🔀',
          colorVar: '--tg-option',
        },
        {
          id: 'diverge_challenge',
          mode: 'challenge',
          label: '核验边界',
          shortHint: '核边界',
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
          { id: 'add_option', kind: 'option', label: '备选方案', shortHint: '方案', icon: '❖', colorVar: '--tg-option' },
          { id: 'add_conclusion', kind: 'conclusion', label: '判断结论', shortHint: '判断', icon: '💡', colorVar: '--tg-conclusion' },
          { id: 'add_issue', kind: 'issue', label: '子问题', shortHint: '子议题', icon: '🎯', colorVar: '--tg-issue' },
        ],
      };

    case 'conclusion':
      return {
        defaultKind: 'con',
        presets: [
          { id: 'add_con', kind: 'con', label: '潜在顾虑', shortHint: '盲区', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_pro', kind: 'pro', label: '支撑论据', shortHint: '论据', icon: '⚖️', colorVar: '--tg-pro' },
          { id: 'add_action', kind: 'action', label: '验证动作', shortHint: '验证', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'option':
      return {
        defaultKind: 'pro',
        presets: [
          { id: 'add_pro', kind: 'pro', label: '支撑论据', shortHint: '论据', icon: '⚖️', colorVar: '--tg-pro' },
          { id: 'add_con', kind: 'con', label: '潜在顾虑', shortHint: '顾虑', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_action', kind: 'action', label: '落地行动', shortHint: '行动', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'con':
      return {
        defaultKind: 'action',
        presets: [
          { id: 'add_action', kind: 'action', label: '应对行动', shortHint: '预案', icon: '▸', colorVar: '--tg-action' },
          { id: 'add_option', kind: 'option', label: '替代方案', shortHint: '替代', icon: '❖', colorVar: '--tg-option' },
          { id: 'add_fact', kind: 'fact', label: '边界事实', shortHint: '边界', icon: '◈', colorVar: '--tg-fact' },
        ],
      };

    case 'pro':
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '事实依据', shortHint: '依据', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_con', kind: 'con', label: '限定条件', shortHint: '限定', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_action', kind: 'action', label: '验证动作', shortHint: '验证', icon: '▸', colorVar: '--tg-action' },
        ],
      };

    case 'action':
      return {
        defaultKind: 'action',
        presets: [
          { id: 'add_action', kind: 'action', label: '执行子步骤', shortHint: '子步骤', icon: '▸', colorVar: '--tg-action' },
          { id: 'add_con', kind: 'con', label: '执行卡点', shortHint: '卡点', icon: '⚠️', colorVar: '--tg-con' },
          { id: 'add_fact', kind: 'fact', label: '验收标准', shortHint: '验收', icon: '◈', colorVar: '--tg-fact' },
        ],
      };

    case 'source':
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '文献摘录', shortHint: '摘录', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_issue', kind: 'issue', label: '延伸问题', shortHint: '问题', icon: '🎯', colorVar: '--tg-issue' },
          { id: 'add_option', kind: 'option', label: '借鉴路线', shortHint: '路线', icon: '❖', colorVar: '--tg-option' },
        ],
      };

    case 'formula':
      return {
        defaultKind: 'formula',
        presets: [
          { id: 'add_formula', kind: 'formula', label: '推导公式', shortHint: '公式', icon: '∑', colorVar: '--tg-formula' },
          { id: 'add_fact', kind: 'fact', label: '符号释义', shortHint: '释义', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_con', kind: 'con', label: '成立边界', shortHint: '边界', icon: '⚠️', colorVar: '--tg-con' },
        ],
      };

    case 'fact':
    case 'ghost_question':
    default:
      return {
        defaultKind: 'fact',
        presets: [
          { id: 'add_fact', kind: 'fact', label: '事实·知识', shortHint: '事实', icon: '◈', colorVar: '--tg-fact' },
          { id: 'add_formula', kind: 'formula', label: '数学公式', shortHint: '公式', icon: '∑', colorVar: '--tg-formula' },
          { id: 'add_option', kind: 'option', label: '衍生方案', shortHint: '方案', icon: '❖', colorVar: '--tg-option' },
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
