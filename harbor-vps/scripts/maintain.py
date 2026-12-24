#!/usr/bin/env python3
"""Verify every configured country end-to-end and rebuild the subscription.

A country passes only if all three hold:
  1. generate_204 succeeds through the node,
  2. the exit country matches the node country,
  3. the exit is residential (isResidential=true).
Only passing countries stay in the feed. If none pass, the previous feed
is kept untouched. Countries without a usable gateway are dropped, never
substituted with another country.

Runs on the server itself (systemd timer, 3x/day). Uses the pinned xray
client at /opt/harbor/bin/xray. Optional webhook: set
HARBOR_NOTIFY_WEBHOOK in /opt/harbor/maintain.env to receive a JSON POST
{"text": "..."} on changes; unset means silent.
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
    ok = code.startswith("204") and info.get("countryCode") == cc \
        and info.get("isResidential") is True
    print(f"{cc} {NAMES[cc]} 204={code} exit_cc={info.get('countryCode')} "
          f"isp={info.get('asOrganization')} residential={info.get('isResidential')} "
          f"{'PASS' if ok else 'FAIL'}", flush=True)
    return ok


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
    passed = []
    for idx, cc in enumerate(countries):
        ok = check_one(domain, uuid, cc, idx)
        if not ok:  # one retry, volunteer exits flap
            ok = check_one(domain, uuid, cc, idx)
        if ok:
            passed.append(cc)
    feed_url = f"https://{domain}/feed-{token}"
    if not passed:
        print("no country passed; keeping previous feed")
        notify(f"家宽维护：全部 {len(countries)} 国验真未通过，已保留上一份订阅。\n订阅链接：{feed_url}")
        return
    plain = "\n".join(links(domain, uuid, passed)) + "\n"
    feed_path = os.path.join(PREFIX, "feed", "list.txt")
    os.makedirs(os.path.dirname(feed_path), exist_ok=True)
    with open(feed_path, "w") as f:
        f.write(base64.b64encode(plain.encode()).decode())
    os.chmod(feed_path, 0o600)
    with open(os.path.join(PREFIX, "links.txt"), "w") as f:
        f.write(plain)
    os.chmod(os.path.join(PREFIX, "links.txt"), 0o600)
    added = [c for c in passed if c not in before]
    removed = [c for c in before if c not in passed]
    print(f"feed updated: {','.join(passed)} (added {added}, removed {removed})")
    if added or removed:
        notify("家宽订阅已更新："
               + (f"新增 {','.join(NAMES[c] for c in added)}；" if added else "")
               + (f"移除 {','.join(NAMES[c] for c in removed)}；" if removed else "")
               + f"当前 {','.join(NAMES[c] for c in passed)}。\n订阅链接：{feed_url}")


if __name__ == "__main__":
    main()
