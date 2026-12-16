import { useEffect, useState } from 'react';

/** 主要输入为触屏（手机、无触控板的平板）：键盘快捷键、拖入文件和选择文件夹在这类设备上通常不可用。 */
const TOUCH_INPUT_QUERY = '(hover: none) and (pointer: coarse)';

function matchesTouch(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia(TOUCH_INPUT_QUERY).matches;
}

/** 跟随系统输入方式变化（如平板接上或拔下触控板），只决定提示文案和入口显示，不改变功能。 */
export function useTouchInput(): boolean {
  const [touch, setTouch] = useState(matchesTouch);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return;
    const media = window.matchMedia(TOUCH_INPUT_QUERY);
    const update = () => setTouch(media.matches);
    update();
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);
  return touch;
}
