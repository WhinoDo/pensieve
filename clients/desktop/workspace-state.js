'use strict';

function bounds(value) {
  if (!value || !['x', 'y', 'width', 'height'].every(key => typeof value[key] === 'number' && Number.isFinite(value[key]))) return null;
  const result = Object.fromEntries(['x', 'y', 'width', 'height'].map(key => [key, Math.round(value[key])]));
  if (!Object.values(result).every(Number.isSafeInteger) || result.width <= 0 || result.height <= 0 ||
      !Number.isSafeInteger(result.x + result.width) || !Number.isSafeInteger(result.y + result.height)) return null;
  return result;
}

/** Restore into an available Electron Display.workArea, including monitors left of the primary. */
function restoreWindowBounds(saved, displays) {
  const previous = bounds(saved);
  const areas = Array.isArray(displays) ? displays.map(display => bounds(display?.workArea)).filter(Boolean) : [];
  let area = areas[0] || { x: 0, y: 0, width: 1180, height: 800 };
  let overlap = 0;
  if (previous) {
    for (const candidate of areas) {
      const intersection = Math.max(0, Math.min(previous.x + previous.width, candidate.x + candidate.width) - Math.max(previous.x, candidate.x)) *
        Math.max(0, Math.min(previous.y + previous.height, candidate.y + candidate.height) - Math.max(previous.y, candidate.y));
      if (intersection > overlap) { overlap = intersection; area = candidate; }
    }
  }
  // A work area smaller than the usual minimum must still expose the whole window.
  const width = Math.min(area.width, Math.max(620, previous?.width ?? 1180));
  const height = Math.min(area.height, Math.max(480, previous?.height ?? 800));
  return {
    x: overlap ? Math.max(area.x, Math.min(previous.x, area.x + area.width - width)) : area.x + Math.floor((area.width - width) / 2),
    y: overlap ? Math.max(area.y, Math.min(previous.y, area.y + area.height - height)) : area.y + Math.floor((area.height - height) / 2),
    width, height,
  };
}

/** Persist only the writing route (dated diary or thinking board), never an origin, credentials, extra query or fragment. */
function normalizeLastDiaryPath(value) {
  if (typeof value !== 'string') return null;
  const boardMatch = /^\/?write\?board=(board-[a-zA-Z0-9_-]{4,64})$/.exec(value);
  if (boardMatch && boardMatch[0] === value) {
    return `write?board=${boardMatch[1]}`;
  }
  const match = /^\/?write\?date=(\d{4})-(\d{2})-(\d{2})$/.exec(value);
  if (!match || match[0] !== value) return null;
  const [year, month, day] = match.slice(1).map(Number);
  const days = [31, year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > days[month - 1]) return null;
  return `write?date=${match[1]}-${match[2]}-${match[3]}`;
}

module.exports = { restoreWindowBounds, normalizeLastDiaryPath };
