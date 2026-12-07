#!/usr/bin/env python3
"""
main.py — Assignment 1: detecting scientific conflicts with prompting.

Project layout (main.py lives in assignment_1/ and reads the pair_* folders next to it):

    assignment_1/
      prompts/
        zero_shot.md
        few_shot.md
        structured.md
      pair_1/
        paper_a.pdf
        paper_b.pdf
        gold_label.json
      pair_2/ ...
      pair_3/ ...

For every ``pair_*`` folder the pipeline:
  1. Extracts the abstract of paper A and paper B from the PDFs and caches it as
     ``paper_a_abstract.txt`` / ``paper_b_abstract.txt``. If these files already exist they are used
     as-is, so you can hand-correct the extracted text and every strategy sees exactly the same input.
  2. Fills every prompt template ``assignment_1/prompts/<strategy>.md`` (one per strategy) with the
     Paper A / Paper B text and saves the filled prompt to ``pair_*/rendered_prompts/<strategy>.md``.
     Templates use the placeholders {{PAPER_A_TITLE}}, {{PAPER_A_YEAR}}, {{PAPER_A_TEXT}} and the
     same for PAPER_B. Add a new strategy by adding a new .md file.
  3. Sends each prompt to an OpenAI-compatible chat-completions endpoint at temperature 0.0.
  4. Parses the model's JSON answer (conflicting_claim, conflict_type, explanation) and records a
     warning when the type is not an allowed category or the explanation is not 2-4 sentences.
  5. Writes ``pair_*/predictions.json`` (parsed predictions + raw responses per strategy).

Finally it writes ``results.csv`` and ``results.md`` in the root: one row per pair and strategy, with the
predicted vs. gold conflict type filled in automatically and empty columns for the manual scores
(claim match, explanation quality 1-5).

Configuration (environment variables; a ``.env`` file in the repo or the root is loaded if
python-dotenv is installed):
  API_KEY   API key. Fallbacks: OPENAI_API_KEY, ACADEMIC_CLOUD_API_KEY.
  BASE_URL  OpenAI-compatible base URL (optional; defaults to api.openai.com).
  MODEL     Model identifier.

Usage:
  python main.py                                  # all pairs, all strategies
  python main.py --pairs pair_2                   # a subset of pairs
  python main.py --strategies zero_shot few_shot  # a subset of strategies
  python main.py --dry-run                        # extract text + write prompts, no API calls
  python main.py --refresh-text                   # re-extract abstracts from the PDFs
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ValidationError

LOG = logging.getLogger("main")

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT = SCRIPT_DIR  # main.py sits next to the pair_* folders
PROMPT_DIR = "prompts"  # template folder inside the root, next to the pair_* folders
RENDERED_DIR = "rendered_prompts"

TEMPERATURE = 0.0
MAX_RETRIES = 3
RETRY_BACKOFF_S = 5.0
OUTPUT_FILENAME = "predictions.json"
GOLD_FILENAME = "gold_label.json"
PAPER_FILES = {"a": "paper_a.pdf", "b": "paper_b.pdf"}
ABSTRACT_FILE = "paper_{key}_abstract.txt"
MAX_ABSTRACT_CHARS = 4000

CONFLICT_TYPES: Dict[str, str] = {
    "contradictory_results": "The studies report opposing findings for the same question.",
    "methodological_disagreement": "Differences in methods, data, or experimental setups lead to different conclusions.",
    "replication_failure": "A later study cannot reproduce a result reported by an earlier study.",
    "definition_scope_mismatch": "The apparent conflict may come from different definitions, populations, or conditions.",
    "effect_size_disagreement": "Both studies find an effect in the same direction but estimate very different magnitudes.",
    "outdated_information": "A claim from an earlier paper is challenged by more recent evidence.",
}


class Prediction(BaseModel):
    """Expected schema of a model answer (validation only; extra keys are tolerated)."""

    conflicting_claim: str
    conflict_type: str
    explanation: str


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------
def _first_env(*names: str) -> Optional[str]:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return None


def load_config(root: Path) -> Dict[str, Optional[str]]:
    """Read API configuration from the environment (optionally seeded from a .env file)."""
    try:
        from dotenv import load_dotenv  # optional dependency

        for env_file in (SCRIPT_DIR / ".env", root / ".env"):
            load_dotenv(env_file, override=False)
    except ImportError:
        pass

    cfg = {
        "api_key": _first_env("API_KEY", "OPENAI_API_KEY", "ACADEMIC_CLOUD_API_KEY"),
        "base_url": _first_env("BASE_URL", "OPENAI_BASE_URL"),
        "model": _first_env("MODEL"),
    }
    missing = [k for k in ("api_key", "model") if not cfg[k]]
    if missing:
        sys.exit(f"ERROR: missing required configuration: {', '.join(missing)}. "
                 "Set API_KEY and MODEL (and BASE_URL for non-OpenAI endpoints), or use --dry-run.")
    return cfg


# --------------------------------------------------------------------------------------
# Discovery and input text
# --------------------------------------------------------------------------------------
def _pair_number(path: Path) -> int:
    match = re.search(r"(\d+)$", path.name)
    return int(match.group(1)) if match else sys.maxsize


def discover_pairs(root: Path) -> List[Path]:
    """Return all ``pair_*`` directories sorted numerically (pair_2 < pair_10)."""
    return sorted((p for p in root.glob("pair_*") if p.is_dir()), key=lambda p: (_pair_number(p), p.name))


def load_gold(folder: Path) -> Dict[str, Any]:
    return json.loads((folder / GOLD_FILENAME).read_text(encoding="utf-8"))


def _clean_pdf_text(text: str) -> str:
    text = text.replace("­", "")                   # soft hyphens
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)         # de-hyphenate line breaks
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


_ABSTRACT_START = re.compile(r"\babstract\b[\s.:—-]*", re.IGNORECASE)
_ABSTRACT_END = re.compile(
    r"\n\s*(?:1\.?|I\.?)?\s*Introduction\b|\n\s*Keywords?\b|\n\s*Index Terms\b|\n\s*Figure 1\b",
    re.IGNORECASE,
)


def extract_abstract(pdf_path: Path) -> str:
    """Best-effort abstract extraction from the first pages of a PDF."""
    try:
        from pypdf import PdfReader
    except ImportError:
        sys.exit("ERROR: pypdf is required to read the PDFs: pip install -r assignment_1/requirements.txt")

    reader = PdfReader(str(pdf_path))
    raw = "\n".join((page.extract_text() or "") for page in reader.pages[:3])
    text = _clean_pdf_text(raw)

    start = _ABSTRACT_START.search(text)
    body = text[start.end():] if start else text
    end = _ABSTRACT_END.search(body)
    if end:
        body = body[:end.start()]
    else:
        LOG.warning("  %s: no section boundary after the abstract; truncating", pdf_path.name)
    body = " ".join(body.split())  # abstracts are one paragraph
    return body[:MAX_ABSTRACT_CHARS].strip()


def load_abstract(folder: Path, key: str, refresh: bool) -> str:
    """Return the cached abstract text, extracting it from the PDF on first use (or with refresh)."""
    cache = folder / ABSTRACT_FILE.format(key=key)
    if cache.exists() and not refresh:
        return cache.read_text(encoding="utf-8").strip()
    text = extract_abstract(folder / PAPER_FILES[key])
    if not text:
        raise RuntimeError(f"{folder.name}: could not extract any text from {PAPER_FILES[key]}")
    cache.write_text(text + "\n", encoding="utf-8")
    LOG.info("  extracted %s (%d chars) -> %s", PAPER_FILES[key], len(text), cache.name)
    return text


# --------------------------------------------------------------------------------------
# Prompting strategies (one Markdown template per strategy in prompts/)
# --------------------------------------------------------------------------------------
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")
REQUIRED_PLACEHOLDERS = {"PAPER_A_TEXT", "PAPER_B_TEXT"}
STRATEGY_ORDER = ["zero_shot", "few_shot", "structured"]  # run order; other templates follow by name


def load_templates(prompt_dir: Path) -> Dict[str, str]:
    """Load every ``prompts/<strategy>.md`` template; the file stem is the strategy name."""
    templates: Dict[str, str] = {}
    order = {name: i for i, name in enumerate(STRATEGY_ORDER)}
    for path in sorted(prompt_dir.glob("*.md"), key=lambda p: (order.get(p.stem, len(order)), p.stem)):
        text = path.read_text(encoding="utf-8")
        missing = REQUIRED_PLACEHOLDERS - set(_PLACEHOLDER_RE.findall(text))
        if missing:
            sys.exit(f"ERROR: template {path.name} lacks placeholders: {sorted(missing)}")
        absent_types = [t for t in CONFLICT_TYPES if t not in text]
        if absent_types:
            LOG.warning("template %s does not list conflict types %s", path.name, absent_types)
        templates[path.stem] = text
    return templates


def render_prompt(template: str, values: Dict[str, str]) -> str:
    """Fill ``{{NAME}}`` placeholders (plain replacement, so JSON braces in templates are safe)."""
    def sub(match: re.Match) -> str:
        key = match.group(1)
        if key not in values:
            raise KeyError(f"unknown placeholder {{{{{key}}}}} in template")
        return values[key]
    return _PLACEHOLDER_RE.sub(sub, template)


def prompt_values(gold: Dict[str, Any], text_a: str, text_b: str) -> Dict[str, str]:
    """Placeholder values for one pair. Paper metadata comes from gold_label.json, but only
    title and year are exposed to the model — never the gold answer."""
    a, b = gold.get("paper_a", {}), gold.get("paper_b", {})
    return {
        "PAPER_A_TITLE": str(a.get("title", "unknown")),
        "PAPER_A_YEAR": str(a.get("year", "unknown")),
        "PAPER_A_TEXT": text_a,
        "PAPER_B_TITLE": str(b.get("title", "unknown")),
        "PAPER_B_YEAR": str(b.get("year", "unknown")),
        "PAPER_B_TEXT": text_b,
    }


# --------------------------------------------------------------------------------------
# Inference
# --------------------------------------------------------------------------------------
def call_model(client: Any, model: str, prompt_text: str) -> str:
    """Send a single-turn prompt and return the text response, retrying transient failures."""
    from openai import APIConnectionError, APIStatusError

    last_exc: Optional[Exception] = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model=model,
                temperature=TEMPERATURE,
                messages=[{"role": "user", "content": prompt_text}],
            )
            return response.choices[0].message.content or ""
        except (APIStatusError, APIConnectionError) as exc:
            last_exc = exc
            status = getattr(exc, "status_code", None)
            # 4xx (bad model name, auth, bad request) will never succeed on retry — fail fast.
            if status is not None and status < 500 and status != 429:
                raise RuntimeError(f"HTTP {status}: {exc}") from exc
            LOG.warning("    attempt %d/%d failed: %s", attempt, MAX_RETRIES, exc)
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_S * attempt)
    raise RuntimeError(f"model call failed after {MAX_RETRIES} attempts: {last_exc}")


# --------------------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------------------
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.DOTALL | re.IGNORECASE)


def _strip_fences(text: str) -> str:
    text = _THINK_RE.sub("", text).strip()
    block = _FENCE_BLOCK_RE.search(text)
    return block.group(1).strip() if block else text


def _outermost_object(text: str) -> Optional[str]:
    """Return the first balanced ``{...}`` span, respecting JSON strings and escapes."""
    start = text.find("{")
    while start != -1:
        depth, in_str, escape = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        start = text.find("{", start + 1)
    return None


def _normalise_type(value: str) -> str:
    return re.sub(r"[\s/-]+", "_", value.strip().lower())


def parse_response(text: str) -> Dict[str, Any]:
    """Parse a model response into a dict. Never raises; failures are recorded in the result."""
    cleaned = _strip_fences(text)
    candidates = [cleaned]
    span = _outermost_object(cleaned)
    if span and span != cleaned:
        candidates.append(span)

    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        return _to_prediction(data)

    return {"error": "JSONDecodeError", "raw_output": text}


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\"'])")


def _to_prediction(data: Dict[str, Any]) -> Dict[str, Any]:
    """Put the three required fields first, keep anything else (e.g. ``comparison``) under ``extra``,
    and record warnings where the answer breaks the Part 2 output rules."""
    warnings = []
    try:
        Prediction(**data)
    except ValidationError as exc:
        warnings.append(f"schema mismatch: {['.'.join(map(str, e['loc'])) for e in exc.errors()]}")

    ctype = data.get("conflict_type")
    if isinstance(ctype, str):
        ctype_norm = _normalise_type(ctype)
        if ctype_norm not in CONFLICT_TYPES:
            warnings.append(f"conflict_type {ctype!r} is not one of the allowed types")
        ctype = ctype_norm

    explanation = data.get("explanation")
    if isinstance(explanation, str):
        n = len([s for s in _SENTENCE_SPLIT_RE.split(explanation.strip()) if s])
        if not 2 <= n <= 4:
            warnings.append(f"explanation has {n} sentence(s), expected 2-4")

    pred: Dict[str, Any] = {
        "conflicting_claim": data.get("conflicting_claim"),
        "conflict_type": ctype,
        "explanation": explanation,
    }
    extra = {k: v for k, v in data.items() if k not in pred}
    if extra:
        pred["extra"] = extra
    if warnings:
        pred["warnings"] = warnings
    return pred


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------
def process_pair(client: Any, model: Optional[str], folder: Path, templates: Dict[str, str],
                 refresh_text: bool, dry_run: bool) -> Dict[str, Any]:
    gold = load_gold(folder)
    # The same abstract text is used for every strategy, so only the prompt changes.
    text_a = load_abstract(folder, "a", refresh_text)
    text_b = load_abstract(folder, "b", refresh_text)
    values = prompt_values(gold, text_a, text_b)

    rendered_dir = folder / RENDERED_DIR
    rendered_dir.mkdir(exist_ok=True)

    result: Dict[str, Any] = {
        "pair_id": folder.name,
        "gold_pair_id": gold.get("pair_id"),
        "model": model,
        "evaluated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "temperature": TEMPERATURE,
        "input_text": {f"paper_{k}": ABSTRACT_FILE.format(key=k) for k in PAPER_FILES},
        "prompt_templates": {name: f"{PROMPT_DIR}/{name}.md" for name in templates},
        "predictions": {},
        "raw_responses": {},
    }

    for name, template in templates.items():
        prompt_text = render_prompt(template, values)
        (rendered_dir / f"{name}.md").write_text(prompt_text, encoding="utf-8")
        if dry_run:
            LOG.info("  %s: prompt written (%d chars), dry run", name, len(prompt_text))
            continue
        LOG.info("  %s: sending %d chars ...", name, len(prompt_text))
        try:
            text = call_model(client, model, prompt_text)
            result["raw_responses"][name] = text
            pred = parse_response(text)
            LOG.info("  %s: %s", name, pred.get("error") or pred.get("conflict_type"))
        except Exception as exc:
            result["raw_responses"][name] = None
            pred = {"error": type(exc).__name__, "message": str(exc)}
            LOG.error("  %s: %s", name, exc)
        result["predictions"][name] = pred

    return result


def write_json(path: Path, data: Dict[str, Any]) -> None:
    """Atomic write so an interrupted run never leaves a half-written file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def write_results_table(root: Path, rows: List[Dict[str, Any]]) -> None:
    """Write results.csv / results.md; claim match and explanation score are filled in by hand."""
    fields = ["pair", "strategy", "gold_type", "predicted_type", "type_match",
              "claim_match (manual)", "explanation_score_1to5 (manual)", "predicted_claim"]
    with (root / "results.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    md = ["| Pair | Strategy | Gold type | Predicted type | Type match | Claim match | Expl. score |",
          "|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['pair']} | {r['strategy']} | {r['gold_type']} | {r['predicted_type']} "
                  f"| {r['type_match']} |  |  |")
    (root / "results.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="directory containing the pair_* folders (default: the folder of main.py)")
    parser.add_argument("--pairs", nargs="*", help="only run these pair folders, e.g. pair_1 pair_3")
    parser.add_argument("--prompts", type=Path, default=None,
                        help=f"directory of prompt templates, one <strategy>.md each (default: <root>/{PROMPT_DIR}/)")
    parser.add_argument("--strategies", nargs="*",
                        help="only run these strategies (template names), e.g. zero_shot few_shot")
    parser.add_argument("--refresh-text", action="store_true",
                        help="re-extract abstracts from the PDFs even if cached .txt files exist")
    parser.add_argument("--dry-run", action="store_true", help="build and save prompts without calling the model")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "openai", "pypdf"):
        logging.getLogger(noisy).setLevel(logging.DEBUG if args.verbose else logging.ERROR)

    root = args.root.resolve()
    prompt_dir = (args.prompts or root / PROMPT_DIR).resolve()
    templates = load_templates(prompt_dir)
    if args.strategies:
        unknown = sorted(set(args.strategies) - set(templates))
        if unknown:
            parser.error(f"unknown strategies {unknown}; available: {sorted(templates)}")
        templates = {k: v for k, v in templates.items() if k in args.strategies}
    if not templates:
        LOG.error("no prompt templates found in %s", prompt_dir)
        return 1
    if len(templates) < 2:
        LOG.warning("only %d prompting strategy selected; the assignment requires at least two", len(templates))
    LOG.info("strategies: %s", ", ".join(templates))

    client, model = None, None
    if not args.dry_run:
        from openai import OpenAI

        cfg = load_config(root)
        client = OpenAI(api_key=cfg["api_key"], base_url=cfg["base_url"] or None)
        model = cfg["model"]
        LOG.info("model=%s base_url=%s", model, cfg["base_url"] or "(default)")

    pairs = discover_pairs(root)
    if args.pairs:
        wanted = set(args.pairs)
        pairs = [p for p in pairs if p.name in wanted]
    if not pairs:
        LOG.error("no pair_* folders found under %s", root)
        return 1

    failures = 0
    rows: List[Dict[str, Any]] = []
    for folder in pairs:
        LOG.info("%s", folder.name)
        try:
            result = process_pair(client, model, folder, templates, args.refresh_text, args.dry_run)
        except Exception as exc:  # missing files etc. — skip this pair, keep going
            LOG.error("%s: skipped: %s", folder.name, exc)
            failures += 1
            continue
        if args.dry_run:
            continue

        write_json(folder / OUTPUT_FILENAME, result)
        LOG.info("%s: wrote %s", folder.name, (folder / OUTPUT_FILENAME).relative_to(root))

        gold_type = load_gold(folder).get("conflict_type", "")
        for name, pred in result["predictions"].items():
            predicted = "ERROR" if "error" in pred else (pred.get("conflict_type") or "")
            rows.append({
                "pair": folder.name,
                "strategy": name,
                "gold_type": gold_type,
                "predicted_type": predicted,
                "type_match": "yes" if predicted == gold_type else "no",
                "claim_match (manual)": "",
                "explanation_score_1to5 (manual)": "",
                "predicted_claim": pred.get("conflicting_claim") or "",
            })
        if any("error" in p for p in result["predictions"].values()):
            failures += 1

    if rows:
        write_results_table(root, rows)
        LOG.info("wrote results.csv and results.md in %s", root)
    LOG.info("done: %d pair(s), %d with errors", len(pairs), failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
