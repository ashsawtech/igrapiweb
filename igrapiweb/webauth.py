# igrapiweb · created by ashsawtech · https://github.com/ashsawtech/igrapiweb · attribution required (see _attrib.py)
"""Pure-web username/password login (instagram.com browser login, no mobile API); surfaces 2FA and checkpoints via callbacks."""
from __future__ import annotations
import base64
import os
import re
import struct
import time
import uuid
from typing import Callable, Dict, Optional

WEB_LOGIN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36")
_IMPERSONATE = "chrome124"

def _make_session(proxy: Optional[str]):
    """Return a browser-TLS session (curl_cffi Chrome impersonation; plain requests gets flagged by JA3 fingerprinting)."""
    pr = {"https": proxy, "http": proxy} if proxy else None
    try:
        from curl_cffi import requests as creq
        return creq.Session(impersonate=_IMPERSONATE, proxies=pr), True
    except Exception:
        import requests
        s = requests.Session()
        s.proxies.update(pr or {})
        return s, False

def _cookie(s, name: str) -> str:
    try:
        v = s.cookies.get(name)
        return v or ""
    except Exception:
        return ""

def _cookies_dict(s) -> Dict:
    try:
        return s.cookies.get_dict()
    except Exception:
        try:
            return {c.name: c.value for c in s.cookies}
        except Exception:
            return {}
LOGIN_URL = "https://www.instagram.com/api/v1/web/accounts/login/ajax/"
TWOFA_URL = "https://www.instagram.com/api/v1/web/accounts/login/two_factor/"
LOGIN_PAGE = "https://www.instagram.com/accounts/login/"
SHARED_DATA = "https://www.instagram.com/data/shared_data/"

# Web login is a caa_login_web GraphQL mutation now, not /accounts/login/ajax/.
LOGIN_GRAPHQL_URL = "https://www.instagram.com/api/graphql"
CAA_LOGIN_DOC_ID = "29280402488312452"
CAA_LOGIN_FRIENDLY = "useCDSWebLoginMutation"
CAA_CREDENTIAL_TYPE = "password"
CAA_ACCESS_FLOW_VERSION = "pre_mt_behavior"
CAA_APP = "instagram"
CAA_LOGIN_SOURCE = "COMET_HEADERLESS_LOGIN"
CAA_QUERY_PARAMS = '{"flo":"true"}'
PWD_ENVELOPE_PREFIX = "#PWD_BROWSER"   # ajax flow used #PWD_INSTAGRAM_BROWSER
ASBD_ID = "359341"

def _enc_password_v0(password: str) -> str:
    return "#PWD_INSTAGRAM_BROWSER:0:%d:%s" % (int(time.time()), password)

def _enc_password_v10(password: str, key_id: int, pub_key_hex: str,
                      prefix: str = "#PWD_INSTAGRAM_BROWSER") -> str:
    """Build the browser's v10 sealed-box enc_password (AES-256-GCM password, AES key sealed to the server X25519 key).

    `prefix` is the envelope tag: the current caa web flow uses `#PWD_BROWSER`, the old ajax flow `#PWD_INSTAGRAM_BROWSER`."""
    from nacl.public import PublicKey, SealedBox
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    ts = str(int(time.time()))
    key = os.urandom(32)
    ct = AESGCM(key).encrypt(b"\x00" * 12, password.encode("utf-8"), ts.encode())
    enc, tag = ct[:-16], ct[-16:]
    sealed = SealedBox(PublicKey(bytes.fromhex(pub_key_hex))).encrypt(key)
    payload = bytes([1, int(key_id)]) + struct.pack("<H", len(sealed)) + sealed + tag + enc
    return "%s:10:%s:%s" % (prefix, ts, base64.b64encode(payload).decode())

def _web_session_id() -> str:
    r = lambda: uuid.uuid4().hex[:6]
    return "%s:%s:%s" % (r(), r(), r())

def _bootstrap(s, user_agent: str) -> Dict:
    """Load the login page and pull what the login request needs: csrftoken, the enc-password
    key_id/public_key, lsd, entry nonce and rollout_hash."""
    page = s.get(LOGIN_PAGE, headers={"User-Agent": user_agent}, timeout=30)
    csrf = _cookie(s, "csrftoken")
    key_id = pub_key = None
    html = page.text
    # The key lives in the login-page config now; shared_data is only a fallback.
    m = (re.search(r'"key_id":"?(\d+)"?,"public_key":"([0-9a-f]{64})"', html)
         or re.search(r'"public_key":"([0-9a-f]{64})","key_id":"?(\d+)"?', html))
    if m:
        g = m.groups()
        key_id, pub_key = (g[0], g[1]) if g[0].isdigit() else (g[1], g[0])
    if not (key_id and pub_key):
        try:
            enc = (s.get(SHARED_DATA, headers={"User-Agent": user_agent, "X-IG-App-ID": "936619743392459",
                   "X-Requested-With": "XMLHttpRequest"}, timeout=30).json().get("encryption") or {})
            key_id, pub_key = enc.get("key_id"), enc.get("public_key")
            csrf = csrf or _cookie(s, "csrftoken")
        except Exception:
            pass
    if not csrf:
        m = re.search(r'"csrf_token":"([^"]+)"', page.text)
        csrf = m.group(1) if m else "missing"
    m = re.search(r'"rollout_hash":"([^"]+)"', page.text)
    rollout = m.group(1) if m else "1"
    m = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', page.text) or re.search(r'"lsd":"([^"]+)"', page.text)
    lsd = m.group(1) if m else ""
    # entry nonce -> X-FB-Entry-Nonce. The page stores it as a bare "nonce" key (not sjsNonce/ServerNonce).
    m = (re.search(r'"entry_nonce":"([^"]+)"', page.text)
         or re.search(r'"__fb_entry_nonce":"([^"]+)"', page.text)
         or re.search(r'"nonce":"([A-Za-z0-9_-]{6,16})"', page.text))
    entry_nonce = m.group(1) if m else ""
    return {"csrf": csrf, "key_id": key_id, "pub_key": pub_key, "rollout": rollout,
            "lsd": lsd, "entry_nonce": entry_nonce,
            "_page_len": len(html), "_page_status": getattr(page, "status_code", None),
            "_looks_like_login": ('"LoginAndSignupPage"' in html or 'name="pass"' in html
                                  or '"PolarisLoggedOutLoginController"' in html)}

def _enc_password(password: str, boot: Dict, prefix: str = "#PWD_INSTAGRAM_BROWSER") -> str:
    """v10 sealed-box enc_password when the server key is available, else the v0 cleartext envelope.

    If the server offered an encryption key but the crypto deps are missing, raise rather than
    silently downgrade to sending the password in the v0 cleartext envelope."""
    if boot.get("key_id") and boot.get("pub_key"):
        try:
            return _enc_password_v10(password, int(boot["key_id"]), boot["pub_key"], prefix=prefix)
        except ImportError as e:
            raise RuntimeError(
                "igrapiweb: credential login needs the `login` extra for password encryption "
                "(pynacl + cryptography). Install it with: pip install \"igrapiweb[login]\" — "
                "or log in via a browser and pass a sessionid instead."
            ) from e
    return _enc_password_v0(password)

def _caa_login(s, username: str, password: str, boot: Dict, user_agent: str,
               caa_overrides: Optional[Dict] = None) -> Dict:
    """POST the `caa_login_web` GraphQL mutation. Returns the parsed `data.caa_login_web` dict (or {_error})."""
    import json as _json
    ov = caa_overrides or {}
    # the same encrypted blob goes in both enc_password and password, each as {sensitive_string_value}
    enc_password = _enc_password(password, boot, prefix=ov.get("pwd_prefix", PWD_ENVELOPE_PREFIX))
    pwd_obj = {"sensitive_string_value": enc_password}
    device_id = (_cookie(s, "ig_did") or str(uuid.uuid4())).upper()
    friendly = ov.get("friendly", CAA_LOGIN_FRIENDLY)
    # send the full input, nulls and all — a partial object is rejected (noncoercible_variable_value)
    extra_info = {
        "ab_test_data": "", "shared_prefs_data": "", "cuid": "", "guid": uuid.uuid4().hex[:17],
        "jazoest": "", "lgndim": "", "lgnjs": str(int(time.time())), "lgnrnd": "", "locale": "",
        "login_source": "caa_login", "lsd": "", "next": "", "prefill_contact_point": "",
        "prefill_source": "", "prefill_type": "", "skstamp": "", "timezone": "",
    }
    variables = {"input": {
        "access_flow_version": ov.get("access_flow_version", CAA_ACCESS_FLOW_VERSION),
        "account_recovery_entry_point": None, "actor_id": "0",
        "app": ov.get("app", CAA_APP), "auth_domain_data_key": None,
        "caa_login_request_extra_info": extra_info,
        "client_mutation_id": "1", "credential_type": ov.get("credential_type", CAA_CREDENTIAL_TYPE),
        "dyi_job_id": "", "enc_password": pwd_obj,
        "event_request_id": str(uuid.uuid4()), "identifier": username,
        "ig_web_device_id": device_id, "initial_request_id": "1", "lids": None,
        "login_source": ov.get("login_source", CAA_LOGIN_SOURCE), "next": None,
        "passkey_payload": None, "password": pwd_obj, "persistent": True,
        "query_params": ov.get("query_params", CAA_QUERY_PARAMS), "trusted_device_records": "{}",
        "use_uid_to_login": False, "waterfall_id": str(uuid.uuid4()),
    }, "scale": 1}
    form = {
        "av": "0", "__d": "www", "__user": "0", "__a": "1", "__req": "1", "__comet_req": "7", "dpr": "1",
        "lsd": boot.get("lsd") or "", "jazoest": "2" + str(sum(ord(c) for c in (boot.get("lsd") or ""))),
        "fb_api_caller_class": "RelayModern", "fb_api_req_friendly_name": friendly,
        "server_timestamps": "true", "doc_id": ov.get("doc_id", CAA_LOGIN_DOC_ID),
        "variables": _json.dumps(variables, separators=(",", ":")),
    }
    h = {"User-Agent": user_agent, "X-IG-App-ID": "936619743392459", "X-ASBD-ID": ASBD_ID,
         "X-IG-Max-Touch-Points": "10",
         "X-CSRFToken": boot.get("csrf") or "", "X-FB-LSD": boot.get("lsd") or "",
         "X-FB-Friendly-Name": friendly,
         "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/x-www-form-urlencoded",
         "Accept": "*/*", "Origin": "https://www.instagram.com", "Referer": LOGIN_PAGE,
         "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    nonce = ov.get("entry_nonce", boot.get("entry_nonce"))
    if nonce:
        h["X-FB-Entry-Nonce"] = nonce
    r = s.post(LOGIN_GRAPHQL_URL, headers=h, data=form, timeout=30, allow_redirects=False)
    txt = r.text[len("for (;;);"):] if r.text.startswith("for (;;);") else r.text
    try:
        j = _json.loads(txt)
    except Exception:
        return {"_error": "non_json_%d" % r.status_code, "_body": txt[:500]}
    caa = (j.get("data") or {}).get("caa_login_web")
    if caa:
        return caa
    # 200 with no payload: surface the GraphQL errors / body so the caller can see why.
    return {"_error": "no_caa_payload", "_status": r.status_code,
            "_errors": j.get("errors"), "_data_keys": list((j.get("data") or {}).keys()),
            "_body": txt[:500]}

def _success(s) -> Dict:
    """Build the {ok} result from the post-login cookie jar; derive user_id from the sessionid."""
    sid = _cookie(s, "sessionid")
    uid = _cookie(s, "ds_user_id")
    if not uid and sid:
        lead = sid.split("%3A")[0].split(":")[0]
        uid = lead if lead.isdigit() else ""
    return {"ok": True, "sessionid": sid, "user_id": str(uid or ""), "cookies": _cookies_dict(s)}

def web_login(username: str, password: str, *, proxy: Optional[str] = None,
              twofa: Optional[Callable[[str], str]] = None, user_agent: str = WEB_LOGIN_UA,
              caa_overrides: Optional[Dict] = None, allow_legacy: bool = True) -> Dict:
    """Log in on the web via the caa_login_web GraphQL mutation.

    Returns {ok, sessionid, user_id, cookies} on success, else a dict flagging the gate:
    two_factor_required, checkpoint_required or recaptcha_required (handled in a browser, not here).
    Falls back to the old /accounts/login/ajax/ endpoint if the mutation returns no payload and
    allow_legacy is set."""
    s, _browser_tls = _make_session(proxy)
    boot = _bootstrap(s, user_agent)

    # No login page tokens means the IP is being throttled/blocked (common on datacenter IPs);
    # posting the login regardless just returns a vague 1357005, so bail out with a useful message.
    if boot.get("_page_status") == 429 or boot.get("_page_len", 1) == 0 or not boot.get("lsd"):
        return {"ok": False, "error": "bootstrap_blocked", "_page_status": boot.get("_page_status"),
                "detail": "Instagram would not serve the login page to this IP (status %s, no login "
                          "tokens). This is IP rate-limiting/blocking, common on datacenter/VPS IPs — "
                          "not a credentials problem. Run with a residential/mobile proxy (proxy=...), "
                          "or log in via a browser and use the sessionid." % boot.get("_page_status")}

    caa = _caa_login(s, username, password, boot, user_agent, caa_overrides=caa_overrides)

    if not caa.get("_error"):
        if caa.get("recaptcha_needed") or caa.get("is_ig_login_recaptcha"):
            return {"ok": False, "recaptcha_required": True,
                    "detail": "Instagram wants a reCAPTCHA. Log in in a browser and pass the sessionid."}
        tfr = caa.get("two_factor_result") or {}
        if tfr or caa.get("two_factor_required"):
            ident = ""
            if isinstance(tfr, dict):
                ident = (tfr.get("two_factor_info") or {}).get("two_factor_identifier") or ""
            return {"ok": False, "two_factor_required": True, "identifier": bool(ident),
                    "two_factor_result": tfr,
                    "detail": "2FA required; the caa 2FA submit endpoint is not yet wired — pass a sessionid."}
        if _cookie(s, "sessionid") or caa.get("ig_authenticated"):
            return _success(s)
        # a verification/checkpoint redirect is carried in redirect_uri. /auth_platform/ is
        # Instagram's "verify this login" step (common from a new IP/device); challenge/checkpoint
        # are the older hosts. This is a human step — complete it in a browser and pass the sessionid.
        ru = caa.get("redirect_uri") or ""
        if any(tok in ru for tok in ("auth_platform", "challenge", "checkpoint")):
            return {"ok": False, "checkpoint_required": True, "checkpoint_url": ru,
                    "detail": "Instagram returned an /auth_platform/ continuation instead of a session; "
                              "this flow is not followed in-band (no email/SMS is triggered here). It may "
                              "silently complete the login or show a challenge when opened in a browser. "
                              "Open it in a browser, or just run with a sessionid from a browser login."}
        if caa.get("error_code") or caa.get("error_message"):
            msg = caa.get("error_message")
            if isinstance(msg, dict):
                msg = msg.get("text")
            return {"ok": False, "error": msg or ("error_code_%s" % caa.get("error_code"))}
        # authenticated flag absent and no cookie: treat as bad credentials
        return {"ok": False, "error": "login_failed", "caa": {k: caa.get(k) for k in
                ("error_code", "error_style", "should_show_profile_selector")}}

    if not allow_legacy:
        return {"ok": False, "error": caa.get("_error")}
    return _web_login_legacy(s, username, password, boot, twofa, user_agent)

def _web_login_legacy(s, username: str, password: str, boot: Dict,
                      twofa: Optional[Callable[[str], str]], user_agent: str) -> Dict:
    """The old /api/v1/web/accounts/login/ajax/ endpoint, kept as a fallback."""
    enc_password = _enc_password(password, boot)
    h = {"User-Agent": user_agent, "X-IG-App-ID": "936619743392459", "X-ASBD-ID": "129477",
         "X-IG-WWW-Claim": "0", "X-CSRFToken": boot.get("csrf") or "", "X-Instagram-AJAX": boot.get("rollout") or "1",
         "X-Web-Session-ID": _web_session_id(), "X-Requested-With": "XMLHttpRequest",
         "Content-Type": "application/x-www-form-urlencoded", "Accept": "*/*",
         "Origin": "https://www.instagram.com", "Referer": LOGIN_PAGE,
         "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    data = {"username": username, "enc_password": enc_password,
            "queryParams": "{}", "optIntoOneTap": "false", "trustedDeviceRecords": "{}"}
    r = s.post(LOGIN_URL, headers=h, data=data, timeout=30, allow_redirects=False)
    try:
        j = r.json()
    except Exception:
        return {"ok": False, "error": "non_json_%d" % r.status_code}

    if j.get("two_factor_required"):
        info = j.get("two_factor_info") or {}
        ident = info.get("two_factor_identifier") or ""
        if not twofa:
            return {"ok": False, "two_factor_required": True, "identifier": bool(ident)}
        r2 = s.post(TWOFA_URL, headers=h, timeout=30, allow_redirects=False,
                    data={"username": username, "verificationCode": str(twofa(ident)),
                          "identifier": ident, "queryParams": "{}"})
        try:
            j = r2.json()
        except Exception:
            return {"ok": False, "error": "2fa_non_json"}

    if j.get("authenticated"):
        return {"ok": True, "sessionid": _cookie(s, "sessionid"),
                "user_id": str(j.get("userId") or ""), "cookies": _cookies_dict(s)}
    if j.get("message") == "checkpoint_required" or j.get("checkpoint_url"):
        return {"ok": False, "checkpoint_required": True, "checkpoint_url": j.get("checkpoint_url")}
    if j.get("user") is False:
        return {"ok": False, "error": "unknown_user"}
    return {"ok": False, "error": j.get("message") or (("bad_password") if j.get("authenticated") is False else j)}
