"""Live fal adapter (2026-09-01, widened 2026-09-02): the creative backbone,
images, edits, upscales, cutouts and short video for ads and social."""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

SYNC_BASE = "https://fal.run"
QUEUE_BASE = "https://queue.fal.run"
IMAGE_TIMEOUT_S = 120
UPSCALE_TIMEOUT_S = 180
VIDEO_POLL_S = 3
VIDEO_MAX_WAIT_S = 300
VIDEO_RUNNING_WAIT_S = 600

IMAGE_MODELS: dict[str, dict] = {
    "flux-schnell":   {"id": "fal-ai/flux/schnell", "usd_per_mp": 0.0, "usd_per_image": None, "size": "image_size"},
    "flux-pro":       {"id": "fal-ai/flux-pro/v1.1", "usd_per_mp": None, "usd_per_image": 0.0, "size": "image_size"},
    "flux-pro-ultra": {"id": "fal-ai/flux-pro/v1.1-ultra", "usd_per_mp": None, "usd_per_image": 0.0, "size": "aspect_ratio"},
    "nano-banana":    {"id": "fal-ai/nano-banana", "usd_per_mp": None, "usd_per_image": 0.0, "size": "aspect_ratio"},
    "recraft-v3":     {"id": "fal-ai/recraft/v3/text-to-image", "usd_per_mp": None, "usd_per_image": 0.0, "size": "image_size"},
}
EDIT_MODELS: dict[str, dict] = {
    "nano-banana-edit": {"id": "fal-ai/nano-banana/edit", "usd_per_image": 0.0},
    "flux-kontext":     {"id": "fal-ai/flux-pro/kontext", "usd_per_image": 0.0},
}
UPSCALE_MODEL = {"id": "fal-ai/clarity-upscaler", "usd_per_mp": 0.0}
REMOVE_BG_MODEL = {"id": "fal-ai/bria/background/remove", "usd_per_image": 0.0}
VIDEO_MODELS: dict[str, dict] = {
    "hailuo-02": {"text": "fal-ai/minimax/hailuo-02/standard/text-to-video",
                  "image": "fal-ai/minimax/hailuo-02/standard/image-to-video",
                  "durations": (6, 10), "usd_per_second": 0.0, "aspect": False, "audio": False},
    "kling-2.5": {"text": "fal-ai/kling-video/v2.5-turbo/pro/text-to-video",
                  "image": "fal-ai/kling-video/v2.5-turbo/pro/image-to-video",
                  "durations": (5, 10), "usd_per_second": 0.0, "aspect": True, "audio": False},
    "kling-2.1": {"text": "fal-ai/kling-video/v2.1/master/text-to-video",
                  "image": "fal-ai/kling-video/v2.1/master/image-to-video",
                  "durations": (5, 10), "usd_per_second": 0.0, "aspect": True, "audio": False},
    "wan-2.2":   {"text": "fal-ai/wan/v2.2-a14b/text-to-video",
                  "image": "fal-ai/wan/v2.2-a14b/image-to-video",
                  "durations": (5,), "usd_per_second": 0.0, "aspect": True, "audio": False},
    "veo3-fast": {"text": "fal-ai/veo3/fast", "image": "fal-ai/veo3/fast/image-to-video",
                  "durations": (4, 6, 8), "usd_per_second": 0.0, "usd_per_second_audio": 0.0,
                  "usd_per_second_image": 0.0, "usd_per_second_image_audio": 0.0, "aspect": True, "audio": True},
    "veo3":      {"text": "fal-ai/veo3", "image": "fal-ai/veo3/image-to-video",
                  "durations": (4, 6, 8), "usd_per_second": 0.0, "usd_per_second_audio": 0.0,
                  "usd_per_second_image": 0.0, "usd_per_second_image_audio": 0.0, "aspect": True, "audio": True},
}
SPEECH_MODELS: dict[str, dict] = {
    "eleven-turbo": {"id": "fal-ai/elevenlabs/tts/turbo-v2.5", "usd_per_1k_chars": 0.0, "tuning": True},
    "eleven-v3":    {"id": "fal-ai/elevenlabs/tts/eleven-v3", "usd_per_1k_chars": 0.0, "tuning": False},
}
SPEECH_MAX_CHARS = 5000
SPEECH_TIMEOUT_S = 180
SPEECH_SPEED = (0.7, 1.2)
DEFAULT_IMAGE_MODEL = "flux-schnell"
DEFAULT_EDIT_MODEL = "nano-banana-edit"
DEFAULT_VIDEO_MODEL = "hailuo-02"
DEFAULT_SPEECH_MODEL = "eleven-turbo"
RECRAFT_STYLES = ("realistic_image", "digital_illustration", "vector_illustration")
UPSCALE_FACTORS = (2, 4)

ASPECTS = {"1:1": "square_hd", "16:9": "landscape_16_9", "9:16": "portrait_16_9",
           "4:3": "landscape_4_3", "3:4": "portrait_4_3"}
VIDEO_ASPECTS = ("16:9", "9:16", "1:1")
_SIZE_MP = {"square_hd": 1.05, "square": 0.26, "landscape_16_9": 0.79, "portrait_16_9": 0.79,
            "landscape_4_3": 0.79, "portrait_4_3": 0.79}

ENDPOINTS: dict[str, list[str]] = {
    "creative.image": ["/{model}"], "creative.image_edit": ["/{model}"], "creative.video": ["/{model}"],
    "creative.upscale": ["/" + UPSCALE_MODEL["id"]], "creative.remove_background": ["/" + REMOVE_BG_MODEL["id"]],
    "creative.speech": ["/{model}"],
}
PLATFORMS: dict[str, list[str]] = {
    "creative.image": list(IMAGE_MODELS), "creative.image_edit": list(EDIT_MODELS),
    "creative.video": list(VIDEO_MODELS), "creative.upscale": [], "creative.remove_background": [],
    "creative.speech": list(SPEECH_MODELS),
}
LIMITS: dict[str, int] = {"creative.image": 1, "creative.image_edit": 1}
VERIFIED: set[str] = {"creative.image", "creative.image_edit", "creative.upscale",
                      "creative.remove_background", "creative.video", "creative.speech"}

RECRAFT_VECTOR_USD = 0.0
IMAGE_PRICE_MICRO = {name: price(m["usd_per_image"] if m["usd_per_image"] is not None else m["usd_per_mp"] * 0.0)
                     for name, m in IMAGE_MODELS.items()}
RECRAFT_VECTOR_PRICE_MICRO = price(RECRAFT_VECTOR_USD)
EDIT_PRICE_MICRO = {name: price(m["usd_per_image"]) for name, m in EDIT_MODELS.items()}
UPSCALE_PRICE_MICRO = {2: price(UPSCALE_MODEL["usd_per_mp"] * 0), 4: price(UPSCALE_MODEL["usd_per_mp"] * 0)}
REMOVE_BG_PRICE_MICRO = price(REMOVE_BG_MODEL["usd_per_image"])
VIDEO_PRICE_MICRO_PER_S = {name: per_result(m["usd_per_second"]) for name, m in VIDEO_MODELS.items()}
SPEECH_PRICE_MICRO_PER_1K = {name: per_result(m["usd_per_1k_chars"]) for name, m in SPEECH_MODELS.items()}
PRICING: dict[str, dict[str, int]] = {
    "creative.image": {"base": 0, "per_result": IMAGE_PRICE_MICRO[DEFAULT_IMAGE_MODEL]},
    "creative.image_edit": {"base": 0, "per_result": EDIT_PRICE_MICRO[DEFAULT_EDIT_MODEL]},
    "creative.upscale": {"base": UPSCALE_PRICE_MICRO[2], "per_result": 0},
    "creative.remove_background": {"base": REMOVE_BG_PRICE_MICRO, "per_result": 0},
    "creative.video": {"base": 0, "per_result": VIDEO_PRICE_MICRO_PER_S[DEFAULT_VIDEO_MODEL]},
    "creative.speech": {"base": 0, "per_result": SPEECH_PRICE_MICRO_PER_1K[DEFAULT_SPEECH_MODEL]},
}


def _image_model(p: dict) -> str:
    return str(p.get("model") or DEFAULT_IMAGE_MODEL).lower()


def _edit_model(p: dict) -> str:
    return str(p.get("model") or DEFAULT_EDIT_MODEL).lower()


def _video_model(p: dict) -> str:
    return str(p.get("model") or DEFAULT_VIDEO_MODEL).lower()


def _speech_model(p: dict) -> str:
    return str(p.get("model") or DEFAULT_SPEECH_MODEL).lower()


def _speech_text(p: dict) -> str:
    return str(p.get("text") or "").strip()


def speech_cost_usd(p: dict) -> float:
    """fal's charge for this text: the model's rate per 1,000 characters, pro rata."""
    return SPEECH_MODELS[_speech_model(p)]["usd_per_1k_chars"] * len(_speech_text(p)) / 1000


def _count(p: dict) -> int:
    return max(1, min(int(p.get("count") or 1), 4))


def _duration(p: dict) -> int:
    model = VIDEO_MODELS[_video_model(p)]
    wanted = int(p.get("duration_seconds") or model["durations"][0])
    return min(model["durations"], key=lambda d: abs(d - wanted))


def _audio(p: dict) -> bool:
    return bool(p.get("audio")) and VIDEO_MODELS[_video_model(p)]["audio"]


def video_rate_usd(p: dict) -> float:
    """fal's per-second rate for this call: the model's text-to-video rate, or
    its image-to-video rate when the model prices image input separately
    (Veo 3 does, at well under half the text rate), each with its audio variant."""
    m = VIDEO_MODELS[_video_model(p)]
    audio = _audio(p)
    if p.get("image_url") and m.get("usd_per_second_image") is not None:
        return m["usd_per_second_image_audio"] if audio else m["usd_per_second_image"]
    return m["usd_per_second_audio"] if audio else m["usd_per_second"]


def _upscale_factor(p: dict) -> int:
    wanted = int(p.get("upscale_factor") or 2)
    return min(UPSCALE_FACTORS, key=lambda f: abs(f - wanted))


def _style(p: dict) -> str:
    return str(p.get("style") or "realistic_image")


def _image_body(p: dict) -> dict:
    model = IMAGE_MODELS[_image_model(p)]
    ar = str(p.get("aspect_ratio") or "1:1")
    body = {"prompt": str(p["prompt"])[:2000], "num_images": _count(p), "output_format": "jpeg"}
    if model["size"] == "aspect_ratio":
        body["aspect_ratio"] = ar
    else:
        body["image_size"] = ASPECTS.get(ar, "square_hd")
    if _image_model(p) == "recraft-v3":
        body["style"] = _style(p)
        body.pop("output_format")
    else:
        body["enable_safety_checker"] = True
    return body


def _edit_body(p: dict) -> dict:
    body = {"prompt": str(p["prompt"])[:2000], "num_images": _count(p), "output_format": "jpeg"}
    if _edit_model(p) == "nano-banana-edit":
        body["image_urls"] = [str(p["image_url"])]
    else:
        body["image_url"] = str(p["image_url"])
    return body


def _upscale_body(p: dict) -> dict:
    return {"image_url": str(p["image_url"]), "upscale_factor": _upscale_factor(p)}


def _remove_bg_body(p: dict) -> dict:
    return {"image_url": str(p["image_url"])}


def _video_body(p: dict) -> dict:
    name = _video_model(p)
    m = VIDEO_MODELS[name]
    body = {"prompt": str(p["prompt"])[:2000]}
    d = _duration(p)
    if name.startswith("veo3"):
        body["duration"] = f"{d}s"
        body["generate_audio"] = _audio(p)
    elif name != "wan-2.2":
        body["duration"] = str(d)
    if name == "wan-2.2":
        body["resolution"] = "720p"
    if p.get("image_url"):
        body["image_url"] = str(p["image_url"])
        if name.startswith("veo3") or name == "wan-2.2":
            body["aspect_ratio"] = "auto"
    elif m["aspect"]:
        ar = str(p.get("aspect_ratio") or "16:9")
        body["aspect_ratio"] = ar if (ar in VIDEO_ASPECTS and not (name.startswith("veo3") and ar == "1:1")) else "16:9"
    return body


def _speech_body(p: dict) -> dict:
    body: dict = {"text": _speech_text(p)}
    if p.get("voice"):
        body["voice"] = str(p["voice"]).strip()
    if p.get("language"):
        body["language_code"] = str(p["language"]).strip().lower()
    if p.get("stability") is not None:
        body["stability"] = float(p["stability"])
    if p.get("speed") is not None and SPEECH_MODELS[_speech_model(p)]["tuning"]:
        body["speed"] = float(p["speed"])
    if p.get("timestamps"):
        body["timestamps"] = True
    return body


def word_timings(raw) -> list[dict]:
    """fal returns ElevenLabs' alignment per character (three parallel lists
    per chunk); captions need words. One row per word: its text, start and end
    in seconds."""
    words: list[dict] = []
    for chunk in raw if isinstance(raw, list) else []:
        if not isinstance(chunk, dict):
            continue
        chars = chunk.get("characters") or []
        starts = chunk.get("character_start_times_seconds") or []
        ends = chunk.get("character_end_times_seconds") or []
        current: dict | None = None
        for ch, start, end in zip(chars, starts, ends):
            if not str(ch).strip():
                current = None
                continue
            if current is None:
                current = {"word": "", "start": round(float(start), 3), "end": round(float(end), 3)}
                words.append(current)
            current["word"] += str(ch)
            current["end"] = round(float(end), 3)
    return words


def video_model_id(p: dict) -> str:
    m = VIDEO_MODELS[_video_model(p)]
    return m["image"] if p.get("image_url") else m["text"]


def _require_url(payload: dict, field: str = "image_url") -> None:
    url = payload.get(field)
    if not url or not str(url).startswith(("http://", "https://")):
        raise err("invalid_request", f"{field} is required and must be a public absolute URL.")


class FalAdapter:
    provider_slug = "fal"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"fal does not serve {capability}.")
        if capability in ("creative.image", "creative.image_edit", "creative.video"):
            if not str(payload.get("prompt") or "").strip():
                raise err("invalid_request", "prompt is required.")
        if capability == "creative.image":
            if _image_model(payload) not in IMAGE_MODELS:
                raise err("invalid_request", f"model must be one of {', '.join(IMAGE_MODELS)}.")
            ar = payload.get("aspect_ratio")
            if ar and str(ar) not in ASPECTS:
                raise err("invalid_request", f"aspect_ratio must be one of {', '.join(ASPECTS)}.")
            if payload.get("style") and str(payload["style"]) not in RECRAFT_STYLES:
                raise err("invalid_request", f"style must be one of {', '.join(RECRAFT_STYLES)} (recraft-v3 only).")
        elif capability == "creative.image_edit":
            if _edit_model(payload) not in EDIT_MODELS:
                raise err("invalid_request", f"model must be one of {', '.join(EDIT_MODELS)}.")
            _require_url(payload)
        elif capability == "creative.upscale":
            _require_url(payload)
            if payload.get("upscale_factor") and int(payload["upscale_factor"]) not in UPSCALE_FACTORS:
                raise err("invalid_request", "upscale_factor must be 2 or 4.")
        elif capability == "creative.remove_background":
            _require_url(payload)
        elif capability == "creative.speech":
            if _speech_model(payload) not in SPEECH_MODELS:
                raise err("invalid_request", f"model must be one of {', '.join(SPEECH_MODELS)}.")
            text = _speech_text(payload)
            if not text:
                raise err("invalid_request", "text is required.")
            if len(text) > SPEECH_MAX_CHARS:
                raise err("invalid_request", f"text is {len(text)} characters; the limit is {SPEECH_MAX_CHARS} per call. "
                                             "Split the script and run one call per part.")
            lang = payload.get("language")
            if lang and not (isinstance(lang, str) and len(lang.strip()) == 2 and lang.strip().isalpha()):
                raise err("invalid_request", "language must be a two-letter ISO 639-1 code, for example en or fr.")
            for field, (low, high) in (("stability", (0.0, 1.0)), ("speed", SPEECH_SPEED)):
                value = payload.get(field)
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                    raise err("invalid_request", f"{field} must be a number from {low} to {high}.")
        else:
            if _video_model(payload) not in VIDEO_MODELS:
                raise err("invalid_request", f"model must be one of {', '.join(VIDEO_MODELS)}.")
            url = payload.get("image_url")
            if url and not str(url).startswith(("http://", "https://")):
                raise err("invalid_request", "image_url must be a public absolute URL.")
            ar = payload.get("aspect_ratio")
            if ar and str(ar) not in VIDEO_ASPECTS:
                raise err("invalid_request", f"aspect_ratio must be one of {', '.join(VIDEO_ASPECTS)}.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        if capability == "creative.image":
            name = _image_model(payload)
            per = (RECRAFT_VECTOR_PRICE_MICRO if name == "recraft-v3" and _style(payload).startswith("vector")
                   else IMAGE_PRICE_MICRO[name])
            return Quote(price_micro=per * _count(payload))
        if capability == "creative.image_edit":
            return Quote(price_micro=EDIT_PRICE_MICRO[_edit_model(payload)] * _count(payload))
        if capability == "creative.upscale":
            return Quote(price_micro=UPSCALE_PRICE_MICRO[_upscale_factor(payload)])
        if capability == "creative.remove_background":
            return Quote(price_micro=REMOVE_BG_PRICE_MICRO)
        if capability == "creative.speech":
            return Quote(price_micro=price(speech_cost_usd(payload)))
        return Quote(price_micro=per_result(video_rate_usd(payload)) * _duration(payload))

    def _headers(self) -> dict:
        return {"Authorization": f"Key {get_settings().fal_key}", "Content-Type": "application/json"}

    def _sync(self, model: str, body: dict, started: float, timeout: int) -> RawProviderResponse:
        r = httpx.post(f"{SYNC_BASE}/{model}", json=body, headers=self._headers(), timeout=timeout)
        return RawProviderResponse(r.status_code, {**parse_json(r), "_model": model},
                                   int((time.monotonic() - started) * 1000))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if capability == "creative.image":
                return self._sync(IMAGE_MODELS[_image_model(payload)]["id"], _image_body(payload), started, IMAGE_TIMEOUT_S)
            if capability == "creative.image_edit":
                return self._sync(EDIT_MODELS[_edit_model(payload)]["id"], _edit_body(payload), started, IMAGE_TIMEOUT_S)
            if capability == "creative.upscale":
                return self._sync(UPSCALE_MODEL["id"], _upscale_body(payload), started, UPSCALE_TIMEOUT_S)
            if capability == "creative.remove_background":
                return self._sync(REMOVE_BG_MODEL["id"], _remove_bg_body(payload), started, IMAGE_TIMEOUT_S)
            if capability == "creative.speech":
                resp = self._sync(SPEECH_MODELS[_speech_model(payload)]["id"], _speech_body(payload), started,
                                  SPEECH_TIMEOUT_S)
                resp.payload["_characters"] = len(_speech_text(payload))
                return resp
            model = video_model_id(payload)
            submit = httpx.post(f"{QUEUE_BASE}/{model}", json=_video_body(payload), headers=self._headers(),
                                timeout=60)
            body = parse_json(submit)
            if submit.status_code >= 400 or not body.get("request_id"):
                return RawProviderResponse(submit.status_code if submit.status_code >= 400 else 502,
                                           {**body, "_model": model}, int((time.monotonic() - started) * 1000))
            status_url = body.get("status_url") or f"{QUEUE_BASE}/{model}/requests/{body['request_id']}/status"
            result_url = body.get("response_url") or f"{QUEUE_BASE}/{model}/requests/{body['request_id']}"
            deadline = started + VIDEO_MAX_WAIT_S
            running = False
            while time.monotonic() < deadline:
                st = parse_json(httpx.get(status_url, headers=self._headers(), timeout=30))
                if st.get("status") == "IN_PROGRESS" and not running:
                    running = True
                    deadline = started + VIDEO_RUNNING_WAIT_S
                if st.get("status") == "COMPLETED":
                    res = httpx.get(result_url, headers=self._headers(), timeout=60)
                    return RawProviderResponse(res.status_code, {**parse_json(res), "_model": model,
                                                                 "_request_id": body["request_id"]},
                                               int((time.monotonic() - started) * 1000))
                if st.get("status") not in ("IN_QUEUE", "IN_PROGRESS", None):
                    return RawProviderResponse(502, {**st, "_model": model}, int((time.monotonic() - started) * 1000))
                time.sleep(VIDEO_POLL_S)
            cancel_url = body.get("cancel_url") or f"{QUEUE_BASE}/{model}/requests/{body['request_id']}/cancel"
            try:
                httpx.put(cancel_url, headers=self._headers(), timeout=15)
            except httpx.HTTPError:
                pass
            return RawProviderResponse(408, {"error": "fal video generation did not finish in time",
                                             "_model": model, "_request_id": body["request_id"],
                                             "_started": running},
                                       int((time.monotonic() - started) * 1000))
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "fal timed out"}, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("detail") or body.get("error") or body.get("message") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail=detail or "fal timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="fal rate limit")
        if code == 401:
            return Outcome("provider_error", billable=False, detail="fal rejected the platform credentials")
        if code in (402, 403):
            return Outcome("provider_error", billable=False, detail="fal platform account balance exhausted or forbidden")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"fal HTTP {code}: {detail}")
        if capability in ("creative.image", "creative.image_edit"):
            images = body.get("images")
            ok = isinstance(images, list) and any(isinstance(i, dict) and i.get("url") for i in images)
        elif capability in ("creative.upscale", "creative.remove_background"):
            ok = isinstance(body.get("image"), dict) and bool(body["image"].get("url"))
        elif capability == "creative.speech":
            ok = isinstance(body.get("audio"), dict) and bool(body["audio"].get("url"))
        else:
            ok = isinstance(body.get("video"), dict) and bool(body["video"].get("url"))
        if ok:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                       detail=detail or "fal returned no output")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code == 408 and response.payload.get("_started"):
            pass
        elif response.status_code >= 400:
            return 0, "estimated"
        images = [i for i in (response.payload.get("images") or []) if isinstance(i, dict)]
        if capability == "creative.image":
            m = IMAGE_MODELS[_image_model(payload)]
            if m["usd_per_image"] is not None:
                per = m["usd_per_image"]
                if _image_model(payload) == "recraft-v3" and _style(payload).startswith("vector"):
                    per = 0.0
                return round(per * len(images) * 1_000_000), "estimated"
            mp = 0.0
            for i in images:
                if i.get("width") and i.get("height"):
                    mp += (i["width"] * i["height"]) / 1_000_000
                else:
                    mp += _SIZE_MP.get(_image_body(payload).get("image_size", "square_hd"), 1.0)
            return round(m["usd_per_mp"] * mp * 1_000_000), "estimated"
        if capability == "creative.image_edit":
            return round(EDIT_MODELS[_edit_model(payload)]["usd_per_image"] * len(images) * 1_000_000), "estimated"
        if capability == "creative.upscale":
            img = response.payload.get("image") or {}
            if img.get("width") and img.get("height"):
                mp = img["width"] * img["height"] / 1_000_000
            else:
                mp = _upscale_factor(payload) ** 2
            return round(UPSCALE_MODEL["usd_per_mp"] * mp * 1_000_000), "estimated"
        if capability == "creative.remove_background":
            return round(REMOVE_BG_MODEL["usd_per_image"] * 1_000_000), "estimated"
        if capability == "creative.speech":
            return round(speech_cost_usd(payload) * 1_000_000), "estimated"
        return round(video_rate_usd(payload) * _duration(payload) * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        note = "URLs are temporary; download and store what you keep."
        if capability in ("creative.image", "creative.image_edit"):
            images = [{"url": i.get("url"), "width": i.get("width"), "height": i.get("height"),
                       "content_type": i.get("content_type") or "image/jpeg"}
                      for i in (b.get("images") or []) if isinstance(i, dict) and i.get("url")]
            return {"prompt": b.get("prompt") or "", "model": b.get("_model") or "", "seed": b.get("seed"),
                    "images": images, "provider_items": len(images), "note": note}
        if capability in ("creative.upscale", "creative.remove_background"):
            i = b.get("image") or {}
            return {"model": b.get("_model") or "",
                    "image": {"url": i.get("url"), "width": i.get("width"), "height": i.get("height"),
                              "content_type": i.get("content_type") or "image/png"}, "note": note}
        if capability == "creative.speech":
            a = b.get("audio") or {}
            out = {"model": b.get("_model") or "", "characters": b.get("_characters") or 0,
                   "audio": {"url": a.get("url"), "content_type": a.get("content_type") or "audio/mpeg",
                             "file_size": a.get("file_size")}, "note": note}
            words = word_timings(b.get("timestamps"))
            if words:
                out["timestamps"] = words
            return out
        v = b.get("video") or {}
        return {"model": b.get("_model") or "", "request_id": b.get("_request_id") or "",
                "video": {"url": v.get("url"), "content_type": v.get("content_type") or "video/mp4",
                          "file_size": v.get("file_size")}, "note": note}
