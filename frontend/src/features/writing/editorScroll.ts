export interface RevealRectParams {
  containerTop: number;
  containerHeight: number;
  scrollTop: number;
  scrollHeight: number;
  targetTop: number;
  targetHeight: number;
  padding?: number;
}

/**
 * 计算将目标元素/高亮切片平滑滚入容器可视带所需的 scrollTop；
 * 若目标已完整位于留白后的可视区内，则返回 null 以避免悬停抖动。
 */
export function computeScrollTopToRevealRect(params: RevealRectParams): number | null {
  const {
    containerTop,
    containerHeight,
    scrollTop,
    scrollHeight,
    targetTop,
    targetHeight,
  } = params;
  if (containerHeight <= 0 || scrollHeight <= containerHeight + 1) {
    return null;
  }
  const pad = Math.min(params.padding ?? 28, Math.max(0, (containerHeight - 16) / 2));
  const targetBottom = targetTop + targetHeight;
  const visibleTop = containerTop + pad;
  const visibleBottom = containerTop + containerHeight - pad;
  if (targetTop >= visibleTop && targetBottom <= visibleBottom) {
    return null;
  }
  const rawDelta =
    targetHeight > containerHeight - pad * 2
      ? targetTop - visibleTop
      : targetTop + targetHeight / 2 - (containerTop + containerHeight / 2);
  const maxScrollTop = Math.max(0, scrollHeight - containerHeight);
  const nextScrollTop = Math.max(0, Math.min(maxScrollTop, scrollTop + rawDelta));
  return Math.abs(nextScrollTop - scrollTop) < 2 ? null : nextScrollTop;
}

export interface ScrollEdgeState {
  hasTopOverflow: boolean;
  hasBottomOverflow: boolean;
}

/**
 * 判断可滚动容器的顶部/底部是否仍有未滚入可视区的内容，供渐隐遮罩与滚动提示复用。
 */
export function computeScrollEdgeState(
  scrollTop: number,
  clientHeight: number,
  scrollHeight: number,
  thresholdPx = 4,
): ScrollEdgeState {
  const maxScroll = Math.max(0, scrollHeight - clientHeight);
  if (maxScroll <= thresholdPx) {
    return { hasTopOverflow: false, hasBottomOverflow: false };
  }
  return {
    hasTopOverflow: scrollTop > thresholdPx,
    hasBottomOverflow: scrollTop < maxScroll - thresholdPx,
  };
}
