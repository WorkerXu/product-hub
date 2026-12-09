import type { CategorySpec, NodeSpec } from "@/protocol/types";
import { NODE_CATEGORIES_EN_US, NODE_SPECS_EN_US, SCALAR_LABELS_EN_US } from "./locales/en-US/nodeSpecs";
import type { AppLocale } from "./types";

export function localizeCategory(category: CategorySpec, locale: AppLocale): CategorySpec {
  if (locale === "zh-CN") return category;
  const entry = NODE_CATEGORIES_EN_US[category.key];
  if (!entry) return category;
  return {
    ...category,
    label: entry.label || category.label,
    description: entry.description || category.description,
  };
}

export function localizeNodeSpec<T extends NodeSpec>(spec: T, locale: AppLocale): T {
  if (locale === "zh-CN") return spec;
  const presetTarget = (spec as T & { preset?: { target?: string } }).preset?.target;
  const entry = NODE_SPECS_EN_US[spec.type];
  if (!entry && !presetTarget) return spec;

  let label = entry?.label ?? spec.label;
  let description = entry?.description ?? spec.description;

  if (spec.type === "extract.scalar" && presetTarget) {
    const presetEn = SCALAR_LABELS_EN_US[presetTarget];
    if (presetEn) label = presetEn;
    const targetOptionEn = entry?.params?.target?.options?.[presetTarget];
    if (targetOptionEn) description = targetOptionEn;
  }

  const outputHandles = entry?.outputHandles
    ? spec.outputHandles.map((handle) => ({
        ...handle,
        label: entry.outputHandles?.[handle.id] ?? handle.label,
      }))
    : spec.outputHandles;

  const params = entry?.params
    ? spec.params.map((param) => {
        const paramEntry = entry.params?.[param.key];
        if (!paramEntry) return param;
        const options =
          param.options && paramEntry.options
            ? param.options.map((opt) => ({
                ...opt,
                label: paramEntry.options?.[opt.value] ?? opt.label,
              }))
            : param.options;
        return {
          ...param,
          label: paramEntry.label ?? param.label,
          placeholder: paramEntry.placeholder ?? param.placeholder,
          ...(options ? { options } : {}),
        };
      })
    : spec.params;

  const keywords =
    entry?.keywords && entry.keywords.length > 0
      ? Array.from(new Set([...(spec.keywords ?? []), ...entry.keywords]))
      : spec.keywords;

  return {
    ...spec,
    label,
    description,
    keywords,
    outputHandles,
    params,
  };
}

export function localizeScalarPresetLabel(target: string, fallbackZh: string, locale: AppLocale): string {
  if (locale === "zh-CN") return fallbackZh;
  return SCALAR_LABELS_EN_US[target] ?? fallbackZh;
}

export function isBuiltinDefaultNodeLabel(
  nodeType: string,
  nodeLabel: string,
  builtinZhLabel?: string,
  scalarPresetTarget?: string,
): boolean {
  if (!nodeLabel) return false;
  if (builtinZhLabel && nodeLabel === builtinZhLabel) return true;
  const enEntry = NODE_SPECS_EN_US[nodeType];
  if (enEntry?.label && nodeLabel === enEntry.label) return true;
  if (scalarPresetTarget && SCALAR_LABELS_EN_US[scalarPresetTarget] === nodeLabel) return true;
  return false;
}
