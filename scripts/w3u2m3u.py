
#!/usr/bin/env python3
"""
Converte una playlist W3U (JSON, formato Wiseplay) in M3U estesa,
applicando le personalizzazioni di un file overrides.json (facoltativo).

Supporta:
- W3U JSON con commenti e virgole finali
- Collegamenti W3U remoti e relativi
- Playlist M3U remote annidate
- URL contenenti spazi e caratteri speciali
- Retry automatici per errori HTTP temporanei
- Overrides e gruppi nascosti

Uso:
  python w3u2m3u.py <input.w3u | URL> <output.m3u>
      [--overrides overrides.json] [--follow-links]
"""

import json
import re
import sys
import time
import urllib.request
import urllib.error

from urllib.parse import urlsplit, urlunsplit, urljoin, quote

MAX_DEPTH = 5
MAX_RETRIES = 3
TIMEOUT = 30


# ---------------------------------------------------------------- URL

def normalize_url(url, base_url=None):
    """Risolve URL relativi e codifica gli spazi senza ricodificare % già presenti."""

    url = str(url).strip()

    if base_url:
        url = urljoin(base_url, url)

    parts = urlsplit(url)

    path = quote(parts.path, safe="/:@%+~!$&'()*,-._;=")
    query = quote(parts.query, safe="/?:@&=+$,#;%-._~!()*'")

    return urlunsplit((
        parts.scheme,
        parts.netloc,
        path,
        query,
        parts.fragment
    ))


# ---------------------------------------------------------------- lettura JSON

def strip_comments(raw):
    """Toglie i commenti // e /* */ fuori dalle stringhe."""

    out, i, n, in_str = [], 0, len(raw), False

    while i < n:
        c = raw[i]

        if in_str:
            out.append(c)

            if c == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue

            if c == '"':
                in_str = False

            i += 1

        elif c == '"':
            in_str = True
            out.append(c)
            i += 1

        elif raw.startswith("//", i):
            j = raw.find("\n", i)
            i = n if j < 0 else j

        elif raw.startswith("/*", i):
            j = raw.find("*/", i + 2)
            i = n if j < 0 else j + 2

        else:
            out.append(c)
            i += 1

    return "".join(out)


def load_json_text(raw):
    raw = strip_comments(raw.lstrip("\ufeff"))
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    return json.loads(raw)


# ---------------------------------------------------------------- download

def load(source, base_url=None):
    """
    Scarica o legge una risorsa.
    Restituisce (JSON, URL finale, testo originale).
    Se la risorsa è M3U, JSON sarà None.
    """

    is_remote = bool(re.match(r"^https?://", source))

    if is_remote:
        url = normalize_url(source, base_url)

        for attempt in range(MAX_RETRIES):

            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "application/json, text/plain, */*"
                }
            )

            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                    raw = response.read().decode(
                        "utf-8-sig",
                        errors="replace"
                    )
                    final_url = response.geturl()

                break

            except urllib.error.HTTPError as e:

                status = e.code
                detail = e.read(300).decode("utf-8", errors="replace")

                if status in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES - 1:
                    wait = 2 ** attempt
                    print(
                        f"[retry] HTTP {status}: attendo {wait}s - {url}",
                        file=sys.stderr
                    )
                    time.sleep(wait)
                    continue

                raise RuntimeError(
                    f"HTTP {status} - URL: {url} - Risposta: {detail[:200]!r}"
                ) from e

            except (urllib.error.URLError, TimeoutError, OSError) as e:

                if attempt < MAX_RETRIES - 1:
                    wait = 2 ** attempt
                    print(
                        f"[retry] Errore rete: {e} - attendo {wait}s",
                        file=sys.stderr
                    )
                    time.sleep(wait)
                    continue

                raise RuntimeError(
                    f"Download fallito dopo {MAX_RETRIES} tentativi: {url}: {e}"
                ) from e

    else:
        with open(source, encoding="utf-8-sig") as f:
            raw = f.read()

        final_url = None

    content = raw.lstrip()

    # Playlist M3U: non deve essere interpretata come JSON
    if content.upper().startswith("#EXTM3U") or content.startswith("#EXTINF"):
        return None, final_url, raw

    if not content:
        raise ValueError(
            f"Risposta vuota: {source}"
        )

    if content.startswith("<"):
        raise ValueError(
            f"Il server ha restituito HTML anziché W3U JSON: {source}. "
            f"Risposta: {content[:200]!r}"
        )

    try:
        data = load_json_text(raw)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"Risposta non JSON: {source}. "
            f"Errore: {e}. Contenuto: {content[:200]!r}"
        ) from e

    return data, final_url, raw


# ---------------------------------------------------------------- lettura M3U remote

def parse_m3u(raw, group, base_url):
    """Legge una playlist M3U remota e restituisce i relativi canali."""

    channels = []
    current = None
    referer = ""
    user_agent = ""

    for line in raw.splitlines():

        line = line.strip()

        if not line:
            continue

        if line.startswith("#EXTVLCOPT:"):

            option = line[len("#EXTVLCOPT:"):]

            if option.startswith("http-referrer="):
                referer = option.split("=", 1)[1]

            elif option.startswith("http-user-agent="):
                user_agent = option.split("=", 1)[1]

            continue

        if line.startswith("#EXTINF:"):

            info = line.split(",", 1)

            metadata = info[0]
            name = info[1].strip() if len(info) > 1 else "Senza nome"

            attrs = dict(
                re.findall(r'([\w-]+)="([^"]*)"', metadata)
            )

            current = {
                "name": attrs.get("tvg-name") or name or "Senza nome",
                "url": "",
                "group": attrs.get("group-title") or group,
                "logo": attrs.get("tvg-logo", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "referer": "",
                "user_agent": ""
            }

            referer = ""
            user_agent = ""
            continue

        if line.startswith("#"):
            continue

        if current:

            current["url"] = normalize_url(line, base_url)
            current["referer"] = referer
            current["user_agent"] = user_agent

            channels.append(current)
            current = None

            referer = ""
            user_agent = ""

    return channels


# ---------------------------------------------------------------- W3U -> lista canali

def is_hidden(group, hidden):
    """Verifica se il gruppo o uno dei suoi genitori è nascosto."""

    g = group.casefold()

    return any(
        g == h or g.startswith(h + " / ")
        for h in hidden
    )


def walk(node, group, follow, depth, out,
         hidden=frozenset(), base_url=None):

    for st in node.get("stations", []) or []:

        if not st.get("url"):
            continue

        out.append({
            "name": str(st.get("name") or "Senza nome").strip(),
            "url": normalize_url(st["url"], base_url),
            "group": group,
            "logo": st.get("image") or "",
            "tvg_id": "",
            "referer": st.get("referer") or "",
            "user_agent": (
                st.get("userAgent")
                or st.get("user-agent")
                or ""
            )
        })

    for g in node.get("groups", []) or []:

        gname = " / ".join(
            x for x in [
                group,
                str(g.get("name") or "").strip()
            ] if x
        )

        if is_hidden(gname, hidden):
            continue

        if g.get("stations") or g.get("groups"):

            walk(
                g,
                gname,
                follow,
                depth,
                out,
                hidden,
                base_url
            )

        elif follow and g.get("url") and depth < MAX_DEPTH:

            try:

                data, final_url, raw = load(
                    g["url"],
                    base_url
                )

                # Collegamento a una playlist M3U
                if data is None:

                    channels = parse_m3u(
                        raw,
                        gname,
                        final_url or base_url
                    )

                    out.extend(channels)

                    print(
                        f"[info] M3U remota: {gname} "
                        f"- {len(channels)} canali",
                        file=sys.stderr
                    )

                # Collegamento a una playlist W3U JSON
                else:

                    walk(
                        data,
                        gname,
                        follow,
                        depth + 1,
                        out,
                        hidden,
                        final_url or base_url
                    )

            except Exception as e:

                print(
                    f"[warn] gruppo '{gname}' "
                    f"- URL: {g.get('url')} "
                    f"- {e}",
                    file=sys.stderr
                )


# ---------------------------------------------------------------- personalizzazioni

FIELDS = (
    "name",
    "url",
    "group",
    "logo",
    "tvg_id",
    "referer",
    "user_agent"
)


def rule_matches(rule, ch):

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
        ch["orig_name"] = ch["name"]
        ch["orig_group"] = ch["group"]
        ch["hide"] = False

    # 1) Regole sui singoli canali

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
            print(
                f"[info] regola channels[{i}] non ha trovato canali: "
                f"{ov['channels'][i]}",
                file=sys.stderr
            )

    # 2) Rinomina gruppi

    rg = {
        k.casefold(): v
        for k, v in ov.get("rename_groups", {}).items()
    }

    for ch in channels:
        ch["group"] = rg.get(
            ch["group"].casefold(),
            ch["group"]
        )

    # 3) Gruppi nascosti

    hg = {
        g.strip().casefold()
        for g in ov.get("hide_groups", [])
    }

    channels = [
        c for c in channels
        if not c["hide"] and not is_hidden(c["group"], hg)
    ]

    # 4) Canali aggiunti manualmente

    for extra in ov.get("add", []):

        c = {k: "" for k in FIELDS}
        c.update({
            k: v
            for k, v in extra.items()
            if k in FIELDS
        })

        if c["url"]:
            channels.append(c)

    # 5) Ordine dei gruppi

    order = [
        g.casefold()
        for g in ov.get("group_order", [])
    ]

    if order:

        pos = lambda c: (
            order.index(c["group"].casefold())
            if c["group"].casefold() in order
            else len(order)
        )

        channels.sort(key=pos)

    return channels


# ---------------------------------------------------------------- scrittura M3U

def q(s):
    return str(s or "").replace('"', "'").replace("\n", " ").strip()


def to_m3u(channels, epg_url=""):

    head = "#EXTM3U" + (
        f' url-tvg="{q(epg_url)}"'
        if epg_url else ""
    )

    out = [head]

    for c in channels:

        attrs = []

        if c.get("tvg_id"):
            attrs.append(f'tvg-id="{q(c["tvg_id"])}"')

        if c.get("logo"):
            attrs.append(f'tvg-logo="{q(c["logo"])}"')

        if c.get("group"):
            attrs.append(f'group-title="{q(c["group"])}"')

        out.append(
            "#EXTINF:-1"
            + (" " + " ".join(attrs) if attrs else "")
            + ","
            + q(c["name"])
        )

        if c.get("referer"):
            out.append(
                f'#EXTVLCOPT:http-referrer={c["referer"]}'
            )

        if c.get("user_agent"):
            out.append(
                f'#EXTVLCOPT:http-user-agent={c["user_agent"]}'
            )

        out.append(c["url"])

    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- main

def main():

    argv = sys.argv[1:]

    follow = "--follow-links" in argv

    ov_path = None

    if "--overrides" in argv:

        i = argv.index("--overrides")

        if i + 1 >= len(argv):
            sys.exit("ERRORE: specificare il file dopo --overrides")

        ov_path = argv[i + 1]
        del argv[i:i + 2]

    argv = [
        a for a in argv
        if not a.startswith("--")
    ]

    if len(argv) != 2:
        sys.exit(__doc__)

    ov = {}

    if ov_path:

        try:

            with open(ov_path, encoding="utf-8-sig") as f:
                ov = load_json_text(f.read())

        except FileNotFoundError:

            print(
                f"[info] {ov_path} non trovato: "
                "nessuna personalizzazione",
                file=sys.stderr
            )

    hidden = {
        g.strip().casefold()
        for g in ov.get("hide_groups", [])
    }

    channels = []

    data, root_url, raw = load(argv[0])

    if data is None:
        sys.exit(
            "ERRORE: il file principale è M3U, "
            "ma è richiesta una playlist W3U JSON."
        )

    walk(
        data,
        "",
        follow,
        0,
        channels,
        hidden,
        root_url
    )

    total = len(channels)

    channels = apply_overrides(channels, ov)

    with open(
        argv[1],
        "w",
        encoding="utf-8",
        newline="\n"
    ) as f:

        f.write(
            to_m3u(
                channels,
                ov.get("epg_url", "")
            )
        )

    print(
        f"Canali nella W3U: {total} "
        f"- scritti in {argv[1]}: {len(channels)}"
    )


if __name__ == "__main__":
    main()
