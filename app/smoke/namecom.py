"""python -m app.smoke.namecom                       # availability search only (free)
   python -m app.smoke.namecom --buy=acme-mail.com   # ALSO registers that domain for real, then writes a TXT record"""
import sys

from ..adapters.namecom import VERIFIED, NameComAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]


class _Scoped(NameComAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


REGISTRANT = {"first_name": "Jordan", "last_name": "Rivera", "email": "hello@routergrowth.com", "phone": "+33600000000",
              "address1": "1 Rue Example", "city": "Lyon", "state": "", "zip": "69001", "country": "FR"}


def main() -> int:
    buy = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--buy=")), None)
    payloads = {"domain.search": {"name": buy.split(".")[0] if buy else "routergrowth-smoke-2026"}}
    if buy:
        payloads["domain.register"] = {"domain": buy, "registrant": REGISTRANT, "years": 1}
        payloads["domain.dns"] = {"domain": buy, "records": [{"type": "TXT", "host": "_routergrowth", "answer": "smoke"}]}
    else:
        print("domain.register / domain.dns skipped: pass --buy=<domain> to register one for real.")
    argv = [a for a in sys.argv[1:] if not a.startswith("--buy=")]
    from ._runner import run
    from ..config import get_settings
    s = get_settings()
    return run("namecom", _Scoped, payloads, bool(s.namecom_username and s.namecom_token), VERIFIED, argv)


if __name__ == "__main__":
    raise SystemExit(main())
