"""python -m app.smoke.fal  (needs FAL_KEY; about $0.47: one schnell image, one
nano-banana edit, one 2x upscale, one background removal, one 6s hailuo video,
two short voiceovers). `python -m app.smoke.fal creative.speech` runs the
voiceovers alone, about $0.02."""
from ..adapters.fal import VERIFIED, FalAdapter
from ._runner import main_for

SOURCE = "https://www.routergrowth.com/static/logos/fal.png"
PAYLOADS = {
    "creative.image": {"prompt": "flat vector illustration of a small router box glowing green, white background",
                       "aspect_ratio": "1:1"},
    "creative.image_edit": {"prompt": "place this logo on a dark slate background with soft studio light", "image_url": SOURCE},
    "creative.upscale": {"image_url": SOURCE, "upscale_factor": 2},
    "creative.remove_background": {"image_url": SOURCE},
    "creative.video": {"prompt": "slow push-in on a glowing green router on a clean desk, soft light", "duration_seconds": 6},
    "creative.speech": {"text": "Your agent found twelve buyers overnight. Three already replied.", "voice": "George",
                        "timestamps": True},
    "creative.speech:v3": {"text": "Your agent found twelve buyers overnight. Three already replied.", "model": "eleven-v3"},
}
if __name__ == "__main__":
    raise SystemExit(main_for("fal", FalAdapter, PAYLOADS, lambda s: bool(s.fal_key), VERIFIED))
