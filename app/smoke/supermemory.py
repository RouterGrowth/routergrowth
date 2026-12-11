"""python -m app.smoke.supermemory  (needs SUPERMEMORY_API_KEY; well under a cent)"""
from ..adapters.supermemory import VERIFIED, SupermemoryAdapter
from ._runner import main_for

NAMESPACE = "smoke"
PAYLOADS = {
    "memory.add:facts": {"facts": ["RouterGrowth is the OpenRouter for growth", "RouterGrowth answers agents in many languages"],
                         "namespace": NAMESPACE, "static": True},
    "memory.add:text": {"content": "Smoke test note: RouterGrowth added Supermemory as a provider on 2026-09-08 for agent memory.",
                        "namespace": NAMESPACE, "custom_id": "smoke-note-2026-09-08", "instant": True},
    "memory.add:conversation": {"messages": [{"role": "user", "content": "What did we decide about the Supermemory provider?"},
                                             {"role": "assistant", "content": "It ships as memory.add, memory.search, memory.profile, memory.list and memory.forget."}],
                                "conversation_id": "smoke-conv-2026-09-08", "namespace": NAMESPACE},
    "memory.search": {"query": "who runs RouterGrowth", "namespace": NAMESPACE, "limit": 5},
    "memory.profile": {"namespace": NAMESPACE, "query": "writing about RouterGrowth"},
    "memory.list": {"namespace": NAMESPACE, "limit": 10},
    "memory.forget": {"query": "everything about the smoke test", "namespace": NAMESPACE, "dry_run": True},
}


def _adapter(price_micro: int) -> SupermemoryAdapter:
    adapter = SupermemoryAdapter(price_micro)
    adapter.context = {"organization_id": "org_smoke_supermemory"}
    return adapter


if __name__ == "__main__":
    raise SystemExit(main_for("supermemory", _adapter, PAYLOADS, lambda s: bool(s.supermemory_api_key), VERIFIED))
