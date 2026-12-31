export type Locale = 'en' | 'zh-CN' | 'zh-TW';
export const languages: Record<Locale, string>;
export function locale(value?: string): Locale;
export function translate(language: Locale, key: string, values?: Record<string, string | number>): string;
