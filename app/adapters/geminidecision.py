"""Gemini Decision adapter (2026-12-07): typed judgments from Google's decision model.

  ai.decide → POST https://generativelanguage.googleapis.com/v1beta/decisions  (model gemini-decision-1)"""

import json
import re
import time
from urllib.parse import urlsplit

import httpx

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-1"
MODELS = (MODEL,)
TIMEOUT_S = 90
USD_PER_INPUT_TOKEN = 0.0 / 1_000_000

ENDPOINTS: dict[str, list[str]] = {"ai.decide": ["/v1beta/decisions"]}
VERIFIED: set[str] = {"ai.decide"}

MAX_QUESTIONS = 1000
MAX_MEDIA = 20
MAX_INLINE_B64 = 7_000_000
MAX_INPUT_CHARS = 400_000
KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TYPES = ("noul", "choice", "score")
MEDIA_TYPES = ("image", "video", "audio", "document")
RESOLUTIONS = ("low", "medium", "high", "ultra_high")
SAFETY_CODES = {"safety", "prohibited_content", "blocklist", "image_safety", "content_blocked", "other"}

MEDIA_TOKENS = {"image": 1_500, "video": 60_000, "audio": 20_000, "document": 15_000}
DEFAULT_MIME = {"image": "image/jpeg", "video": "video/mp4", "audio": "audio/mpeg", "document": "application/pdf"}
EXT_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
    ".heic": "image/heic", ".heif": "image/heif", ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".mp4": "video/mp4", ".mpeg": "video/mpeg", ".mov": "video/mov", ".avi": "video/avi", ".webm": "video/webm",
    ".wmv": "video/wmv", ".flv": "video/x-flv", ".3gp": "video/3gpp",
    ".mp3": "audio/mp3", ".wav": "audio/wav", ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac",
    ".m4a": "audio/m4a", ".opus": "audio/opus", ".aiff": "audio/aiff",
    ".pdf": "application/pdf",
}
PRICING: dict[str, dict[str, int]] = {"ai.decide": {"base": price(0.0), "per_result": 0}}


def _text(value) -> str:
    """The evidence as text: a string as given, anything else as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _criteria(q: dict) -> object:
    kind, c = q["type"], q.get("criteria")
    if kind == "noul":
        if not c:
            return None
        if not isinstance(c, dict):
            raise err("invalid_request", "a noul question's criteria is an object: {\"true\": ..., \"false\": ...}.")
        t = c.get("true_description", c.get("true"))
        f = c.get("false_description", c.get("false"))
        out = {k: str(v) for k, v in (("true_description", t), ("false_description", f)) if v}
        return out or None
    if kind == "choice":
        if not isinstance(c, dict) or not 2 <= len(c) <= 255:
            raise err("invalid_request", "a choice question's criteria maps 2 to 255 option ids to their descriptions (\"\" when the id says it all).")
        for k in c:
            ks = str(k)
            if not ks or ks != ks.strip() or len(ks) > 128:
                raise err("invalid_request", f"choice option '{ks}' must be 1 to 128 characters with no leading or trailing space.")
        return {str(k): "" if v is None else str(v) for k, v in c.items()}
    if not isinstance(c, list) or not 2 <= len(c) <= 255 or not all(str(x).strip() for x in c):
        raise err("invalid_request", "a score question's criteria is a list of 2 to 255 non-empty levels, lowest first (2 to 10 work best).")
    return [str(x) for x in c]


def _questions(raw) -> dict:
    if not isinstance(raw, dict) or not raw:
        raise err("invalid_request", "questions is required: an object of question id -> {type, instructions, criteria}.")
    if len(raw) > MAX_QUESTIONS:
        raise err("invalid_request", f"at most {MAX_QUESTIONS} questions a call.")
    out = {}
    for key, q in raw.items():
        if not KEY.match(str(key)):
            raise err("invalid_request", f"question id '{key}' must be 1 to 64 letters, digits, _ or -.")
        if not isinstance(q, dict) or q.get("type") not in TYPES:
            raise err("invalid_request", f"question '{key}' needs a type: noul, choice or score.")
        instructions = str(q.get("instructions") or "").strip()
        if not instructions:
            raise err("invalid_request", f"question '{key}' needs instructions: what to decide, in full.")
        body = {"type": q["type"], "instructions": instructions}
        crit = _criteria(q)
        if crit is not None:
            body["criteria"] = crit
        out[str(key)] = body
    return out


def _mime(kind: str, url: str, given) -> str:
    if given:
        m = str(given).strip().lower()
        if m == "application/octet-stream" or "/" not in m:
            raise err("invalid_request", f"mime_type '{given}' is not one Gemini reads; give the real type, e.g. {DEFAULT_MIME[kind]}.")
        return m
    path = urlsplit(url).path.lower()
    for ext, m in EXT_MIME.items():
        if path.endswith(ext) and m.split("/")[0] == {"document": "application"}.get(kind, kind):
            return m
    return DEFAULT_MIME[kind]


def _media(raw) -> list[dict]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_MEDIA:
        raise err("invalid_request", f"media is a list of up to {MAX_MEDIA} items: {{type, url}} or {{type, data, mime_type}}.")
    out = []
    for i, m in enumerate(raw):
        if not isinstance(m, dict) or m.get("type") not in MEDIA_TYPES:
            raise err("invalid_request", f"media[{i}].type must be one of {', '.join(MEDIA_TYPES)}.")
        if m.get("data") is not None:
            data = str(m["data"]).strip()
            if not data or len(data) > MAX_INLINE_B64 or not re.fullmatch(r"[A-Za-z0-9+/=\s]+", data):
                raise err("invalid_request", f"media[{i}].data must be base64, at most {MAX_INLINE_B64 // 1_000_000} MB encoded.")
            if not m.get("mime_type"):
                raise err("invalid_request", f"media[{i}].mime_type is required with data (image/jpeg, application/pdf...).")
            block = {"type": m["type"], "data": re.sub(r"\s", "", data), "mime_type": str(m["mime_type"])}
            res = m.get("resolution")
            if res:
                if res not in RESOLUTIONS or (res == "ultra_high" and m["type"] != "image") or m["type"] == "audio":
                    raise err("invalid_request", f"media[{i}].resolution: low, medium or high (ultra_high for images only, none for audio).")
                block["resolution"] = res
            out.append(block)
            continue
        url = str(m.get("url") or "").strip()
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not host:
            raise err("invalid_request", f"media[{i}].url must be a public https URL (Google fetches it, up to 15 MB).")
        if host.endswith(("youtube.com", "youtu.be")):
            raise err("invalid_request", f"media[{i}]: Gemini Decision does not read YouTube links; pass the video file's own URL.")
        block = {"type": m["type"], "uri": url, "mime_type": _mime(m["type"], url, m.get("mime_type"))}
        res = m.get("resolution")
        if res:
            if res not in RESOLUTIONS or (res == "ultra_high" and m["type"] != "image") or m["type"] == "audio":
                raise err("invalid_request", f"media[{i}].resolution: low, medium or high (ultra_high for images only, none for audio).")
            block["resolution"] = res
        out.append(block)
    return out


def _body(p: dict) -> dict:
    text = _text(p.get("input")) if p.get("input") not in (None, "") else ""
    media = _media(p.get("media"))
    if media:
        blocks = ([{"type": "text", "text": text + "\n"}] if text else []) + media
        inp = blocks
    else:
        inp = text
    return {"model": p.get("model") or MODEL, "input": inp, "questions": _questions(p.get("questions"))}


def _estimated_tokens(p: dict) -> int:
    text = _text(p.get("input")) if p.get("input") not in (None, "") else ""
    qs = json.dumps(p.get("questions") or {}, ensure_ascii=False)
    media = sum(MEDIA_TOKENS.get(m.get("type"), 0) for m in (p.get("media") or []) if isinstance(m, dict))
    return (len(text) + len(qs)) // 3 + 200 + media


class GeminiDecisionAdapter:
    provider_slug = "gemini"

    def __init__(self, price_micro: int = 0):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"gemini does not serve {capability}.")
        model = payload.get("model")
        if model and model not in MODELS:
            raise err("invalid_request", f"model must be one of {', '.join(MODELS)}.")
        has_input = payload.get("input") not in (None, "", [], {})
        if not has_input and not payload.get("media"):
            raise err("invalid_request", "input is required: the evidence to judge, as text or JSON (or pass media).")
        if has_input and len(_text(payload["input"])) > MAX_INPUT_CHARS:
            raise err("invalid_request", f"input is over {MAX_INPUT_CHARS:,} characters; split the rows over several calls.")
        _body(payload)
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=price(_estimated_tokens(payload) * USD_PER_INPUT_TOKEN))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        key = credential.reveal() if credential else get_settings().gemini_api_key
        try:
            r = httpx.post(API_URL, json=_body(payload),
                           headers={"x-goog-api-key": key, "Content-Type": "application/json"}, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "gemini timed out"}, int((time.monotonic() - started) * 1000))
        except httpx.HTTPError as e:
            return RawProviderResponse(502, {"error": f"gemini unreachable: {type(e).__name__}"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        body, code = response.payload, response.status_code
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        reason = str(error.get("code") or error.get("status") or "").lower()
        detail = str(error.get("message") or body.get("error") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="gemini timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="gemini rate or spend limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="gemini rejected the platform credentials")
        if code == 400 and reason in SAFETY_CODES:
            return Outcome("no_match", billable=False,
                           detail=f"Google's safety filter blocked the input ({reason}): nothing was judged, which is not a 'no'")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"gemini HTTP {code}: {detail}")
        feedback = body.get("prompt_feedback") or {}
        if feedback.get("block_reason"):
            return Outcome("no_match", billable=False,
                           detail=f"Google blocked the input ({feedback['block_reason']}): nothing was judged, which is not a 'no'")
        if isinstance(body.get("answers"), dict) and body["answers"]:
            return Outcome("succeeded", billable=True)
        return Outcome("provider_error", billable=False, detail="gemini answered without answers")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        usage = response.payload.get("usage") if isinstance(response.payload, dict) else None
        tokens = (usage or {}).get("total_input_tokens")
        if isinstance(tokens, int):
            return round(tokens * USD_PER_INPUT_TOKEN * 1_000_000), "measured"
        return (0, "estimated") if response.status_code >= 400 else (None, None)

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        body = response.payload
        answers = {}
        for key, a in (body.get("answers") or {}).items():
            if not isinstance(a, dict):
                continue
            row = {"type": a.get("type"), "confidence": a.get("confidence")}
            if a.get("type") == "noul":
                row["noul"] = a.get("noul")
            elif a.get("type") == "choice":
                row["choice"] = a.get("choice")
                row["probabilities"] = a.get("probabilities") or {}
            elif a.get("type") == "score":
                row["score"] = a.get("score")
                row["probabilities"] = a.get("probabilities") or {}
                row["legend"] = a.get("legend") or {}
            answers[key] = row
        usage = body.get("usage") or {}
        return {
            "model": MODEL,
            "answers": answers,
            "usage": {"input_tokens": usage.get("total_input_tokens"),
                      "by_modality": {m.get("modality"): m.get("tokens") for m in usage.get("input_tokens_by_modality") or []
                                      if isinstance(m, dict)}},
            "provider_items": len(answers),
        }

