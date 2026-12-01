"""Hastane yatırım kayıtları için resmî belge kanıtı, proje eşleştirme ve
zaman çizelgesi modülü (yalnız standart kütüphane).

Sözleşme (çekirdek / arayüz / QA ile paylaşıldı):

    load_registry(path) -> dict
    save_registry(path, registry) -> None          # legacy alanları türetip yazar
    validate_evidence(ev) -> (ok: bool, reason: str|None)
    validate_registry(registry) -> list[str]       # boş liste = geçerli
    match_project(text, registry) -> hospital_id | None
    derive_status(timeline) -> (status, basis_event_id | None)
    merge_observation(registry, observations, today=None) -> (registry, changes)

Gözlem (observation) biçimi:
    {
      "hospital_text": "Trabzon Şehir Hastanesi ...",   # eşleştirme metni
      "hospital": {"name", "city", "type", "pid"?},     # yalnız yeni proje için
      "claim": "target_date" | "beds" | ... | None,
      "value": ...,                                     # claim değeri (None olabilir)
      "precision": "day|month|year|half|not_later_than" (ops.)
      "kind": timeline türü | None,
      "event_date": "YYYY[-MM[-DD]]" (ops., yoksa doc_date),
      "text": "zaman çizelgesi metni" (ops.),
      "source_kind": "official_news|plan_document|placement_guide|budget_document",
      "evidence": EV,
      "synthetic": bool
    }

Change biçimi:
    {type, priority, notify_eligible, hospital_id, claim, previous:{value,evidence},
     new:{value,evidence}, reason, synthetic, status_before, status_after}

Kurallar:
  * Kanıt doğrudan resmî (.gov.tr, https) belge olmalı; kurum ana sayfası,
    tarih/konum/alıntı eksiği reddedilir. Sayısal değer alıntıda geçmelidir.
  * Statü yalnız fiilî olaylardan türetilir ve geriye gitmez: tarihi eski bir
    inşaat haberi hizmetteki hastaneyi geriletmez.
  * Tören (ceremony) statü üretmez; plan, tören ve hizmet ayrı olaylardır.
  * Ebe kontenjanı yalnız ÖSYM/YHGM yerleştirme kılavuzundan gelebilir;
    açılış/yatırım/plan belgesinden çıkarılmaz.
  * Bildirime aday: yalnız new_project ve önemli target_revision.
"""

import copy
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.parse
from datetime import date, datetime, timezone

SCHEMA_VERSION = 2

CLAIM_KEYS = (
    "beds",
    "maternity",
    "progress",
    "target_date",
    "actual_service_start",
    "staff_need",
    "midwife_quota",
)
NUMERIC_CLAIMS = {"beds", "progress", "staff_need", "midwife_quota"}

TIMELINE_KINDS = (
    "plan",
    "target_revision",
    "groundbreaking",
    "progress",
    "opening_prep",
    "ceremony",
    "partial_service",
    "service_start",
    "service_expansion",
)

STATUS_ORDER = ("planned", "under_construction", "opening_prep", "partial_service", "in_service")
STATUS_RANK = {s: i for i, s in enumerate(STATUS_ORDER)}
STATUS_LABEL_TR = {
    "planned": "Planlandı",
    "under_construction": "İnşaat Devam Ediyor",
    "opening_prep": "Açılış Hazırlığı (Geçici Kabul / Taşınma Öncesi)",
    "partial_service": "Kısmi Hizmet (Kademeli Hasta Kabulü)",
    "in_service": "Hizmette",
}
# Tören kasıtlı olarak yok: tören tek başına hizmet kanıtı değildir.
KIND_STATUS = {
    "plan": "planned",
    "groundbreaking": "under_construction",
    "progress": "under_construction",
    "opening_prep": "opening_prep",
    "partial_service": "partial_service",
    "service_start": "in_service",
    "service_expansion": "partial_service",
}

PLACEMENT_GUIDE_HOSTS = ("osym.gov.tr", "yhgm.saglik.gov.tr")
HOMEPAGE_PATHS = {
    "", "/", "/index.html", "/index.htm", "/index.php", "/default.aspx",
    "/anasayfa", "/anasayfa.html", "/tr", "/tr/", "/home", "/siteagaci",
}
REQUIRED_EV_FIELDS = ("url", "publisher", "doc_title", "doc_date", "locator", "quote")

POSTPONE_KW = ("ertelen", "ertele", "iptal", "geri çekil", "askıya", "vazgeç", "belirsiz", "gecik")
WITHDRAW_KW = ("iptal", "geri çekil", "askıya", "vazgeç", "belirsiz", "takvim belirtilmedi", "tarih verilmedi")

SIGNIFICANT_SHIFT_DAYS = 90
NEAR_TERM_DAYS = 365

PRIORITY = {
    "new_project": "P1",
    "target_revision": "P1",
    "status_advance": "P2",
    "claim_filled": "P2",
    "claim_revised": "P2",
    "routine_progress": "P3",
    "duplicate": "P3",
    "stale": "P3",
    "rejected": None,
}


# ---------------------------------------------------------------- yardımcılar
def tr_lower(s):
    return (s or "").replace("İ", "i").replace("I", "ı").lower()


_FOLD = str.maketrans("çğıöşüâîû", "cgiosuaiu")


def normalize_text(s):
    s = unicodedata.normalize("NFC", tr_lower(s)).translate(_FOLD)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _collapse_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def today_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


_DATE_RE = re.compile(r"^(\d{4})(?:-(\d{2}|H1|H2)(?:-(\d{2}))?)?$")


def parse_partial_date(value):
    """'2027' | '2027-01' | '2027-01-15' | '2026-H1' -> (start: date, end: date, precision).
    Geçersizse None."""
    if value is None:
        return None
    m = _DATE_RE.match(str(value).strip())
    if not m:
        return None
    y = int(m.group(1))
    mid, d = m.group(2), m.group(3)
    try:
        if mid is None:
            return date(y, 1, 1), date(y, 12, 31), "year"
        if mid in ("H1", "H2"):
            if d:
                return None
            return (date(y, 1, 1), date(y, 6, 30), "half") if mid == "H1" else (date(y, 7, 1), date(y, 12, 31), "half")
        mo = int(mid)
        if d is None:
            nxt = date(y + (mo == 12), (mo % 12) + 1, 1)
            return date(y, mo, 1), date.fromordinal(nxt.toordinal() - 1), "month"
        dt = date(y, mo, int(d))
        return dt, dt, "day"
    except ValueError:
        return None


def _iso(d):
    return d.isoformat() if isinstance(d, date) else d


def _number_variants(n):
    """Alıntıda aranacak sayı biçimleri: 1300, 1.300, '1 bin 300', '2 bin'."""
    n = int(n)
    out = {str(n), f"{n:,}".replace(",", ".")}
    if n >= 1000:
        k, r = divmod(n, 1000)
        out.add(f"{k} bin {r}" if r else f"{k} bin")
    return out


def _quote_supports_value(quote, value):
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, (int, float)):
        q = _collapse_ws(quote)
        for v in _number_variants(value):
            if re.search(r"(?<![\d.])" + re.escape(v) + r"(?![\d])", q):
                return True
        return False
    return True


def _host(url):
    return (urllib.parse.urlparse(url or "").hostname or "").lower()


def is_homepage_url(url):
    p = urllib.parse.urlparse(url or "")
    path = (p.path or "").rstrip("/").lower() or "/"
    return path in HOMEPAGE_PATHS or (path + "/") in HOMEPAGE_PATHS


# ------------------------------------------------------------------- kanıt
def validate_evidence(ev, claim=None, value=None, today=None):
    """(ok, reason). reason ∈ missing_evidence|missing_field:<f>|not_https|
    not_official_domain|homepage|bad_doc_date|value_not_in_quote."""
    if not isinstance(ev, dict):
        return False, "missing_evidence"
    for f in REQUIRED_EV_FIELDS:
        if not str(ev.get(f) or "").strip():
            return False, f"missing_field:{f}"
    url = ev["url"].strip()
    p = urllib.parse.urlparse(url)
    if p.scheme != "https":
        return False, "not_https"
    host = _host(url)
    if not (host == "gov.tr" or host.endswith(".gov.tr")):
        return False, "not_official_domain"
    if is_homepage_url(url):
        return False, "homepage"
    pd = parse_partial_date(ev["doc_date"])
    if not pd or pd[2] != "day":
        return False, "bad_doc_date"
    if today is not None and pd[0] > today:
        return False, "future_doc_date"
    if claim in NUMERIC_CLAIMS and value is not None and not _quote_supports_value(ev["quote"], value):
        return False, "value_not_in_quote"
    return True, None


def _ev_date(ev):
    pd = parse_partial_date((ev or {}).get("doc_date"))
    return pd[0] if pd else date.min


def _latest_ev(evs):
    evs = [e for e in (evs or []) if isinstance(e, dict)]
    return max(evs, key=_ev_date) if evs else None


# ---------------------------------------------------------------- eşleştirme
_SUFFIX_NOISE = re.compile(r"\b(hastanesi\w*|hastanemiz\w*|hastane)\b")


def _alias_tokens(alias):
    t = _SUFFIX_NOISE.sub(" ", normalize_text(alias))
    return [w for w in t.split() if w not in {"t", "c", "il", "ve"}]


def match_project(text, registry):
    """Metindeki proje adını kayıt kimliğine eşler. Belirsiz/eşleşmez → None.
    Takma ad belirteçlerinin tamamı metinde (Türkçe ek toleransıyla) geçmelidir;
    'Denizli Devlet Hastanesi' 'Denizli Şehir Hastanesi'ne eşlenmez."""
    words = normalize_text(text).split()
    if not words:
        return None
    best, best_score, tie = None, 0, False
    for h in registry.get("hospitals", []):
        for alias in [h.get("name", "")] + list(h.get("aliases", [])):
            toks = _alias_tokens(alias)
            if len(toks) < 2:
                continue
            ok = all(any(w == t or (len(t) >= 4 and w.startswith(t)) for w in words) for t in toks)
            if not ok:
                continue
            score = sum(len(t) for t in toks)
            if score > best_score:
                best, best_score, tie = h["id"], score, False
            elif score == best_score and h["id"] != best:
                tie = True
    return None if tie else best


def slugify(name):
    t = _SUFFIX_NOISE.sub(" ", normalize_text(name))
    return "-".join(t.split()) or "proje"


# ----------------------------------------------------------------- statü
def derive_status(timeline):
    """Fiilî olaylar arasındaki en ileri statü. Tarih sırası önemsizdir:
    eski tarihli bir inşaat haberi statüyü geriletmez."""
    best, basis = None, None
    for ev in timeline or []:
        st = KIND_STATUS.get(ev.get("kind"))
        if not st:
            continue
        if best is None or STATUS_RANK[st] > STATUS_RANK[best] or (
            STATUS_RANK[st] == STATUS_RANK[best] and _sort_key(ev) < _sort_key(_find(timeline, basis))
        ):
            best, basis = st, ev.get("id")
    return (best or "planned"), basis


def _find(timeline, eid):
    for ev in timeline or []:
        if ev.get("id") == eid:
            return ev
    return {}


def _sort_key(ev):
    pd = parse_partial_date((ev or {}).get("date"))
    return pd[0] if pd else date.max


def _display_key(ev):
    # Yıl/yarıyıl hassasiyetli olaylar dönem sonuna sıralanır (“en geç bu dönemde”).
    pd = parse_partial_date((ev or {}).get("date"))
    if not pd:
        return date.max
    return pd[1] if pd[2] in ("year", "half") else pd[0]


def _sort_timeline(tl):
    tl.sort(key=lambda e: (_display_key(e), TIMELINE_KINDS.index(e["kind"]) if e.get("kind") in TIMELINE_KINDS else 99))


# ---------------------------------------------------------- hedef revizyonu
def target_revision_significance(prev_value, new_value, quote, today):
    """(significant: bool, reason: str). Varsayımlar rapora yazılır:
    yıl değişimi, ≥90 gün kayma, ≤12 ay içindeki ay hassasiyetli hedefin
    başka aya taşınması, açık erteleme/geri çekme ifadesi."""
    q = tr_lower(quote)
    if new_value is None:
        if any(k in q for k in WITHDRAW_KW):
            return True, "withdrawn_explicit"
        return False, "no_explicit_withdrawal"
    a, b = parse_partial_date(prev_value), parse_partial_date(new_value)
    if not b:
        return False, "unparsable_new_target"
    if not a:
        return True, "first_explicit_target"
    reasons = []
    if any(k in q for k in POSTPONE_KW):
        reasons.append("explicit_postponement")
    if a[0].year != b[0].year:
        reasons.append("target_year_changed")
    shift = abs((b[0] - a[0]).days)
    if shift >= SIGNIFICANT_SHIFT_DAYS:
        reasons.append(f"shift_{shift}_days")
    near = (a[0] - today).days <= NEAR_TERM_DAYS
    if near and a[2] in ("month", "day") and b[2] in ("month", "day") and (a[0].year, a[0].month) != (b[0].year, b[0].month):
        reasons.append("near_term_month_changed")
    if reasons:
        return True, "+".join(reasons)
    return False, f"minor_shift_{shift}_days"


CURRENT_DOC_MAX_AGE_DAYS = 180


def _is_current_doc(ev, today):
    age = (today - _ev_date(ev)).days
    return 0 <= age <= CURRENT_DOC_MAX_AGE_DAYS


def _is_current_target(value, ev, today):
    """Hedef geçmişte kalmamış ve belge güncel (≤180 gün) olmalı; eski bir
    sayfada geçen yürürlükten düşmüş hedef bildirim üretmez."""
    pd = parse_partial_date(value)
    if not pd or pd[1] < today:
        return False
    return _is_current_doc(ev, today)


def _new_project_notifiable(kind, claim, value, ev, today):
    """Yeni proje yalnız güncel belgede güncel bir hedef/plan varsa bildirim adayıdır.
    İlk kez görülen rutin inşaat/ilerleme haberi kayda girer ama bildirilmez."""
    if kind not in ("plan", "target_revision") or claim != "target_date" or value is None:
        return False, "new_project_routine_first_seen"
    if not _is_current_target(value, ev, today):
        return False, "new_project_target_not_current"
    return True, "new_project_current_plan"


# ------------------------------------------------------------------ birleştir
def _empty_claims():
    return {k: {"value": None, "evidence": []} for k in CLAIM_KEYS}


def _change(type_, hid, obs, claim=None, prev=None, new=None, reason=None, st_before=None, st_after=None, notify=False):
    new_ev = (new or {}).get("evidence") if isinstance(new, dict) else None
    sig = "|".join(str(x) for x in (hid, type_, claim, (new or {}).get("value") if isinstance(new, dict) else None,
                                    (new_ev or obs.get("evidence") or {}).get("url"), reason))
    return {
        "change_id": hashlib.sha1(sig.encode("utf-8")).hexdigest()[:16],
        "type": type_,
        "priority": PRIORITY[type_],
        "notify_eligible": bool(notify),
        "hospital_id": hid,
        "claim": claim,
        "previous": prev,
        "new": new,
        "reason": reason,
        "synthetic": bool(obs.get("synthetic")),
        "status_before": st_before,
        "status_after": st_after,
        "source_url": (obs.get("evidence") or {}).get("url"),
    }


def _ev_record(ev):
    keep = ("url", "publisher", "doc_title", "doc_date", "doc_date_kind", "doc_date_note", "locator", "quote", "doc_type", "retrieved_at")
    out = {k: ev.get(k) for k in keep if ev.get(k) is not None}
    out.setdefault("doc_type", "pdf" if ev.get("url", "").lower().endswith(".pdf") else "html")
    return out


def _same_event(a, b):
    return a.get("kind") == b.get("kind") and a.get("date") == b.get("date")


def _add_timeline(h, obs, ev):
    kind = obs.get("kind")
    event_date = obs.get("event_date") or ev["doc_date"]
    entry = {
        "id": None,
        "date": event_date,
        "date_precision": (parse_partial_date(event_date) or (None, None, None))[2],
        "kind": kind,
        "text": obs.get("text") or ev.get("quote"),
        "evidence": _ev_record(ev),
    }
    if obs.get("synthetic"):
        entry["synthetic"] = True
    for old in h["timeline"]:
        if _same_event(old, entry):
            urls = {old["evidence"]["url"]} | {e["url"] for e in old.get("also_reported_by", [])}
            if ev["url"] not in urls:
                old.setdefault("also_reported_by", []).append(_ev_record(ev))
            return False
    entry["id"] = f"{h['id']}:{kind}:{event_date}"
    h["timeline"].append(entry)
    _sort_timeline(h["timeline"])
    return True


def _rank(status):
    return STATUS_RANK.get(status, 0)


AUDITED_TYPES = {"new_project", "target_revision", "status_advance", "claim_filled", "claim_revised", "routine_progress"}


def _record_audit(reg, ch, obs, today):
    """Kayıt değiştiren her gözleme kanıta bağlı denetim izi ekler."""
    if ch["type"] not in AUDITED_TYPES or not ch["hospital_id"]:
        return
    h = next((x for x in reg["hospitals"] if x["id"] == ch["hospital_id"]), None)
    if h is None:
        return
    ev = obs.get("evidence") or {}
    entry = {
        "checked_at": today.isoformat(),
        "target": ev.get("url"),
        "doc_date": ev.get("doc_date"),
        "change_id": ch["change_id"],
        "result": f"{ch['type']}: {ch['claim'] or obs.get('kind')} ({ch['reason']})",
    }
    if obs.get("synthetic"):
        entry["synthetic"] = True
    h.setdefault("audit", []).append(entry)


def merge_observation(registry, observations, today=None):
    """Saf fonksiyon: kopya kayıt ve değişiklik listesi döndürür."""
    reg = copy.deepcopy(registry)
    reg.setdefault("hospitals", [])
    if isinstance(observations, dict):
        observations = [observations]
    td = parse_partial_date(today or today_iso())
    td = td[0] if td else date.today()
    changes = []
    for obs in observations:
        ch = _merge_one(reg, obs, td)
        changes.append(ch)
        _record_audit(reg, ch, obs, td)
    for h in reg["hospitals"]:
        h["status"], h["status_basis"] = derive_status(h["timeline"])
        h["status_label"] = STATUS_LABEL_TR[h["status"]]
    return reg, changes


def _merge_one(reg, obs, today):
    ev = obs.get("evidence")
    claim = obs.get("claim")
    value = obs.get("value")
    kind = obs.get("kind")
    if claim is not None and claim not in CLAIM_KEYS:
        return _change("rejected", None, obs, claim, reason="unknown_claim")
    if kind is not None and kind not in TIMELINE_KINDS:
        return _change("rejected", None, obs, claim, reason="unknown_kind")
    ok, why = validate_evidence(ev, claim, value, today)
    if not ok:
        return _change("rejected", None, obs, claim, reason=why)

    if claim == "midwife_quota":
        host = _host(ev["url"])
        from_guide = obs.get("source_kind") == "placement_guide" and any(
            host == g or host.endswith("." + g) for g in PLACEMENT_GUIDE_HOSTS
        )
        if not from_guide:
            return _change("rejected", None, obs, claim, reason="quota_not_from_placement_guide")

    hid = match_project(obs.get("hospital_text") or (obs.get("hospital") or {}).get("name", ""), reg)
    if hid is None:
        info = obs.get("hospital") or {}
        if not (info.get("name") and info.get("city")) or kind not in ("plan", "groundbreaking", "progress", "target_revision"):
            return _change("rejected", None, obs, claim, reason="unmatched_project")
        nid = slugify(info["name"])
        if any(x["id"] == nid for x in reg["hospitals"]):
            nid = f"{nid}-{len(reg['hospitals']) + 1}"
        h = {
            "id": nid,
            "name": info["name"],
            "aliases": list(info.get("aliases", [])),
            "pid": info.get("pid"),
            "city": info["city"],
            "district": info.get("district"),
            "type": info.get("type"),
            "claims": _empty_claims(),
            "timeline": [],
            "audit": [],  # aşağıda kanıta bağlı kayıt eklenir
        }
        if obs.get("synthetic"):
            h["synthetic"] = True
        if claim:
            h["claims"][claim] = {"value": value, "evidence": [_ev_record(ev)]}
            if obs.get("precision"):
                h["claims"][claim]["precision"] = obs["precision"]
        _add_timeline(h, obs, ev)
        reg["hospitals"].append(h)
        st, _ = derive_status(h["timeline"])
        notify, why = _new_project_notifiable(kind, claim, value, ev, today)
        ch = _change(
            "new_project", nid, obs, claim, prev=None,
            new={"value": value, "evidence": _ev_record(ev)},
            reason=why, st_before=None, st_after=st, notify=notify,
        )
        if not notify:
            ch["priority"] = "P2"
        return ch

    h = next(x for x in reg["hospitals"] if x["id"] == hid)
    st_before, _ = derive_status(h["timeline"])
    result = None

    if claim:
        result = _merge_claim(h, obs, ev, claim, value, today, st_before)
        if result["type"] == "rejected":
            return result

    added = _add_timeline(h, obs, ev) if kind else False
    st_after, _ = derive_status(h["timeline"])

    if result and result["type"] in ("target_revision", "claim_filled", "claim_revised") :
        result["status_before"], result["status_after"] = st_before, st_after
        return result
    if _rank(st_after) > _rank(st_before):
        return _change("status_advance", hid, obs, claim,
                       prev={"value": st_before}, new={"value": st_after, "evidence": _ev_record(ev)},
                       reason=f"{kind}_event", st_before=st_before, st_after=st_after)
    if result:
        result["status_before"], result["status_after"] = st_before, st_after
        return result
    if kind and not added:
        return _change("duplicate", hid, obs, None, reason="same_event_other_source",
                       st_before=st_before, st_after=st_after)
    reason = "older_or_equal_status_event" if kind and KIND_STATUS.get(kind) else f"{kind}_event"
    return _change("routine_progress", hid, obs, claim, reason=reason, st_before=st_before, st_after=st_after)


def _merge_claim(h, obs, ev, claim, value, today, st_before):
    c = h["claims"].setdefault(claim, {"value": None, "evidence": []})
    hid = h["id"]
    cur_ev = _latest_ev(c.get("evidence"))
    new_ev = _ev_record(ev)
    prev = {"value": c.get("value"), "evidence": cur_ev}
    newer = cur_ev is None or _ev_date(ev) > _ev_date(cur_ev)

    if value == c.get("value") and c.get("value") is not None:
        if ev["url"] not in {e.get("url") for e in c.get("evidence", [])}:
            c["evidence"].append(new_ev)
        return _change("duplicate", hid, obs, claim, prev=prev, new={"value": value, "evidence": new_ev},
                       reason="same_value_reconfirmed")

    if claim == "target_date":
        if value is not None and not parse_partial_date(value):
            return _change("rejected", hid, obs, claim, reason="unparsable_target_date")
        if c.get("value") is None and value is None:
            return _change("rejected", hid, obs, claim, reason="no_explicit_withdrawal")
        if not newer:
            return _change("stale", hid, obs, claim, prev=prev, new={"value": value, "evidence": new_ev},
                           reason="older_or_same_dated_document")
        if c.get("value") is None and not c.get("withdrawn"):
            _apply(c, value, new_ev, obs)
            return _change("claim_filled", hid, obs, claim, prev=prev, new={"value": value, "evidence": new_ev},
                           reason="first_explicit_target")
        sig, why = target_revision_significance(c.get("value"), value, ev.get("quote", ""), today)
        if value is None and not sig:
            return _change("rejected", hid, obs, claim, reason=why)
        _apply(c, value, new_ev, obs)
        if value is None:
            c["withdrawn"] = True
        if sig:
            current = _is_current_doc(ev, today) if value is None else _is_current_target(value, ev, today)
            ch = _change("target_revision", hid, obs, claim, prev=prev,
                         new={"value": value, "evidence": new_ev},
                         reason=why if current else why + "+target_not_current", notify=current)
            if not current:
                ch["priority"] = "P2"
            return ch
        return _change("routine_progress", hid, obs, claim, prev=prev,
                       new={"value": value, "evidence": new_ev}, reason=why)

    if value is None:
        return _change("rejected", hid, obs, claim, reason="null_value_without_document_rule")
    if not newer and c.get("value") is not None:
        return _change("stale", hid, obs, claim, prev=prev, new={"value": value, "evidence": new_ev},
                       reason="older_or_same_dated_document")
    was_null = c.get("value") is None
    _apply(c, value, new_ev, obs)
    if claim == "progress":
        return _change("routine_progress", hid, obs, claim, prev=prev,
                       new={"value": value, "evidence": new_ev}, reason="progress_update")
    return _change("claim_filled" if was_null else "claim_revised", hid, obs, claim, prev=prev,
                   new={"value": value, "evidence": new_ev},
                   reason="claim_first_documented" if was_null else "newer_document_value")


def _apply(c, value, new_ev, obs):
    if c.get("value") is not None:
        c.setdefault("history", []).append({"value": c["value"], "precision": c.get("precision"),
                                            "evidence": _latest_ev(c.get("evidence"))})
        c["evidence"] = []
    c["value"] = value
    c["evidence"].append(new_ev)
    if obs.get("precision"):
        c["precision"] = obs["precision"]
    else:
        c.pop("precision", None)
    if obs.get("synthetic"):
        c["synthetic"] = True


# --------------------------------------------------------------- doğrulama
def validate_registry(reg):
    errs = []
    if reg.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"schema_version != {SCHEMA_VERSION}")
    ids = set()
    for h in reg.get("hospitals", []):
        hid = h.get("id")
        if not hid or hid in ids:
            errs.append(f"{hid}: eksik/çift id")
        ids.add(hid)
        claims = h.get("claims") or {}
        for k in CLAIM_KEYS:
            c = claims.get(k)
            if not isinstance(c, dict) or "value" not in c:
                errs.append(f"{hid}.{k}: claim eksik")
                continue
            if c["value"] is not None:
                if not c.get("evidence"):
                    errs.append(f"{hid}.{k}: değer var, kanıt yok")
                for e in c.get("evidence", []):
                    ok, why = validate_evidence(e, k, c["value"])
                    if not ok:
                        errs.append(f"{hid}.{k}: kanıt reddi ({why}) {e.get('url')}")
                if k == "midwife_quota" and not any(
                    any(_host(e.get("url")) == g or _host(e.get("url")).endswith("." + g) for g in PLACEMENT_GUIDE_HOSTS)
                    for e in c.get("evidence", [])
                ):
                    errs.append(f"{hid}.midwife_quota: yerleştirme kılavuzu kanıtı değil")
                if k in ("target_date", "actual_service_start") and not parse_partial_date(c["value"]):
                    errs.append(f"{hid}.{k}: tarih biçimi geçersiz ({c['value']})")
            for hist in c.get("history", []):
                ok, why = validate_evidence(hist.get("evidence"), k, hist.get("value"))
                if not ok:
                    errs.append(f"{hid}.{k}.history: kanıt reddi ({why})")
        for ev in h.get("timeline", []):
            if ev.get("kind") not in TIMELINE_KINDS:
                errs.append(f"{hid}: bilinmeyen timeline türü {ev.get('kind')}")
            if not parse_partial_date(ev.get("date")):
                errs.append(f"{hid}: timeline tarihi geçersiz {ev.get('date')}")
            for e in [ev.get("evidence")] + list(ev.get("also_reported_by", [])):
                ok, why = validate_evidence(e)
                if not ok:
                    errs.append(f"{hid}: timeline kanıt reddi ({why}) {ev.get('id')}")
        st, basis = derive_status(h.get("timeline"))
        if h.get("status") != st:
            errs.append(f"{hid}: status {h.get('status')} != türetilen {st}")
        if not h.get("audit"):
            errs.append(f"{hid}: denetim izi (audit) boş")
    return errs


# ----------------------------------------------------------------- dosya G/Ç
def load_registry(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _fmt_date_tr(value, precision=None):
    pd = parse_partial_date(value)
    if not pd:
        return None
    aylar = ["Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık"]
    s, _, p = pd
    if p == "year":
        txt = str(s.year)
    elif p == "half":
        txt = f"{s.year} {'ilk' if s.month == 1 else 'ikinci'} yarısı"
    elif p == "month":
        txt = f"{aylar[s.month - 1]} {s.year}"
    else:
        txt = f"{s.day} {aylar[s.month - 1]} {s.year}"
    if precision == "not_later_than":
        txt = f"En geç {txt} (belgeye göre bu tarihte başlamıştı)"
    return txt


def derive_legacy_fields(h):
    """Eski arayüz alanları (geçiş dönemi): yalnız kanıtlı claim'lerden türetilir."""
    c = h["claims"]
    h["status"], h["status_basis"] = derive_status(h["timeline"])
    h["status_label"] = STATUS_LABEL_TR[h["status"]]
    # Eski arayüz h.beds.toLocaleString() çağırıyor: null yerine açıklayıcı metin.
    h["beds"] = c["beds"]["value"] if c["beds"]["value"] is not None else "Belgelenmedi —"
    for t in h["timeline"]:
        t["event"] = t.get("text")
    plans = [t for t in h["timeline"] if t.get("kind") in ("plan", "target_revision")]
    h["first_announced_date"] = (_fmt_date_tr(min(plans, key=_sort_key)["date"]) if plans else None)
    m = c["maternity"]["value"]
    h["maternity"] = m if m else "Resmî belgede bulunamadı"
    p = c["progress"]["value"]
    h["progress"] = f"%{p}" if p is not None else ("%100 (hizmette)" if h["status"] == "in_service" else "Resmî belgede bulunamadı")
    td = c["target_date"]
    h["latest_target_date"] = _fmt_date_tr(td["value"], td.get("precision")) or "Resmî hedef belgesi bulunamadı"
    a = c["actual_service_start"]
    h["actual_open_date"] = _fmt_date_tr(a["value"], a.get("precision")) or "Henüz fiilî hasta kabulü belgelenmedi"
    sn = c["staff_need"]["value"]
    h["announced_staff_need"] = sn if sn is not None else "Resmî belgede açıklanmadı"
    q = c["midwife_quota"]["value"]
    h["announced_midwife_quota"] = q if q is not None else "Bilinmiyor (yerleştirme kılavuzunda açıklanmadı)"
    year_src = a["value"] if a["value"] else td["value"]
    pd = parse_partial_date(year_src)
    h["year"] = pd[0].year if pd else None
    h["verify"] = "Resmî ve Kesinleşmiş" if h["status"] == "in_service" else "Resmî Plan / Hedef"
    best = _latest_ev([e for k in CLAIM_KEYS for e in c[k].get("evidence", [])] + [t["evidence"] for t in h["timeline"]])
    h["source_url"] = best["url"] if best else None
    h["last_verified"] = max((a.get("checked_at", "") for a in h.get("audit", [])), default=None)
    return h


def save_registry(path, reg):
    for h in reg.get("hospitals", []):
        derive_legacy_fields(h)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


# ------------------------------------------------------------------- selftest
def _sev(url, doc_date, quote, title="Sentetik test belgesi", publisher="Sentetik (test)"):
    return {"url": url, "publisher": publisher, "doc_title": title, "doc_date": doc_date,
            "locator": "Sentetik metin, 1. paragraf", "quote": quote, "doc_type": "html"}


def _selftest_registry():
    def hosp(hid, name, city, status_events, target=None):
        h = {"id": hid, "name": name, "aliases": [], "pid": None, "city": city, "district": None,
             "type": "Şehir Hastanesi", "claims": _empty_claims(), "timeline": [], "audit": [{"checked_at": "2026-11-29", "target": "selftest", "result": "sentetik"}],
             "synthetic": True}
        if target:
            h["claims"]["target_date"] = {"value": target[0], "evidence": [target[1]]}
        h["timeline"] = status_events
        return h
    ev_old_target = _sev("https://example.saglik.gov.tr/TR-1/hedef.html", "2026-03-01", "Hastanenin 2026 yılında hizmete girmesi hedefleniyor.")
    return {
        "schema_version": SCHEMA_VERSION,
        "hospitals": [
            hosp("bursa-sehir", "Bursa Şehir Hastanesi", "Bursa", [
                {"id": "bursa-sehir:ceremony:2019-08-04", "date": "2019-08-04", "kind": "ceremony", "text": "Açılış töreni",
                 "evidence": _sev("https://bursaism.saglik.gov.tr/TR%2C189392/bursa-sehir-hastanesinde-bir-yilda-bir-bucuk-milyon-poliklinik-hizmeti.html", "2020-07-16", "4 Ağustos 2019 açılış töreni")},
                {"id": "bursa-sehir:service_start:2019-07-16", "date": "2019-07-16", "kind": "service_start", "text": "Fiilî hasta kabulü",
                 "evidence": _sev("https://bursaism.saglik.gov.tr/TR%2C189392/bursa-sehir-hastanesinde-bir-yilda-bir-bucuk-milyon-poliklinik-hizmeti.html", "2020-07-16", "16 Temmuz 2019 hasta kabulüne başladı")},
            ]),
            hosp("ornek-sehir", "Örnek Şehir Hastanesi", "Örnek", [
                {"id": "ornek-sehir:progress:2026-03-01", "date": "2026-03-01", "kind": "progress", "text": "İnşaat sürüyor", "evidence": ev_old_target},
            ], target=("2026", ev_old_target)),
            hosp("eskiiptal-sehir", "Eskiiptal Şehir Hastanesi", "Eski", [], target=("2019", _sev("https://example.saglik.gov.tr/TR-16/h.html", "2018-01-01", "2019 yılında açılacak"))),
            hosp("guncel-sehir", "Guncel Şehir Hastanesi", "Güncel", [], target=("2027-03", _sev("https://example.saglik.gov.tr/TR-17/h.html", "2026-06-01", "Mart 2027'de açılacak"))),
            hosp("denizli-sehir", "Denizli Şehir Hastanesi", "Denizli", [
                {"id": "denizli-sehir:progress:2026-02-11", "date": "2026-02-11", "kind": "progress", "text": "İnşaat",
                 "evidence": _sev("https://denizliism.saglik.gov.tr/TR-375226/x.html", "2026-02-11", "inşaatı devam eden 1000 yataklı Denizli Şehir Hastanesi")}]),
        ],
    }


def run_selftest():
    reg = _selftest_registry()
    today = "2026-11-29"
    results = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond), detail))

    st, basis = derive_status(reg["hospitals"][0]["timeline"])
    check("bursa_2019_service_before_ceremony", st == "in_service" and basis == "bursa-sehir:service_start:2019-07-16", f"{st} {basis}")

    obs = [
        # 1 ana sayfa
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "beds", "value": 900, "synthetic": True,
         "evidence": _sev("https://sygm.saglik.gov.tr/", "2026-11-01", "900 yataklı")},
        # 2 eski haber hizmetteki hastaneyi geriletmez
        {"hospital_text": "Bursa Şehir Hastanesinde inşaat %80", "kind": "progress", "event_date": "2018-05-01", "synthetic": True,
         "evidence": _sev("https://bursaism.saglik.gov.tr/TR-1/insaat.html", "2018-05-02", "inşaatı yüzde 80 tamamlandı")},
        # 3 yeni 2027 projesi
        {"hospital_text": "Yeniil Şehir Hastanesi", "hospital": {"name": "Yeniil Şehir Hastanesi", "city": "Yeniil", "type": "Şehir Hastanesi"},
         "claim": "target_date", "value": "2027", "kind": "plan", "synthetic": True,
         "evidence": _sev("https://sygm.saglik.gov.tr/TR-9/yeniil.html", "2026-11-16", "Yeniil Şehir Hastanesi 2027 yılında hizmete açılacak.")},
        # 4 önemli hedef değişimi 2026 -> 2027
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2028-06", "kind": "target_revision", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-2/yeni-hedef.html", "2026-11-20", "Hastanenin Haziran 2028'de hizmete girmesi planlanıyor.")},
        # 5 aynı hedef ikinci URL → duplicate
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2028-06", "synthetic": True,
         "evidence": _sev("https://example2.saglik.gov.tr/TR-3/ayni.html", "2026-11-21", "Haziran 2028 hedefi")},
        # 6 eski hedefin yeniden taranması → stale
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2026", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-1/hedef.html", "2026-03-01", "Hastanenin 2026 yılında hizmete girmesi hedefleniyor.")},
        # 7 küçük kayma → routine
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2028-07", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-4/kucuk.html", "2026-11-25", "Temmuz 2028")},
        # 8 rutin ilerleme yüzdesi
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "progress", "value": 75, "kind": "progress", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-5/ilerleme.html", "2026-11-26", "fiziki gerçekleşme yüzde 75")},
        # 9 açılış belgesinden ebe kontenjanı
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "midwife_quota", "value": 120, "synthetic": True, "source_kind": "official_news",
         "evidence": _sev("https://sygm.saglik.gov.tr/TR-6/acilis.html", "2026-11-26", "120 ebe")},
        # 10 Denizli Devlet Hastanesi Denizli Şehir'e eşlenmez
        {"hospital_text": "Denizli Devlet Hastanesi Hizmete Açıldı", "kind": "service_start", "synthetic": True,
         "evidence": _sev("https://sygm.saglik.gov.tr/TR-126959/denizli-devlet-hastanesi-hizmete-acildi.html", "2026-11-06", "Denizli Devlet Hastanesi hizmete açıldı")},
        # 11 hedef hakkında söz etmeyen null → hedef silinmez
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": None, "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-7/ziyaret.html", "2026-11-27", "Bakan inşaat alanını ziyaret etti.")},
        # 12 açık erteleme ifadesiyle yakın ay değişimi
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2027-08", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-8/erteleme.html", "2026-11-28", "Açılış Ağustos 2027'ye ertelendi.")},
        # 12b yakın vadeli ay değişimi (anahtar kelime yok, 31 gün)
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2027-09", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-11/eylul.html", "2026-11-29", "Hasta kabulü Eylül 2027'de başlayacak.")},
        # 12c ilk kez görülen projenin rutin ilerlemesi: kayda girer, bildirilmez
        {"hospital_text": "Ilerleme Şehir Hastanesi", "hospital": {"name": "İlerleme Şehir Hastanesi", "city": "İlerleme"},
         "claim": "progress", "value": 75, "kind": "progress", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-12/ilerleme.html", "2026-11-20", "inşaat yüzde 75")},
        # 12d eski sayfada geçen yürürlükten düşmüş hedef: yeni proje ama bildirim yok
        {"hospital_text": "Eskiplan Şehir Hastanesi", "hospital": {"name": "Eskiplan Şehir Hastanesi", "city": "Eskiplan"},
         "claim": "target_date", "value": "2023", "kind": "plan", "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-13/eski.html", "2022-05-01", "2023 yılında tamamlanacak")},
        # 12e geçmişte yapılmış iptal bugün ilk kez taranıyor → bildirim yok
        {"hospital_text": "Eskiiptal Şehir Hastanesi", "claim": "target_date", "value": None, "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-14/iptal-2019.html", "2019-06-01", "2019 hedefi iptal edildi.")},
        # 12f güncel iptal → bildirim
        {"hospital_text": "Guncel Şehir Hastanesi", "claim": "target_date", "value": None, "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-15/iptal-2026.html", "2026-11-28", "Açılış takvimi iptal edildi, yeni tarih belirsiz.")},
        # 13 sayı alıntıda yoksa ret
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "beds", "value": 1500, "synthetic": True,
         "evidence": _sev("https://example.saglik.gov.tr/TR-10/yatak.html", "2026-11-28", "1.200 yatak kapasiteli")},
        # 14 yerleştirme kılavuzundan ebe kontenjanı kabul
        {"hospital_text": "Örnek Şehir Hastanesi", "claim": "midwife_quota", "value": 12, "synthetic": True, "source_kind": "placement_guide",
         "evidence": _sev("https://www.osym.gov.tr/TR,1/kpss-2027-x-tercih-kilavuzu.pdf", "2026-11-28", "Ebe (Lisans) 12")},
    ]
    new_reg, ch = merge_observation(reg, obs, today)
    t = [c["type"] for c in ch]
    check("homepage_rejected", ch[0]["type"] == "rejected" and ch[0]["reason"] == "homepage", ch[0]["reason"])
    bursa = next(h for h in new_reg["hospitals"] if h["id"] == "bursa-sehir")
    check("old_construction_news_no_regression", ch[1]["type"] == "routine_progress" and bursa["status"] == "in_service" and not ch[1]["notify_eligible"], f"{t[1]} {bursa['status']}")
    check("new_2027_project", ch[2]["type"] == "new_project" and ch[2]["notify_eligible"] and ch[2]["priority"] == "P1", t[2])
    check("significant_target_revision", ch[3]["type"] == "target_revision" and ch[3]["notify_eligible"]
          and ch[3]["previous"]["value"] == "2026" and ch[3]["previous"]["evidence"]["doc_date"] == "2026-03-01"
          and ch[3]["new"]["evidence"]["doc_date"] == "2026-11-20", ch[3]["reason"])
    check("second_url_duplicate", ch[4]["type"] == "duplicate" and not ch[4]["notify_eligible"], t[4])
    check("rescan_old_target_stale", ch[5]["type"] == "stale" and not ch[5]["notify_eligible"], t[5])
    check("minor_shift_routine", ch[6]["type"] == "routine_progress" and not ch[6]["notify_eligible"], ch[6]["reason"])
    check("progress_routine_not_notified", ch[7]["type"] == "routine_progress" and not ch[7]["notify_eligible"], t[7])
    check("quota_from_opening_rejected", ch[8]["type"] == "rejected" and ch[8]["reason"] == "quota_not_from_placement_guide", ch[8]["reason"])
    check("devlet_not_matched_to_sehir", ch[9]["type"] == "rejected" and ch[9]["reason"] == "unmatched_project", ch[9]["reason"])
    ornek = next(h for h in new_reg["hospitals"] if h["id"] == "ornek-sehir")
    check("silent_news_keeps_target", ch[10]["type"] == "rejected" and [x["value"] for x in ornek["claims"]["target_date"]["history"]][-1] == "2027-08", ch[10]["reason"])
    check("explicit_postponement_significant", ch[11]["type"] == "target_revision" and "explicit_postponement" in ch[11]["reason"], ch[11]["reason"])
    check("near_term_month_change_significant", ch[12]["type"] == "target_revision" and ch[12]["reason"] == "near_term_month_changed", ch[12]["reason"])
    check("value_not_in_quote_rejected", ch[17]["type"] == "rejected" and ch[17]["reason"] == "value_not_in_quote", ch[17]["reason"])
    check("old_withdrawal_not_notified", ch[15]["type"] == "target_revision" and not ch[15]["notify_eligible"] and "target_not_current" in ch[15]["reason"], ch[15]["reason"])
    check("current_withdrawal_notified", ch[16]["type"] == "target_revision" and ch[16]["notify_eligible"] and ch[16]["reason"].startswith("withdrawn_explicit"), ch[16]["reason"])
    check("first_seen_routine_progress_not_notified", ch[13]["type"] == "new_project" and not ch[13]["notify_eligible"] and ch[13]["priority"] == "P2", ch[13]["reason"])
    check("stale_old_plan_not_notified", ch[14]["type"] == "new_project" and not ch[14]["notify_eligible"] and ch[14]["reason"] == "new_project_target_not_current", ch[14]["reason"])
    check("quota_from_placement_guide_accepted", ch[18]["type"] == "claim_filled" and not ch[18]["notify_eligible"], t[18])
    check("synthetic_flag_propagates", all(c["synthetic"] for c in ch), "")
    check("pure_function", reg["hospitals"][1]["claims"]["target_date"]["value"] == "2026", "")
    check("history_kept", [x["value"] for x in ornek["claims"]["target_date"].get("history", [])][:1] == ["2026"], "")

    _, fch = merge_observation(reg, [{"hospital_text": "Örnek Şehir Hastanesi", "claim": "target_date", "value": "2028", "synthetic": True,
                                       "evidence": _sev("https://example.saglik.gov.tr/TR-18/gelecek.html", "2026-12-15", "2028 hedefi")}], today)
    check("future_doc_date_rejected", fch[0]["type"] == "rejected" and fch[0]["reason"] == "future_doc_date", fch[0]["reason"])
    newp = next(h for h in new_reg["hospitals"] if h["id"] == ch[2]["hospital_id"])
    check("new_project_has_evidence_audit", newp["audit"] and newp["audit"][0]["target"] == obs[2]["evidence"]["url"], "")

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_path = os.path.join(root, "data", "future_hospitals.json")
    if os.path.exists(data_path):
        prod = load_registry(data_path)
        errs = validate_registry(prod)
        check("production_registry_valid", not errs, "; ".join(errs[:5]))
        # Gerçek registry + yeni proje + önemli revizyon → kaydet → yeniden aç → doğrula
        import tempfile
        reg_obs = [
            {"hospital_text": "Regresyon Şehir Hastanesi", "hospital": {"name": "Regresyon Şehir Hastanesi", "city": "Regresyon"},
             "claim": "target_date", "value": "2027-06", "kind": "plan", "synthetic": True,
             "evidence": _sev("https://sygm.saglik.gov.tr/TR-900001/regresyon.html", "2026-11-20", "Regresyon Şehir Hastanesi Haziran 2027'de açılacak.")},
            {"hospital_text": "Sakarya Şehir Hastanesi", "claim": "target_date", "value": "2027-06", "kind": "target_revision", "synthetic": True,
             "evidence": _sev("https://sygm.saglik.gov.tr/TR-900002/sakarya-erteleme.html", "2026-11-28", "Hasta kabulü Haziran 2027'ye ertelendi.")},
        ]
        merged, rch = merge_observation(prod, reg_obs, today)
        with tempfile.TemporaryDirectory() as td:
            tmp = os.path.join(td, "reg.json")
            save_registry(tmp, merged)
            reloaded = load_registry(tmp)
        rerrs = validate_registry(reloaded)
        check("prod_merge_save_reload_valid", not rerrs and [c["type"] for c in rch] == ["new_project", "target_revision"]
              and all(c["notify_eligible"] for c in rch), "; ".join(rerrs[:5]) or str([c["type"] for c in rch]))
        check("prod_registry_untouched", validate_registry(load_registry(data_path)) == [] and
              not any(h["id"].startswith("regresyon") for h in load_registry(data_path)["hospitals"]), "")
    return results


# ------------------------------------------------------------------------ CLI
def _main(argv):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default = os.path.join(root, "data", "future_hospitals.json")
    if not argv or argv[0] in ("-h", "--help"):
        print("Kullanım: hospital_evidence.py validate [path] | selftest | merge <obs.json> [--registry path] [--today YYYY-MM-DD] [--dry-run]")
        return 0 if argv else 2
    cmd = argv[0]
    if cmd == "validate":
        path = argv[1] if len(argv) > 1 else default
        errs = validate_registry(load_registry(path))
        print(json.dumps({"path": path, "ok": not errs, "errors": errs}, ensure_ascii=False, indent=2))
        return 0 if not errs else 1
    if cmd == "selftest":
        res = run_selftest()
        for name, ok, detail in res:
            print(f"{'PASS' if ok else 'FAIL'} {name} {detail}")
        failed = [r for r in res if not r[1]]
        print(f"{len(res) - len(failed)}/{len(res)} geçti")
        return 0 if not failed else 1
    if cmd == "merge":
        if len(argv) < 2:
            print("merge <obs.json> gerekli", file=sys.stderr)
            return 2
        args = argv[2:]
        reg_path = args[args.index("--registry") + 1] if "--registry" in args else default
        today = args[args.index("--today") + 1] if "--today" in args else None
        with open(argv[1], encoding="utf-8") as f:
            obs = json.load(f)
        reg = load_registry(reg_path)
        new_reg, changes = merge_observation(reg, obs, today)
        if "--dry-run" not in args:
            save_registry(reg_path, new_reg)
        print(json.dumps({"changes": changes}, ensure_ascii=False, indent=2))
        return 0
    print(f"Bilinmeyen komut: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
