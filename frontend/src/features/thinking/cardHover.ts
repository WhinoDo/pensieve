export interface HoverTargetLike {
  contains?: (node: unknown) => boolean;
  matches?: (selector: string) => boolean;
}

/**
 * Determine whether a card's mouseleave event is spurious (pointer moved to a
 * descendant or the card shell still matches `:hover` during streaming DOM churn).
 */
export function shouldIgnoreCardMouseLeave(
  currentTarget: unknown,
  relatedTarget: unknown,
): boolean {
  if (!currentTarget || typeof currentTarget !== 'object') {
    return false;
  }
  const target = currentTarget as HoverTargetLike;
  if (
    relatedTarget !== null &&
    relatedTarget !== undefined &&
    typeof target.contains === 'function'
  ) {
    try {
      if (target.contains(relatedTarget)) {
        return true;
      }
    } catch {
      // Ignore non-Node relatedTarget values rejected by native contains()
    }
  }
  if (typeof target.matches === 'function') {
    try {
      if (target.matches(':hover')) {
        return true;
      }
    } catch {
      // Ignore environments without :hover selector support
    }
  }
  return false;
}

/**
 * Guard hover clearing so a delayed mouseleave from a previously hovered card
 * cannot wipe out the active hover state owned by another card.
 */
export function shouldClearHoveredNode(
  currentOwnerId: string | null,
  leavingNodeId: string,
): boolean {
  return currentOwnerId !== null && currentOwnerId === leavingNodeId;
}
