/** 运行时窄化基础守卫：严格区分普通键值对象与 null / 数组。 */
export function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
