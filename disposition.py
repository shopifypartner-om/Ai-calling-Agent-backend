# disposition.py - AI call-disposition generator
#
# Analyzes a finished call's TRANSCRIPT and produces a structured disposition
# (auto-filled fields + summary) for the admin "View" page.
#
# HARD RULE — no hallucination: the model is instructed to use ONLY facts that
# appear in the transcript. Anything not discussed becomes "Not discussed".

import os
import json
import logging
from typing import Dict, Optional

logger = logging.getLogger(__name__)

OPENAI_API_KEY    = os.getenv("OPENAI_API_KEY")
DISPOSITION_MODEL = os.getenv("DISPOSITION_MODEL", "gpt-4o-mini")

# The exact fields we ask the model to fill (keys are stable → UI renders them).
DISPOSITION_SCHEMA_KEYS = [
    "call_outcome",          # Connected | Not Connected | Voicemail
    "identity_confirmed",    # Yes | No | Unclear
    "interested",            # Yes | No | Maybe | Not discussed
    "products_discussed",    # short text
    "customer_said",         # what the CUSTOMER said / asked (their side)
    "main_concern",          # objection / reason, or Not discussed
    "offer_or_discount",     # any discount/offer mentioned, or Not discussed
    "customer_sentiment",    # Positive | Neutral | Negative
    "language",              # Hindi | English | Mixed | ...
    "resolution",            # what was agreed / outcome
    "next_followup",         # recommended next step / date, or Not discussed
]

_SYSTEM_PROMPT = """You are a call-quality analyst for a voice AI calling agent.
You are given the TRANSCRIPT of a phone call between an AI assistant and a customer,
plus some known context about the customer.

Your job: fill a structured disposition and write a short factual summary.

STRICT RULES (very important):
- Use ONLY information explicitly present in the transcript.
- If something was NOT discussed or is unclear, write exactly "Not discussed".
- NEVER invent prices, dates, product names, or outcomes that are not in the transcript.
- Keep every field concise (a few words), except the summary (2-4 sentences).

CAPTURE BOTH SIDES:
- "customer_said" = paraphrase what the CUSTOMER actually said or ASKED during the
  call (their questions, requests, objections, agreement). Base it strictly on the
  USER lines of the transcript. If the customer barely spoke, say so briefly.
- The summary must cover BOTH what the AI agent said AND what the customer said/asked,
  faithfully reflecting the real conversation (not just the agent's side).

Return a JSON object with EXACTLY these keys:
  call_outcome, identity_confirmed, interested, products_discussed, customer_said,
  main_concern, offer_or_discount, customer_sentiment, language,
  resolution, next_followup, summary
"""


def _client():
    from openai import OpenAI
    return OpenAI(api_key=OPENAI_API_KEY)


def _empty_disposition(reason: str) -> Dict:
    d = {k: "Not discussed" for k in DISPOSITION_SCHEMA_KEYS}
    d["summary"] = reason
    return d


def generate_disposition(transcript_text: str, context: Optional[Dict] = None) -> Dict:
    """
    Analyze a transcript → structured disposition dict (+ summary).
    Returns a dict with all DISPOSITION_SCHEMA_KEYS + "summary".
    Never raises — returns a safe fallback on error.
    """
    context = context or {}

    if not transcript_text or len(transcript_text.strip()) < 20:
        return _empty_disposition("No usable transcript was recorded for this call.")

    # Keep only the conversation lines from the transcript file (skip header)
    convo = "\n".join(
        ln for ln in transcript_text.splitlines()
        if ("USER:" in ln or "ASSISTANT:" in ln)
    ).strip()
    if not convo:
        convo = transcript_text.strip()

    ctx_lines = []
    if context.get("name"):    ctx_lines.append(f"Customer name: {context['name']}")
    if context.get("tag"):     ctx_lines.append(f"Call type: {context['tag']}")
    if context.get("product"): ctx_lines.append(f"Product in cart: {context['product']}")
    ctx_block = "\n".join(ctx_lines) or "No extra context."

    user_prompt = (
        f"CUSTOMER CONTEXT:\n{ctx_block}\n\n"
        f"CALL TRANSCRIPT:\n{convo}\n\n"
        f"Fill the disposition JSON now, using ONLY the transcript above."
    )

    try:
        resp = _client().chat.completions.create(
            model=DISPOSITION_MODEL,
            temperature=0.1,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user",   "content": user_prompt},
            ],
        )
        raw = resp.choices[0].message.content or "{}"
        data = json.loads(raw)
    except Exception as e:
        logger.error(f"[DISPOSITION] generation failed: {e}")
        return _empty_disposition(f"Disposition could not be generated automatically ({e}).")

    # Normalize: ensure every expected key exists
    out = {}
    for k in DISPOSITION_SCHEMA_KEYS:
        v = data.get(k)
        out[k] = str(v).strip() if v not in (None, "") else "Not discussed"
    out["summary"] = str(data.get("summary", "")).strip() or "No summary available."
    return out
