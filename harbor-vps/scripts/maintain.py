#!/usr/bin/env python3
"""Verify every configured country end-to-end and rebuild the subscription.

A country passes only if all three hold:
  1. generate_204 succeeds through the node,
  2. the exit country matches the node country,
  3. the exit is residential (isResidential=true).

Volunteer exits flap, so removal uses hysteresis instead of dropping a
country on a single failed check:
  - timeout / no gateway / no exit info: removed only after
    HARBOR_FAIL_THRESHOLD (default 3) consecutive failed checks;
  - exit present but wrong country or non-residential: removed after
    HARBOR_QUALITY_THRESHOLD (default 2) consecutive such checks;
  - one pass clears the counters and re-adds the country immediately.
Countries below the threshold stay in the feed and no notification is
sent. If no country passes, the previous feed is kept untouched (the
counters still update). Countries without a usable gateway are never
substituted with another country.

Counters persist in HARBOR_STATE_PATH (default
/opt/harbor/maintain-state.json) as {"KR": {"fail": 0, "quality_fail": 0}}.

Runs on the server itself (systemd timer, 3x/day). Uses the pinned xray
client at /opt/harbor/bin/xray. Optional webhook: set
HARBOR_NOTIFY_WEBHOOK in /opt/harbor/maintain.env to receive a JSON POST
{"text": "..."} when countries are actually added or removed; unset
means silent.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen_config import ALL, NAMES, links  # noqa: E402

PREFIX = os.environ.get("HARBOR_PREFIX", "/opt/harbor")
XRAY = os.environ.get("HARBOR_XRAY", os.path.join(PREFIX, "bin", "xray"))
STATE_PATH = os.environ.get("HARBOR_STATE_PATH",
                            os.path.join(PREFIX, "maintain-state.json"))


def _threshold(name, default):
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


FAIL_THRESHOLD = _threshold("HARBOR_FAIL_THRESHOLD", 3)
QUALITY_THRESHOLD = _threshold("HARBOR_QUALITY_THRESHOLD", 2)


def read_env(path):
    env = {}
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def current_countries():
    path = os.path.join(PREFIX, "links.txt")
    out = []
    if os.path.exists(path):
        for line in open(path):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(line.strip()).query)
            p = q.get("path", [""])[0]
            if p.startswith("/ch/"):
                out.append(p[4:].upper())
    return out


def classify(cc, code, info):
    """Return 'pass', 'quality' (exit present but wrong/non-residential)
    or 'timeout' (no usable exit information)."""
    if code.startswith("204") and info.get("countryCode") == cc \
            and info.get("isResidential") is True:
        return "pass"
    if info.get("countryCode") and (info.get("countryCode") != cc
                                    or info.get("isResidential") is not True):
        return "quality"
    return "timeout"


def load_state(path=None):
    path = path or STATE_PATH
    try:
        with open(path) as f:
            data = json.load(f)
        return {str(k).upper(): {"fail": int(v.get("fail", 0)),
                                  "quality_fail": int(v.get("quality_fail", 0))}
                for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        return {}


def save_state(state, path=None):
    path = path or STATE_PATH
    with open(path, "w") as f:
        json.dump(state, f, sort_keys=True)
        f.write("\n")
    os.chmod(path, 0o600)


def apply_hysteresis(countries, before, results, state,
                     fail_threshold=FAIL_THRESHOLD,
                     quality_threshold=QUALITY_THRESHOLD):
    """Fold one check round into counters and decide the feed contents.

    results maps country -> 'pass' | 'quality' | 'timeout'.
    Returns (keep, new_state, added, removed); keep follows countries
    order. A failing country not currently in the feed stays out until
    it passes once.
    """
    keep, new_state = [], {}
    for cc in countries:
        st = dict(state.get(cc, {"fail": 0, "quality_fail": 0}))
        result = results.get(cc, "timeout")
        if result == "pass":
            st = {"fail": 0, "quality_fail": 0}
            keep.append(cc)
        elif result == "quality":
            st["fail"] += 1
            st["quality_fail"] += 1
            if cc in before and st["quality_fail"] < quality_threshold \
                    and st["fail"] < fail_threshold:
                keep.append(cc)
        else:  # timeout
            st["fail"] += 1
            st["quality_fail"] = 0
            if cc in before and st["fail"] < fail_threshold:
                keep.append(cc)
        new_state[cc] = st
    added = [c for c in keep if c not in before]
    removed = [c for c in before if c not in keep]
    return keep, new_state, added, removed


def check_one(domain, uuid, cc, idx):
    sp = 18500 + idx
    cfg = {
        "log": {"loglevel": "warning"},
        "inbounds": [{"listen": "127.0.0.1", "port": sp, "protocol": "socks"}],
        "outbounds": [{
            "protocol": "vless",
            "settings": {"vnext": [{"address": domain, "port": 443,
                                     "users": [{"id": uuid, "encryption": "none"}]}]},
            "streamSettings": {"network": "ws", "security": "tls",
                               "tlsSettings": {"serverName": domain},
                               "wsSettings": {"path": f"/ch/{cc.lower()}", "host": domain}},
        }],
    }
    with tempfile.TemporaryDirectory() as tmp:
        fn = os.path.join(tmp, "client.json")
        json.dump(cfg, open(fn, "w"))
        os.chmod(fn, 0o600)
        proc = subprocess.Popen([XRAY, "run", "-c", fn],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(2)

            def curl(url, extra=()):
                return subprocess.run(
                    ["curl", "-s", "-m", "30", "-x", f"socks5h://127.0.0.1:{sp}", *extra, url],
                    capture_output=True, text=True).stdout

            w = ("-o", "/dev/null", "-w", "%{http_code}")
            code = curl("https://www.gstatic.com/generate_204", w)
            if not code.startswith("204"):
                code = curl("https://www.gstatic.com/generate_204", w)
            try:
                info = json.loads(curl("https://my.ippure.com/v1/info"))
            except Exception:
                info = {}
        finally:
            proc.terminate()
            proc.wait()
    result = classify(cc, code, info)
    print(f"{cc} {NAMES[cc]} 204={code} exit_cc={info.get('countryCode')} "
          f"isp={info.get('asOrganization')} residential={info.get('isResidential')} "
          f"{result.upper()}", flush=True)
    return result


def notify(text):
    url = os.environ.get("HARBOR_NOTIFY_WEBHOOK", "")
    if not url:
        return
    req = urllib.request.Request(
        url, data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:  # notification failure must not break maintenance
        print(f"webhook failed: {e}")


def main():
    env = read_env(os.path.join(PREFIX, "harbor.env"))
    domain = env.get("HARBOR_DOMAIN", "")
    uuid = env.get("HARBOR_UUID", "")
    token = env.get("HARBOR_FEED_TOKEN", "")
    countries = [c.strip().upper() for c in
                 env.get("HARBOR_COUNTRIES", ",".join(ALL)).split(",") if c.strip()]
    if not (domain and uuid and token):
        raise SystemExit("harbor.env incomplete; run install.sh first")
    before = current_countries()
    results = {}
    for idx, cc in enumerate(countries):
        result = check_one(domain, uuid, cc, idx)
        if result != "pass":  # one retry, volunteer exits flap
            result = check_one(domain, uuid, cc, idx)
        results[cc] = result
    state = load_state()
    keep, state, added, removed = apply_hysteresis(
        countries, before, results, state)
    save_state(state)
    for cc in countries:
        st = state[cc]
        if results[cc] != "pass":
            print(f"{cc} consecutive fail={st['fail']} "
                  f"quality_fail={st['quality_fail']} "
                  f"({'kept' if cc in keep else 'out'})", flush=True)
    feed_url = f"https://{domain}/feed-{token}"
    if not any(r == "pass" for r in results.values()):
        print("no country passed; keeping previous feed")
        return
    plain = "\n".join(links(domain, uuid, keep)) + "\n"
    feed_path = os.path.join(PREFIX, "feed", "list.txt")
    os.makedirs(os.path.dirname(feed_path), exist_ok=True)
    with open(feed_path, "w") as f:
        f.write(base64.b64encode(plain.encode()).decode())
    os.chmod(feed_path, 0o600)
    with open(os.path.join(PREFIX, "links.txt"), "w") as f:
        f.write(plain)
    os.chmod(os.path.join(PREFIX, "links.txt"), 0o600)
    print(f"feed updated: {','.join(keep)} (added {added}, removed {removed})")
    if added or removed:
        notify("家宽订阅已更新："
               + (f"新增 {','.join(NAMES[c] for c in added)}；" if added else "")
               + (f"移除 {','.join(NAMES[c] for c in removed)}；" if removed else "")
               + f"当前 {','.join(NAMES[c] for c in keep)}。\n订阅链接：{feed_url}")


if __name__ == "__main__":
    main()
