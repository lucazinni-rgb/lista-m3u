#!/usr/bin/env python3
"""
Converte playlist W3U (JSON/Wiseplay) in M3U estesa.

Supporta:
- W3U JSON con commenti e virgole finali
- link W3U e M3U remoti, anche relativi
- URL con spazi e caratteri speciali
- retry solo per errori potenzialmente temporanei
- esclusione dei gruppi configurati in overrides.json
- personalizzazioni, aggiunte e ordinamento dei canali

Uso:
  python scripts/w3u2m3u.py <input.w3u | URL> <output.m3u>
      [--overrides overrides.json] [--follow-links]
      [--max-output-mb 90]

La conversione rimuove solo i duplicati identici (nome + URL + gruppo).
Per sicurezza, l'output non viene sostituito se supera il limite dimensionale.
"""

import json
import re
import sys
import time
import socket
import urllib.request
import urllib.error
import os
import tempfile

from urllib.parse import (
    urlsplit, urlunsplit, urljoin, quote, parse_qsl, urlencode
)

MAX_DEPTH = 5
MAX_RETRIES = 3
TIMEOUT = 30
RETRY_HTTP_STATUS = {429, 500, 502, 503, 504}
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


def is_transient_network_error(exc):
    """True solo per errori di rete che possono risolversi con un nuovo tentativo."""
    if isinstance(exc, socket.gaierror):
        # EAI_NONAME / EAI_NODATA: nome inesistente o senza record.
        # EAI_AGAIN: errore DNS temporaneo.
        return getattr(exc, "errno", None) == getattr(socket, "EAI_AGAIN", -3)

    if isinstance(exc, (TimeoutError, ConnectionResetError, ConnectionAbortedError)):
        return True

    if isinstance(exc, OSError):
        return exc.errno in {
            101,  # Network is unreachable
            103,  # Software caused connection abort
            104,  # Connection reset by peer
            110,  # Connection timed out
            111,  # Connection refused (può essere temporaneo, ma non sempre)
        }

    return False


def network_error_reason(exc):
    """Estrae la causa reale degli errori urllib."""
    if isinstance(exc, urllib.error.URLError):
        return exc.reason
    return exc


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
    Restituisce (tipo, contenuto, URL finale).
    tipo è 'json' oppure 'm3u'.
    """
    if re.match(r"^https?://", str(source), re.IGNORECASE) or base_url:
        url = normalize_url(source, base_url)
        last_error = None

        for attempt in range(MAX_RETRIES):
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

                kind, content = classify_content(raw, final_url)
                return kind, content, final_url

            except urllib.error.HTTPError as exc:
                detail = exc.read(250).decode("utf-8", errors="replace")
                if exc.code in RETRY_HTTP_STATUS and attempt < MAX_RETRIES - 1:
                    wait = 2 ** attempt
                    print(
                        f"[retry] HTTP {exc.code}; nuovo tentativo tra {wait}s: "
                        f"{safe_url(url)}",
                        file=sys.stderr,
                    )
                    time.sleep(wait)
                    continue

                raise RuntimeError(
                    f"HTTP {exc.code} su {safe_url(url)}; "
                    f"risposta: {detail[:180]!r}"
                ) from exc

            except (urllib.error.URLError, socket.gaierror, OSError, TimeoutError) as exc:
                reason = network_error_reason(exc)
                last_error = reason

                # Un hostname inesistente/non registrato non migliora riprovando.
                if isinstance(reason, socket.gaierror):
                    if getattr(reason, "errno", None) != getattr(socket, "EAI_AGAIN", -3):
                        raise RuntimeError(
                            f"Errore DNS permanente per {safe_url(url)}: {reason}"
                        ) from exc

                if not is_transient_network_error(reason):
                    raise RuntimeError(
                        f"Errore di rete non ritentabile per {safe_url(url)}: {reason}"
                    ) from exc

                if attempt < MAX_RETRIES - 1:
                    wait = 2 ** attempt
                    print(
                        f"[retry] {reason}; nuovo tentativo tra {wait}s: "
                        f"{safe_url(url)}",
                        file=sys.stderr,
                    )
                    time.sleep(wait)
                    continue

        raise RuntimeError(
            f"Download fallito dopo {MAX_RETRIES} tentativi: "
            f"{safe_url(url)}: {last_error}"
        )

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

def is_hidden(group, hidden):
    group_cf = group.casefold()
    return any(
        group_cf == item or group_cf.startswith(item + " / ")
        for item in hidden
    )


def walk(node, group, follow, depth, out, hidden=frozenset(), base_url=None):
    for station in node.get("stations", []) or []:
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

        if is_hidden(group_name, hidden):
            continue

        if subgroup.get("stations") or subgroup.get("groups"):
            walk(
                subgroup, group_name, follow, depth, out,
                hidden, base_url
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
                    hidden, final_url or base_url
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


def apply_overrides(channels, overrides):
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
        item.strip().casefold()
        for item in overrides.get("hide_groups", [])
    }

    channels = [
        channel for channel in channels
        if not channel["hide"] and not is_hidden(channel["group"], hidden_groups)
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


# ---------------------------------------------------------------- controlli output

def deduplicate_channels(channels):
    """Elimina solo doppioni identici nello stesso gruppo.

    Lo stesso URL in gruppi diversi viene mantenuto: può essere una scelta
    intenzionale della playlist sorgente e non va persa la classificazione.
    """
    seen = set()
    result = []
    removed = 0
    for channel in channels:
        key = (
            str(channel.get("url") or "").strip(),
            str(channel.get("group") or "").strip().casefold(),
            str(channel.get("name") or "").strip().casefold(),
        )
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        result.append(channel)
    return result, removed


def write_m3u_atomic(path, channels, epg_url="", max_bytes=90 * 1024 * 1024):
    """Scrive in streaming su file temporaneo e sostituisce l'output solo se valido."""
    destination = os.path.abspath(path)
    directory = os.path.dirname(destination) or "."
    fd, temporary = tempfile.mkstemp(prefix=".m3u-", suffix=".tmp", dir=directory)
    size = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            def emit(line):
                nonlocal size
                encoded_size = len((line + "\n").encode("utf-8"))
                size += encoded_size
                if size > max_bytes:
                    raise RuntimeError(
                        f"M3U oltre il limite di sicurezza ({size / 1024 / 1024:.2f} MB; "
                        f"limite {max_bytes / 1024 / 1024:.0f} MB). "
                        "Output precedente preservato."
                    )
                file.write(line + "\n")

            header = "#EXTM3U" + (f' url-tvg="{q(epg_url)}"' if epg_url else "")
            emit(header)
            for channel in channels:
                attrs = []
                if channel.get("tvg_id"):
                    attrs.append(f'tvg-id="{q(channel["tvg_id"])}"')
                if channel.get("logo"):
                    attrs.append(f'tvg-logo="{q(channel["logo"])}"')
                if channel.get("group"):
                    attrs.append(f'group-title="{q(channel["group"])}"')
                emit(
                    "#EXTINF:-1"
                    + (" " + " ".join(attrs) if attrs else "")
                    + "," + q(channel.get("name"))
                )
                if channel.get("referer"):
                    emit(f'#EXTVLCOPT:http-referrer={channel["referer"]}')
                if channel.get("user_agent"):
                    emit(f'#EXTVLCOPT:http-user-agent={channel["user_agent"]}')
                emit(str(channel.get("url") or ""))

        os.replace(temporary, destination)
        return size
    except Exception:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- main

def main():
    argv = sys.argv[1:]
    follow = "--follow-links" in argv
    argv = [arg for arg in argv if arg != "--follow-links"]

    overrides_path = None
    max_output_mb = 90
    if "--max-output-mb" in argv:
        index = argv.index("--max-output-mb")
        if index + 1 >= len(argv):
            sys.exit("ERRORE: specificare i MB dopo --max-output-mb")
        try:
            max_output_mb = float(argv[index + 1])
            if max_output_mb <= 0:
                raise ValueError
        except ValueError:
            sys.exit("ERRORE: --max-output-mb richiede un numero maggiore di zero")
        del argv[index:index + 2]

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
        item.strip().casefold()
        for item in overrides.get("hide_groups", [])
    }

    kind, root_content, root_url = load(argv[0])
    if kind != "json":
        sys.exit("ERRORE: la playlist principale deve essere una W3U in formato JSON.")

    channels = []
    walk(
        root_content, "", follow, 0, channels,
        hidden, root_url
    )

    total_before_overrides = len(channels)
    channels = apply_overrides(channels, overrides)
    before_deduplication = len(channels)
    channels, duplicates_removed = deduplicate_channels(channels)

    output_size = write_m3u_atomic(
        argv[1], channels, overrides.get("epg_url", ""),
        max_bytes=int(max_output_mb * 1024 * 1024),
    )

    print("")
    print("RIEPILOGO CONVERSIONE")
    print(f"Canali recuperati prima degli overrides: {total_before_overrides}")
    print(f"Canali dopo gli overrides: {before_deduplication}")
    print(f"Doppioni identici rimossi (stesso nome, URL e gruppo): {duplicates_removed}")
    print(f"Canali scritti in {argv[1]}: {len(channels)}")
    print(f"Dimensione M3U: {output_size / 1024 / 1024:.2f} MB")
    print(f"Limite output configurato: {max_output_mb:g} MB")
    print("Nota: i gruppi non scaricabili sono elencati nei messaggi [warn].")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"ERRORE: {exc}")
