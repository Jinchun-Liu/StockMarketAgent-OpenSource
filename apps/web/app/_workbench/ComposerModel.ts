import type { components } from "@/lib/api/openapi.generated";

export type Schema = components["schemas"];
export type Request = Schema["ResearchRequestCreateV3"];
export type Template = Schema["ResearchTemplateV3"];
export type Options = Omit<Schema["ResearchTemplateUpsertV3"], "name">;
export type Material = Schema["UserMaterialV3"];
export type Candidate = Schema["InstrumentResolveCandidateV3"];
export type Method = Schema["MethodCatalogItemV3"];
export type Upload = Schema["MaterialUploadRequestV3"];
export const version = { schema_version: "3.0" } as const;
export const defaultOptions: Options = {
  ...version, depth: "standard", source_policy: "official_disclosures_only",
  allowed_sources: [], method_preferences: { ...version, required: [], excluded: [], auto_enabled: true },
  output: { ...version, layout: "one_page", style: "plain", language: "zh-CN" },
};
export const depthLabels = { quick: "快速了解", standard: "标准研究", deep: "深度研究" };
// Under v3.2, sec-edgar also admits US EOD lookup for authorized market users.
// Keep the same two refs for preflight and creation, including legacy saved scopes.
export const webScope = { source_policy: "custom", allowed_sources: ["sec-edgar", "governed-web"] } satisfies Pick<Options, "source_policy" | "allowed_sources">;
export function isWebScope(options: Pick<Options, "source_policy" | "allowed_sources">) {
  return options.source_policy === "custom" && options.allowed_sources?.length === 2 &&
    webScope.allowed_sources.every(id => options.allowed_sources?.includes(id));
}
export function canSearchWeb(bootstrap: Pick<Schema["WorkbenchBootstrapV3"], "mode" | "permissions">) {
  return bootstrap.mode === "live_astra" &&
    bootstrap.permissions.allow_governed_web &&
    bootstrap.permissions.allow_external_model_export &&
    bootstrap.permissions.enabled_plugin_ids.includes("governed-web");
}
export function defaultScopeFor(bootstrap: Pick<Schema["WorkbenchBootstrapV3"], "mode" | "permissions">): Pick<Options, "source_policy" | "allowed_sources"> {
  if (bootstrap.mode !== "live_astra") {
    return { source_policy: defaultOptions.source_policy, allowed_sources: defaultOptions.allowed_sources ?? [] };
  }
  return canSearchWeb(bootstrap) ? webScope : { source_policy: "authorized_all", allowed_sources: [] };
}
export function defaultOptionsFor(bootstrap: Pick<Schema["WorkbenchBootstrapV3"], "mode" | "permissions">): Options {
  return { ...defaultOptions, ...defaultScopeFor(bootstrap) };
}
export const sourceLabels = {
  official_disclosures_only: "只看正式披露", attachments_only: "仅附件",
  authorized_all: "全部已授权来源", custom: "自定义来源",
};
export const layoutLabels = { one_page: "一页摘要", full: "专业全文", comparison_table: "同口径对比表" };

// Whitelist reusable settings. Never serialize question text, attachments or permissions into templates.
export function optionsFrom(data: Request | Template): Options {
  return {
    ...version, preset_id: data.preset_id ?? null,
    source_policy: data.source_policy, allowed_sources: data.allowed_sources ?? [],
    method_preferences: data.method_preferences ?? defaultOptions.method_preferences,
    depth: data.depth, output: data.output ?? defaultOptions.output,
  };
}

export function materialLimit(sizes: number[]) {
  if (sizes.length > 5) return "最多添加 5 个附件，请先移除多余资料。";
  if (sizes.some(size => size > 20 * 1024 ** 2)) return "单个文件不能超过 20 MiB，请拆分后重试。";
  if (sizes.reduce((total, size) => total + size, 0) > 50 * 1024 ** 2) return "附件合计不能超过 50 MiB，请减少资料。";
}

export function selection(kind: Upload["kind"], value: string): Schema["MaterialSelectionScopeV3"] {
  const parts = value.split(/[,，]/).map(part => part.trim()).filter(Boolean);
  if (kind === "xlsx") return { ...version, selected_sheets: [...new Set(parts)] };
  const pages = new Set<number>();
  for (const part of parts) {
    const match = /^(\d+)(?:\s*[-–]\s*(\d+))?$/.exec(part);
    const first = Number(match?.[1]);
    const last = Number(match?.[2] ?? first);
    if (!first || last < first || !Number.isSafeInteger(last) || last - first > 10000) {
      throw new Error("请输入有效页码，例如 1-3, 6。");
    }
    for (let i = first; i <= last; i++) pages.add(i);
  }
  return { ...version, selected_pages: [...pages] };
}

export function base64(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] ?? "");
    reader.onerror = () => reject(new Error("无法读取文件，请重新选择。"));
    reader.readAsDataURL(blob);
  });
}

export function message(error: unknown) {
  return error instanceof Error ? error.message : "暂时无法连接，请重试。";
}

export function localConflict(request: Request): Schema["ResearchPreflightResultV3"] | undefined {
  const q = request.question.replace(/\s/g, "");
  const attachments = /[仅只](?:看|用|研究)?附件/.test(q);
  const official = /[仅只](?:看|用|研究)?正式披露/.test(q);
  const target = attachments ? "attachments_only" : official ? "official_disclosures_only" : null;
  if (!target || request.source_policy === target) return;
  return {
    ...version, requires_confirmation: true, reason: "文字要求与所选来源不同，请确认本次范围。",
    options: [
      { ...version, resolution: attachments ? "use_attachments" : "use_official", source_policy: target, label: attachments ? "只看附件" : "只看正式披露" },
      { ...version, resolution: "use_manual", source_policy: request.source_policy, label: "使用手选范围" },
    ],
  };
}
