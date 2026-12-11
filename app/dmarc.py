"""DMARC report monitoring (2026-10-20): first-party, no upstream data provider."""

import io
import logging
import re
import secrets
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import get_settings
from .models import DmarcMonitor, DmarcReport

log = logging.getLogger("routergrowth.dmarc")

RESEND_API = "https://api.resend.com"
TIMEOUT_S = 20
MAX_ATTACHMENTS = 5
MAX_COMPRESSED = 10 * 1024 * 1024
MAX_XML = 25 * 1024 * 1024
MAX_ZIP_FILES = 5
MAX_ROWS = 2000
TOP_SOURCES = 25
PTR_LOOKUPS = 12
PTR_TIMEOUT_S = 2.0
MAX_DAYS = 90

SENDERS: tuple[tuple[str, str], ...] = (
    ("google.com", "Google"), ("googlemail.com", "Google"),
    ("outlook.com", "Microsoft 365"), ("protection.outlook.com", "Microsoft 365"),
    ("amazonses.com", "Amazon SES (also behind Resend and AgentMail)"),
    ("sendgrid.net", "SendGrid"), ("mailgun.org", "Mailgun"), ("mailgun.net", "Mailgun"),
    ("mcsv.net", "Mailchimp"), ("mcdlv.net", "Mailchimp"), ("rsgsv.net", "Mailchimp"),
    ("mandrillapp.com", "Mailchimp Transactional"), ("sparkpostmail.com", "SparkPost"),
    ("hubspotemail.net", "HubSpot"), ("hubspot.com", "HubSpot"), ("zoho.com", "Zoho"), ("zohomail.com", "Zoho"),
    ("mailjet.com", "Mailjet"), ("postmarkapp.com", "Postmark"), ("mtasv.net", "Postmark"),
    ("exacttarget.com", "Salesforce Marketing Cloud"), ("salesforce.com", "Salesforce"),
    ("brevo.com", "Brevo"), ("sendinblue.com", "Brevo"), ("klaviyomail.com", "Klaviyo"),
    ("intercom-mail.com", "Intercom"), ("yahoo.com", "Yahoo"), ("icloud.com", "Apple iCloud"),
)


class ReportError(ValueError):
    """An attachment that is not a readable DMARC aggregate report."""


class FetchError(RuntimeError):
    """Resend could not hand over the attachments now: worth a retry."""



def report_domain() -> str:
    return get_settings().dmarc_report_domain.strip().lower().rstrip(".")


def enabled() -> bool:
    return bool(report_domain())


def address(monitor: DmarcMonitor) -> str:
    return f"{monitor.token}@{report_domain()}"


def new_token() -> str:
    return "r" + secrets.token_hex(6)


def _bare(addr) -> str:
    """'Name <a@b.com>' or {'email': ...} -> a@b.com, lowercased."""
    if isinstance(addr, dict):
        addr = addr.get("email") or addr.get("address") or ""
    s = str(addr or "").strip()
    m = re.search(r"<([^>]+)>", s)
    return (m.group(1) if m else s).strip().lower()


def recipients(*fields) -> list[str]:
    out = []
    for f in fields:
        for v in f if isinstance(f, list) else [f] if f else []:
            a = _bare(v)
            if a and a not in out:
                out.append(a)
    return out


def monitors_for(db: Session, addresses: list[str]) -> list[DmarcMonitor]:
    """The monitors whose report address is among these recipients."""
    domain = report_domain()
    if not domain:
        return []
    tokens = []
    for a in addresses:
        local, _, host = a.rpartition("@")
        if host == domain and local:
            tokens.append(local.split("+", 1)[0])
    if not tokens:
        return []
    return db.query(DmarcMonitor).filter(DmarcMonitor.token.in_(tokens)).all()



def status(m: DmarcMonitor) -> str:
    if m.stopped:
        return "stopped"
    if m.reports_count:
        return "receiving"
    if m.dns_seen_at:
        return "waiting_for_reports"
    return "pending_dns"


def get(db: Session, organization_id: str, domain: str) -> DmarcMonitor | None:
    return db.query(DmarcMonitor).filter_by(organization_id=organization_id, domain=domain).first()


def start(db: Session, organization_id: str, domain: str) -> tuple[DmarcMonitor, bool]:
    """The workspace's monitor for the domain, created or resumed. Returns (monitor, created)."""
    m = get(db, organization_id, domain)
    if m is not None:
        if m.stopped:
            m.stopped = False
            db.commit()
        return m, False
    m = DmarcMonitor(organization_id=organization_id, domain=domain, token=new_token())
    db.add(m)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return get(db, organization_id, domain), False
    return m, True


def stop(db: Session, m: DmarcMonitor) -> None:
    """Stop counting reports. Stored reports stay readable; start resumes on the same address."""
    m.stopped = True
    db.commit()



def parse_tags(record: str) -> list[tuple[str, str]]:
    out = []
    for part in str(record or "").split(";"):
        k, sep, v = part.partition("=")
        if sep and k.strip():
            out.append((k.strip().lower(), v.strip()))
    return out


def rua_addresses(tags: list[tuple[str, str]]) -> list[str]:
    out = []
    for k, v in tags:
        if k != "rua":
            continue
        for uri in v.split(","):
            uri = uri.strip()
            if uri.lower().startswith("mailto:"):
                out.append(uri[7:].split("!", 1)[0].strip().lower())
    return out


def suggested_record(record: str | None, report_address: str) -> str:
    """The DMARC record to publish so reports also reach report_address:
    the current record with the address added to rua, or a monitoring-only
    record (p=none) when the domain has none."""
    uri = f"mailto:{report_address}"
    if not record:
        return f"v=DMARC1; p=none; rua={uri}"
    tags = parse_tags(record)
    if report_address.lower() in rua_addresses(tags):
        return record
    out, placed = [], False
    for k, v in tags:
        if k == "rua":
            v, placed = (f"{v},{uri}" if v else uri), True
        out.append((k, v))
    if not placed:
        at = next((i + 1 for i, (k, _) in enumerate(out) if k == "p"), len(out))
        out.insert(at, ("rua", uri))
    return "; ".join(f"{k}={v}" for k, v in out)


def dmarc_record(domain: str) -> str | None:
    from .adapters.routergrowth import _resolver, _txt
    found = [t for t in _txt(_resolver(), f"_dmarc.{domain}") if t.lower().startswith("v=dmarc1")]
    return found[0] if found else None


def check(db: Session, m: DmarcMonitor, record: str | None = None, lookup=None) -> dict:
    """The domain's DMARC record against the monitor's address. Records the
    first time the address shows up in rua."""
    record = (lookup or dmarc_record)(m.domain) if record is None else record
    tags = parse_tags(record) if record else []
    rua = rua_addresses(tags)
    mine = address(m)
    listed = mine in rua
    if listed and m.dns_seen_at is None:
        m.dns_seen_at = datetime.now(timezone.utc)
        db.commit()
    return {"present": bool(record), "record": record or "", "policy": dict(tags).get("p", ""),
            "rua": rua, "includes_report_address": listed, "suggested": suggested_record(record, mine)}


def authorization_record() -> dict:
    """The TXT record the report domain publishes once for every monitored domain."""
    return {"type": "TXT", "name": f"*._report._dmarc.{report_domain()}", "value": "v=DMARC1"}



def _gunzip(data: bytes) -> bytes:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, MAX_XML + 1)
    except zlib.error as e:
        raise ReportError(f"not a readable gzip file: {e}") from None
    if len(out) > MAX_XML or d.unconsumed_tail:
        raise ReportError("report is over 25 MB unpacked")
    return out


def unpack(data: bytes, depth: int = 0) -> list[bytes]:
    """The XML documents in one attachment: plain XML, gzip or zip."""
    if len(data) > MAX_COMPRESSED:
        raise ReportError("attachment is over 10 MB")
    if data[:2] == b"\x1f\x8b":
        inner = _gunzip(data)
        return unpack(inner, depth + 1) if depth == 0 and inner[:4] == b"PK\x03\x04" else [inner]
    if data[:4] == b"PK\x03\x04":
        if depth:
            raise ReportError("nested archives are not read")
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ReportError("not a readable zip file") from None
        docs = []
        for info in [i for i in zf.infolist() if not i.is_dir()][:MAX_ZIP_FILES]:
            if info.file_size > MAX_XML:
                raise ReportError("report is over 25 MB unpacked")
            with zf.open(info) as f:
                blob = f.read(MAX_XML + 1)
            if len(blob) > MAX_XML:
                raise ReportError("report is over 25 MB unpacked")
            docs.extend(unpack(blob, depth + 1) if blob[:2] == b"\x1f\x8b" else [blob])
        return docs
    body = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    return [body] if body.startswith(b"<") else []


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el, path: str):
    for name in path.split("/"):
        if el is None:
            return None
        el = next((c for c in el if _local(c.tag) == name), None)
    return el


def _findall(el, name: str) -> list:
    return [c for c in el if _local(c.tag) == name] if el is not None else []


def _text(el, path: str) -> str:
    node = _find(el, path)
    return (node.text or "").strip() if node is not None and node.text else ""


def _int(value: str) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def parse_xml(doc: bytes) -> dict:
    """One aggregate report (RFC 7489 appendix C, or DMARCbis with its namespace)."""
    if re.search(rb"<!(doctype|entity)", doc, re.IGNORECASE):
        raise ReportError("documents with a DTD are not read")
    try:
        root = ET.fromstring(doc)
    except ET.ParseError as e:
        raise ReportError(f"not XML: {e}") from None
    if _local(root.tag) != "feedback":
        raise ReportError("not a DMARC aggregate report")
    meta, pol = _find(root, "report_metadata"), _find(root, "policy_published")
    reporter, report_id = _text(meta, "org_name"), _text(meta, "report_id")
    begin, end = _int(_text(meta, "date_range/begin")), _int(_text(meta, "date_range/end"))
    domain = _text(pol, "domain").lower().rstrip(".")
    if not (reporter and report_id and domain and begin and end):
        raise ReportError("report_metadata or policy_published is incomplete")
    records = []
    for rec in _findall(root, "record"):
        row, ids, auth = _find(rec, "row"), _find(rec, "identifiers"), _find(rec, "auth_results")
        records.append({
            "source_ip": _text(row, "source_ip"),
            "count": _int(_text(row, "count")),
            "disposition": _text(row, "policy_evaluated/disposition").lower() or "none",
            "dkim": _text(row, "policy_evaluated/dkim").lower(),
            "spf": _text(row, "policy_evaluated/spf").lower(),
            "header_from": _text(ids, "header_from").lower(),
            "envelope_from": _text(ids, "envelope_from").lower(),
            "dkim_auth": [{"domain": _text(d, "domain").lower(), "selector": _text(d, "selector"),
                           "result": _text(d, "result").lower()} for d in _findall(auth, "dkim")],
            "spf_auth": [{"domain": _text(s, "domain").lower(), "result": _text(s, "result").lower()}
                         for s in _findall(auth, "spf")],
        })
    return {"reporter": reporter, "reporter_email": _text(meta, "email"), "report_id": report_id,
            "begin": datetime.fromtimestamp(begin, timezone.utc), "end": datetime.fromtimestamp(end, timezone.utc),
            "domain": domain,
            "policy": {k: _text(pol, k).lower() for k in ("p", "sp", "pct", "adkim", "aspf", "np") if _text(pol, k)},
            "records": records}


def _passes(row: dict) -> bool:
    return row.get("dkim") == "pass" or row.get("spf") == "pass"


def compact_rows(records: list[dict]) -> list[dict]:
    """Rows merged on what a summary groups by, largest first, capped."""
    merged: dict[tuple, dict] = {}
    for r in records:
        key = (r["source_ip"], r["header_from"], r["disposition"], r["dkim"], r["spf"])
        if key in merged:
            merged[key]["count"] += r["count"]
        else:
            merged[key] = dict(r)
    return sorted(merged.values(), key=lambda r: -r["count"])[:MAX_ROWS]



def _belongs(policy_domain: str, monitored: str) -> bool:
    return policy_domain == monitored or policy_domain.endswith("." + monitored)


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def store(db: Session, m: DmarcMonitor, parsed: dict, source: str = "") -> DmarcReport | None:
    """Keep one parsed report for a monitor and emit its event. None when it
    is not the monitor's (another domain, a stopped monitor) or a resend."""
    if m.stopped or not _belongs(parsed["domain"], m.domain):
        return None
    if db.query(DmarcReport.id).filter_by(monitor_id=m.id, reporter=parsed["reporter"],
                                         report_id=parsed["report_id"]).first():
        return None
    rows = compact_rows(parsed["records"])
    messages = sum(r["count"] for r in parsed["records"])
    passed = sum(r["count"] for r in parsed["records"] if _passes(r))
    report = DmarcReport(organization_id=m.organization_id, monitor_id=m.id, domain=parsed["domain"],
                         reporter=parsed["reporter"], reporter_email=parsed.get("reporter_email") or None,
                         report_id=parsed["report_id"], date_begin=parsed["begin"], date_end=parsed["end"],
                         policy=parsed["policy"], messages=messages, passed=passed, rows=rows, source=source or None)
    db.add(report)
    m.reports_count = (m.reports_count or 0) + 1
    m.last_report_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    from . import events
    failing = {r["source_ip"] for r in rows if not _passes(r)}
    events.record(db, m.organization_id, "email.dmarc_report", "routergrowth", f"dmarc:{report.id}", {
        "domain": m.domain, "report_domain": parsed["domain"], "reporter": parsed["reporter"],
        "report_id": parsed["report_id"], "period": {"from": _iso(parsed["begin"]), "to": _iso(parsed["end"])},
        "messages": messages, "dmarc_pass": passed, "dmarc_fail": messages - passed,
        "pass_rate": round(passed / messages, 4) if messages else None,
        "failing_sources": len(failing), "policy": parsed["policy"].get("p", "")})
    return report


def ingest(db: Session, monitors: list[DmarcMonitor], files: list[tuple[str, bytes]], source: str = "") -> dict:
    out = {"monitors": len(monitors), "reports": 0, "stored": 0, "skipped": 0}
    for _name, blob in files:
        try:
            docs = unpack(blob)
        except ReportError:
            out["skipped"] += 1
            continue
        for doc in docs:
            try:
                parsed = parse_xml(doc)
            except ReportError:
                out["skipped"] += 1
                continue
            out["reports"] += 1
            out["stored"] += sum(1 for m in monitors if store(db, m, parsed, source) is not None)
    return out


def send(method: str, url: str, **kw) -> httpx.Response:
    return httpx.request(method, url, timeout=TIMEOUT_S, **kw)


def download(url: str) -> bytes:
    """One attachment from its signed URL, refused past MAX_COMPRESSED."""
    if not url.startswith("https://"):
        raise FetchError("attachment URL is not https")
    chunks, size = [], 0
    with httpx.stream("GET", url, timeout=TIMEOUT_S) as r:
        if r.status_code >= 400:
            raise FetchError(f"attachment download answered {r.status_code}")
        for chunk in r.iter_bytes():
            size += len(chunk)
            if size > MAX_COMPRESSED:
                raise ReportError("attachment is over 10 MB")
            chunks.append(chunk)
    return b"".join(chunks)


def receiving_key() -> str:
    s = get_settings()
    return s.resend_receiving_api_key or s.resend_api_key


def resend_attachments(email_id: str) -> list[tuple[str, bytes]]:
    key = receiving_key()
    if not key or not email_id:
        raise FetchError("no Resend key or email id")
    try:
        r = send("GET", f"{RESEND_API}/emails/receiving/{email_id}/attachments",
                 headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        raise FetchError(f"Resend unreachable: {type(e).__name__}") from None
    if r.status_code >= 400:
        raise FetchError(f"Resend attachments answered {r.status_code}")
    try:
        items = (r.json() or {}).get("data") or []
    except ValueError:
        raise FetchError("Resend attachments answered non-JSON") from None
    files = []
    for a in [x for x in items if isinstance(x, dict)][:MAX_ATTACHMENTS]:
        if int(a.get("size") or 0) > MAX_COMPRESSED or not a.get("download_url"):
            continue
        try:
            files.append((str(a.get("filename") or ""), download(str(a["download_url"]))))
        except ReportError:
            continue
        except httpx.HTTPError as e:
            raise FetchError(f"attachment download failed: {type(e).__name__}") from None
    return files


def ingest_resend(db: Session, data: dict) -> dict:
    """An email.received event from Resend. Mail for any other address is
    dropped here, before any call: the webhook covers the whole account."""
    monitors = monitors_for(db, recipients(data.get("to"), data.get("cc")))
    if not monitors:
        return {"monitors": 0, "reports": 0, "stored": 0, "skipped": 0}
    email_id = str(data.get("email_id") or data.get("id") or "")
    return ingest(db, monitors, resend_attachments(email_id), f"resend:{email_id}")



def _ptr(ip: str) -> str:
    import dns.exception
    import dns.resolver
    import dns.reversename
    try:
        r = dns.resolver.Resolver()
        r.timeout = r.lifetime = PTR_TIMEOUT_S
        return str(r.resolve(dns.reversename.from_address(ip), "PTR")[0]).rstrip(".").lower()
    except (dns.exception.DNSException, ValueError):
        return ""


def reverse_dns(ips: list[str]) -> dict[str, str]:
    ips = [ip for ip in ips if ip][:PTR_LOOKUPS]
    if not ips:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(ips))) as pool:
        return dict(zip(ips, pool.map(_ptr, ips)))


def sender(ptr: str, domains: list[str]) -> str:
    for name in [ptr, *domains]:
        for suffix, label in SENDERS:
            if name == suffix or name.endswith("." + suffix):
                return label
    return ""


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _readiness(p: str, messages: int, rate: float, days_covered: int, failing: list[dict]) -> tuple[str, str]:
    if not messages:
        return "no_data", "No reports in this window yet."
    worst = ", ".join(f"{s['source_ip']}" + (f" ({s['sender']})" if s["sender"] else "") for s in failing[:3])
    fix = (f" Failing senders first: {worst}. If one is yours, sign its mail with DKIM on your domain or add it "
           "to SPF; if not, it is spoofing your domain and enforcement stops it.") if failing else ""
    if p == "reject":
        return "enforcing", "p=reject: receivers refuse mail that fails DMARC." + fix
    if p == "quarantine":
        if rate >= 0.99 and days_covered >= 14:
            return "ready_for_reject", "99% of mail passes over two weeks: move the policy to p=reject." + fix
        return "quarantine", "p=quarantine sends failing mail to spam. Reach 99% passing over two weeks before p=reject." + fix
    if rate >= 0.98 and messages >= 100:
        return "ready_for_quarantine", ("98% of mail passes: move the policy from p=none to p=quarantine "
                                        "(pct=25 first if you want a gradual start)." + fix)
    return "monitoring", "p=none only observes. Get passing mail to 98% before p=quarantine." + fix


def summary(db: Session, m: DmarcMonitor, days: int = 7, now: datetime | None = None, ptr=reverse_dns) -> dict:
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    reports = (db.query(DmarcReport).filter(DmarcReport.monitor_id == m.id, DmarcReport.date_end >= since)
               .order_by(DmarcReport.date_begin).all())
    messages = sum(r.messages for r in reports)
    passed = sum(r.passed for r in reports)
    by_reporter: dict[str, dict] = {}
    daily: dict[str, dict] = {}
    sources: dict[str, dict] = {}
    for rep in reports:
        b = by_reporter.setdefault(rep.reporter, {"reporter": rep.reporter, "reports": 0, "messages": 0, "dmarc_pass": 0})
        b["reports"] += 1
        b["messages"] += rep.messages
        b["dmarc_pass"] += rep.passed
        day = _utc(rep.date_begin).date().isoformat()
        d = daily.setdefault(day, {"date": day, "messages": 0, "dmarc_pass": 0})
        d["messages"] += rep.messages
        d["dmarc_pass"] += rep.passed
        for row in rep.rows or []:
            ip, n = row.get("source_ip") or "", int(row.get("count") or 0)
            s = sources.setdefault(ip, {"source_ip": ip, "messages": 0, "dmarc_pass": 0, "dkim_pass": 0, "spf_pass": 0,
                                        "_from": set(), "_disp": Counter(), "_dkim": set(), "_spf": set()})
            s["messages"] += n
            s["dmarc_pass"] += n if _passes(row) else 0
            s["dkim_pass"] += n if row.get("dkim") == "pass" else 0
            s["spf_pass"] += n if row.get("spf") == "pass" else 0
            s["_from"].add(row.get("header_from") or "")
            s["_disp"][row.get("disposition") or "none"] += n
            s["_dkim"].update(a["domain"] for a in row.get("dkim_auth") or [] if a.get("domain"))
            s["_spf"].update(a["domain"] for a in row.get("spf_auth") or [] if a.get("domain"))
    ranked = sorted(sources.values(), key=lambda s: -s["messages"])
    failing_ranked = sorted([s for s in ranked if s["messages"] > s["dmarc_pass"]],
                            key=lambda s: -(s["messages"] - s["dmarc_pass"]))
    shown = ranked[:TOP_SOURCES]
    names = ptr(list(dict.fromkeys([s["source_ip"] for s in failing_ranked[:10]] + [s["source_ip"] for s in shown]))) if ptr else {}

    def view(s: dict) -> dict:
        domains = sorted(s["_dkim"] | s["_spf"])
        host = names.get(s["source_ip"], "")
        return {"source_ip": s["source_ip"], "reverse_dns": host, "sender": sender(host, domains),
                "messages": s["messages"], "dmarc_pass": s["dmarc_pass"], "dmarc_fail": s["messages"] - s["dmarc_pass"],
                "dkim_pass": s["dkim_pass"], "spf_pass": s["spf_pass"],
                "header_from": sorted(x for x in s["_from"] if x), "dispositions": dict(s["_disp"]),
                "dkim_domains": sorted(s["_dkim"]), "spf_domains": sorted(s["_spf"])}

    failing = [view(s) for s in failing_ranked[:10]]
    latest = reports[-1].policy if reports else {}
    rate = passed / messages if messages else 0.0
    verdict, advice = _readiness((latest or {}).get("p", "none"), messages, rate, len(daily), failing)
    for b in by_reporter.values():
        b["pass_rate"] = round(b["dmarc_pass"] / b["messages"], 4) if b["messages"] else None
    for d in daily.values():
        d["pass_rate"] = round(d["dmarc_pass"] / d["messages"], 4) if d["messages"] else None
    if not reports:
        state = status(m)
        next_step = {"pending_dns": "Add the report address to the domain's DMARC record (email.dmarc_monitor shows the record), then reports start within 24 to 48 hours.",
                     "waiting_for_reports": "The record is live; the first reports usually arrive within 24 to 48 hours.",
                     "stopped": "Monitoring is stopped: run email.dmarc_monitor with action start to resume."}.get(
            state, f"No report ended in the last {days} days: try a longer window (days up to {MAX_DAYS}).")
    else:
        next_step = advice
    return {
        "domain": m.domain, "status": status(m), "days": days,
        "period": {"from": _iso(min((r.date_begin for r in reports), default=None)),
                   "to": _iso(max((r.date_end for r in reports), default=None))},
        "reports": len(reports), "messages": messages, "dmarc_pass": passed, "dmarc_fail": messages - passed,
        "pass_rate": round(rate, 4) if messages else None,
        "policy": latest or {},
        "by_reporter": sorted(by_reporter.values(), key=lambda b: -b["messages"]),
        "sources": [view(s) for s in shown],
        "failing_sources": failing,
        "daily": [daily[k] for k in sorted(daily)],
        "readiness": {"verdict": verdict, "advice": advice},
        "next_step": next_step,
    }


def monitor_view(m: DmarcMonitor, dns: dict | None, created: bool = False) -> dict:
    """What email.dmarc_monitor answers."""
    state = status(m)
    out = {"domain": m.domain, "status": state, "report_address": address(m), "created": created,
           "reports_received": m.reports_count or 0, "last_report_at": _iso(m.last_report_at),
           "started_at": _iso(m.created_at)}
    if dns is not None:
        out["dmarc_record"] = {k: dns[k] for k in ("present", "record", "policy", "rua", "includes_report_address")}
        out["dns_record"] = {"type": "TXT", "name": f"_dmarc.{m.domain}", "value": dns["suggested"]}
    if state == "stopped":
        out["next_step"] = "Stopped: new reports are dropped. Run again with action start to resume on the same address."
    elif dns is not None and not dns["includes_report_address"]:
        out["next_step"] = (f"Publish dns_record at the domain's DNS provider: it keeps the current record and adds "
                            f"{address(m)} to rua" + (" (no DMARC record yet, so it starts at p=none, which only observes)."
                                                      if not dns["present"] else ".")
                            + " Then run this again to confirm; reports follow within 24 to 48 hours.")
    elif state == "waiting_for_reports":
        out["next_step"] = "The record lists the report address. Reports usually arrive within 24 to 48 hours; read them with email.dmarc_report."
    else:
        out["next_step"] = "Read the reports with email.dmarc_report (pass rate, senders, failing sources, policy readiness)."
    return out
