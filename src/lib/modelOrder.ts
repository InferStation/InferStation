// 2026-11 models added to the weekly bench. Their display names come from
// bench/registry.yaml (`name`) unchanged; see canonicalModelName.
export const REGISTRY_NAMED_MODELS = [
  "qwen4-35b-a3b",
  "lfm3-1.7b",
  "nemotron-3.5-super-vl-120b-a12b",
  "lfm2.5-24b-a2b",
  "nemotron-3.5-bolt-74b-a9b",
  "minicpm-v-4.7-35b-a3b",
  "minicpm-v-4.7-1b",
  "nemotron-3.5-bolt-e4b",
  "mimo-v2.6-distill-qwen-9b",
  "minicpm5-2b",
  "ling-3.0-tiny",
  "qwen3.8-flash-next",
  "granite-4.2-30b",
  "granite-4.2-8b",
  "qwen3.8-27b",
  "ling-3.0-flash",
  "nemotron-3.5-lightning-30b-a3b",
  "deepseek-v4-flash-0731",
];

export const MODEL_RELEASE_ORDER = [
  ...REGISTRY_NAMED_MODELS,
  "mimo-v2.5",
  "qwen3.6-27b",
  "qwen3.6-35b-a3b",
  "diffusiongemma-26b-a4b",
  "gemma-4-26b-a4b-it",
  "gemma-4-31b-it",
  "step-3.5-flash",
  "qwen3-32b",
  "qwen3-30b-a3b",
  "qwen3-14b",
  "qwen3-8b",
  "qwen3-4b",
  "llama-3.3-70b-instruct",
  "llama-3.1-8b-instruct",
];

export function modelReleaseRank(slug: string): number {
  const i = MODEL_RELEASE_ORDER.indexOf((slug || "").toLowerCase());
  return i < 0 ? MODEL_RELEASE_ORDER.length : i;
}
