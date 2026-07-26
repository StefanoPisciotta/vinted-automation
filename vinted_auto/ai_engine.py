"""AI engine: drives the bundled Claude Code CLI in headless mode.

This uses your Claude Pro/Max subscription (no API key, no metering). The CLI
must be logged in once: run `claude` interactively and use `/login`.

We talk to it with:  claude -p "<prompt>" --output-format json
The prompt references local image files by absolute path; Claude Code reads
them with its built-in file tools. We ask it to return a single JSON object,
then extract that JSON from the response.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger("ai")


class AIError(RuntimeError):
    pass


def resolve_claude_cli(configured: str = "") -> str:
    """Find the claude.exe shipped with the desktop app (or use configured path)."""
    if configured:
        if Path(configured).exists():
            return configured
        raise AIError(f"Configured claude_cli_path does not exist: {configured}")

    # The desktop app may be a normal install (%APPDATA%\Claude\claude-code) OR
    # an MSIX/Store package, whose files live (un-virtualised, as a normal
    # terminal sees them) under
    # %LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude\claude-code.
    appdata = os.environ.get("APPDATA", "")
    localappdata = os.environ.get("LOCALAPPDATA", "")
    bases: list[Path] = []
    if appdata:
        bases.append(Path(appdata) / "Claude" / "claude-code")
    if localappdata:
        pkg_root = Path(localappdata) / "Packages"
        if pkg_root.exists():
            for pkg in pkg_root.glob("Claude_*"):
                bases.append(pkg / "LocalCache" / "Roaming" / "Claude" / "claude-code")

    candidates: list[Path] = []
    for base in bases:
        if base.exists():
            for ver_dir in base.iterdir():
                exe = ver_dir / "claude.exe"
                if exe.exists():
                    candidates.append(exe)
    if not candidates:
        # Fall back to PATH.
        from shutil import which

        found = which("claude")
        if found:
            return found
        raise AIError(
            "Could not find the Claude Code CLI. Set ai.claude_cli_path in config.yaml."
        )
    # Newest version folder wins (lexical sort is close enough for x.y.z dirs).
    candidates.sort(key=lambda p: p.parent.name)
    return str(candidates[-1])


class AIEngine:
    def __init__(
        self,
        cli_path: str,
        timeout: int,
        language: str,
        learnings_path: str | None = None,
        inject_learnings: bool = True,
    ):
        self.cli_path = cli_path
        self.timeout = timeout
        self.language = language
        self.learnings_path = learnings_path
        self.inject_learnings = inject_learnings

    # -- learnings ----------------------------------------------------------
    def _learnings_block(self) -> str:
        """Past lessons (from self-improvement mode) to fold into chooser prompts.

        Reads the learnings file, keeps the last ~30 bullet lines (newest mistakes
        matter most), caps the size so it never bloats a prompt, and returns a
        ready-to-embed block. Best-effort: any problem yields "" so the choosers
        behave exactly as before when there are no learnings.
        """
        if not self.inject_learnings or not self.learnings_path:
            return ""
        try:
            path = Path(self.learnings_path)
            if not path.exists():
                return ""
            lines = [
                ln.strip()
                for ln in path.read_text(encoding="utf-8").splitlines()
                if ln.strip().startswith("-")
            ]
            if not lines:
                return ""
            bullets = "\n".join(lines[-30:])[:2000]
            return (
                "\nLessons from past mistakes on this marketplace (apply them):\n"
                f"{bullets}\n"
            )
        except Exception:  # noqa: BLE001 - learnings are optional, never fatal
            return ""

    # -- low level ----------------------------------------------------------
    def _run(self, prompt: str, extra_args: list[str] | None = None) -> str:
        """Run claude -p and return the assistant's text result.

        `extra_args` are appended verbatim to the CLI command — used e.g. to allow
        web tools for the ISBN lookup (`--allowedTools WebSearch WebFetch`)."""
        cmd = [
            self.cli_path,
            "-p",
            prompt,
            "--output-format",
            "json",
            *(extra_args or []),
        ]
        log.debug("Invoking claude CLI (%d char prompt)", len(prompt))
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self.timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise AIError(f"Claude CLI timed out after {self.timeout}s") from exc

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip()
            if "Not logged in" in stderr or "/login" in stderr:
                raise AIError(
                    "Claude CLI is not logged in. Run `claude` once and use /login "
                    "with your Pro account."
                )
            raise AIError(f"Claude CLI failed (exit {proc.returncode}): {stderr[:500]}")

        # --output-format json wraps the result; extract the "result" text field.
        raw = (proc.stdout or "").strip()
        try:
            envelope = json.loads(raw)
            if isinstance(envelope, dict) and "result" in envelope:
                return str(envelope["result"])
        except json.JSONDecodeError:
            pass
        return raw

    def _run_json(self, prompt: str, extra_args: list[str] | None = None) -> dict[str, Any]:
        """Run a prompt expected to return a JSON object; parse it robustly.

        The model often wraps the object in prose or markdown fences and may add
        trailing text after it. We decode only the FIRST complete JSON object
        (via raw_decode, which ignores trailing data) instead of grabbing the
        widest brace span — a greedy match would include trailing braces and
        fail with "Extra data".
        """
        text = self._run(prompt, extra_args=extra_args)
        decoder = json.JSONDecoder()
        last_exc: json.JSONDecodeError | None = None
        start = text.find("{")
        while start != -1:
            try:
                obj, _ = decoder.raw_decode(text, start)
            except json.JSONDecodeError as exc:
                last_exc = exc
                start = text.find("{", start + 1)
                continue
            if isinstance(obj, dict):
                return obj
            start = text.find("{", start + 1)
        if last_exc is not None:
            raise AIError(f"Could not parse model JSON: {last_exc}\n{text[:300]}")
        raise AIError(f"Model did not return JSON. Got: {text[:300]}")

    # -- high level tasks ---------------------------------------------------
    def recognize(self, image_paths: list[str], user_hint: str = "") -> dict[str, Any]:
        """Identify the product from its photos and propose clarifying questions."""
        files = "\n".join(f"- {p}" for p in image_paths)
        hint_block = (
            f"\nThe seller added this note about the item (use it, but still verify "
            f"against the photos): {user_hint}\n"
            if user_hint.strip()
            else ""
        )
        prompt = f"""You are an expert second-hand clothing/goods reseller assistant.
Look carefully at ALL of these product photos (they are different angles of the
SAME item) and identify it:

{files}
{hint_block}

Then respond with ONE JSON object only (no prose, no markdown fences) with keys:
{{
  "item_name": "short human label, e.g. 'Nike running jacket'",
  "looks_like_multiple_products": false,
  "brand": "best-guess brand or '' if unknown",
  "category_path": ["top-level", "...", "specific"],  // Vinted-style category breadcrumb
  "condition_guess": "new with tags | very good | good | satisfactory",
  "color": "primary colour",
  "material": "best-guess material or ''",
  "notable_features": ["..."],
  "visible_flaws": ["any defects you can see, else empty"],
  "isbn": "for a book/comic/manga, the ISBN if clearly visible on a cover or barcode, else ''",
  "questions": [
     {{"key":"size","text":"<a question in {self.language} that helps set price/description>"}},
     {{"key":"...","text":"..."}}
  ]
}}

Rules for "questions": ask 2-5 SHORT questions, in {self.language}, that are
SPECIFIC to THIS item and genuinely matter for its price/description, and that you
cannot already answer from the photos. Be smart and relevant:
- Good: exact size/measurements, age/usage, model/version, completeness (box,
  tags, accessories), real condition details or flaws not visible in the photos.
- NEVER ask what the seller paid or the original retail price — the market price
  decides the listing, not the purchase price.
- ALSO ask for the structured attributes Vinted will require for this kind of item
  when you can't read them from the photos — e.g. SIZE/Taglia for clothing & shoes,
  the platform/model for games & electronics, the material if unclear. These feed
  the listing's dropdown fields, so getting them now avoids a half-filled form.
- Do NOT ask generic boilerplate. NEVER ask whether the item comes from a
  smoke-free or pet-free home — the operator considers this question useless and
  it must not be asked for ANY item type.
- Skip anything already obvious from the photos. Fewer, sharper questions are
  better than padding to a fixed count."""
        result = self._run_json(prompt)
        log.info("Recognised: %s", result.get("item_name", "?"))
        return result

    def lookup_isbn(
        self, item_name: str, brand: str, attributes: dict[str, Any]
    ) -> str:
        """Find a book/comic's ISBN-13 by title/author/edition via web search.

        Used as a fallback when the ISBN wasn't readable in the photos. The CLI is
        allowed to use web tools for this one call. Returns a clean digits-only
        ISBN (10 or 13 digits) or "" if it can't be found with confidence — never
        a guessed/wrong-edition number."""
        prompt = f"""Find the exact ISBN for this book/comic so it can be listed for sale.

Title / item: {item_name}
Author / publisher / brand: {brand or 'unknown'}
Other details: {json.dumps(attributes, ensure_ascii=False)}

Use web search to find the correct ISBN-13 (or ISBN-10) for THIS specific edition.
If you cannot identify the exact book with confidence, return an empty string —
do NOT guess or return the ISBN of a different edition.
Return ONE JSON object only: {{"isbn": "<digits only, no dashes/spaces, or ''>"}}"""
        try:
            result = self._run_json(
                prompt, extra_args=["--allowedTools", "WebSearch", "WebFetch"]
            )
        except AIError as exc:
            log.warning("ISBN lookup failed: %s", exc)
            return ""
        raw = str(result.get("isbn", "") or "")
        digits = re.sub(r"[^0-9Xx]", "", raw)
        if len(digits) in (10, 13):
            log.info("ISBN looked up for %r: %s", item_name, digits)
            return digits.upper()
        return ""

    def category_search_terms(
        self, item_name: str, category_path: list[str]
    ) -> list[str]:
        """Keywords to type into Vinted's category search box, best first.

        Walks the AI's category breadcrumb (already Italian Vinted-style labels)
        from leaf to generic parent, so a too-specific leaf (e.g. 'PlayStation 2')
        that returns nothing falls through to a real catalog concept the search box
        does index (e.g. 'Videogiochi'). Then falls back to the FULL item name —
        never single-word fragments of it (splitting 'Gran Turismo' into 'Gran'/
        'Turismo' matched nothing useful)."""
        terms: list[str] = []
        seen: set[str] = set()

        def add(t: str) -> None:
            t = (t or "").strip()
            if t and t.lower() not in seen:
                seen.add(t.lower())
                terms.append(t)

        for level in reversed(category_path or []):
            add(str(level))
        add(item_name)  # full name only, never word fragments
        return terms[:5]

    def choose_category_result(
        self,
        item_name: str,
        attributes: dict[str, Any],
        results: list[str],
    ) -> str:
        """Pick the best Vinted category from search results (each a full breadcrumb
        like 'Cuscini Casa > Tessili'). Return one verbatim, or "" if none fit.
        """
        prompt = f"""Choose the correct Vinted category for this item.

Item: {item_name}
Details: {json.dumps(attributes, ensure_ascii=False)}
Candidate categories (each shows the full breadcrumb path): {json.dumps(results, ensure_ascii=False)}
{self._learnings_block()}
Return ONE JSON object only: {{"choice": "<one candidate copied EXACTLY from the list, or empty string if none fit>"}}.
Pick the single most accurate category for this specific item."""
        try:
            result = self._run_json(prompt)
            choice = str(result.get("choice", "")).strip()
        except AIError:
            return ""
        for opt in results:
            if opt.strip().lower() == choice.lower():
                return opt
        return ""

    def choose_attribute_option(
        self,
        field_label: str,
        context: dict[str, Any],
        options: list[str],
    ) -> str:
        """Pick the best option for one Vinted attribute field (Brand, Condizioni,
        Colori, Taglia, Materiale, …) from the live option labels. Returns one
        option verbatim, or "" to leave the field for the human."""
        prompt = f"""You are filling the "{field_label}" field of a Vinted listing in {self.language}.

What we know about this item: {json.dumps(context, ensure_ascii=False)}
Available options for "{field_label}" (each is a label shown in the dropdown): {json.dumps(options, ensure_ascii=False)}
{self._learnings_block()}
Return ONE JSON object only: {{"choice": "<one option copied EXACTLY from the list, or empty string if none clearly fit>"}}.
Rules:
- Choose the single option that best matches what we know about THIS item for the "{field_label}" field.
- For a condition field, map the item's known condition to the closest option.
- For brand, pick the exact brand if it is in the list; otherwise "".
- For a SIZE/Taglia field: if the seller stated a standard size — a letter size (XS/S/M/L/XL/XXL/…) or a standard numeric size (EU shoe size, jeans waist, etc.) — and that size is among the options, PICK it. A stated size MUST be filled, never left manual. Body measurements in cm (shoulders/length/collar) are NOT the size value — do not let them push you toward a "NN cm" option; use the stated letter/number size instead.
- Only when NO size was stated at all: if an "adjustable/Regolabile/One size/Taglia unica" option exists prefer it; otherwise return "" rather than guessing a number.
- For a COLOUR/Colori field: when the item is PATTERNED (plaid/check, striped, floral, camo, or any multi-coloured print), pick "Multi" if that option exists, unless one single colour clearly dominates the whole garment. For a solid-colour item, pick the dominant colour.
- For a MATERIAL/Materiale field: pick the SINGLE most specific material. Do NOT add a second option the first already implies (e.g. "Canvas" already implies "Cotone"; "Denim" implies "Cotone"). If some materials were already chosen (see "already_selected"), only add another when it is genuinely distinct and clearly present — otherwise return "".
- Treat duplicate option labels as one choice (a UI artifact); pick the first occurrence.
- If we don't have the information, or nothing clearly fits, return "" (the human will complete it). Do NOT guess."""
        try:
            result = self._run_json(prompt)
            choice = str(result.get("choice", "")).strip()
        except AIError:
            return ""
        for opt in options:
            if opt.strip().lower() == choice.lower():
                return opt
        return ""

    def map_answers(
        self, questions: list[dict[str, str]], reply: str
    ) -> dict[str, str]:
        """Map one free-text reply (answering several questions at once, in any
        order, possibly partially) onto each question key."""
        qs = json.dumps(questions, ensure_ascii=False)
        prompt = f"""The seller was asked these questions about an item (JSON list of {{key,text}}):
{qs}

They answered everything in a single free-text message (any order, maybe not all,
in {self.language}):
\"\"\"{reply}\"\"\"

Return ONE JSON object only, mapping each question "key" to the seller's answer as
a short plain string. If a question was not answered, use "". Do not invent answers.
Example shape: {{"size": "M", "paid": "10€", "flaws": ""}}"""
        try:
            return self._run_json(prompt)
        except AIError:
            # Fallback: keep the raw reply so nothing the seller said is lost.
            return {"_raw": reply}

    def build_listing(
        self,
        item_name: str,
        brand: str,
        attributes: dict[str, Any],
        answers: dict[str, str],
        comparables: list[dict[str, Any]],
        currency_symbol: str,
    ) -> dict[str, Any]:
        """Write the title + description AND decide a sensible price in one call.

        `comparables` is a list of {"title","price"} from Vinted search; the model
        judges which are actually similar and ignores the rest.
        """
        comps = (
            json.dumps(comparables[:20], ensure_ascii=False)
            if comparables
            else "none found"
        )
        prompt = f"""You are an experienced second-hand seller writing a Vinted listing in {self.language}.

Item: {item_name}
Brand: {brand or 'unknown'}
Details seen in photos: {json.dumps(attributes, ensure_ascii=False)}
Seller's answers (size, flaws, completeness, etc.): {json.dumps(answers, ensure_ascii=False)}
Comparable Vinted listings (title + asking price in {currency_symbol}); some may be UNRELATED — judge by title and ignore mismatches: {comps}

Write it like a real person, not an AI. Return ONE JSON object only:
{{
  "title": "natural concise Vinted title in {self.language}, <= 55 chars, brand first if known",
  "description": "SHORT, natural description in {self.language}: 2-4 plain sentences max. State the essentials (what it is, condition, size/measurements if given, any real flaw). Write in the FIRST PERSON as the seller's OWN words; state facts directly and NEVER use attribution like 'secondo il venditore'/'il venditore dice'/'according to the seller'. NO emoji-bullet list, NO filler hype, NO invented facts. End with at most 3 relevant hashtags.",
  "condition": "one of: new with tags | new without tags | very good | good | satisfactory",
  "suggested_price": <number in {currency_symbol}, no symbol>,
  "price_reasoning": "one short sentence, in {self.language}, explaining the price"
}}

Pricing rules (be realistic, this is the most important part):
- Anchor on the MARKET: base the price on the comparables that are genuinely the SAME kind of item; discard outliers and irrelevant hits. The going market rate decides the price, not what the seller paid.
- If the seller happens to mention what they paid, use it only as a loose sanity check (a used resale of a cheap/no-name item rarely exceeds it), never as the main anchor.
- Factor in condition. Pick a single price that would actually sell, not the maximum seen.
- If there are no usable comparables, estimate conservatively from the item type and what similar second-hand items go for."""
        return self._run_json(prompt)

    def revise_listing(
        self,
        title: str,
        description: str,
        condition: str,
        instructions: str,
    ) -> dict[str, Any]:
        """Revise an existing listing per the seller's free-text instructions."""
        prompt = f"""You are editing an existing Vinted listing written in {self.language}.

Current title: {title}
Current description: {description}
Current condition: {condition}

The seller wants these changes: {instructions}

Apply ONLY what they ask, keep the rest, stay truthful (invent nothing). Keep the
description natural and concise, written in the FIRST PERSON as the seller's OWN
words — NEVER use attribution like 'secondo il venditore'/'according to the seller'.
Return ONE JSON object only:
{{
  "title": "...",
  "description": "...",
  "condition": "one of: new with tags | new without tags | very good | good | satisfactory"
}}"""
        return self._run_json(prompt)

    # -- self-improvement ---------------------------------------------------
    _ANALYZE_FALLBACK = {
        "summary": "(analysis unavailable)",
        "issues": [],
        "needs_feedback": False,
        "feedback_question": "",
        "learnings": [],
    }

    def analyze_listing(
        self,
        summary: dict[str, Any],
        trace: list[dict[str, Any]],
        log_tail: str,
        published: bool,
    ) -> dict[str, Any]:
        """Review one finished listing attempt and report what went wrong.

        `trace` is the structured decision record the uploader captured (what
        category search results / attribute options the AI saw, what it picked,
        whether the click stuck). `log_tail` is the run log slice for this item.
        Returns a diagnosis dict; NEVER raises (returns a safe default on any
        failure) so the pipeline can call it best-effort.
        """
        status = "PUBLISHED" if published else "NOT PUBLISHED (operator gave up / timed out)"
        prompt = f"""You are a QA engineer reviewing ONE automated attempt to fill a Vinted listing form.
The automation chooses a category and per-category attribute dropdowns (Brand, Taglia,
Condizioni, Colori, Materiale). The single most common failure is picking the WRONG or
MISLEADING category, which forces the human operator to fix it by hand before publishing.

Outcome: {status}
Form summary (category_set / auto-filled / left-manual): {json.dumps(summary, ensure_ascii=False)}

Decision trace — exactly what the model saw and chose at each step:
{json.dumps(trace, ensure_ascii=False, indent=2)}

Relevant run log slice for this item:
\"\"\"{log_tail[-12000:]}\"\"\"

Identify wrong/misleading category or attribute choices, options that clearly fit but
were left manual, and selector/logic failures. Judge the CATEGORY choice critically:
given the item and the candidate breadcrumbs offered, was the pick the most accurate one?

Return ONE JSON object only:
{{
  "summary": "1-3 sentence verdict on this listing attempt",
  "issues": [
    {{
      "field": "category | Brand | Taglia | Condizioni | Colori | Materiale | other",
      "severity": "low | medium | high",
      "what_happened": "what the automation did",
      "likely_cause": "why it went wrong (e.g. weak search terms, ambiguous options)",
      "suggested_fix": "concrete target, e.g. 'ai_engine.choose_category_result prompt' or 'uploader _ATTR_FIELDS' or 'category_search_terms'"
    }}
  ],
  "needs_feedback": <true ONLY if you suspect a mistake the log/trace can't confirm and operator confirmation would help>,
  "feedback_question": "if needs_feedback, ONE short question in {self.language} asking the operator what the correct category/attribute should have been; else \\"\\"",
  "learnings": ["terse, imperative, GENERALIZABLE rules (not item-specific) to avoid repeating any mistakes found; empty list if the attempt was clean"]
}}"""
        try:
            result = self._run_json(prompt)
        except Exception as exc:  # noqa: BLE001 - best-effort, must never raise
            log.warning("analyze_listing failed: %s", exc)
            return dict(self._ANALYZE_FALLBACK)
        # Normalise so callers can rely on the shape.
        return {
            "summary": str(result.get("summary", "")).strip() or "(no summary)",
            "issues": result.get("issues", []) or [],
            "needs_feedback": bool(result.get("needs_feedback", False)),
            "feedback_question": str(result.get("feedback_question", "")).strip(),
            "learnings": [str(x).strip() for x in (result.get("learnings", []) or []) if str(x).strip()],
        }
