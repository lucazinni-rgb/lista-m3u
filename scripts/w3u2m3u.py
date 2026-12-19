#!/usr/bin/env python3
"""
Converte playlist W3U (JSON/Wiseplay) in M3U estesa.

Supporta:
- W3U JSON con commenti e virgole finali
- link W3U e M3U remoti, anche relativi
- URL con spazi e caratteri speciali
- un solo tentativo HTTP per ogni URL remoto, con cache dei risultati
- esclusione dei gruppi configurati in overrides.json
- personalizzazioni, aggiunte e ordinamento dei canali

Uso:
  python scripts/w3u2m3u.py <input.w3u | URL> <output.m3u>
      [--overrides overrides.json] [--follow-links]
"""

import json
import re
import sys
import time
import socket
import os
import urllib.request
import urllib.error

from urllib.parse import (
    urlsplit, urlunsplit, urljoin, quote, parse_qsl, urlencode
)

MAX_DEPTH = 5
TIMEOUT = 30
REMOTE_CACHE = {}  # URL remota -> risultato oppure errore del primo tentativo
REMOTE_CONSIDERED = set()  # URL già incontrate: non vengono elaborate una seconda volta
SENSITIVE_QUERY_KEYS = {
    "username", "user", "password", "pass", "token",
    "access_token", "api_key", "apikey"
}


# ---------------------------------------------------------------- URL e diagnostica

def normalize_url(url, base_url=None):
    """Risolve URL relativi e codifica gli spazi senza ricodificare i %."""
    url = str(url).strip()
    if base_url:
        url = urljoin(base_url, url)

    parts = urlsplit(url)
    path = quote(parts.path, safe="/:@%+~!$&'()*,-._;=")
    query = quote(parts.query, safe="/?:@&=+$,#;%-._~!()*'")
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def safe_url(url):
    """Oscura credenziali e token presenti nella query prima di scrivere nei log."""
    try:
        parts = urlsplit(str(url))
        query = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.casefold() in SENSITIVE_QUERY_KEYS:
                value = "***"
            query.append((key, value))
        return urlunsplit((
            parts.scheme, parts.netloc, parts.path,
            urlencode(query), parts.fragment
        ))
    except Exception:
        return "<URL non disponibile>"


# ---------------------------------------------------------------- lettura JSON

def strip_comments(raw):
    """Rimuove // e /* */ fuori dalle stringhe JSON."""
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


# ---------------------------------------------------------------- download e classificazione contenuto

def classify_content(raw, source):
    """Restituisce ('json', oggetto) oppure ('m3u', testo)."""
    content = raw.lstrip("\ufeff \t\r\n")

    if not content:
        raise ValueError(f"Risposta vuota da {safe_url(source)}")

    if content.startswith("<"):
        raise ValueError(
            f"Il server ha restituito HTML anziché W3U/M3U: "
            f"{safe_url(source)}; risposta: {content[:180]!r}"
        )

    # Le playlist M3U possono iniziare con #EXTM3U oppure direttamente #EXTINF.
    if content.upper().startswith("#EXTM3U") or content.upper().startswith("#EXTINF"):
        return "m3u", raw

    try:
        data = load_json_text(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Risposta né JSON né M3U da {safe_url(source)}; "
            f"errore JSON: {exc}; contenuto: {content[:180]!r}"
        ) from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"La W3U non contiene un oggetto JSON: {safe_url(source)}"
        )

    return "json", data


def load(source, base_url=None):
    """
    Carica una risorsa locale o remota.
    Per ogni URL remoto effettua un solo tentativo HTTP per tutta la
    conversione: anche se richiamato da più gruppi, riutilizza il risultato
    oppure restituisce lo stesso errore senza contattare nuovamente il server.
    Restituisce (tipo, contenuto, URL finale).
    """
    if re.match(r"^https?://", str(source), re.IGNORECASE) or base_url:
        url = normalize_url(source, base_url)
        REMOTE_CONSIDERED.add(url)

        if url in REMOTE_CACHE:
            cached = REMOTE_CACHE[url]
            if isinstance(cached, Exception):
                raise RuntimeError(str(cached))
            return cached

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; W3U-to-M3U/1.0)",
                "Accept": "application/json, audio/x-mpegurl, "
                          "application/vnd.apple.mpegurl, text/plain, */*",
                "Connection": "close",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                raw = response.read().decode("utf-8-sig", errors="replace")
                final_url = response.geturl()
            REMOTE_CONSIDERED.add(normalize_url(final_url))

            kind, content = classify_content(raw, final_url)
            result = (kind, content, final_url)
            REMOTE_CACHE[url] = result
            print(f"[info] fonte remota scaricata (1 tentativo): {safe_url(url)}", file=sys.stderr)
            return result

        except urllib.error.HTTPError as exc:
            detail = exc.read(250).decode("utf-8", errors="replace")
            error = RuntimeError(
                f"HTTP {exc.code} su {safe_url(url)}; risposta: {detail[:180]!r}"
            )
            REMOTE_CACHE[url] = error
            raise error from exc

        except (urllib.error.URLError, socket.gaierror, OSError, TimeoutError, ValueError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            error = RuntimeError(
                f"Fonte non disponibile dopo l'unico tentativo per {safe_url(url)}: {reason}"
            )
            REMOTE_CACHE[url] = error
            raise error from exc

    with open(source, encoding="utf-8-sig") as file:
        raw = file.read()

    kind, content = classify_content(raw, source)
    return kind, content, None


# ---------------------------------------------------------------- lettura M3U remota

def parse_m3u(raw, group, base_url):
    """Converte le voci di una M3U remota in canali interni."""
    channels = []
    current = None
    pending_referer = ""
    pending_user_agent = ""
    # Gruppo dichiarato dalla playlist M3U remota, distinto dal contenitore W3U.
    pending_group = ""

    def qualify_group(local_group):
        """Mantiene il contenitore W3U come prefisso del gruppo M3U."""
        local_group = (local_group or "").strip()
        parent_group = (group or "").strip()

        if not local_group:
            return parent_group
        if not parent_group:
            return local_group

        local_cf = local_group.casefold()
        parent_cf = parent_group.casefold()
        if local_cf == parent_cf or local_cf.startswith(parent_cf + " / "):
            return local_group
        return f"{parent_group} / {local_group}"

    for original_line in raw.splitlines():
        line = original_line.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            metadata, separator, display_name = line.partition(",")
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', metadata))
            current = {
                "name": attrs.get("tvg-name") or display_name.strip() or "Senza nome",
                "url": "",
                "group": qualify_group(attrs.get("group-title") or pending_group),
                "logo": attrs.get("tvg-logo", ""),
                "tvg_id": attrs.get("tvg-id", ""),
                "referer": "",
                "user_agent": "",
            }
            pending_referer = ""
            pending_user_agent = ""
            continue

        if line.startswith("#EXTVLCOPT:"):
            option = line[len("#EXTVLCOPT:"):]
            key, _, value = option.partition("=")
            if key == "http-referrer":
                pending_referer = value
            elif key == "http-user-agent":
                pending_user_agent = value
            continue

        if line.startswith("#EXTGRP:"):
            pending_group = line[len("#EXTGRP:"):].strip()
            continue

        if line.startswith("#"):
            continue

        if current:
            current["url"] = normalize_url(line, base_url)
            current["referer"] = pending_referer
            current["user_agent"] = pending_user_agent
            channels.append(current)
            current = None
            pending_referer = ""
            pending_user_agent = ""

    return channels


# ---------------------------------------------------------------- W3U -> lista canali

def normalize_group_path(path):
    """Normalizza percorsi configurati con '/' o ' / ' come separatore."""
    return " / ".join(
        part.strip()
        for part in str(path or "").replace("\\", "/").split("/")
        if part.strip()
    ).casefold()


def is_included(group, included):
    """True se il gruppo è un percorso incluso o un suo discendente."""
    group_cf = normalize_group_path(group)
    return any(
        group_cf == item or group_cf.startswith(item + " / ")
        for item in included
    )


def has_included_descendant(group, included):
    """True se il gruppo è antenato di almeno un percorso incluso."""
    group_cf = normalize_group_path(group)
    return any(item.startswith(group_cf + " / ") for item in included)


def is_hidden(group, hidden, included=frozenset()):
    """
    Un gruppo nascosto resta attraversabile se contiene un percorso incluso.
    I suoi canali diretti restano comunque esclusi: viene incluso solo il
    percorso indicato in include_groups e i suoi discendenti.
    """
    group_cf = normalize_group_path(group)
    hidden_match = any(
        group_cf == item or group_cf.startswith(item + " / ")
        for item in hidden
    )
    return (
        hidden_match
        and not is_included(group, included)
        and not has_included_descendant(group, included)
    )


def channels_are_hidden(group, hidden, included=frozenset()):
    """Decide se escludere i canali diretti di un gruppo."""
    group_cf = normalize_group_path(group)
    hidden_match = any(
        group_cf == item or group_cf.startswith(item + " / ")
        for item in hidden
    )
    return hidden_match and not is_included(group, included)


def walk(
    node, group, follow, depth, out,
    hidden=frozenset(), base_url=None, included=frozenset()
):
    stations = node.get("stations", []) or []
    if channels_are_hidden(group, hidden, included):
        stations = []

    for station in stations:
        if not station.get("url"):
            continue

        out.append({
            "name": str(station.get("name") or "Senza nome").strip(),
            "url": normalize_url(station["url"], base_url),
            "group": group,
            "logo": station.get("image") or "",
            "tvg_id": station.get("tvg_id") or station.get("tvg-id") or "",
            "referer": station.get("referer") or "",
            "user_agent": station.get("userAgent") or station.get("user-agent") or "",
        })

    for subgroup in node.get("groups", []) or []:
        group_name = " / ".join(
            part for part in (
                group,
                str(subgroup.get("name") or "").strip()
            ) if part
        )

        if is_hidden(group_name, hidden, included):
            continue

        if subgroup.get("stations") or subgroup.get("groups"):
            walk(
                subgroup, group_name, follow, depth, out,
                hidden, base_url, included
            )
            continue

        if not (follow and subgroup.get("url")):
            continue

        if depth >= MAX_DEPTH:
            print(
                f"[warn] profondità massima raggiunta: {group_name}",
                file=sys.stderr,
            )
            continue

        source_url = normalize_url(subgroup["url"], base_url)
        if source_url in REMOTE_CONSIDERED:
            print(
                f"[info] fonte già considerata: {safe_url(source_url)} "
                f"(gruppo '{group_name}' ignorato)",
                file=sys.stderr,
            )
            continue

        # Segna la fonte prima del download: anche in caso di errore, timeout,
        # risposta non valida o redirect non verrà rivalutata in un altro ramo.
        REMOTE_CONSIDERED.add(source_url)

        try:
            # Elaborazione transazionale: i canali del gruppo vengono aggiunti
            # alla playlist finale solo dopo aver scaricato e interpretato
            # correttamente la risorsa remota. Se il download fallisce, il
            # gruppo resta completamente escluso dalla M3U.
            kind, content, final_url = load(subgroup["url"], base_url)
            group_channels = []

            if kind == "m3u":
                group_channels = parse_m3u(
                    content, group_name, final_url or base_url
                )
                print(
                    f"[info] M3U remota: {group_name} - "
                    f"{len(group_channels)} canali",
                    file=sys.stderr,
                )
            else:
                walk(
                    content, group_name, follow, depth + 1, group_channels,
                    hidden, final_url or base_url, included
                )

            # Commit del gruppo: nessuna voce significa nessun gruppo in M3U.
            if group_channels:
                out.extend(group_channels)
            else:
                print(
                    f"[info] gruppo '{group_name}' senza canali: escluso dalla M3U",
                    file=sys.stderr,
                )

        except Exception as exc:
            # Non aggiunge nulla a 'out': il gruppo remoto non comparirà in M3U.
            print(
                f"[warn] gruppo '{group_name}' non scaricato: {exc}",
                file=sys.stderr,
            )


# ---------------------------------------------------------------- personalizzazioni

FIELDS = ("name", "url", "group", "logo", "tvg_id", "referer", "user_agent")


def rule_matches(rule, channel):
    conditions = 0

    if "match" in rule:
        conditions += 1
        if channel["orig_name"].casefold() != str(rule["match"]).casefold():
            return False

    if "match_contains" in rule:
        conditions += 1
        if str(rule["match_contains"]).casefold() not in channel["orig_name"].casefold():
            return False

    if "match_regex" in rule:
        conditions += 1
        if not re.search(rule["match_regex"], channel["orig_name"]):
            return False

    if "match_group" in rule:
        conditions += 1
        if channel["orig_group"].casefold() != str(rule["match_group"]).casefold():
            return False

    if "match_url" in rule:
        conditions += 1
        if str(rule["match_url"]) not in channel["url"]:
            return False

    return conditions > 0


def apply_overrides(channels, overrides, included=frozenset()):
    for channel in channels:
        channel["orig_name"] = channel["name"]
        channel["orig_group"] = channel["group"]
        channel["hide"] = False

    rules = overrides.get("channels", [])
    used = [0] * len(rules)

    for channel in channels:
        for index, rule in enumerate(rules):
            if rule_matches(rule, channel):
                used[index] += 1
                for field in FIELDS + ("hide",):
                    if field in rule:
                        channel[field] = rule[field]

    for index, count in enumerate(used):
        if count == 0:
            print(
                f"[info] regola channels[{index}] non ha trovato canali: "
                f"{rules[index]}",
                file=sys.stderr,
            )

    rename_groups = {
        key.casefold(): value
        for key, value in overrides.get("rename_groups", {}).items()
    }

    for channel in channels:
        channel["group"] = rename_groups.get(
            channel["group"].casefold(), channel["group"]
        )

    hidden_groups = {
        normalize_group_path(item)
        for item in overrides.get("hide_groups", [])
    }

    channels = [
        channel for channel in channels
        if not channel["hide"]
        and not is_hidden(channel["group"], hidden_groups, included)
    ]

    for extra in overrides.get("add", []):
        channel = {field: "" for field in FIELDS}
        channel.update({
            key: value for key, value in extra.items()
            if key in FIELDS
        })
        if channel["url"]:
            channels.append(channel)

    order = [item.casefold() for item in overrides.get("group_order", [])]
    if order:
        def position(channel):
            group = channel["group"].casefold()
            return order.index(group) if group in order else len(order)
        channels.sort(key=position)

    return channels


# ---------------------------------------------------------------- scrittura M3U

def q(value):
    return str(value or "").replace('"', "'").replace("\n", " ").strip()


def to_m3u(channels, epg_url=""):
    header = "#EXTM3U" + (f' url-tvg="{q(epg_url)}"' if epg_url else "")
    output = [header]

    for channel in channels:
        attrs = []

        if channel.get("tvg_id"):
            attrs.append(f'tvg-id="{q(channel["tvg_id"])}"')
        if channel.get("logo"):
            attrs.append(f'tvg-logo="{q(channel["logo"])}"')
        if channel.get("group"):
            attrs.append(f'group-title="{q(channel["group"])}"')

        output.append(
            "#EXTINF:-1"
            + (" " + " ".join(attrs) if attrs else "")
            + ","
            + q(channel["name"])
        )

        if channel.get("referer"):
            output.append(f'#EXTVLCOPT:http-referrer={channel["referer"]}')
        if channel.get("user_agent"):
            output.append(f'#EXTVLCOPT:http-user-agent={channel["user_agent"]}')

        output.append(channel["url"])

    return "\n".join(output) + "\n"


# ---------------------------------------------------------------- main

def main():
    argv = sys.argv[1:]
    follow = "--follow-links" in argv
    argv = [arg for arg in argv if arg != "--follow-links"]

    overrides_path = None
    if "--overrides" in argv:
        index = argv.index("--overrides")
        if index + 1 >= len(argv):
            sys.exit("ERRORE: specificare il file dopo --overrides")
        overrides_path = argv[index + 1]
        del argv[index:index + 2]

    if len(argv) != 2:
        sys.exit(__doc__)

    overrides = {}
    if overrides_path:
        try:
            with open(overrides_path, encoding="utf-8-sig") as file:
                overrides = load_json_text(file.read())
        except FileNotFoundError:
            print(
                f"[info] {overrides_path} non trovato: nessuna personalizzazione",
                file=sys.stderr,
            )

    hidden = {
        normalize_group_path(item)
        for item in overrides.get("hide_groups", [])
    }
    included = {
        normalize_group_path(item)
        for item in overrides.get("include_groups", [])
    }

    kind, root_content, root_url = load(argv[0])
    if kind != "json":
        sys.exit("ERRORE: la playlist principale deve essere una W3U in formato JSON.")

    # Elabora separatamente ogni gruppo di primo livello (root), mantenendo
    # un'unica cache globale: ogni URL remota viene considerata una sola volta
    # nell'intera esecuzione, anche se compare in root differenti.
    root_groups = root_content.get("groups", []) or []
    root_channels = {}
    root_names = []

    if root_groups:
        for index, root_node in enumerate(root_groups, start=1):
            root_name = str(root_node.get("name") or f"ROOT_{index}").strip()
            if not root_name:
                root_name = f"ROOT_{index}"

            # Un root nascosto va escluso prima di walk(): non deve essere
            # elaborato né comparire tra i file M3U da generare.
            if is_hidden(root_name, hidden, included):
                print(
                    f"[info] root '{root_name}' presente in hide_groups: "
                    "ignorato (nessun file generato)"
                )
                continue

            root_names.append(root_name)
            current_channels = []
            walk(
                {"groups": [root_node]}, "", follow, 0, current_channels,
                hidden, root_url, included
            )
            for channel in current_channels:
                channel["_root"] = root_name
            root_channels[root_name] = current_channels
    else:
        # Compatibilità con W3U che non organizzano i contenuti in gruppi root.
        root_name = "ROOT"
        root_names.append(root_name)
        current_channels = []
        walk(
            root_content, "", follow, 0, current_channels,
            hidden, root_url, included
        )
        for channel in current_channels:
            channel["_root"] = root_name
        root_channels[root_name] = current_channels

    all_channels = [
        channel
        for root_name in root_names
        for channel in root_channels.get(root_name, [])
    ]
    total_before_overrides = len(all_channels)

    # Applica le regole una sola volta sull'insieme completo, così gli
    # overrides non vengono ripetuti. Le voci aggiunte manualmente (add)
    # vengono assegnate al primo root.
    all_channels = apply_overrides(all_channels, overrides, included)
    first_root = root_names[0] if root_names else "ROOT"
    for channel in all_channels:
        channel.setdefault("_root", first_root)

    # Ricostruisce i file separati dopo rename/hide/order e dopo gli overrides.
    split_channels = {name: [] for name in root_names}
    for channel in all_channels:
        root_name = channel.get("_root", first_root)
        split_channels.setdefault(root_name, []).append(channel)

    output_dir = os.path.dirname(os.path.abspath(argv[1]))
    epg_url = overrides.get("epg_url", "")
    written = 0
    used_filenames = set()

    for root_name in root_names:
        # Nomi adatti a file Windows/Linux; conserva maiuscole e spazi.
        filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", root_name).strip(" .")
        filename = filename or "ROOT"
        candidate = f"{filename}.m3u"
        if candidate.casefold() in used_filenames:
            candidate = f"{filename}_{root_names.index(root_name) + 1}.m3u"
        used_filenames.add(candidate.casefold())
        output_path = os.path.join(output_dir, candidate)
        root_list = split_channels.get(root_name, [])
        if not root_list:
            print(
                f"[info] root '{root_name}' senza canali: "
                "nessun file M3U generato"
            )
            continue

        with open(output_path, "w", encoding="utf-8", newline="\n") as file:
            file.write(to_m3u(root_list, epg_url))
        print(f"File creato: {output_path} ({len(root_list)} canali)")
        written += len(root_list)

    # Il file aggregato (normalmente z.m3u) non deve essere generato.
    # Se esiste da una precedente esecuzione o è presente nel checkout,
    # lo rimuove per evitare che venga pubblicato accidentalmente.
    aggregate_path = os.path.abspath(argv[1])
    if os.path.isfile(aggregate_path):
        os.remove(aggregate_path)
        print(f"[info] file aggregato rimosso: {aggregate_path}")

    print("")
    print("RIEPILOGO CONVERSIONE")
    print(f"Root elaborati: {len(root_names)}")
    print(f"Canali recuperati prima degli overrides: {total_before_overrides}")
    print(f"Canali scritti nei file per root: {written}")
    print("File M3U aggregato: non generato")
    print("Nota: i gruppi non scaricabili sono elencati nei messaggi [warn].")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"ERRORE: {exc}")
