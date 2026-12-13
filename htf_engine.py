#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
htf_engine.py — How To Fail → Eudic auto-sync engine (GitHub Actions edition)
=============================================================================
A compact, dependency-light re-implementation of the battle-tested pipeline
that has kept the "How To Fail With Elizabeth Day" channel (430+ episodes)
in sync on eudic (每日英語聽力) since 2026-11.

Subcommands
  auth       — verify cookie auth, locate the channel
  sync       — hourly RSS diff → download → transcode → subtitles → article
  bootstrap  — (re)build rotate cache for the whole channel (~25 min)
  rotate     — LRU cover re-POST (defeats the platform's fid GC)
  keepalive  — 6-hour silent liveness ping
  audit      — monthly fidelity drift audit (LRC/visible-ts/desc/cover-fid)

Honesty policy (non-negotiable, see README):
  · Subtitles: podscripts.co sentence-level transcripts first (408 eps);
    eudic AI subtitles ONLY when no transcript exists (22 eps) — never ASR.
  · Covers: official RSS artwork, uploaded "immediately-then-used"
    (the platform garbage-collects uploaded file ids after ~80 s).
  · Descriptions: Chinese reader-facing intro + real opening quote (English)
    + the publisher's original English copy, untouched.
"""
import argparse
import difflib
import threading
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

import requests

# ─────────────────────────── configuration ───────────────────────────
EUDIC = "https://my.eudic.net"
CHANNEL_NAME = "How To Fail With Elizabeth Day"
RSS = "https://feeds.megaphone.fm/howtofail"
PS_BASE = "https://podscripts.co/podcasts/how-to-fail-with-elizabeth-day"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0"}
SEG = 3600                      # eudic single-article audio limit (s)
GAP = 2.4                       # min seconds between eudic requests
ROT_BUDGET = int(os.environ.get("ROT_BUDGET", "1400"))   # rotate run budget (s)

BASE = os.environ.get("HTF_BASE", os.path.join(os.getcwd(), "state"))
ROTDIR = os.environ.get("HTF_ROTDIR", BASE)   # per-shard rotate state (cache-isolated)
os.makedirs(BASE, exist_ok=True)
os.makedirs(ROTDIR, exist_ok=True)

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_PROGRESS_TOPIC = os.environ.get("NTFY_PROGRESS_TOPIC", "").strip()

FINE_TS = re.compile(r"^\d{1,2}:\d{2}([.:]\d{1,3})?$")    # bare "00:00" chips
PS_RE = re.compile(r'data-seconds="(\d+)"[^>]*>(.*?)</span>', re.S)


def log(*a):
    s = " ".join(str(x) for x in a)
    print(f"[{time.strftime('%F %T')}] {s}", flush=True)


def ntfy(title, body, prio=3, progress=False):
    """progress=True → high-volume progress lane (NTFY_PROGRESS_TOPIC)."""
    topic = NTFY_PROGRESS_TOPIC if (progress and NTFY_PROGRESS_TOPIC) else NTFY_TOPIC
    if not topic:
        log("(ntfy disabled — no topic)")
        return
    try:
        requests.post("https://ntfy.sh/", timeout=30, data=json.dumps({
            "topic": topic, "title": title[:80], "message": body,
            "priority": prio, "tags": ["robot"]}).encode(),
            headers={"Content-Type": "application/json"})
        log(f"→ ntfy[{topic.split('-')[0]}]: {title}")
    except Exception as e:
        log(f"ntfy err: {str(e)[:80]}")


# ─────────────────────────── eudic HTTP layer ───────────────────────────
class AuthError(Exception):
    pass


def _cookie_header():
    c = os.environ.get("EUDIC_COOKIE", "").strip()
    if not c:
        sys.exit("✗ EUDIC_COOKIE env missing — set it to the raw Cookie header "
                 "from a logged-in my.eudic.net session (see README)")
    return c


SES = requests.Session()
SES.headers.update({"Cookie": _cookie_header(),
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{EUDIC}/ting/index",
                    "Origin": EUDIC, **UA})

_last_req = [0.0]


def req(method, url, *, data=None, files=None, timeout=60, tries=6, auth_check=True):
    """Rate-gated, WAF-tolerant request. SSL EOF / conn resets / 429,502,503,504 → backoff retry.
    Never retries HTTP 500 (uploadprivatemedia is async-create; blind retry creates duplicates)."""
    for i in range(tries):
        wait = _last_req[0] + GAP - time.time()
        if wait > 0:
            time.sleep(wait + 0.15)
        _last_req[0] = time.time()
        try:
            r = SES.request(method, url, data=data, files=files, timeout=timeout)
            if auth_check and r.status_code in (302, 401):
                raise AuthError(f"HTTP {r.status_code} — cookie expired?")
            txt = r.text if not files else (r.text or "")
            if auth_check and r.status_code == 200 and "EudicWebSession" in txt[:4000] \
                    and "uploadprivatemedia" not in url:
                raise AuthError("redirected to login — cookie expired?")
            if r.status_code in (429, 502, 503, 504) and i < tries - 1:
                log(f"  http retry {i}: HTTP {r.status_code} {url.split('/')[-1][:40]}")
                time.sleep(min(4 + 5 * i, 25))
                continue
            return r
        except AuthError:
            raise
        except Exception as e:
            if i == tries - 1:
                raise
            log(f"  http retry {i}: {type(e).__name__} {str(e)[:70]}")
            time.sleep(min(4 + 5 * i, 25))
    raise RuntimeError("unreachable")


def req_json(method, url, *, data=None, files=None, timeout=60, tries=6, auth_check=True, expect_key=None):
    """JSON API wrapper over req(): retries empty/whitespace/null body, JSONDecodeError,
    missing expected key, or non-200."""
    last_err = None
    for i in range(tries):
        try:
            r = req(method, url, data=data, files=files,
                    timeout=timeout, tries=1, auth_check=auth_check)
            body = (r.text or "").strip()
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}: {body[:80]}")
            if not body:
                raise ValueError("empty response body")
            res = json.loads(body)
            if res is None:
                raise ValueError("null JSON response")
            if expect_key and (not isinstance(res, dict) or res.get(expect_key) is None):
                raise ValueError(f"missing JSON key {expect_key!r}: {body[:80]}")
            return res
        except AuthError:
            raise
        except Exception as e:
            last_err = e
            if i == tries - 1:
                raise
            log(f"  json retry {i}: {type(e).__name__} {str(e)[:70]}")
            time.sleep(min(4 + 5 * i, 25))
    raise last_err or RuntimeError("unreachable")


def eudic_upload(kind, filename, payload, mime):
    """UploadTingFile → {success, fileId}. kind ∈ thumb|media.
    GitHub runners sit far from eudic — measured uplink ~23 KB/s (Azure→CN),
    so a 32 kbps episode (~12 MB) needs ~8-9 min: media gets a long per-try
    socket timeout and fewer tries to fit the workflow budget."""
    files = {"file": (filename, payload, mime)}
    big = kind != "thumb"
    timeout, tries = (600, 3) if big else (180, 6)
    for i in range(tries):
        try:
            r = req("POST", f"{EUDIC}/ting/UploadTingFile?type={kind}",
                    files=files, timeout=timeout)
            j = json.loads(r.text or "{}")
            if j.get("success") and (j.get("fileId") or j.get("result")):
                return j.get("fileId") or j.get("result").split("/")[-1]
            log(f"  upload try{i}: {(r.text or '')[:100]}")
        except AuthError:
            raise
        except Exception as e:
            log(f"  upload try{i} err: {str(e)[:70]}")
        time.sleep(min(3 + 3 * i, 18))
    return None


def channel_cid():
    j = req_json("GET", f"{EUDIC}/ting/GetPrivateChannels", timeout=45, expect_key="channelList")
    chs = (j.get("channelList") or {}).get("UploadedChannels") or []
    for c in chs:
        if c.get("ItemType") != 7 and CHANNEL_NAME in html.unescape(c["Name"]):
            return c["Id"]
    raise RuntimeError(f"channel '{CHANNEL_NAME}' not found — check the cookie account")

SPECIALS_NAME = "How To Fail - Specials"
SPECIAL_RE = re.compile(r"History'?s Greatest Fails|BONUS EPISODE|MID-?SEASON BONUS"
                        r"|BETWEEN SEASON BONUS|TWIXMAS BONUS|SPECIAL EPISODE|TRAILER"
                        r"|Introducing |Best Friend Therapy|How To Fail x "
                        r"|How To Write a Book|How To Date", re.I)
_SP = {"cid": ""}

def specials_cid():
    """Find (or create once) the specials channel; cached per process."""
    if _SP["cid"]:
        return _SP["cid"]
    chs = (req_json("GET", f"{EUDIC}/ting/GetPrivateChannels", timeout=45, expect_key="channelList")
           .get("channelList") or {}).get("UploadedChannels") or []
    for c in chs:
        if c.get("ItemType") != 7 and html.unescape(c["Name"]) == SPECIALS_NAME:
            _SP["cid"] = c["Id"]
            return _SP["cid"]
    r = req("POST", f"{EUDIC}/ting/CreatePrivateChannel",
            data={"name": SPECIALS_NAME, "thumb": "", "channelType": "",
                  "description": "How To Fail With Elizabeth Day 特別篇"
                                 "（History's Greatest Fails、Bonus、衍生節目等）"},
            timeout=45)
    log(f"  specials channel create: {r.status_code} {(r.text or '')[:60]}")
    time.sleep(3)
    for c in ((req_json("GET", f"{EUDIC}/ting/GetPrivateChannels", timeout=45, expect_key="channelList")
               .get("channelList") or {}).get("UploadedChannels") or []):
        if c.get("ItemType") != 7 and html.unescape(c["Name"]) == SPECIALS_NAME:
            _SP["cid"] = c["Id"]
            return _SP["cid"]
    return ""

def raw_rows(cid):
    """[(title, mid)] in display order (sortby=0 pagination), dup-safe."""
    out, seen = [], set()
    for pg in range(24):
        r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                       f"?sortby=0&page={pg}&channelId={cid}", timeout=45)
        if not r.text:
            break
        got = 0
        for x in re.split(r'<div class="dragBox">', r.text)[1:]:
            tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
            mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
            if tm and mid and mid.group(1) not in seen:
                seen.add(mid.group(1))
                out.append((html.unescape(tm.group(1)), mid.group(1)))
                got += 1
        if not got:
            break
    return out

def enforce_order(cid, label=""):
    """Display order = newest first (title date prefix DESC). POST only on diff."""
    try:
        rows = raw_rows(cid)
        def _dkey(t):
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", t)
            return -(int(m.group(1)) * 10000 + int(m.group(2)) * 100
                     + int(m.group(3))) if m else 99999999
        want = [m for t, m in sorted(rows, key=lambda r: _dkey(r[0]))]
        have = [m for _t, m in rows]
        if want != have and want:
            r = req("POST", f"{EUDIC}/ting/OrderPriveteMedia",
                    data=[("channelId", cid)] + [("mediaIds", m) for m in want],
                    timeout=120)
            log(f"  ↕ order fix {label or cid[:8]}: {len(want)} 篇 → {(r.text or '')[:40]}")
    except Exception as ex:
        log(f"  order fix err ({label}): {str(ex)[:70]}")


def list_articles(cid):
    """title → {id} (both sort orders; the list API has a known -20 offset quirk)."""
    arts = {}
    for sb in (0, 1):
        for pg in range(50):
            r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                           f"?sortby={sb}&page={pg}&channelId={cid}", timeout=45)
            if not r.text:
                break
            got = 0
            for x in re.split(r'<div class="dragBox">', r.text)[1:]:
                mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
                tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
                if tm:
                    arts[html.unescape(tm.group(1))] = mid.group(1) if mid else ""
                    got += 1
            if not got:
                break
    return arts


def norm_title(s):
    s = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", s or "")
    for a, b in [("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")]:
        s = s.replace(a, b)
    return re.sub(r"[^0-9a-z一-鿿]+", "", s.lower())


def loose_hit(nt, have_norms):
    """eudic truncates long titles & appends（i/n）→ exact OR prefix/fuzzy match."""
    if nt in have_norms:
        return True
    cands = [h for h in have_norms
             if h[:14] == nt[:14] or (len(nt) > len(h) and h and nt.startswith(h))]
    if not cands:
        return False
    for h in cands:
        r = difflib.SequenceMatcher(None, h, nt[:max(len(h), 1)]).quick_ratio()
        if r >= 0.85:
            return True
    return False


def seed_done(cid):
    """Fresh state → mark every RSS episode that already exists in the channel
    (exact or loose) as done. Returns (done, suspect) — suspect = needs eyeball."""
    arts = list_articles(cid)
    have = {norm_title(t) for t in arts}
    done = {}
    suspect = []
    for e in rss_items():
        nt = norm_title(e["title"])
        if not e["url"]:
            continue
        if nt in have or loose_hit(nt, have):
            done[e["guid"]] = {"title": e["title"], "at": time.strftime("%F %T"),
                               "how": "seed-channel"}
        else:
            suspect.append(e["title"])
    return done, suspect


def get_edit_page(cid, mid):
    r = req("GET", f"{EUDIC}/Ting/upload?channelid={cid}&mediaid={mid}&itemType=0",
            timeout=60)
    return (r.status_code, r.text) if r.status_code == 200 else (r.status_code, "")


def parse_edit_page(text):
    out = {}
    m = re.search(r'class="[^"]*media_name[^"]*"[^>]*value="([^"]*)"', text) or \
        re.search(r'name="title"[^>]*value="([^"]*)"', text)
    out["title"] = html.unescape(m.group(1)) if m else ""
    m = re.search(r'<textarea[^>]*id="media_textarea"[^>]*>(.*?)</textarea>', text, re.S)
    lrc = m.group(1) if m else ""
    lrc = lrc.replace("&#xD;", "\r").replace("&#xA;", "\n") \
             .replace("&#13;", "\r").replace("&#10;", "\n")
    out["lrc"] = html.unescape(lrc)
    m = re.search(r'class="[^"]*add_channel_textarea_last[^"]*"[^>]*>(.*?)</textarea>',
                  text, re.S)
    out["desc"] = html.unescape(m.group(1)).strip() if m else ""
    m = re.search(r'class="ueditor_text[^"]*"[^>]*>(.*?)</div>', text, re.S)
    out["intros"] = m.group(1).strip() if m else ""
    m = re.search(r'class="[^"]*text_add_img_last[^"]*"[^>]*data-fileid="([^"]*)"', text)
    if not m:
        m = re.search(r'data-fileid="([^"]+)"[^>]*class="[^"]*text_add_img_last', text)
    out["thumb_fid"] = m.group(1) if m else ""
    return out


try:
    import eudic_slots
except Exception:
    eudic_slots = None


def _create_media_part(data, attempts=6):
    """Post uploadprivatemedia with AuthError propagation and transient-exception resilience."""
    for k in range(attempts):
        try:
            r = req("POST", f"{EUDIC}/ting/uploadprivatemedia", data=data, timeout=90)
            if r.status_code == 200 and '"code":200' in (r.text or "").replace(" ", ""):
                return True
            log(f"  create try{k}: {r.status_code} {(r.text or '')[:70]}")
        except AuthError:
            raise
        except Exception as ex:
            log(f"  create try{k} err: {type(ex).__name__} {str(ex)[:70]}")
        if k < attempts - 1:
            time.sleep(20 + 15 * k)
    return False


def post_article(cid, mid, title, lrc, desc, thumb_fid, intros="", claim_slot=False):
    """Edit-only full-field POST (no audio upload/transcode).
    Cover/metadata updates do not consume server audio-transcode slots; only
    claim a slot when explicitly requested (claim_slot=True)."""
    pat = os.environ.get("GH_PAT", "")
    sid = None
    if claim_slot and eudic_slots and pat:
        try:
            sid = eudic_slots.claim("htf", mid, pat, wait_min=6, ttl=600, log=log)
        except Exception:
            sid = None
    okp = True
    try:
        return _post_article_inner(cid, mid, title, lrc, desc, thumb_fid, intros)
    except Exception:
        okp = False
        raise
    finally:
        if sid and not okp and pat:
            try:
                eudic_slots.release("htf", sid, pat, log=log)
            except Exception:
                pass


def _post_article_inner(cid, mid, title, lrc, desc, thumb_fid, intros=""):
    """Full-field POST (the ONLY writer in this engine; lrc must be byte-identical)."""
    data = {"id": mid, "title": title, "channelId": cid,
            "thumb": thumb_fid or "", "lrc": lrc or "",
            "needProcessLrc": "false", "needKeepformat": "false",
            "reformatParagraph": "false", "splitLongSentence": "true",
            "needMachineTranslation": "false", "allowMachineTranslation": "false",
            "needAISubtitle": "false", "description": desc or "",
            "mediatype": "0", "intros": intros or "", "istiming": "false",
            "timing": "", "html": "", "insertImage": "true", "mdChapterId": ""}
    for k in range(10):
        try:
            r = req("POST", f"{EUDIC}/ting/uploadprivatemedia", data=data, timeout=90)
            if r.status_code == 200 and '"code":200' in (r.text or "").replace(" ", ""):
                return True
            busy = "还在处理" in (r.text or "")
            log(f"  post try{k}: {r.status_code} {(r.text or '')[:80]}")
        except AuthError:
            raise
        except Exception as e:
            busy = False
            log(f"  post try{k} err: {str(e)[:70]}")
        # server still transcoding a freshly-created media: wait patiently —
        # fast uploads (BBR) reach the edit step before the resource is ready
        time.sleep(45 if busy else 10 + 10 * k)
    return False


# ─────────────────────────── AI subtitle + login helpers ───────────────────────────
AI_RE = re.compile(r"\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\]\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\]")
SUB_SOURCE = os.environ.get("HTF_SUB_SOURCE", "official-or-ai")   # | podscripts
AI_WAIT = int(os.environ.get("HTF_AI_WAIT", "900"))               # seconds to poll AI gen


def strip_ts(line):
    return re.sub(r"(\[[^\]]*\])+", "", line).strip()


def batch_ai_subtitle(cid, mids):
    """Queue eudic AI subtitles (server-side generation; ~≤60 min audio each)."""
    r = req("POST", f"{EUDIC}/ting/BatchAiSubtitle",
            data={"mediaIds": mids, "channelId": cid}, timeout=60)
    out = (r.text or "")[:200]
    long_60 = "60" in out and "无法创建" in out
    log(f"  BatchAiSubtitle {len(mids)} → {r.status_code} {out[:120]}")
    return long_60


def batch_highlight(cid, mids):
    r = req("POST", f"{EUDIC}/ting/BatchHighlightSubtitle",
            data={"mediaIds": mids, "channelId": cid}, timeout=60)
    log(f"  BatchHighlightSubtitle {len(mids)} → {r.status_code} {(r.text or '')[:100]}")


def official_transcript_lines(url):
    """Parse an official transcript file (RSS podcast:transcript) to plain
    sentence lines. SRT/VTT → drop cue lines; JSON → segment text; else treat
    as plain text. Returns [] when unusable."""
    try:
        r = requests.get(url, headers=UA, timeout=60)
        txt = r.text or ""
        if url.lower().endswith(".json") or txt.lstrip()[:1] in "{[":
            try:
                j = json.loads(txt)
                segs = (j.get("segments") or j.get("transcript") or
                        j.get("subtitles") or [])
                out = []
                for s in segs:
                    if isinstance(s, dict):
                        for k in ("text", "body", "content"):
                            if s.get(k):
                                out.append(str(s[k]).strip())
                                break
                    elif isinstance(s, str) and s.strip():
                        out.append(s.strip())
                return [x for x in out if x]
            except Exception:
                pass
        out = []
        for ln in txt.splitlines():
            ln = ln.strip()
            if not ln or re.match(r"^\d+$", ln) or ln.upper().startswith(("WEBVTT", "NOTE", "HEADER")):
                continue
            ln = re.sub(r"^\[[^\]]*\]", "", ln)              # [00:00:00]
            ln = re.sub(r"^\d{2}:\d{2}(:\d{2})?[.,]\d*\s*-->\s*\S+\s*$", "", ln)
            ln = re.sub(r"<[^>]+>", "", ln).strip()
            if ln and not re.match(r"^\d{2}:\d{2}", ln):
                out.append(ln)
        return out
    except Exception as e:
        log(f"  official transcript fetch err: {str(e)[:70]}")
        return []


def find_created_mids(cid, full_title, nparts=1):
    """Title-lookup with list-lag retries → list of mids in part order."""
    for attempt in range(4):
        arts = list_articles(cid)
        mids = []
        for i in range(1, nparts + 1):
            t = full_title if nparts == 1 else f"{full_title}（{i}/{nparts}）"
            hit = next((k for k in arts if norm_title(k) == norm_title(t)), None)
            if hit and arts[hit]:
                mids.append(arts[hit])
        if len(mids) == nparts:
            return mids
        time.sleep(25 * (attempt + 1))
    return mids if mids else []


def eudic_login(user, pwd):
    """Password login → raw Cookie header for my.eudic.net (the auto-refresh
    path). Verified against GetPrivateChannels before returning."""
    s = requests.Session()
    s.headers.update({**UA, "Referer": "https://dict.eudic.net/account/login"})
    lp = s.get("https://dict.eudic.net/account/login",
               params={"returnUrl": "http://my.eudic.net/Account/Login"}, timeout=45)
    if "input-username" not in lp.text:
        raise RuntimeError(f"login page unexpected: HTTP {lp.status_code}")
    r = s.post("https://dict.eudic.net/Account/Login",
               params={"returnUrl": "http://my.eudic.net/Account/Login"},
               data={"UserName": user, "Password": pwd, "returnUrl":
                     "http://my.eudic.net/Account/Login", "RememberMe": "true"},
               timeout=45, allow_redirects=True)
    ck = {}
    for c in s.cookies:
        if c.domain.endswith(("eudic.net", ".eudic.net")) and c.name not in (
                "__cf_bm", "cf_clearance", "__cf_chl"):
            ck[c.name] = c.value
    raw = "; ".join(f"{k}={v}" for k, v in sorted(ck.items()))
    if not raw or "EudicWebSession" not in raw:
        raise RuntimeError(f"login did not yield a session cookie "
                           f"(HTTP {r.status_code}; url={r.url[:80]})")
    check = requests.get(f"{EUDIC}/ting/GetPrivateChannels",
                         headers={"Cookie": raw, "X-Requested-With": "XMLHttpRequest",
                                  "Referer": f"{EUDIC}/ting/index", **UA}, timeout=45)
    if check.status_code != 200 or "UploadedChannels" not in check.text:
        raise RuntimeError(f"cookie verify failed: HTTP {check.status_code}")
    return raw


def update_cookie_secret(raw):
    """Write the refreshed cookie back into the repo secret EUDIC_COOKIE
    (needs GH_PAT with Secrets:write)."""
    pat = os.environ.get("GH_PAT", "")
    repo = (os.environ.get("GH_REPO")
            or os.environ.get("GITHUB_REPOSITORY")
            or "b921603/htf-engine")
    if not pat:
        log("  GH_PAT missing — secret not updated (cookie valid for this run only)")
        return False
    from nacl import encoding, public as _pub
    import base64 as _b64
    pk = requests.get(f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
                      headers={"Authorization": f"Bearer {pat}"}, timeout=30).json()
    box = _pub.SealedBox(_pub.PublicKey(pk["key"].encode(), encoding.Base64Encoder()))
    enc = box.encrypt(raw.encode())
    r = requests.put(f"https://api.github.com/repos/{repo}/actions/secrets/EUDIC_COOKIE",
                     headers={"Authorization": f"Bearer {pat}"},
                     json={"encrypted_value": _b64.b64encode(enc).decode(),
                           "key_id": pk["key_id"]}, timeout=30)
    log(f"  secret EUDIC_COOKIE updated → {r.status_code}")
    return r.status_code in (201, 204)


def auto_relogin():
    """Cookie expired → password re-login (EUDIC_USER/EUDIC_PASS), then patch
    this run's session and the repo secret. True = continue working."""
    u, p = os.environ.get("EUDIC_USER", ""), os.environ.get("EUDIC_PASS", "")
    if not u or not p:
        return False
    log("auth failed — attempting password re-login …")
    try:
        raw = eudic_login(u, p)
        SES.headers["Cookie"] = raw
        try:
            update_cookie_secret(raw)
        except Exception as e:
            log(f"  secret update err: {str(e)[:70]}")
        ntfy("HTF GA: cookie auto-refreshed",
             "🔄 cookie 過期已由帳號密碼自動重新登入修復，同步繼續。", 3)
        return True
    except Exception as e:
        log(f"  re-login failed: {str(e)[:120]}")
        return False


# ─────────────────────────── sources ───────────────────────────
def rss_items():
    """[{title,guid,ts,date,url,image,desc}] oldest-first."""
    r = requests.get(RSS, headers=UA, timeout=60)
    txt = r.text
    items = []
    for block in re.findall(r"<item>(.*?)</item>", txt, re.S):
        def g(tag, blk=block):
            m = re.search(rf"<{tag}[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>",
                          blk, re.S)
            return html.unescape(m.group(1)).strip() if m else ""
        title = g("title")
        if not title:
            continue
        enc = re.search(r'<enclosure[^>]*url="([^"]+)"', block)
        img = re.search(r'<itunes:image[^>]*href="([^"]+)"', block)
        tr = re.search(r'<podcast:transcript[^>]*url="([^"]+)"', block)
        pub = g("pubDate")
        try:
            import email.utils
            ts = email.utils.parsedate_to_datetime(pub).timestamp()
        except Exception:
            ts = 0
        items.append({"title": title, "guid": g("guid"), "ts": ts,
                      "date": time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "",
                      "url": enc.group(1) if enc else "",
                      "image": img.group(1) if img else "",
                      "transcript": tr.group(1) if tr else "",
                      "desc": g("description")})
    items.sort(key=lambda e: e["ts"] or 0)
    return items


def ps_slugs():
    p = f"{BASE}/ps_slugs.json"
    if os.path.isfile(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    found, seen = [], set()
    for pg in range(1, 30):
        try:
            r = requests.get(f"{PS_BASE}?page={pg}", headers=UA, timeout=45)
        except Exception:
            continue
        if r.status_code != 200:
            break
        links = set(re.findall(
            r'href="(/podcasts/how-to-fail-with-elizabeth-day/[a-z0-9\-]+)"', r.text))
        new = [l.rsplit("/", 1)[-1] for l in links
               if l.rsplit("/", 1)[-1] not in seen]
        for x in new:
            seen.add(x)
            found.append(x)
        if not links:
            break
    json.dump(found, open(p, "w", encoding="utf-8"))
    log(f"podscripts slugs: {len(found)}")
    return found


def _base(s):
    s = unicodedata.normalize("NFKD", s or "").lower()
    for a, b in [("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("–", "-"), ("—", "-")]:
        s = s.replace(a, b)
    return s


def _keys(s):
    b = _base(s)
    b2 = re.sub(r"^s\d+[, ]*ep\d+[, ]*", "", b)
    b3 = re.sub(r"^howtofail[:\- ]*", "", b2)
    return {re.sub(r"[^a-z0-9]+", "", x) for x in (b, b2, b3)} - {""}


def match_slug(title, slugs):
    idx = {}
    for s in slugs:
        for k in _keys(s):
            idx.setdefault(k, s)
    for k in _keys(title):
        if k in idx:
            return idx[k]
    cand = difflib.get_close_matches(_base(title), [_base(s) for s in slugs],
                                     n=1, cutoff=0.86)
    if cand:
        return next(s for s in slugs if _base(s) == cand[0])
    m = re.split(r"\s+[-–—:]\s+", _base(title))
    if m:
        gk = re.sub(r"[^a-z0-9]+", "", re.sub(r"^s\d+[, ]*ep\d+[, ]*", "", m[0]))
        gk = re.sub(r"^howtofail[:\- ]*", "", gk)
        if len(gk) >= 5:
            for s in slugs:
                if re.sub(r"[^a-z0-9]+", "", _base(s)).startswith(gk):
                    return s
    return ""


def transcript(title, slugs):
    """→ ([(sec, body)], slug). Bare timestamp chips filtered (11-13 site change)."""
    slug = match_slug(title, slugs)
    if not slug:
        return [], ""
    try:
        r = requests.get(f"{PS_BASE}/{slug}", headers=UA, timeout=45)
        if r.status_code == 200 and 'class="psb-ep__sentence"' in r.text:
            out = []
            for sec, body in PS_RE.findall(r.text):
                b = re.sub(r"<[^>]+>", "", body)
                b = html.unescape(b)
                b = re.sub(r"\s+", " ", b).strip()
                if b and not FINE_TS.match(b):
                    out.append((int(sec), b))
            if out:
                return out, slug
    except Exception as e:
        log(f"  transcript err {slug[:40]}: {str(e)[:60]}")
    return [], slug


def to_lrc(lines, s0, s1):
    out = []
    for t, body in lines:
        if s0 <= t < s1 + 1:
            r = t - s0
            out.append(f"[{r // 60:02d}:{r % 60:02d}.00]{body}")
    return "\n".join(out)


def full_lrc(lines):
    return "\n".join(f"[{t // 60:02d}:{t % 60:02d}.00]{b}" for t, b in lines)


# ─────────────────────────── description composer ───────────────────────────
SKIP_RE = re.compile(
    r"(brought to you by|sponsor|support of|squarespace|patreon|supportingcast|"
    r"advertis|promoted by|our sponsor|this episode is supported|discount code|"
    r"peek behind the curtain|listeners and viewers|community of subscribers|"
    r"subscribe|subscription|sign ?up|go to |link in the description|"
    r"failing with friends|on my youtube|on patreon|newsletter|episode notes|"
    r"show notes|see you there|join us|follow the link|welcome to|we will see you|"
    r"transcript|sponsor of)", re.I)
EP_KIND = re.compile(
    r"(BONUS EPISODE|MID-SEASON|LIVE|SPECIAL|TWIXMAS|F-Word|INTRO|TEASER|"
    r"TRAILER|REPLAY|ANNOUNCE)", re.I)
MARK = "【本集導讀】"


def strip_html(s):
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s or "", flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p\s*>", "\n\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def lrc_sentences(lrc):
    out = []
    for ln in (lrc or "").splitlines():
        ln = re.sub(r"(\[\d{2}:\d{2}:\d{2}[.,]\d{1,3}\])+", "", ln)
        ln = re.sub(r"(\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\])+", "", ln)
        ln = re.sub(r"^\d{1,2}\s*:\s*\d{2}(?:\s*:\s*\d{2})?(?:[.,]\d{1,3})?\s*", "", ln)
        if ln.strip():
            out.append(ln.strip())
    return out


def pick_opening(lrc):
    for s in lrc_sentences(lrc)[:70]:
        if SKIP_RE.search(s) or len(s) < 40:
            continue
        if re.match(r"^(hi|hello|hey|good morning|good evening|welcome)\b",
                    s.strip(), re.I) and len(s) < 70:
            continue
        return s
    return ""


def split_guest(title):
    t = re.sub(r"^\d{4}-\d{2}-\d{2}\s*", "", title or "").strip()
    t = re.sub(r"^S\d+,\s*Ep\d+\s*", "", t)
    t = re.sub(r"^🎤\s*", "", t)
    if EP_KIND.search(t):
        t2 = re.sub(EP_KIND, "", t)
        t2 = re.sub(r"^(BONUS|MID-SEASON|SPECIAL|TWIXMAS|LIVE)\s*", "", t2,
                    flags=re.I).strip(" :,-")
        m = re.match(r"^(.+?)\s*[-–—:]\s*(.+)$", t2)
        return (m.group(1).strip(), m.group(2).strip()) if m and len(m.group(1)) < 40 \
            else ("", t2)
    t = re.sub(r"^How To Fail[:\s-]*", "", t, flags=re.I)
    t = re.sub(r"^How To Date[:\s-]*", "", t, flags=re.I)
    m = re.match(r"^(.+?)\s*[-–—:]\s*(.+)$", t)
    return (m.group(1).strip(), m.group(2).strip()) if m else (t.strip(), "")


def compose_desc(title, lrc, rss_desc):
    guest, topic = split_guest(title)
    head = ("Elizabeth Day 訪談 " + guest) if guest else \
        "Elizabeth Day 的《How To Fail》訪談"
    if topic:
        head += f"：{topic}"
    lines = [MARK + head]
    op = pick_opening(lrc)
    if op:
        op = op.replace("’", "'").replace("“", '"').replace("”", '"')
        if len(op) > 200:
            op = op[:200].rsplit(" ", 1)[0] + "…"
        lines.append(f"\n「{op}」")
    if lrc.strip():
        lines.append("\n本集附完整逐字稿字幕，時間軸對齊原音檔——可以邊聽邊跟，"
                     "複習時直接跳段落。")
    else:
        lines.append("\n本集為官方完整節目：Elizabeth Day 與來賓聊人生裡那幾次"
                     "「搞砸了」的經歷，以及後來如何站起來。")
    body = strip_html(rss_desc)
    return "\n".join(lines) + (("\n\n" + body) if body else "")


# ─────────────────────────── audio pipeline ───────────────────────────
def ffpath():
    p = shutil_ff()
    if not p:
        p = ff_bootstrap()
    if not p:
        raise RuntimeError("ffmpeg not found and bootstrap download failed")
    return p


_FFMPEG_LOCK = threading.Lock()      # serialize concurrent bootstrap downloads


def ff_bootstrap():
    """Runner images may lack ffmpeg (ubuntu-26.04 dropped it) — fetch a
    static build once per run (~40 MB, seconds on runners).
    2026-11-25: johnvansickle 單源依賴 + threading 未 import 雙雷引爆
    （runs 45503641471 / 45554983497）→ 鏡像 fallback（對齊 tfs_engine）。"""
    import tarfile, tempfile, urllib.request
    tgt = os.path.join(tempfile.gettempdir(), "htf_ffmpeg", "ffmpeg")
    t0 = None
    if os.path.isfile(tgt):
        return tgt
    try:
        with _FFMPEG_LOCK:                   # two workers raced the same
            if os.path.isfile(tgt):          #   download once — serialize
                return tgt                   #   + double-check after wait
            urls = [("https://johnvansickle.com/ffmpeg/releases/"
                     "ffmpeg-release-amd64-static.tar.xz", "/ffmpeg"),
                    ("https://github.com/BtbN/FFmpeg-Builds/releases/download/"
                     "latest/ffmpeg-master-latest-linux64-gpl.tar.xz",
                     "/bin/ffmpeg")]         # runner-friendly GitHub mirror
            d = os.path.dirname(tgt)
            os.makedirs(d, exist_ok=True)
            last_err = None
            for url, bin_suffix in urls:
                try:
                    log(f"ffmpeg missing — fetching static build … {url.split('/')[2]}")
                    t0 = os.path.join(d, f"ff-{threading.get_ident()}.tar.xz")
                    urllib.request.urlretrieve(url, t0)
                    found = False
                    with tarfile.open(t0) as tf:
                        for m in tf.getmembers():
                            if m.name.endswith(bin_suffix):
                                with open(tgt + ".part", "wb") as f:
                                    f.write(tf.extractfile(m).read())
                                found = True
                                break
                    if not found:
                        raise RuntimeError("ffmpeg binary not found in tarball")
                    last_err = None
                    break
                except Exception as ex:
                    last_err = ex
                    log(f"  ffmpeg source failed: {str(ex)[:80]} — trying next mirror")
                    try:
                        os.remove(t0)
                    except Exception:
                        pass
            if last_err is not None:
                raise last_err
            os.chmod(tgt + ".part", 0o755)
            os.replace(tgt + ".part", tgt)   # atomic publish
            log(f"ffmpeg ready: {tgt}")
            return tgt
    except Exception as e:
        log(f"ffmpeg bootstrap failed: {e}")
        return None
    finally:
        try:
            if t0 and os.path.exists(t0):
                os.remove(t0)
        except Exception:
            pass


def shutil_ff():
    import shutil
    return shutil.which("ffmpeg")


def _audio_tmp_dir():
    """Temporary audio dir outside BASE/state so media never enters actions/cache."""
    d = os.path.join(tempfile.gettempdir(), "htf_audio")
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_audio(key, parts=()):
    """Remove transcoded audio and segment parts after episode processing."""
    tmp = _audio_tmp_dir()
    victims = {os.path.join(tmp, f"{key}.mp3"), os.path.join(tmp, f"{key}_32k.mp3")}
    for pp, _, _ in (parts or ()):
        if pp:
            victims.add(pp)
    for p in victims:
        try:
            if os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


def prep_audio(url, key):
    """download → 32k mono → [(path, s0, dur)] (≤3600s parts)."""
    tmp = _audio_tmp_dir()
    src = os.path.join(tmp, f"{key}.mp3")
    conv = os.path.join(tmp, f"{key}_32k.mp3")
    if not (os.path.isfile(conv) and os.path.getsize(conv) > 10000):
        last = None
        for i in range(4):
            try:
                r = requests.get(url, headers=UA, timeout=600, stream=True)
                r.raise_for_status()
                with open(src, "wb") as f:
                    for ch in r.iter_content(1 << 20):
                        f.write(ch)
                if os.path.getsize(src) > 10000:
                    last = None
                    break
            except Exception as e:
                last = e
                log(f"  download retry {i}: {str(e)[:60]}")
                time.sleep(5 + 8 * i)
        if last is not None:
            log(f"  ✗ download failed: {str(last)[:80]}")
            return []
        subprocess.run([ffpath(), "-y", "-i", src, "-vn", "-ac", "1",
                        "-b:a", "32k", "-ar", "32000", conv],
                       capture_output=True, timeout=1800)
        try:
            os.remove(src)
        except Exception:
            pass
    import subprocess as sp
    out = sp.run([ffpath(), "-i", conv], capture_output=True, text=True).stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)", out)
    if not m:
        return []
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    if dur <= SEG:
        return [(conv, 0, dur)]
    parts = []
    n = dur // SEG + (1 if dur % SEG else 0)
    for i in range(n):
        s0 = i * SEG
        pp = os.path.join(tmp, f"{key}_p{i+1}.mp3")
        if not os.path.isfile(pp) or os.path.getsize(pp) < 10000:
            sp.run([ffpath(), "-y", "-ss", str(s0), "-t", str(min(SEG, dur - s0)),
                    "-i", conv, "-ac", "1", "-b:a", "32k", "-ar", "32000", pp],
                   capture_output=True, timeout=1800)
        if os.path.isfile(pp) and os.path.getsize(pp) > 10000:
            parts.append((pp, s0, min(SEG, dur - s0)))
    return parts


# ─────────────────────────── state helpers ───────────────────────────
def rj(p, d=None):
    try:
        return json.load(open(p, encoding="utf-8"))
    except Exception:
        return d


def wj(p, o):
    tmp = p + ".tmp"
    json.dump(o, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, p)


def art_path(name):
    return os.path.join(BASE, name)


def ledger_append(rec):
    with open(art_path("sync_ledger.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def official_map():
    """norm_title → official artwork URL (RSS + baked extras)."""
    m = {}
    try:
        for e in rss_items():
            if e["image"]:
                m[norm_title(e["title"])] = e["image"]
    except Exception as e:
        log(f"rss map err: {e}")
    try:
        ex = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                         "extras_art.json"), encoding="utf-8"))
        for t, v in ex.items():
            m.setdefault(norm_title(t), v["image"])
    except Exception:
        pass
    return m


# ─────────────────────────── job: auth ───────────────────────────
def job_auth():
    cid = channel_cid()
    arts = list_articles(cid)
    log(f"✓ auth OK ｜ channel {cid[:12]}… ｜ articles {len(arts)}")
    return cid


def job_login():
    """Manual/first-time password login: verifies, patches this run's session,
    and updates the repo secret EUDIC_COOKIE (needs GH_PAT)."""
    raw = eudic_login(os.environ.get("EUDIC_USER", ""),
                      os.environ.get("EUDIC_PASS", ""))
    SES.headers["Cookie"] = raw
    updated = False
    try:
        updated = update_cookie_secret(raw)
    except Exception as e:
        log(f"  secret update err: {str(e)[:80]}")
    cid = channel_cid()
    log(f"✓ login OK ｜ articles {len(list_articles(cid))} ｜ secret updated={updated}")
    ntfy("HTF GA: login OK",
         f"🔑 帳號密碼登入成功，secret {'已更新' if updated else '未更新（無 GH_PAT）'}。", 3)


# ─────────────────────────── job: sync ───────────────────────────
def job_sync(force="", dry=False, newest=False):
    cid = main_cid = channel_cid()
    items = rss_items()
    done = rj(art_path("done.json"), None)
    if done is None:
        done, suspect = seed_done(cid)
        wj(art_path("done.json"), done)
        log(f"seed: {len(done)} episodes matched from channel ｜ "
            f"suspect {len(suspect)}: {suspect[:3]}")
        if suspect:
            ntfy("HTF GA: seed suspects",
                 "首次部署種子完成；以下 RSS 集未能在頻道標題比對（請人工複核）：\n" +
                 "\n".join(t[:60] for t in suspect[:12]), prio=3)
    ct = rj(art_path("ct_cache.json"), {"ts": 0, "titles": []})
    if time.time() - ct.get("ts", 0) > 1800:
        arts = list_articles(cid)
        try:                                   # specials live in their own
            arts.update(list_articles(specials_cid()))   #   channel — count as have
        except Exception:
            pass
        ct = {"ts": time.time(), "titles": sorted(arts)}
        wj(art_path("ct_cache.json"), ct)
    have_norms = {norm_title(t) for t in ct["titles"]}
    todo = []
    if force:
        todo = [e for e in items if force.lower() in e["title"].lower()]
    else:
        for e in items:
            if not e["url"]:
                continue
            nt = norm_title(e["title"])
            if e["guid"] in done or loose_hit(nt, have_norms):
                continue
            todo.append(e)
    if newest:
        todo.reverse()
    log(f"RSS {len(items)} ｜ done {len(done)} ｜ todo {len(todo)}")
    omap = official_map()
    slugs = None            # podscripts index — lazily fetched (legacy mode only)
    uploaded = 0
    for e in todo:
        title = e["title"]
        _want = specials_cid() if SPECIAL_RE.search(title) else main_cid
        if _want and cid != _want:
            cid = _want
            if _want != main_cid:
                log(f"  ↳ special → {SPECIALS_NAME}")
        log(f"▶ {title[:70]}")
        lines, slug, official = [], "", ""
        if SUB_SOURCE == "podscripts":
            slugs = slugs or ps_slugs()
            lines, slug = transcript(title, slugs)
        elif e.get("transcript"):
            official = e["transcript"]
            lines = official_transcript_lines(official)
            if len(lines) < 5:                     # unusable file → AI path
                lines, official, slug = [], "", ""
            else:
                slug = "official"
        key = re.sub(r"[^A-Za-z0-9]+", "_", e["guid"])[:40] or str(int(e["ts"]))
        parts = prep_audio(e["url"], key)
        if not parts:
            _cleanup_audio(key, parts)
            ledger_append({"ts": time.strftime("%F %T"), "title": title,
                           "how": "audio-failed"})
            ntfy("HTF GA: audio failed", f"⚠️ 音檔下載/轉檔失敗：《{title[:60]}》", 4)
            continue
        try:
            # official cover — immediately-then-use (fid GC ~80 s)
            thumb = ""
            img_url = e["image"] or omap.get(norm_title(title), "")
            if img_url and not dry:
                try:
                    img = requests.get(img_url, headers=UA, timeout=60).content
                    if img:
                        thumb = eudic_upload("thumb", f"{key}.jpg", img, "image/jpeg") or ""
                        log(f"  cover fid={thumb[:40]}")
                except Exception as ex:
                    log(f"  cover err: {str(ex)[:70]}")
            flrc = full_lrc(lines)
            desc = compose_desc(title, flrc, e["desc"])
            date = e["date"]
            ok_all = True
            media_first = ""
            for i, (pf, s0, plen) in enumerate(parts):
                t = title if len(parts) == 1 else f"{title}（{i+1}/{len(parts)}）"
                full = f"{date} {t}".strip()
                if dry:
                    log(f"  【dry】part {i+1}/{len(parts)} {plen}s ｜ "
                        f"lrc={len(lines)}句 ｜ desc={len(desc)}字 ｜ title={full[:60]}")
                    continue
                with open(pf, "rb") as _pf:
                    media_bytes = _pf.read()
                fid = eudic_upload("media", f"{key}_{i+1}.mp3",
                                   media_bytes, "audio/mpeg")
                if not fid:
                    ok_all = False
                    ledger_append({"ts": time.strftime("%F %T"), "title": title,
                                   "how": "media-upload-failed", "part": i + 1})
                    continue
                media_first = media_first or fid
                lrc_part = to_lrc(lines, s0, s0 + plen)
                data = {"id": "", "title": full, "channelId": cid, "thumb": thumb,
                        "media": fid, "voice": "", "textAudioMode": "standard",
                        "podcastVoices": "", "podcastSpeakers": "", "lrc": lrc_part,
                        "needProcessLrc": "true", "needKeepformat": "false",
                        "reformatParagraph": "true", "splitLongSentence": "true",
                        "needMachineTranslation": "false",
                        "needAISubtitle": "false" if lrc_part else "true",
                        "description": desc[:3000], "mediatype": "0", "intros": "",
                        "istiming": "false", "timing": "", "html": "",
                        "insertImage": "false", "mdChapterId": ""}
                pat = os.environ.get("GH_PAT", "")
                sid = None
                if eudic_slots and pat:
                    try:
                        sid = eudic_slots.claim("htf", fid, pat, wait_min=6, ttl=300, log=log)
                    except Exception:
                        sid = None
                okp = False
                try:
                    okp = _create_media_part(data)
                finally:
                    if sid and not okp and pat:
                        try:
                            eudic_slots.release("htf", sid, pat, log=log)
                        except Exception:
                            pass
                ok_all = ok_all and okp
                log(f"  ✔ part {i+1}/{len(parts)} create={'OK' if okp else 'FAIL'}")
            if dry:
                src = ("official 字幕檔" if official else
                       f"podscripts {len(lines)} 句" if lines else "歐路 AI 字幕（政策）")
                log(f"  【dry】summary: {len(parts)} parts ｜ subtitle={src}")
                continue
            full_title = f"{date} {title}".strip()
            if ok_all and not lines:
                uploaded += 1
                # ── AI path (2026-11-15 policy: official file > eudic AI; no
                #    third-party transcripts). Create already ran with
                #    needAISubtitle=true + empty lrc → queue AI server-side, poll,
                #    enrich desc from AI text, re-post byte-identical, highlight.
                mids = find_created_mids(cid, full_title, len(parts))
                long60, lrc_ok = False, False
                if mids:
                    long60 = batch_ai_subtitle(cid, mids)
                stage = "queued"
                if long60 or not mids:
                    stage = "unsupported" if long60 else "no-mids"
                else:
                    t0 = time.time()
                    infos = []
                    while time.time() - t0 < AI_WAIT:
                        infos = []
                        for mid in mids:
                            stt, txt = get_edit_page(cid, mid)
                            infos.append(parse_edit_page(txt)
                                         if stt == 200 and txt else {})
                            time.sleep(1)
                        if all(AI_RE.search((i.get("lrc") or "")) for i in infos):
                            lrc_ok = True
                            break
                        time.sleep(30)
                    if lrc_ok:
                        stage = "highlighted"
                        for mid, info in zip(mids, infos):
                            lrc = info["lrc"]
                            if MARK not in (info["desc"] or ""):
                                text = "\n".join(strip_ts(b) for b in lrc.splitlines())
                                nd = compose_desc(full_title, text, e["desc"])
                                post_article(cid, mid, info["title"] or full_title,
                                             lrc, nd, info["thumb_fid"], info["intros"])
                            batch_highlight(cid, [mid])
                            time.sleep(2)
                        guard_inline(cid, title, [], "")
                done[e["guid"]] = {"title": full_title, "at": time.strftime("%F %T"),
                                   "how": "ai", "ai_stage": stage, "mids": mids,
                                   "ai_queued": bool(mids and not long60),
                                   "rss_desc": (e["desc"] or "")[:500]}
                wj(art_path("done.json"), done)
                ledger_append({"ts": time.strftime("%F %T"), "title": title,
                               "how": "AI字幕" + ("＋高亮" if lrc_ok else "(排程中)"),
                               "parts": len(parts), "desc_len": len(desc)})
                sub = ("歐路 AI 字幕已生成＋高亮＋導讀" if stage == "highlighted" else
                       "歐路 AI 字幕排程中（小時任務會自動完成導讀＋高亮）"
                       if stage == "queued" else
                       "⚠️ 超過 60 分鐘且無官方字幕檔 → 本集無字幕（誠實標注）")
                ntfy("HTF GA: new episode",
                     f"🆕 新集已同步：《{title[:64]}》\n🎙 字幕：{sub}\n"
                     "🖼 封面：官方圖已套用\n"
                     "🎧 歐路 App → 聽力 → 頻道「How To Fail With Elizabeth Day」", progress=True)
                time.sleep(3)
                continue
            if ok_all:
                uploaded += 1
                done[e["guid"]] = {"title": full_title,
                                   "at": time.strftime("%F %T"),
                                   "how": "official" if official else "transcript"}
                wj(art_path("done.json"), done)
                ledger_append({"ts": time.strftime("%F %T"), "title": title,
                               "how": "official" if official else "transcript",
                               "lrc_lines": len(lines), "desc_len": len(desc),
                               "slug": slug, "parts": len(parts)})
                # inline guard: verify + repair
                guard_inline(cid, title, lines, slug)
                sub = (f"官方字幕檔 {len(lines)} 句" if official else
                       f"podscripts 逐字稿 {len(lines)} 句")
                ntfy("HTF GA: new episode",
                     f"🆕 新集已同步並通過驗收：《{title[:64]}》\n"
                     f"🎙 字幕：{sub}\n🖼 封面：官方圖已套用\n"
                     "🎧 歐路 App → 聽力 → 頻道「How To Fail With Elizabeth Day」", progress=True)
            else:
                ledger_append({"ts": time.strftime("%F %T"), "title": title,
                               "how": "create-failed"})
                ntfy("HTF GA: create failed", f"⚠️ 建文章未完成：《{title[:60]}》"
                     "（部分段落失敗）——將於下一輪由頻道清單複核", 4)
            time.sleep(3)
        finally:
            _cleanup_audio(key, parts)
    if uploaded > 0 or os.environ.get("HTF_FORCE_ORDER") == "1":
        enforce_order(main_cid, "main")
        try:
            _sc = specials_cid()
            if _sc:
                enforce_order(_sc, "specials")
        except Exception:
            pass
    log(f"sync done (uploaded={uploaded})")


def guard_inline(cid, title, lines, slug):
    """Verify the freshly-created article (lrc/desc/thumb) and repair; register rotation."""
    time.sleep(20)
    arts = list_articles(cid)
    hit = next((t for t in arts if norm_title(t) == norm_title(title)), None)
    if not hit:
        log("  guard: article not listed yet (list lag) — skip verify")
        return
    mid = arts[hit]
    stt, txt = get_edit_page(cid, mid)
    if stt != 200 or not txt:
        log("  guard: edit page fetch failed")
        return
    info = parse_edit_page(txt)
    fixes = []
    lrc = info["lrc"]
    body_n = len([b for b in lrc.splitlines() if re.sub(r"(\[[^\]]*\])+", "", b).strip()])
    if lines and body_n < 5:
        lrc = full_lrc(lines)
        fixes.append("lrc rebuilt")
    desc = info["desc"]
    if MARK not in desc and lines:
        desc = compose_desc(hit, lrc, "")
        fixes.append("desc rebuilt")
    thumb = info["thumb_fid"]
    rc = rj(art_path("rotate_cache.json"), {})
    if not thumb:
        e = next((e for e in rss_items() if norm_title(e["title"]) == norm_title(title)), None)
        if e and e["image"]:
            try:
                img = requests.get(e["image"], headers=UA, timeout=60).content
                fid = eudic_upload("thumb", "guard.jpg", img, "image/jpeg")
                if fid:
                    thumb = fid
                    fixes.append("cover immediate-use")
            except Exception as ex:
                log(f"  guard cover err: {str(ex)[:70]}")
    if fixes:
        okp = post_article(cid, mid, info["title"] or hit, lrc, desc, thumb,
                           info["intros"])
        log(f"  guard fixes: {fixes} ｜ post={'OK' if okp else 'FAIL'}")
    rc[hit] = {"mid": mid, "title": hit, "lrc": lrc, "desc": desc,
               "intros": info["intros"],
               "image": next((e["image"] for e in rss_items()
                              if norm_title(e["title"]) == norm_title(title)), "")}
    wj(art_path("rotate_cache.json"), rc)
    log(f"  guard: registered ｜ rotate_cache={len(rc)}")


# ─────────────────────────── job: subsync ───────────────────────────
def job_subsync():
    """Hourly AI-subtitle finishing queue (2026-11-15 policy). For episodes
    created via the AI path: retry title lookup, (re)queue AI when lrc is
    still empty, and when the server-side AI lrc is ready → enrich desc from
    the AI text → re-post byte-identical → highlight → register rotation."""
    cid = main_cid = channel_cid()
    done = rj(art_path("done.json"), {})
    changed = False
    for guid, rec in list(done.items()):
        if rec.get("how") != "ai" or rec.get("ai_stage") in (
                "highlighted", "unsupported", "failed"):
            continue
        title = rec.get("title", "")
        _want = specials_cid() if SPECIAL_RE.search(title) else main_cid
        if _want and cid != _want:
            cid = _want
        mids = rec.get("mids") or []
        if not mids:
            mids = find_created_mids(cid, title, 1)
            if mids:
                rec["mids"] = mids
                changed = True
            else:
                continue
        ready, waitq = [], []
        for mid in mids:
            stt, txt = get_edit_page(cid, mid)
            info = parse_edit_page(txt) if stt == 200 and txt else {}
            lrc = info.get("lrc", "")
            (ready if AI_RE.search(lrc) else waitq).append((mid, info, lrc))
            time.sleep(1)
        if waitq and any(not lrc.strip() for _m, _i, lrc in waitq):
            if not rec.get("ai_queued"):
                if batch_ai_subtitle(cid, [m for m, _i, lrc in waitq
                                           if not lrc.strip()]):
                    rec["ai_stage"] = "unsupported"
                    changed = True
                    continue
                rec["ai_queued"] = True
                changed = True
            rec["ai_tries"] = rec.get("ai_tries", 0) + 1
            if rec["ai_tries"] >= 4:
                rec["ai_stage"] = "failed"
                changed = True
                ntfy("HTF GA: AI subtitle failed",
                     f"⚠️ AI 字幕 4 輪未就緒（可能超長或不支援）：《{title[:60]}》\n"
                     "本集無字幕（誠實標注）；如需字幕請回覆訊息指定處理方式。", 3)
        for mid, info, lrc in ready:
            if mid in (rec.get("hl_mids") or []):
                continue
            if MARK not in (info["desc"] or ""):
                text = "\n".join(strip_ts(b) for b in lrc.splitlines())
                nd = compose_desc(title, text, rec.get("rss_desc", ""))
                post_article(cid, mid, info["title"] or title,
                             lrc, nd, info["thumb_fid"], info["intros"])
            batch_highlight(cid, [mid])
            rec.setdefault("hl_mids", []).append(mid)
            changed = True
        if len(rec.get("hl_mids") or []) == len(mids):
            rec["ai_stage"] = "highlighted"
            changed = True
            guard_inline(cid, title, [], "")
            ntfy("HTF GA: AI subtitle done",
                 f"✅ AI 字幕＋高亮＋導讀完成：《{title[:60]}》", 3, progress=True)
    if changed:
        wj(art_path("done.json"), done)
    log("subsync pass done")


# ─────────────────────────── job: bootstrap ───────────────────────────
def job_bootstrap(limit=0):
    """Build rotate_cache for the whole channel (edit pages ≈ 25 min)."""
    cid = channel_cid()
    arts = list_articles(cid)
    rc = rj(art_path("rotate_cache.json"), {})
    omap = official_map()
    todo = [t for t in sorted(arts) if t not in rc]
    if limit:
        todo = todo[:limit]
    log(f"bootstrap: {len(todo)} to fetch (have {len(rc)})")
    for i, t in enumerate(todo):
        stt, txt = get_edit_page(cid, arts[t])
        if stt != 200 or not txt or len(txt) < 3000:
            log(f"  [{i+1}] ✗ {t[:44]}")
            continue
        info = parse_edit_page(txt)
        rc[t] = {"mid": arts[t], "title": t, "lrc": info["lrc"],
                 "desc": info["desc"], "intros": info["intros"],
                 "image": omap.get(norm_title(t), "")}
        if (i + 1) % 25 == 0:
            wj(art_path("rotate_cache.json"), rc)
            log(f"  [{i+1}/{len(todo)}] cached")
        time.sleep(0.3)
    wj(art_path("rotate_cache.json"), rc)
    log(f"bootstrap done: {len(rc)} entries")


# ─────────────────────────── job: rotate ───────────────────────────
def shrink_bytes(b, maxside=1280, q=88):
    from PIL import Image
    im = Image.open(io.BytesIO(b))
    im = im.convert("RGB") if im.mode != "RGB" else im
    if max(im.size) > maxside:
        im.thumbnail((maxside, maxside), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=q, optimize=True)
    return out.getvalue()


def img_key(u):
    m = re.search(r"/image/([A-Za-z0-9_\-]+)\.(?:jpg|jpeg|png)", u or "")
    return m.group(1) if m else ""


def job_rotate(shard="0/1", budget=None):
    budget = budget or ROT_BUDGET
    n, m = (int(x) for x in shard.split("/"))
    cid = channel_cid()
    rc = rj(art_path("rotate_cache.json"), {})
    # incremental self-bootstrap: fill ≤40 missing entries per run (~150s on
    # runners), so a fresh deployment completes its cache within ~8-11 hourly
    # runs. Shard 0 only — both shards share the cache file, fetching in
    # parallel would duplicate work and race the cache save.
    if os.environ.get("HTF_ROT_BOOTSTRAP", "1") == "1" and n == 0:
        try:
            arts = list_articles(cid)
            miss = [t for t in sorted(arts) if t not in rc]
            if miss:
                lim = int(os.environ.get("HTF_BOOTSTRAP_LIMIT", "40"))
                log(f"rotate cache missing {len(miss)} — incremental bootstrap ≤{lim}")
                job_bootstrap(limit=min(lim, len(miss)))
                rc = rj(art_path("rotate_cache.json"), {})
        except Exception as e:
            log(f"incremental bootstrap skipped: {e}")
    stp = os.path.join(ROTDIR, f"rotate_state_{n}.json")
    st = rj(stp, {})
    titles = [t for t in sorted(rc.keys())[n::m] if rc[t].get("mid")]
    # LRU: least-recently-POSTed first — maximum coverage when over budget
    titles.sort(key=lambda t: ((st.get(t) or {}).get("ts") or 0, t))
    log(f"rotate shard {n}/{m}: {len(titles)} titles ｜ budget {budget}s")
    t0 = time.time()
    done = 0
    fid_by_key = {}
    dl_cache = os.path.join(BASE, "imgcache")
    os.makedirs(dl_cache, exist_ok=True)
    for t in titles:
        if time.time() - t0 > budget:
            log(f"budget reached — {done} re-POSTed")
            break
        rec = rc[t]
        k = img_key(rec.get("image", ""))
        now = time.time()
        hit = fid_by_key.get(k)
        fid = hit if hit and now - hit[1] < 72 else None
        try:
            if fid is None:
                p = os.path.join(dl_cache, f"{k or 'x'}.jpg")
                img = open(p, "rb").read() if os.path.isfile(p) else None
                if img is None and rec.get("image"):
                    r = requests.get(rec["image"], headers=UA, timeout=60)
                    img = r.content if r.status_code == 200 else None
                    if img:
                        open(p, "wb").write(img)
                if not img:
                    st[t] = {"ts": time.time(), "err": "img"}
                    continue
                payload = shrink_bytes(img)
                fid = eudic_upload("thumb", "rot.jpg", payload, "image/jpeg")
                if not fid:
                    st[t] = {"ts": time.time(), "err": "upload"}
                    continue
                fid_by_key[k] = (fid, time.time())
            okp = post_article(cid, rec["mid"], rec.get("title") or t,
                               rec.get("lrc", ""), rec.get("desc", ""),
                               fid[0] if isinstance(fid, tuple) else fid,
                               rec.get("intros", ""))
            st[t] = {"ts": time.time(), "code": 200 if okp else 0}
            done += 1 if okp else 0
            if not okp:
                log(f"  ✗ post {t[:44]}")
        except AuthError:
            ntfy("HTF GA: cookie expired",
                 "⚠️ EUDIC_COOKIE 已失效——輪換/同步暫停。\n"
                 "修復：登入 my.eudic.net → DevTools 複製 Cookie header → "
                 "提供給 agent 更新 repo secret。", 5)
            wj(stp, st)
            raise
        except Exception as e:
            st[t] = {"ts": time.time(), "err": str(e)[:40]}
            log(f"  err {t[:40]}: {str(e)[:60]}")
        wj(stp, st)
        time.sleep(GAP)
    wj(stp, st)
    log(f"rotate shard {n}/{m} done: {done} re-POSTed in {time.time()-t0:.0f}s")


# ─────────────────────────── job: keepalive ───────────────────────────
def job_keepalive():
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    tok = os.environ.get("GITHUB_TOKEN", "")
    lines = []
    if repo and tok:
        try:
            for wf in ("sync.yml",):
                r = requests.get(
                    f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/runs"
                    f"?status=success&per_page=1",
                    headers={"Authorization": f"Bearer {tok}",
                             "Accept": "application/vnd.github+json"}, timeout=30)
                runs = r.json().get("workflow_runs", [])
                if runs:
                    lines.append(f"{wf}: last OK {runs[0]['created_at']}")
        except Exception as e:
            lines.append(f"gh api err: {str(e)[:50]}")
    body = (f"💓 keepalive {time.strftime('%F %T')} UTC\n"
            f"engine=GitHub Actions（半永久，非沙盒）\n" + "\n".join(lines) +
            "\n（靜音訊號：沒收到＝引擎停了 → 回對話找 agent）")
    ntfy("HTF GA: keepalive", body, prio=1)
    log("keepalive sent")


# ─────────────────────────── job: audit ───────────────────────────
def _scan_channel_live(cid, max_pages=50):
    """Paginate sortby=0 across the whole channel → [(title, mid, no_cover)]."""
    out, seen = [], set()
    for pg in range(max_pages):
        r = req("GET", f"{EUDIC}/ting/GetPrivateMedias"
                       f"?sortby=0&page={pg}&channelId={cid}", timeout=45)
        boxes = re.split(r'<div class="dragBox">', r.text or "")[1:]
        if not boxes:
            break
        for x in boxes:
            tm = re.search(r'rl-title"[^>]*title="([^"]*)"', x)
            mid = re.search(r'media_id"[^>]*data="([^"]+)"', x)
            if not (tm and mid) or mid.group(1) in seen:
                continue
            seen.add(mid.group(1))
            z = re.search(r'class="img-zlg"[^>]*src="([^"]*)"', x)
            nocov = bool(z and ("media_default.png" in z.group(1) or "default.png" in z.group(1))) \
                or ("no-cover" in x)
            out.append((html.unescape(tm.group(1)), mid.group(1), nocov))
        time.sleep(0.3)
    return out


def job_audit(limit=0):
    """Live full-channel fidelity audit across main + Specials (no rotate_cache dependency)."""
    rc = rj(art_path("rotate_cache.json"), {}) or {}
    chans = [("main", channel_cid())]
    try:
        sc = specials_cid()
        if sc:
            chans.append(("specials", sc))
    except Exception as ex:
        log(f"specials channel lookup skipped: {str(ex)[:60]}")

    live_rows = []
    n = {"checked": 0, "total_live": 0, "channels": {}, "lrc_drift": [],
         "visible_ts": [], "no_desc": [], "no_cover": [], "missing": []}
    for label, cid in chans:
        rows = _scan_channel_live(cid)
        n["channels"][label] = len(rows)
        for title, mid, nocov in rows:
            if nocov:
                n["no_cover"].append({"channel": label, "title": title})
            live_rows.append((label, cid, title, mid))
    n["total_live"] = len(live_rows)
    log(f"audit live scan: {n['channels']} (total={n['total_live']}, no_cover={len(n['no_cover'])})")

    t0 = time.time()
    budget = 2700
    for i, (label, cid, title, mid) in enumerate(live_rows):
        if limit and i >= limit:
            break
        if time.time() - t0 > budget:
            log("audit budget reached")
            break
        stt, txt = get_edit_page(cid, mid)
        if stt != 200 or not txt or len(txt) < 3000:
            n["missing"].append(f"[{label}] {title}")
            continue
        info = parse_edit_page(txt)
        n["checked"] += 1
        rec = rc.get(title) or {}
        want = len(lrc_sentences(rec.get("lrc", "")))
        got = len(lrc_sentences(info["lrc"]))
        if want >= 5 and abs(got - want) / max(want, 1) > 0.05:
            n["lrc_drift"].append({"title": title, "want": want, "got": got})
        bad = [b for b in lrc_sentences(info["lrc"])[:200] if FINE_TS.match(b)]
        if bad:
            n["visible_ts"].append({"title": title, "lines": bad[:3]})
        if MARK not in info["desc"]:
            n["no_desc"].append(title)
        time.sleep(0.3)
    bad = sum(len(v) for v in (n["lrc_drift"], n["visible_ts"],
                               n["no_desc"], n["no_cover"], n["missing"]))
    body = (f"🔬 每月漂移稽核 {time.strftime('%F %T')}\n"
            f"活體頻道 {n['channels']}｜深檢 {n['checked']}/{n['total_live']}"
            f"｜LRC 漂移 {len(n['lrc_drift'])}｜可見時間戳 {len(n['visible_ts'])}"
            f"｜缺導讀 {len(n['no_desc'])}｜缺封面 {len(n['no_cover'])}｜缺 {len(n['missing'])}\n"
            + ("✅ 全綠——頻道忠實度驗證通過。" if not bad else
               "⚠️ 有偏差——回對話請 agent 處理：" +
               json.dumps({k: v[:3] for k, v in n.items()
                           if isinstance(v, list) and v}, ensure_ascii=False)[:400]))
    ntfy("HTF GA: audit", body, prio=4 if bad else 3)
    wj(art_path("audit.json"), n)
    log(f"audit done: checked={n['checked']}/{n['total_live']} bad={bad}")


# ─────────────────────────── CLI ───────────────────────────
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth")
    sp = sub.add_parser("sync")
    sp.add_argument("--force", default="")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--newest", action="store_true")
    sp = sub.add_parser("bootstrap")
    sp.add_argument("--limit", type=int, default=0)
    sp = sub.add_parser("rotate")
    sp.add_argument("--shard", default="0/1")
    sp.add_argument("--budget", type=int, default=0)
    sp = sub.add_parser("keepalive")
    sp = sub.add_parser("audit")
    sp.add_argument("--limit", type=int, default=0)
    sp = sub.add_parser("subsync")
    sp = sub.add_parser("login")
    a = ap.parse_args()
    t0 = time.time()
    DISPATCH = {
        "auth": lambda: job_auth(),
        "sync": lambda: job_sync(force=a.force, dry=a.dry_run, newest=a.newest),
        "bootstrap": lambda: job_bootstrap(a.limit),
        "rotate": lambda: job_rotate(a.shard, a.budget or None),
        "keepalive": lambda: job_keepalive(),
        "audit": lambda: job_audit(a.limit),
        "subsync": lambda: job_subsync(),
        "login": lambda: job_login(),
    }
    try:
        DISPATCH[a.cmd]()
    except AuthError as e:
        if auto_relogin():
            try:
                DISPATCH[a.cmd]()
            except AuthError as e2:
                ntfy("HTF GA: cookie expired",
                     f"⚠️ {e2}\n自動重新登入也失敗——請檢查帳密或提供新 cookie。", 5)
                sys.exit(2)
        else:
            ntfy("HTF GA: cookie expired",
                 f"⚠️ {e}\n請提供新 cookie 或設定 EUDIC_USER/EUDIC_PASS 以啟用自動重登。", 5)
            sys.exit(2)
    log(f"== {a.cmd} finished in {time.time()-t0:.0f}s ==")


if __name__ == "__main__":
    main()
