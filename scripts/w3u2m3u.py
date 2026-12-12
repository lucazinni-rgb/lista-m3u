#!/usr/bin/env python3
"""
Converte una playlist W3U (JSON, formato Wiseplay) in M3U estesa,
applicando le personalizzazioni di un file overrides.json (facoltativo).

Uso:
  python w3u2m3u.py <input.w3u | URL> <output.m3u> [--overrides overrides.json] [--follow-links]
"""
import json
import re
import sys
import urllib.request

MAX_DEPTH = 5


# ---------------------------------------------------------------- lettura
def strip_comments(raw):
    """Toglie i commenti // e /* */ fuori dalle stringhe (gli URL restano intatti)."""
    out, i, n, in_str = [], 0, len(raw), False
    while i < n:
        c = raw[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(raw[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True; out.append(c); i += 1
        elif raw.startswith("//", i):
            j = raw.find("\n", i); i = n if j < 0 else j
        elif raw.startswith("/*", i):
            j = raw.find("*/", i + 2); i = n if j < 0 else j + 2
        else:
            out.append(c); i += 1
    return "".join(out)


def load_json_text(raw):
    raw = strip_comments(raw.lstrip("﻿"))
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)           # virgole finali
    return json.loads(raw)


def load(source):
    if re.match(r"^https?://", source):
        req = urllib.request.Request(source, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode("utf-8-sig", errors="replace")
        if raw.lstrip().startswith("<"):
            sys.exit("ERRORE: il server ha risposto con una pagina HTML, non con la lista W3U "
                     "(probabile blocco anti-bot dell'host).")
    else:
        with open(source, encoding="utf-8-sig") as f:
            raw = f.read()
    return load_json_text(raw)


# ---------------------------------------------------------------- W3U -> lista canali
def is_hidden(group, hidden):
    """Vero se il gruppo, o uno dei gruppi che lo contengono, e' in hide_groups."""
    g = group.casefold()
    return any(g == h or g.startswith(h + " / ") for h in hidden)


def walk(node, group, follow, depth, out, hidden=frozenset()):
    for st in node.get("stations", []) or []:
        if not st.get("url"):
            continue
        out.append({
            "name": str(st.get("name") or "Senza nome").strip(),
            "url": st["url"].strip(),
            "group": group,
            "logo": st.get("image") or "",
            "tvg_id": "",
            "referer": st.get("referer") or "",
            "user_agent": st.get("userAgent") or st.get("user-agent") or "",
        })
    for g in node.get("groups", []) or []:
        gname = " / ".join(x for x in [group, str(g.get("name") or "").strip()] if x)
        if is_hidden(gname, hidden):
            continue                       # gruppo escluso: non lo leggo e non lo scarico
        if g.get("stations") or g.get("groups"):
            walk(g, gname, follow, depth, out, hidden)
        elif follow and g.get("url") and depth < MAX_DEPTH:
            try:
                walk(load(g["url"]), gname, follow, depth + 1, out, hidden)
            except Exception as e:
                print(f"[warn] gruppo '{gname}' non scaricato: {e}", file=sys.stderr)


# ---------------------------------------------------------------- personalizzazioni
FIELDS = ("name", "url", "group", "logo", "tvg_id", "referer", "user_agent")


def rule_matches(rule, ch):
    """Tutte le condizioni presenti nella regola devono essere vere."""
    conds = 0
    if "match" in rule:
        conds += 1
        if ch["orig_name"].casefold() != str(rule["match"]).casefold():
            return False
    if "match_contains" in rule:
        conds += 1
        if str(rule["match_contains"]).casefold() not in ch["orig_name"].casefold():
            return False
    if "match_regex" in rule:
        conds += 1
        if not re.search(rule["match_regex"], ch["orig_name"]):
            return False
    if "match_group" in rule:
        conds += 1
        if ch["orig_group"].casefold() != str(rule["match_group"]).casefold():
            return False
    if "match_url" in rule:
        conds += 1
        if str(rule["match_url"]) not in ch["url"]:
            return False
    return conds > 0


def apply_overrides(channels, ov):
    for ch in channels:
        ch["orig_name"], ch["orig_group"] = ch["name"], ch["group"]
        ch["hide"] = False

    # 1) regole sui singoli canali, nell'ordine in cui sono scritte
    used = [0] * len(ov.get("channels", []))
    for ch in channels:
        for i, rule in enumerate(ov.get("channels", [])):
            if rule_matches(rule, ch):
                used[i] += 1
                for k in FIELDS + ("hide",):
                    if k in rule:
                        ch[k] = rule[k]
    for i, n in enumerate(used):
        if n == 0:
            print(f"[info] regola channels[{i}] non ha trovato canali: {ov['channels'][i]}", file=sys.stderr)

    # 2) rinomina gruppi (vale anche per i gruppi assegnati dalle regole)
    rg = {k.casefold(): v for k, v in ov.get("rename_groups", {}).items()}
    for ch in channels:
        ch["group"] = rg.get(ch["group"].casefold(), ch["group"])

    # 3) gruppi nascosti
    hg = {g.strip().casefold() for g in ov.get("hide_groups", [])}
    channels = [c for c in channels if not c["hide"] and not is_hidden(c["group"], hg)]

    # 4) canali aggiunti a mano
    for extra in ov.get("add", []):
        c = {k: "" for k in FIELDS}
        c.update({k: v for k, v in extra.items() if k in FIELDS})
        if c["url"]:
            channels.append(c)

    # 5) ordine dei gruppi (quelli non elencati restano dopo, nell'ordine originale)
    order = [g.casefold() for g in ov.get("group_order", [])]
    if order:
        pos = lambda c: order.index(c["group"].casefold()) if c["group"].casefold() in order else len(order)
        channels.sort(key=pos)   # sort stabile: dentro il gruppo resta l'ordine originale
    return channels


# ---------------------------------------------------------------- scrittura M3U
def q(s):
    return str(s or "").replace('"', "'").replace("\n", " ").strip()


def to_m3u(channels, epg_url=""):
    head = "#EXTM3U" + (f' url-tvg="{q(epg_url)}"' if epg_url else "")
    out = [head]
    for c in channels:
        attrs = []
        if c.get("tvg_id"):
            attrs.append(f'tvg-id="{q(c["tvg_id"])}"')
        if c.get("logo"):
            attrs.append(f'tvg-logo="{q(c["logo"])}"')
        if c.get("group"):
            attrs.append(f'group-title="{q(c["group"])}"')
        out.append("#EXTINF:-1" + (" " + " ".join(attrs) if attrs else "") + "," + q(c["name"]))
        if c.get("referer"):
            out.append(f"#EXTVLCOPT:http-referrer={c['referer']}")
        if c.get("user_agent"):
            out.append(f"#EXTVLCOPT:http-user-agent={c['user_agent']}")
        out.append(c["url"])
    return "\n".join(out) + "\n"


def main():
    argv = sys.argv[1:]
    follow = "--follow-links" in argv
    ov_path = None
    if "--overrides" in argv:
        i = argv.index("--overrides")
        ov_path = argv[i + 1]
        del argv[i:i + 2]
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 2:
        sys.exit(__doc__)

    ov = {}
    if ov_path:
        try:
            with open(ov_path, encoding="utf-8-sig") as f:
                ov = load_json_text(f.read())
        except FileNotFoundError:
            print(f"[info] {ov_path} non trovato: nessuna personalizzazione", file=sys.stderr)
    hidden = {g.strip().casefold() for g in ov.get("hide_groups", [])}

    channels = []
    walk(load(args[0]), "", follow, 0, channels, hidden)
    total = len(channels)
    channels = apply_overrides(channels, ov)

    with open(args[1], "w", encoding="utf-8", newline="\n") as f:
        f.write(to_m3u(channels, ov.get("epg_url", "")))
    print(f"Canali nella W3U: {total} - scritti in {args[1]}: {len(channels)}")


if __name__ == "__main__":
    main()
