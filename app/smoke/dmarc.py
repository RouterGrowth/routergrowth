"""python -m app.smoke.dmarc  (needs DMARC_REPORT_DOMAIN and a Resend key that can read received mail)"""
import gzip
import sys

from .. import dmarc
from ..db import SessionLocal

SAMPLE = b"""<?xml version="1.0" encoding="UTF-8" ?>
<feedback>
  <report_metadata><org_name>google.com</org_name><email>noreply-dmarc-support@google.com</email>
    <report_id>smoke-1</report_id><date_range><begin>1760918400</begin><end>1761004799</end></date_range></report_metadata>
  <policy_published><domain>example.com</domain><adkim>r</adkim><aspf>r</aspf><p>none</p><sp>none</sp><pct>100</pct></policy_published>
  <record><row><source_ip>209.85.220.41</source_ip><count>3</count>
    <policy_evaluated><disposition>none</disposition><dkim>pass</dkim><spf>pass</spf></policy_evaluated></row>
    <identifiers><header_from>example.com</header_from></identifiers>
    <auth_results><dkim><domain>example.com</domain><selector>google</selector><result>pass</result></dkim>
      <spf><domain>example.com</domain><result>pass</result></spf></auth_results></record>
</feedback>"""


def _check(name: str, ok: bool, detail: str) -> bool:
    print(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    return ok


def main() -> int:
    from ..adapters.routergrowth import _resolver, _txt
    from ..events import resend_secret

    results = []
    domain = dmarc.report_domain()
    results.append(_check("settings", bool(domain and dmarc.receiving_key()),
                           f"report domain {domain or '(unset)'}, Resend key {'set' if dmarc.receiving_key() else 'missing'}"))
    if not domain:
        return 1

    import dns.exception
    resolver = _resolver()
    try:
        mx = [str(r.exchange).rstrip(".") for r in resolver.resolve(domain, "MX")]
    except dns.exception.DNSException:
        mx = []
    results.append(_check("dns:mx", bool(mx), ", ".join(mx) or f"no MX on {domain}"))
    probe = f"smoke-check.example.com._report._dmarc.{domain}"
    auth = [t for t in _txt(resolver, probe) if t.lower().startswith("v=dmarc1")]
    results.append(_check("dns:authorization", bool(auth),
                          f"{probe} -> {auth[0]}" if auth else f"publish TXT {dmarc.authorization_record()['name']} = v=DMARC1"))

    db = SessionLocal()
    try:
        results.append(_check("webhook", bool(resend_secret(db)),
                              "Resend webhook on file" if resend_secret(db) else "not registered yet: it registers at boot once the key and domain are set"))
    finally:
        db.close()

    if dmarc.receiving_key():
        r = dmarc.send("GET", f"{dmarc.RESEND_API}/emails/receiving",
                       headers={"Authorization": f"Bearer {dmarc.receiving_key()}"}, params={"limit": 1})
        results.append(_check("key", r.status_code < 300,
                              "can read received mail" if r.status_code < 300
                              else f"Resend answered {r.status_code}: set RESEND_RECEIVING_API_KEY to a full-access key"))

    docs = dmarc.unpack(gzip.compress(SAMPLE))
    parsed = dmarc.parse_xml(docs[0]) if docs else {}
    results.append(_check("parse", parsed.get("report_id") == "smoke-1" and len(parsed.get("records") or []) == 1,
                          f"{parsed.get('reporter')} report {parsed.get('report_id')} with {len(parsed.get('records') or [])} record"))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
