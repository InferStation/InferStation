#!/usr/bin/env python3
"""Generate /docs pages for the 2026-11 weekly-bench models from bench/registry.yaml.

Each page describes what the weekly bench runs for the model (one GGUF quant,
llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent requests). Measured numbers
live on the Performance pages, not here. Re-run after editing MODELS or the
registry entries:

    python3 scripts/gen-weekly-model-docs.py
"""
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REG = yaml.safe_load((ROOT / "bench/registry.yaml").read_text())
DOCS = ROOT / "src/app/docs"

# slug: (vendor, base repo, kind, size badge, extra badges, arch line)
MODELS = {
    "qwen3.8-27b": ("Alibaba Qwen", "Qwen/Qwen3.8-27B", "Dense", "Dense 27B", [], "Dense 27B"),
    "qwen3.8-flash-next": ("Alibaba Qwen", "Qwen/Qwen3.8-Flash-Next", "MoE", "MoE", [], "Mixture of experts"),
    "deepseek-v4-flash-0731": ("DeepSeek", "deepseek-ai/DeepSeek-V4-Flash-0731", "MoE", "MoE", [], "Mixture of experts"),
    "nemotron-3.5-super-vl-120b-a12b": ("NVIDIA", "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16", "MoE", "MoE 120B / 12B", ["vision"], "MoE · 120B total / 12B active · vision-language"),
    "nemotron-3.5-bolt-74b-a9b": ("NVIDIA", "nvidia/NVIDIA-Nemotron-3.5-Bolt-74B-A9B-BF16", "MoE", "MoE 74B / 9B", [], "MoE · 74B total / 9B active"),
    "nemotron-3.5-lightning-30b-a3b": ("NVIDIA", "nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16", "MoE", "MoE 30B / 3B", [], "MoE · 30B total / 3B active"),
    "nemotron-3.5-bolt-e4b": ("NVIDIA", "nvidia/NVIDIA-Nemotron-3.5-Bolt-E4B-BF16", "Small", "E4B", [], "Small model (E4B)"),
    "minicpm-v-4.7-35b-a3b": ("OpenBMB", "openbmb/MiniCPM-V-4.7-35B-A3B", "MoE", "MoE 35B / 3B", ["vision"], "MoE · 35B total / 3B active · vision-language"),
    "minicpm-v-4.7-1b": ("OpenBMB", "openbmb/MiniCPM-V-4.7-1B", "Dense", "1B", ["vision"], "1B · vision-language"),
    "minicpm5-2b": ("OpenBMB", "openbmb/MiniCPM5-2B-GGUF", "Dense", "2B", [], "2B"),
    "ling-3.0-flash": ("inclusionAI", "inclusionAI/Ling-3.0-flash", "MoE", "MoE", [], "Mixture of experts"),
    "ling-3.0-tiny": ("inclusionAI", "inclusionAI/Ling-3.0-tiny-GGUF", "Small", "Small", [], "Small model"),
    "granite-4.2-30b": ("IBM", "ibm-granite/granite-4.2-30b", "Model", "30B", [], "30B"),
    "granite-4.2-8b": ("IBM", "ibm-granite/granite-4.2-8b", "Model", "8B", [], "8B"),
    "lfm2.5-24b-a2b": ("Liquid AI", "LiquidAI/LFM2.5-24B-A2B", "MoE", "MoE 24B / 2B", [], "MoE · 24B total / 2B active"),
    "lfm3-1.7b": ("Liquid AI", "LiquidAI/LFM3-1.7B", "Small", "1.7B", [], "1.7B"),
    "mimo-v2.6-distill-qwen-9b": ("Xiaomi MiMo", "XiaomiMiMo/MiMo-V2.6-Distill-Qwen-9B", "Dense", "Dense 9B", [], "Dense 9B (Qwen base, distilled from MiMo-V2.6)"),
}

ENGINE_ROWS = """    {engine:"llama.cpp",badge:{label:"CUDA",tone:"emerald"},host:"NVIDIA DGX Spark / RTX 4090",imageHtml:<span>ghcr.io/inferstation/llama-cuda-* (weekly)</span>,versionHtml:<span>exact image digest and llama.cpp commit recorded in each run</span>},
    {engine:"llama.cpp",badge:{label:"Vulkan"},host:"All weekly hosts",imageHtml:<span>ghcr.io/inferstation/llama-vulkan-* (weekly)</span>,versionHtml:<span>exact image digest and llama.cpp commit recorded in each run</span>},
    {engine:"llama.cpp",badge:{label:"HIP/ROCm",tone:"amber"},host:"AMD Strix Halo / Radeon AI PRO R9700",imageHtml:<span>ghcr.io/inferstation/llama-rocm-* (weekly)</span>,versionHtml:<span>exact image digest and llama.cpp commit recorded in each run</span>}"""


def docs_slug(slug: str) -> str:
    return slug.replace(".", "-")


def ts(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def plan():
    runs = [r for r in REG["runs"] if r.get("host") == "dgx-spark-01"]
    out = {}
    for slug in MODELS:
        rs = [r for r in runs if r["model"] == slug]
        if not rs:
            raise SystemExit(f"no weekly runs for {slug}")
        quant = rs[0]["quant"]
        limited = any(r.get("weekly_hosts") for r in rs)
        args = next((r.get("llama_args") for r in rs if r.get("llama_args")), "")
        out[slug] = (quant, limited, args)
    return out


def page(slug, quant, limited, args):
    vendor, base, kind, size, extra, arch = MODELS[slug]
    m = REG["models"][slug]
    name, gguf = m["name"], m["hf_repo"]
    fn = m["quants"][quant]["filename"]
    split = re.search(r"-00001-of-(\d{5})\.gguf$", fn)
    hosts_txt = "DGX Spark and Strix Halo only (128 GB unified memory)" if limited else "DGX Spark, Strix Halo, RTX 4090 and R9700"
    tagline = (f"{quant} GGUF in the weekly bench: llama.cpp CUDA / Vulkan / HIP at 1, 4, 16 and 32 "
               f"concurrent requests on {hosts_txt}.")
    badges = [f'{{label:{ts(size)},tone:"violet"}}', f'{{label:{ts(quant)}}}'] + [f'{{label:{ts(b)},tone:"amber"}}' for b in extra]
    caveats = [
        "One server per (quant, backend) serves the 1, 4, 16 and 32 concurrency points; prompts are 512 tokens of text and each request generates 128 tokens.",
    ]
    if limited:
        caveats.append("Too large for the 4090 and R9700 weekly GPU pools, so the weekly plan expands it to Spark and Halo only.")
    if args:
        caveats.append(f"llama-server runs with {args} so the weights load without mmap on 128 GB unified memory.")
    if split:
        caveats.append(f"The GGUF is split into {int(split.group(1))} files; the bench downloads every part and loads the first.")
    if extra:
        caveats.append("Vision-language model: the bench sends text prompts only, so the numbers are text generation speed.")
    caveat_js = ",\n    ".join(f"<>{c}</>" for c in caveats)
    hosts = '["halo", "spark"]'
    return f"""/* AUTO-GENERATED by scripts/gen-weekly-model-docs.py from bench/registry.yaml; do not hand-edit. */
import {{ ModelDocPage }} from "@/components/ModelDocPage";

export default function Doc() {{
  return <ModelDocPage
  slug={ts(docs_slug(slug))}
  name={ts(name)}
  vendor={ts(vendor)}
  kicker={ts(f"Model · {kind} · {vendor}")}
  tagline={{{ts(tagline)}}}
  badges={{[{", ".join(badges)}]}}
  links={{[{{label:"Original weights",href:{ts("https://huggingface.co/" + base)},primary:true,external:true}}, {{label:"GGUF quants",href:{ts("https://huggingface.co/" + gguf)},external:true}}]}}
  atGlance={{[
    {{label:"Weekly quant",value:{ts(quant)}}},
    {{label:"Concurrency",value:"1 / 4 / 16 / 32"}},
    {{label:"Hosts",value:{ts("2" if limited else "4")}}},
    {{label:"Engines",value:"3"}}
  ]}}
  overview={{[
    ["Vendor",{ts(vendor)}],
    ["Architecture",{ts(arch)}],
    ["Repo (original)",{ts(base)}],
    ["Repo (GGUF)",{ts(gguf)}],
    ["GGUF file",{ts(fn)}]
  ]}}
  quants={{[
    {{ name:{ts(quant)}, family:{ts("UD" if quant.startswith("UD-") else "Standard")} }}
  ]}}
  ggufRepo={ts(gguf)}
  hosts={{{hosts}}}
  engineRows={{[
{ENGINE_ROWS}
  ]}}
  reproduce={{[
    {{title:`Repository planner`,
     code:`# Preview the exact scenarios before dispatching a runner.
python3 scripts/bench-batch.py \\\\
  --filter='<host-profile>:{slug}:{quant}' \\\\
  --scope=all --dry-run

# Execute the reviewed plan through the bench-batch GitHub Actions workflow.
# Each published JSON records the exact command, image digest, and Actions log.`}}
  ]}}
  caveats={{[
    {caveat_js}
  ]}}
  />;
}}
"""


def main():
    p = plan()
    for slug, (quant, limited, args) in p.items():
        d = DOCS / docs_slug(slug)
        d.mkdir(exist_ok=True)
        (d / "page.tsx").write_text(page(slug, quant, limited, args))
    # docs index + sidebar
    nav_lines, idx_lines = [], []
    for slug, (quant, limited, args) in p.items():
        vendor, base, kind, size, extra, arch = MODELS[slug]
        name = REG["models"][slug]["name"]
        nav_lines.append(f'      {{ href: "/docs/{docs_slug(slug)}", label: {ts(name)}, meta: {ts(f"{size} · {quant}")} }},')
        badges = [f'{{ label: {ts(size)}, tone: "violet" }}', f'{{ label: {ts(quant)} }}'] + [f'{{ label: {ts(b)}, tone: "amber" }}' for b in extra]
        hosts = "BOTH_HOSTS" if limited else "WEEKLY_HOSTS"
        idx_lines.append(
            "  {\n"
            f"    slug: {ts(docs_slug(slug))},\n    name: {ts(name)},\n    vendor: {ts(vendor)},\n    arch: {ts(arch)},\n"
            f"    tagline: {ts(f'{quant} GGUF in the weekly bench (llama.cpp CUDA / Vulkan / HIP, 1/4/16/32 concurrent).')},\n"
            f"    badges: [{', '.join(badges)}],\n    hosts: {hosts},\n    engines: ENG_LLAMA4,\n    quantCount: 1,\n  }},")
    begin, end = "      // BEGIN weekly-2026-11 (scripts/gen-weekly-model-docs.py)\n", "      // END weekly-2026-11\n"
    lay = DOCS / "layout.tsx"
    s = lay.read_text()
    s = re.sub(re.escape(begin) + r".*?" + re.escape(end), "", s, flags=re.S)
    anchor = '    label: "Models",\n    items: [\n'
    assert anchor in s
    s = s.replace(anchor, anchor + begin + "\n".join(nav_lines) + "\n" + end)
    lay.write_text(s)
    idx = DOCS / "page.tsx"
    s = idx.read_text()
    b2, e2 = "  // BEGIN weekly-2026-11 (scripts/gen-weekly-model-docs.py)\n", "  // END weekly-2026-11\n"
    s = re.sub(re.escape(b2) + r".*?" + re.escape(e2), "", s, flags=re.S)
    anchor = "const MODELS: ModelDoc[] = [\n"
    assert anchor in s
    s = s.replace(anchor, anchor + b2 + "\n".join(idx_lines) + "\n" + e2)
    if "const WEEKLY_HOSTS" not in s:
        s = s.replace("const ENG_LLAMA4",
                      'const WEEKLY_HOSTS = [...BOTH_HOSTS, "NVIDIA RTX 4090", "AMD Radeon AI PRO R9700"];\nconst ENG_LLAMA4', 1)
    idx.write_text(s)
    print(f"wrote {len(p)} pages")


if __name__ == "__main__":
    main()
