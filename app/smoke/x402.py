"""python -m app.smoke.x402  (needs X402_PAY_TO, and CDP_API_KEY_ID + CDP_API_KEY_SECRET
for Coinbase's facilitator)"""

import secrets
import sys
import time

from .. import x402
from ..billing import from_micro
from ..config import get_settings


def _balance_of(asset: str, holder: str) -> int:
    data = "0x70a08231" + holder.lower().removeprefix("0x").rjust(64, "0")
    return int(x402._rpc("eth_call", [{"to": asset, "data": data}, "latest"]) or "0x0", 16)


def main() -> int:
    s = get_settings()
    failures = []

    def check(name: str, ok: bool, detail: str) -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
        if not ok:
            failures.append(name)

    closed = x402.closed_reason()
    check("settings", closed is None, closed or
          f"{x402.NETWORKS[s.x402_network]['name']}, paying {s.x402_pay_to}, "
          f"{'recorded in Stripe' if s.x402_record_in_stripe else 'a wallet of ours'}, "
          f"${from_micro(s.x402_min_topup_micro)} to ${from_micro(s.x402_max_topup_micro)} a payment, "
          f"facilitator {s.x402_facilitator_url}")
    if closed is not None:
        print("\nThe endpoint answers \"x402 top-ups are not enabled\" until this is fixed.")
        return 2

    try:
        kinds = x402.supported().get("kinds") or []
        ours = [k for k in kinds if k.get("scheme") == "exact" and k.get("network") == s.x402_network
                and k.get("x402Version") == x402.X402_VERSION]
        check("facilitator /supported", bool(ours),
              f"{len(kinds)} kinds listed, exact on {s.x402_network} (version {x402.X402_VERSION}) "
              + ("among them" if ours else "NOT among them"))
    except x402.FacilitatorError as exc:
        check("facilitator /supported", False, str(exc))

    required = x402.requirements(s.x402_min_topup_micro)
    nobody = "0x" + secrets.token_hex(20)
    unsigned = {"x402Version": x402.X402_VERSION, "accepted": required,
                "resource": {"url": s.public_api_url.rstrip("/") + "/v1/wallet/topups/x402",
                             "description": "smoke", "mimeType": "application/json"},
                "payload": {"signature": "0x" + "11" * 65,
                            "authorization": {"from": nobody, "to": required["payTo"], "value": required["amount"],
                                              "validAfter": "0", "validBefore": str(int(time.time()) + 300),
                                              "nonce": "0x" + secrets.token_hex(32)}}}
    try:
        answer = x402.verify(unsigned, required)
        check("facilitator /verify", answer.get("isValid") is False,
              f"a payment signed by nobody came back isValid={answer.get('isValid')} "
              f"({answer.get('invalidReason') or 'no reason given'})")
    except x402.FacilitatorError as exc:
        refused_key = " 401" in str(exc) or " 403" in str(exc)
        check("facilitator /verify", not refused_key and "answered 4" in str(exc), str(exc))

    try:
        held = _balance_of(required["asset"], required["payTo"])
        check("node", True, f"{from_micro(held)} USDC at the receiving address now")
    except Exception as exc:
        check("node", False, f"{type(exc).__name__}: {exc}")

    print()
    if failures:
        print("FAILED: " + ", ".join(failures) + ". Do not announce the endpoint yet.")
        return 1
    print("All checks passed. Send one real $1 top-up next, then python -m app.ops.x402 audit.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
