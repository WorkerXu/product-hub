export type AppLocale = "zh-CN" | "en-US";
export type LanguagePreference = "system" | AppLocale;
export type TranslationParams = Record<string, string | number | boolean | null | undefined>;

export const SUPPORTED_LOCALES: ReadonlyArray<{ code: AppLocale; label: string }> = [
  { code: "zh-CN", label: "简体中文" },
  { code: "en-US", label: "English" },
] as const;

export interface LocalizedCategoryText {
  label: string;
  description: string;
}

export interface LocalizedParamText {
  label?: string;
  placeholder?: string;
  options?: Record<string, string>;
}

export interface LocalizedNodeSpecText {
  label?: string;
  description?: string;
  keywords?: string[];
  outputHandles?: Record<string, string>;
  params?: Record<string, LocalizedParamText>;
}
