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
    pending_group = group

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
                "group": attrs.get("group-title") or pending_group or group,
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
            pending_group = line[len("#EXTGRP:"):].strip() or group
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
