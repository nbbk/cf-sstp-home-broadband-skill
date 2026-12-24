#!/usr/bin/env python3
"""Generate Harbor VPS configs from variables (no secrets are stored in the repo).

Writes into --out-dir:
  core.yaml    Mihomo: per-country VLESS+WS listeners 18100+, DoH DNS
  front.json   sing-box front: per-country listeners 18200+, per-inbound
               Cloudflare DoH detoured through the matching country exit
  edge.conf    Caddy: automatic HTTPS, /ch/<cc> -> front, /feed-<token>
  harbor.env   domain/uuid/token/countries (mode 0600, reused on reinstall)
  feed/list.txt  base64 combined subscription
  links.txt      plain-text node list (mode 0600)
  seeds/countries.txt

Example:
  python3 gen_config.py --domain sub.example.com --uuid <uuid> \
      --token <token> --countries JP,KR,US --out-dir /opt/harbor
"""
import argparse
import base64
import json
import os
import urllib.parse

# Fixed country order: index decides the internal ports
# (Mihomo 18100+index, front 18200+index) so ports stay stable
# even when a subset of countries is enabled.
ALL = ["JP", "KR", "US", "CA", "VN", "TH", "MX", "AR", "AE", "EC", "HU", "UA", "RU"]
NAMES = {
    "JP": "JP日本家宽", "KR": "KR韩国家宽", "US": "US美国家宽",
    "CA": "CA加拿大家宽", "VN": "VN越南家宽", "TH": "TH泰国家宽",
    "MX": "MX墨西哥家宽", "AR": "AR阿根廷家宽", "AE": "AE阿联酋家宽",
    "EC": "EC厄瓜多尔家宽", "HU": "HU匈牙利家宽", "UA": "UA乌克兰家宽",
    "RU": "RU俄罗斯家宽",
}


def ports(cc):
    i = ALL.index(cc)
    return 18100 + i, 18200 + i


def core_yaml(uuid, countries, prefix):
    out = [
        "mode: rule",
        "log-level: warning",
        "ipv6: false",
        "external-controller: 127.0.0.1:19090",
        "dns:",
        "  enable: true",
        "  ipv6: false",
        "  nameserver:",
        "    - https://1.1.1.1/dns-query",
        "    - https://8.8.8.8/dns-query",
        "listeners:",
    ]
    for cc in countries:
        port, _ = ports(cc)
        out += [
            f"  - name: in-{cc.lower()}",
            "    type: vless",
            f"    port: {port}",
            "    listen: 127.0.0.1",
            "    udp: true",
            "    allow-insecure: true",
            f'    ws-path: "/ch/{cc.lower()}"',
            "    users:",
            "      - username: u",
            f'        uuid: "{uuid}"',
        ]
    out.append("proxy-providers:")
    for cc in countries:
        out += [
            f"  {cc.lower()}:",
            "    type: file",
            f"    path: {prefix}/lists/{cc.lower()}.yaml",
            "    health-check:",
            "      enable: true",
            "      url: http://www.gstatic.com/generate_204",
            "      interval: 30",
            "      timeout: 8000",
            "      lazy: false",
        ]
    out.append("proxy-groups:")
    for cc in countries:
        out += [
            f"  - name: HOME-{cc}",
            "    type: fallback",
            "    use:",
            f"      - {cc.lower()}",
            '    url: "http://www.gstatic.com/generate_204"',
            "    interval: 30",
            "    lazy: false",
        ]
    out.append("rules:")
    for cc in countries:
        out.append(f"  - IN-NAME,in-{cc.lower()},HOME-{cc}")
    out.append("  - MATCH,REJECT")
    return "\n".join(out) + "\n"


def front_json(uuid, countries):
    cfg = {
        "log": {"level": "warn", "timestamp": True},
        "dns": {
            "servers": [
                {
                    "type": "https",
                    "tag": f"dns-{cc.lower()}",
                    "server": "1.1.1.1",
                    "server_port": 443,
                    "path": "/dns-query",
                    "detour": f"out-{cc.lower()}",
                    "tls": {"enabled": True, "server_name": "cloudflare-dns.com"},
                }
                for cc in countries
            ],
            "strategy": "ipv4_only",
        },
        "inbounds": [
            {
                "type": "vless",
                "tag": f"in-{cc.lower()}",
                "listen": "127.0.0.1",
                "listen_port": ports(cc)[1],
                "users": [{"uuid": uuid}],
                "transport": {"type": "ws", "path": f"/ch/{cc.lower()}"},
            }
            for cc in countries
        ],
        "outbounds": [
            {
                "type": "vless",
                "tag": f"out-{cc.lower()}",
                "server": "127.0.0.1",
                "server_port": ports(cc)[0],
                "uuid": uuid,
                "transport": {"type": "ws", "path": f"/ch/{cc.lower()}"},
            }
            for cc in countries
        ] + [{"type": "block", "tag": "block"}],
        "route": {
            "rules": sum(
                [
                    [
                        {"inbound": [f"in-{cc.lower()}"], "action": "resolve",
                         "server": f"dns-{cc.lower()}", "strategy": "ipv4_only"},
                        {"inbound": [f"in-{cc.lower()}"], "outbound": f"out-{cc.lower()}"},
                    ]
                    for cc in countries
                ],
                [],
            ),
            "final": "block",
        },
    }
    return json.dumps(cfg, indent=2) + "\n"


def edge_conf(domain, token, countries, prefix):
    out = [
        "{",
        "\tadmin off",
        "}",
        f"{domain} {{",
        f"\thandle /feed-{token} {{",
        f"\t\troot * {prefix}/feed",
        "\t\trewrite * /list.txt",
        '\t\theader Content-Type "text/plain; charset=utf-8"',
        "\t\tfile_server",
        "\t}",
    ]
    for cc in countries:
        out += [
            f"\thandle /ch/{cc.lower()} {{",
            f"\t\treverse_proxy 127.0.0.1:{ports(cc)[1]}",
            "\t}",
        ]
    out += [
        "\thandle {",
        '\t\theader Content-Type "text/html; charset=utf-8"',
        '\t\trespond "<!doctype html><html><head><meta charset=utf-8><title>Harbor</title></head>'
        '<body><h1>Harbor</h1><p>Service is running.</p></body></html>" 200',
        "\t}",
        "}",
    ]
    return "\n".join(out) + "\n"


def links(domain, uuid, countries):
    out = []
    for cc in countries:
        q = urllib.parse.urlencode(
            dict(encryption="none", security="tls", sni=domain, fp="chrome",
                 type="ws", host=domain, path=f"/ch/{cc.lower()}")
        )
        out.append(f"vless://{uuid}@{domain}:443?{q}#{urllib.parse.quote(NAMES[cc])}")
    return out


def write(path, content, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(content)
    os.chmod(path, mode)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", required=True)
    ap.add_argument("--uuid", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--countries", default=",".join(ALL))
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--prefix", default="",
                    help="path prefix written into configs (default: --out-dir)")
    a = ap.parse_args()
    countries = [c.strip().upper() for c in a.countries.split(",") if c.strip()]
    bad = [c for c in countries if c not in ALL]
    if bad:
        raise SystemExit(f"unsupported countries: {','.join(bad)} (supported: {','.join(ALL)})")
    prefix = a.prefix or a.out_dir
    plain = "\n".join(links(a.domain, a.uuid, countries)) + "\n"
    write(os.path.join(a.out_dir, "core.yaml"), core_yaml(a.uuid, countries, prefix), 0o600)
    write(os.path.join(a.out_dir, "front.json"), front_json(a.uuid, countries), 0o600)
    write(os.path.join(a.out_dir, "edge.conf"), edge_conf(a.domain, a.token, countries, prefix), 0o600)
    write(os.path.join(a.out_dir, "feed", "list.txt"),
          base64.b64encode(plain.encode()).decode(), 0o600)
    write(os.path.join(a.out_dir, "links.txt"), plain, 0o600)
    write(os.path.join(a.out_dir, "harbor.env"),
          f"HARBOR_DOMAIN={a.domain}\nHARBOR_UUID={a.uuid}\n"
          f"HARBOR_FEED_TOKEN={a.token}\nHARBOR_COUNTRIES={','.join(countries)}\n", 0o600)
    write(os.path.join(a.out_dir, "seeds", "countries.txt"), "\n".join(countries) + "\n")
    print(f"configs written for {len(countries)} countries to {a.out_dir}")


if __name__ == "__main__":
    main()
