import Link from "next/link";

interface ModelDoc {
  slug: string;
  name: string;
  vendor: string;
  arch: string;
  tagline: string;
  badges: { label: string; tone?: "default" | "emerald" | "amber" | "violet" }[];
  hosts: string[];
  engines: string[];
  quantCount: number;
}

const BOTH_HOSTS = ["NVIDIA DGX Spark (GB10, 128 GB)", "AMD Strix Halo (128 GB)"];
const WEEKLY_HOSTS = [...BOTH_HOSTS, "NVIDIA RTX 4090", "AMD Radeon AI PRO R9700"];
const ENG_LLAMA4 = ["llama.cpp CUDA", "llama.cpp Vulkan", "llama.cpp HIP/ROCm"];
const ENG_FULL   = [...ENG_LLAMA4, "vLLM"];

const MODELS: ModelDoc[] = [
  // BEGIN weekly-2026-11 (scripts/gen-weekly-model-docs.py)
  {
    slug: "qwen3-8-27b",
    name: "Qwen3.8-27B",
    vendor: "Alibaba Qwen",
    arch: "Dense 27B",
    tagline: "UD-Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "Dense 27B", tone: "violet" }, { label: "UD-Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "qwen3-8-flash-next",
    name: "Qwen3.8-Flash-Next",
    vendor: "Alibaba Qwen",
    arch: "Mixture of experts",
    tagline: "UD-Q3_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE", tone: "violet" }, { label: "UD-Q3_K_XL" }],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "deepseek-v4-flash-0731",
    name: "DeepSeek-V4-Flash-0731",
    vendor: "DeepSeek",
    arch: "Mixture of experts",
    tagline: "UD-Q2_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE", tone: "violet" }, { label: "UD-Q2_K_XL" }],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "nemotron-3-5-super-vl-120b-a12b",
    name: "Nemotron-3.5-Super-VL-120B-A12B",
    vendor: "NVIDIA",
    arch: "MoE · 120B total / 12B active · vision-language",
    tagline: "UD-Q4_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE 120B / 12B", tone: "violet" }, { label: "UD-Q4_K_XL" }, { label: "vision", tone: "amber" }],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "nemotron-3-5-bolt-74b-a9b",
    name: "Nemotron-3.5-Bolt-74B-A9B",
    vendor: "NVIDIA",
    arch: "MoE · 74B total / 9B active",
    tagline: "UD-Q4_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE 74B / 9B", tone: "violet" }, { label: "UD-Q4_K_XL" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "nemotron-3-5-lightning-30b-a3b",
    name: "Nemotron-3.5-Lightning-30B-A3B",
    vendor: "NVIDIA",
    arch: "MoE · 30B total / 3B active",
    tagline: "Q4_0 GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE 30B / 3B", tone: "violet" }, { label: "Q4_0" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "nemotron-3-5-bolt-e4b",
    name: "Nemotron-3.5-Bolt-E4B",
    vendor: "NVIDIA",
    arch: "Small model (E4B)",
    tagline: "UD-Q4_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "E4B", tone: "violet" }, { label: "UD-Q4_K_XL" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "minicpm-v-4-7-35b-a3b",
    name: "MiniCPM-V-4.7-35B-A3B",
    vendor: "OpenBMB",
    arch: "MoE · 35B total / 3B active · vision-language",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE 35B / 3B", tone: "violet" }, { label: "Q4_K_M" }, { label: "vision", tone: "amber" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "minicpm-v-4-7-1b",
    name: "MiniCPM-V-4.7-1B",
    vendor: "OpenBMB",
    arch: "1B · vision-language",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "1B", tone: "violet" }, { label: "Q4_K_M" }, { label: "vision", tone: "amber" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "minicpm5-2b",
    name: "MiniCPM5-2B",
    vendor: "OpenBMB",
    arch: "2B",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "2B", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "ling-3-0-flash",
    name: "Ling-3.0-flash",
    vendor: "inclusionAI",
    arch: "Mixture of experts",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "ling-3-0-tiny",
    name: "Ling-3.0-tiny",
    vendor: "inclusionAI",
    arch: "Small model",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "Small", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "granite-4-2-30b",
    name: "Granite-4.2-30B",
    vendor: "IBM",
    arch: "30B",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "30B", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "granite-4-2-8b",
    name: "Granite-4.2-8B",
    vendor: "IBM",
    arch: "8B",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "8B", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "lfm2-5-24b-a2b",
    name: "LFM2.5-24B-A2B",
    vendor: "Liquid AI",
    arch: "MoE · 24B total / 2B active",
    tagline: "UD-Q4_K_XL GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "MoE 24B / 2B", tone: "violet" }, { label: "UD-Q4_K_XL" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "lfm3-1-7b",
    name: "LFM3-1.7B",
    vendor: "Liquid AI",
    arch: "1.7B",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "1.7B", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "mimo-v2-6-distill-qwen-9b",
    name: "MiMo-V2.6-Distill-Qwen-9B",
    vendor: "Xiaomi MiMo",
    arch: "Dense 9B (Qwen base, distilled from MiMo-V2.6)",
    tagline: "Q4_K_M GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).",
    badges: [{ label: "Dense 9B", tone: "violet" }, { label: "Q4_K_M" }],
    hosts: WEEKLY_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  // END weekly-2026-11
  {
    slug: "qwen3-6-35b-a3b",
    name: "Qwen3.6-35B-A3B",
    vendor: "Alibaba Qwen",
    arch: "MoE 256E · 8 active · hybrid linear+full attn · MTP=1 · vision",
    tagline:
      "35B-parameter MoE with ~3B active per token, 40 layers (30 linear / 10 full attn), 256K context, native BF16, vision encoder.",
    badges: [
      { label: "MoE 35B / 3B", tone: "violet" },
      { label: "256K ctx" },
      { label: "BF16 native", tone: "emerald" },
      { label: "vision · MTP=1", tone: "amber" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_FULL,
    quantCount: 24,
  },
  {
    slug: "qwen3-6-27b",
    name: "Qwen3.6-27B",
    vendor: "Alibaba Qwen",
    arch: "Dense 27B · next-gen Qwen3.6 architecture",
    tagline: "27B dense Qwen3.6 with 22 GGUF quant tiers plus BF16 safetensors; covered on all four engines.",
    badges: [
      { label: "Dense 27B", tone: "violet" },
      { label: "256K ctx" },
      { label: "BF16 native", tone: "emerald" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_FULL,
    quantCount: 22,
  },
  {
    slug: "qwen3-30b-a3b",
    name: "Qwen3-30B-A3B",
    vendor: "Alibaba Qwen",
    arch: "MoE · 30B total / ~3B active",
    tagline: "Qwen3 MoE, Q4_K_M sweep across CUDA / Vulkan / HIP on both Spark and Halo.",
    badges: [
      { label: "MoE 30B / 3B", tone: "violet" },
      { label: "128K ctx" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "qwen3-32b",
    name: "Qwen3-32B",
    vendor: "Alibaba Qwen",
    arch: "Dense 32B · GQA",
    tagline: "Largest dense Qwen3, Q4_K_M sweep on all four llama.cpp backends across both hosts.",
    badges: [
      { label: "Dense 32B", tone: "violet" },
      { label: "128K ctx" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "qwen3-14b",
    name: "Qwen3-14B",
    vendor: "Alibaba Qwen",
    arch: "Dense 14B · GQA",
    tagline: "Mid-size dense Qwen3, Q4_K_M sweep on all four llama.cpp backends.",
    badges: [
      { label: "Dense 14B", tone: "violet" },
      { label: "128K ctx" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "qwen3-8b",
    name: "Qwen3-8B",
    vendor: "Alibaba Qwen",
    arch: "Dense 8B · GQA",
    tagline: "Compact dense Qwen3, Q4_K_M sweep on CUDA / Vulkan / HIP across both hosts.",
    badges: [
      { label: "Dense 8B", tone: "violet" },
      { label: "128K ctx" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 1,
  },
  {
    slug: "qwen3-4b",
    name: "Qwen3-4B",
    vendor: "Alibaba Qwen",
    arch: "Dense 4B · GQA",
    tagline: "Wide-coverage sweep target: 26 GGUF quant tiers from UD-IQ1_S up to BF16 on both Spark and Halo.",
    badges: [
      { label: "Dense 4B", tone: "violet" },
      { label: "26 quants" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 26,
  },
  {
    slug: "gemma-4-26b-a4b-it",
    name: "Gemma-4-26B-A4B-it",
    vendor: "Google Gemma",
    arch: "MoE · 26B total / ~4B active · instruct",
    tagline: "Gemma-4 MoE instruction-tuned. 21 GGUF quants plus BF16 vLLM on both hosts.",
    badges: [
      { label: "MoE 26B / 4B", tone: "violet" },
      { label: "Instruct" },
      { label: "BF16 native", tone: "emerald" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_FULL,
    quantCount: 21,
  },
  {
    slug: "llama-3-3-70b-instruct",
    name: "Llama-3.3-70B-Instruct",
    vendor: "Meta Llama",
    arch: "Dense 70B · GQA · instruct",
    tagline: "Meta Llama 3.3 70B Instruct at Q4_K_M and Q8_0 on all four llama.cpp backends across both hosts.",
    badges: [
      { label: "Dense 70B", tone: "violet" },
      { label: "Instruct" },
      { label: "128K ctx" },
    ],
    hosts: BOTH_HOSTS,
    engines: ENG_LLAMA4,
    quantCount: 2,
  },
];

function Badge({ children, tone = "default" }: { children: React.ReactNode; tone?: "default" | "emerald" | "amber" | "violet" }) {
  const map = {
    default: "border-zinc-300 bg-zinc-50 text-zinc-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300",
    emerald: "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950/40 dark:text-emerald-300",
    amber:   "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-300",
    violet:  "border-violet-300 bg-violet-50 text-violet-800 dark:border-violet-800 dark:bg-violet-950/40 dark:text-violet-300",
  } as const;
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${map[tone]}`}>
      {children}
    </span>
  );
}

export default function DocsIndex() {
  return (
    <div className="py-12 sm:py-16">
      <header className="flex flex-col gap-4 border-b border-zinc-200 pb-10 dark:border-zinc-800">
        <p className="text-[11px] uppercase tracking-widest text-zinc-500">Docs</p>
        <h1 className="text-4xl font-semibold tracking-tight sm:text-5xl">Model Docs</h1>
        <p className="max-w-3xl text-base text-zinc-600 dark:text-zinc-400">
          For each model under test: exact weight repo and file list, host hardware and driver
          stack, engine images with pinned commits, the verbatim benchmark command lines, and a
          link to the raw run records. Every chart bar on{" "}
          <Link className="underline underline-offset-2" href="/charts">/charts</Link> is reproducible from one of these recipes.
        </p>
        <div className="flex flex-wrap gap-3 text-sm">
          <Link
            href="/docs/methodology"
            className="rounded-md border border-zinc-300 px-3 py-1.5 hover:bg-zinc-100 dark:border-zinc-700 dark:hover:bg-zinc-900"
          >
            Methodology
          </Link>
        </div>
      </header>

      <section className="mt-10">
        <div className="mb-3 flex items-baseline justify-between">
          <h2 className="text-xs uppercase tracking-widest text-zinc-500">Models</h2>
          <span className="text-[11px] text-zinc-500">{MODELS.length} model · more on the way</span>
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {MODELS.map((m) => (
            <Link
              key={m.slug}
              href={`/docs/${m.slug}`}
              className="group flex flex-col gap-4 rounded-lg border border-zinc-200 bg-white p-5 transition hover:border-zinc-400 dark:border-zinc-800 dark:bg-zinc-950 dark:hover:border-zinc-600"
            >
              <div>
                <div className="text-[11px] uppercase tracking-widest text-zinc-500">{m.vendor}</div>
                <h3 className="mt-1 text-xl font-semibold tracking-tight group-hover:underline">{m.name}</h3>
                <p className="mt-2 text-sm text-zinc-600 dark:text-zinc-400">{m.tagline}</p>
              </div>

              <div className="flex flex-wrap gap-1.5">
                {m.badges.map((b) => (
                  <Badge key={b.label} tone={b.tone}>{b.label}</Badge>
                ))}
              </div>

              <dl className="mt-1 grid grid-cols-2 gap-x-4 gap-y-2 border-t border-zinc-200 pt-3 text-xs dark:border-zinc-800">
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-zinc-500">Architecture</dt>
                  <dd className="mt-0.5 font-mono text-[11.5px] text-zinc-700 dark:text-zinc-300">{m.arch}</dd>
                </div>
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-zinc-500">Quants benched</dt>
                  <dd className="mt-0.5 font-mono text-[11.5px] tabular-nums text-zinc-700 dark:text-zinc-300">{m.quantCount}</dd>
                </div>
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-zinc-500">Hosts</dt>
                  <dd className="mt-0.5 font-mono text-[11.5px] text-zinc-700 dark:text-zinc-300">
                    {m.hosts.join(" · ")}
                  </dd>
                </div>
                <div>
                  <dt className="text-[10px] uppercase tracking-wide text-zinc-500">Engines</dt>
                  <dd className="mt-0.5 font-mono text-[11.5px] text-zinc-700 dark:text-zinc-300">
                    {m.engines.join(" · ")}
                  </dd>
                </div>
              </dl>

              <div className="mt-1 inline-flex items-center text-xs font-medium text-zinc-500 group-hover:text-zinc-900 dark:group-hover:text-zinc-100">
                Read the Doc
              </div>
            </Link>
          ))}
        </div>
      </section>
    </div>
  );
}
