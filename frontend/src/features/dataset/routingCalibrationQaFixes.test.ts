import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';
import { resolvePruneBoxMode } from './routingCaseInspector.ts';

function extractDeclarationsForSelector(css: string, selectorRegex: RegExp): string[] {
  const uncommented = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const bodies: string[] = [];
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  let match: RegExpExecArray | null;
  while ((match = blockRegex.exec(uncommented)) !== null) {
    const selector = match[1]!.trim();
    if (selectorRegex.test(selector)) {
      bodies.push(match[2]!);
    }
  }
  return bodies;
}

describe('Loop 3 Batch #10: RoutingCalibrationSection 布局与空框缺陷回归测试', () => {
  it('BUG-oop3wb-R2-2-c56680: 长画板溯源链接在内部标题 span 上省略并始终保留 ↗ 图标', () => {
    const tsx = fs.readFileSync(
      new URL('./RoutingCalibrationSection.tsx', import.meta.url),
      'utf8',
    );
    const css = fs.readFileSync(new URL('../../ui/workspace.css', import.meta.url), 'utf8');

    assert.match(tsx, /className="rc-source-link-title"/);
    assert.match(tsx, /className="rc-source-link-arrow"[^>]*>\s*↗\s*<\/span>/);
    assert.match(tsx, /className="rc-card-head-right"/);
    assert.doesNotMatch(
      tsx,
      /className="rc-card-head-right"\s+style=\{\{/,
      'rc-card-head-right layout rules should live in workspace.css',
    );

    const headRightCss = extractDeclarationsForSelector(css, /^\.rc-card-head-right$/).join('\n');
    assert.match(headRightCss, /\bmin-width\s*:\s*0\s*;/);
    assert.match(headRightCss, /\bmax-width\s*:\s*100%\s*;/);

    const statusPillCss = extractDeclarationsForSelector(css, /^\.rc-status-pill$/).join('\n');
    assert.match(statusPillCss, /\bflex-shrink\s*:\s*0\s*;/);

    const linkCss = extractDeclarationsForSelector(css, /^\.rc-source-link$/).join('\n');
    assert.match(linkCss, /\bdisplay\s*:\s*inline-flex\s*;/);
    assert.match(linkCss, /\bmin-width\s*:\s*0\s*;/);
    assert.match(linkCss, /\bmax-width\s*:\s*min\(240px,\s*100%\)\s*;/);
    assert.match(linkCss, /\boverflow\s*:\s*hidden\s*;/);
    assert.match(linkCss, /\bwhite-space\s*:\s*nowrap\s*;/);
    assert.doesNotMatch(
      linkCss,
      /\btext-overflow\s*:\s*ellipsis\s*;/,
      'text-overflow: ellipsis has no effect on flex container .rc-source-link',
    );

    const titleCss = extractDeclarationsForSelector(css, /^\.rc-source-link-title$/).join('\n');
    assert.match(titleCss, /\bmin-width\s*:\s*0\s*;/);
    assert.match(titleCss, /\boverflow\s*:\s*hidden\s*;/);
    assert.match(titleCss, /\btext-overflow\s*:\s*ellipsis\s*;/);
    assert.match(titleCss, /\bwhite-space\s*:\s*nowrap\s*;/);

    const arrowCss = extractDeclarationsForSelector(css, /^\.rc-source-link-arrow$/).join('\n');
    assert.match(arrowCss, /\bflex\s*:\s*0\s+0\s+auto\s*;/);
  });

  it('BUG-oop3wb-R2-8-b69e28: .rc-auth-inline 显式覆写全局 label 的 column 方向并保持行内居中', () => {
    const css = fs.readFileSync(new URL('../../ui/workspace.css', import.meta.url), 'utf8');

    const authCss = extractDeclarationsForSelector(css, /^\.rc-auth-inline$/).join('\n');
    assert.match(authCss, /\bdisplay\s*:\s*inline-flex\s*;/);
    assert.match(authCss, /\bflex-direction\s*:\s*row\s*;/);
    assert.match(authCss, /\balign-items\s*:\s*center\s*;/);
    assert.match(authCss, /\bwidth\s*:\s*auto\s*;/);
    assert.match(authCss, /\bgap\s*:\s*6px\s*;/);
    assert.match(authCss, /\bwhite-space\s*:\s*nowrap\s*;/);
    assert.match(authCss, /\bfont-size\s*:\s*11\.5px\s*;/);

    const checkboxCss = extractDeclarationsForSelector(
      css,
      /^\.rc-auth-inline\s*>\s*input\[type=['"]checkbox['"]\]$/,
    ).join('\n');
    assert.match(checkboxCss, /\bmargin\s*:\s*0\s*;/);
    assert.match(checkboxCss, /\bflex-shrink\s*:\s*0\s*;/);

    const footerActionsCss = extractDeclarationsForSelector(
      css,
      /^\.rc-card-footer-actions$/,
    ).join('\n');
    assert.match(footerActionsCss, /\bflex-shrink\s*:\s*0\s*;/);
  });

  it('BUG-oop3wb-R2-9-59b6ea: resolvePruneBoxMode 仅在存在待二选一或说明文案时返回非空模式', () => {
    // 待审删废卡（draft / needs_review）应展示二选一提示
    assert.equal(
      resolvePruneBoxMode({
        status: 'needs_review',
        review_mode: 'prune_disambiguate',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: null,
      }),
      'disambiguate',
    );
    assert.equal(
      resolvePruneBoxMode({
        status: 'draft',
        review_mode: 'standard',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: null,
      }),
      'disambiguate',
    );

    // 自动撤销 / 模型写差了保留对应说明文案
    assert.equal(
      resolvePruneBoxMode({
        status: 'revoked',
        review_mode: 'prune_disambiguate',
        signal_kind: 'wheel_noise_prune',
        retract_reason: 'auto_retracted_rewrite',
        prune_resolution: null,
      }),
      'auto_retracted_rewrite',
    );
    assert.equal(
      resolvePruneBoxMode({
        status: 'rejected',
        review_mode: 'prune_disambiguate',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: 'bad_model_output',
      }),
      'bad_model_output',
    );

    // 已确认删废卡（confirm_no_card 或 null）以及无文案终态不得渲染空白 .rc-prune-box
    assert.equal(
      resolvePruneBoxMode({
        status: 'approved',
        review_mode: 'prune_disambiguate',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: 'confirm_no_card',
      }),
      null,
    );
    assert.equal(
      resolvePruneBoxMode({
        status: 'approved',
        review_mode: 'standard',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: null,
      }),
      null,
    );
    assert.equal(
      resolvePruneBoxMode({
        status: 'source_stale',
        review_mode: 'prune_disambiguate',
        signal_kind: 'wheel_noise_prune',
        retract_reason: null,
        prune_resolution: null,
      }),
      null,
    );

    // 非删废卡样本始终返回 null
    assert.equal(
      resolvePruneBoxMode({
        status: 'needs_review',
        review_mode: 'standard',
        signal_kind: 'wheel_diverge_escalation',
        retract_reason: null,
        prune_resolution: null,
      }),
      null,
    );

    const tsx = fs.readFileSync(
      new URL('./RoutingCalibrationSection.tsx', import.meta.url),
      'utf8',
    );
    assert.match(tsx, /resolvePruneBoxMode\(/);
    assert.match(tsx, /\{pruneBoxMode\s*\?\s*\(\s*<div className="rc-prune-box">/);
    assert.doesNotMatch(tsx, /\{isPruneDisambiguate\s*\?\s*\(\s*<div className="rc-prune-box">/);
  });
});
