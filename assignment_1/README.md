# Assignment 1: Detecting Scientific Conflicts with Prompting

This folder contains three pairs of self-supervised learning papers that disagree with each other, a hand-written gold label for each pair, and a script that asks an LLM to find the conflict in each pair. The script uses three prompting strategies (zero-shot, few-shot and structured comparison), saves the model's answers as JSON, and builds a results table that compares them with the gold labels.

## Folder layout

```
assignment_1/
├── main.py               # the pipeline
├── requirements.txt
├── .env.example          # sample configuration, copy it to .env
├── prompts/              # one prompt template per strategy
│   ├── zero_shot.md
│   ├── few_shot.md
│   └── structured.md
├── pair_1/               # DINOv3 vs. CAPI
├── pair_2/               # DINOv3 vs. I-JEPA
├── pair_3/               # CAPI vs. I-JEPA
│   ├── paper_a.pdf
│   ├── paper_b.pdf
│   └── gold_label.json   # reference answer, written before any model was run
├── results.csv           # generated
└── results.md            # generated, then scored by hand
```

| Pair | Paper A | Paper B |
|---|---|---|
| pair_1 | DINOv3 (Siméoni et al., 2025), [arXiv:2508.10104](https://arxiv.org/abs/2508.10104) | CAPI: Cluster and Predict Latent Patches for Improved Masked Image Modeling (Darcet et al., 2025), [arXiv:2502.08769](https://arxiv.org/abs/2502.08769) |
| pair_2 | DINOv3 (Siméoni et al., 2025), [arXiv:2508.10104](https://arxiv.org/abs/2508.10104) | I-JEPA: Self-Supervised Learning from Images with a Joint-Embedding Predictive Architecture (Assran et al., 2023), [arXiv:2301.08243](https://arxiv.org/abs/2301.08243) |
| pair_3 | CAPI (Darcet et al., 2025), [arXiv:2502.08769](https://arxiv.org/abs/2502.08769) | I-JEPA (Assran et al., 2023), [arXiv:2301.08243](https://arxiv.org/abs/2301.08243) |

## Setup

You need Python 3.10 or newer and an API key for an OpenAI-compatible chat endpoint. The results in this repository were produced with `gemma-4-31b-it` on the GWDG Academic Cloud endpoint.

```bash
cd assignment_1
python3 -m venv ../.venv
source ../.venv/bin/activate
pip install -r requirements.txt

cp .env.example .env    # then put your own key in .env
```

`.env` holds three settings:

| Variable | Meaning |
|---|---|
| `API_KEY` | Your API key. `OPENAI_API_KEY` and `ACADEMIC_CLOUD_API_KEY` also work. |
| `BASE_URL` | The endpoint, e.g. `https://chat-ai.academiccloud.de/v1`. Leave it empty for OpenAI. |
| `MODEL` | The model name, e.g. `gemma-4-31b-it`. |

`.env` is git-ignored. Never commit a real key.

## Running

```bash
python main.py --dry-run   # extract the abstracts and build the prompts, no API calls
python main.py             # full run: 3 pairs × 3 strategies = 9 model calls
```

Options:

```bash
python main.py --pairs pair_2                    # only some pairs
python main.py --strategies zero_shot few_shot   # only some strategies
python main.py --refresh-text                    # re-extract the abstracts from the PDFs
python main.py -v                                # verbose logging
```

The script exits with code 1 if any model call or JSON parse failed. Failed answers are still written to the output, with an `error` field.

## What the pipeline does

1. **Input text.** It extracts the abstract of each PDF with `pypdf` and saves it as `pair_N/paper_{a,b}_abstract.txt`. Later runs reuse these files, so every strategy sees exactly the same text. You can correct them by hand; `--refresh-text` overwrites them.
2. **Prompts.** It fills each template in `prompts/` with the Paper A and Paper B title, year and abstract, and saves the filled prompt to `pair_N/rendered_prompts/<strategy>.md`. From the gold label, only the title and year are given to the model.
3. **Model call.** It sends each prompt as a single user message at temperature 0.0. Rate limits, server errors and timeouts are retried up to three times.
4. **Parsing.** It reads the JSON answer, even when the model wraps it in code fences or adds text around it. It records a warning if `conflict_type` is not one of the six allowed types, or if `explanation` is not two to four sentences long.
5. **Output.** It writes `pair_N/predictions.json` and the results table.

## Prompting strategies

Every template gives the model the same role (an expert scientific reviewer in Computer Science, specialized in Computer Vision and Self-Supervised Learning), the table of six conflict types from the assignment, both abstracts labelled as Paper A and Paper B, and the required JSON output format.

| Strategy | What changes |
|---|---|
| `zero_shot` | A direct instruction, with no example. |
| `few_shot` | Adds one worked example with its answer. The example comes from psychology (the ego-depletion replication failure), so it doesn't hint at any of the answers. |
| `structured` | Asks the model to compare research question, method, evaluation, main finding and cause before answering, and to return that comparison in a `comparison` field. |

To add a strategy, add another `.md` file to `prompts/` that uses the placeholders `{{PAPER_A_TITLE}}`, `{{PAPER_A_YEAR}}`, `{{PAPER_A_TEXT}}` and the matching `PAPER_B` ones. The script picks it up automatically.

## Outputs

| File | Contents |
|---|---|
| `pair_N/predictions.json` | For each strategy: `conflicting_claim`, `conflict_type` and `explanation`, plus any extra fields, warnings and the model's unprocessed reply. |
| `pair_N/rendered_prompts/*.md` | The exact prompt sent to the model. |
| `results.csv`, `results.md` | One row per pair and strategy. The type match against the gold label is filled in automatically. Claim match and the 1–5 explanation score are filled in by hand. |

Note that a new run overwrites `results.md` and `results.csv`, including the manual scores. Copy them somewhere else first if you want to keep them.

## Reproducibility

Temperature 0.0, the cached abstract files and the saved prompts make reruns close to identical. Hosted models can still change slightly between runs or when the provider updates the model. The model name and a UTC timestamp are stored in every `predictions.json`.
