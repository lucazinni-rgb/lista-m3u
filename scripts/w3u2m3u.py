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
"""

import json
import re
import sys
import time
import socket
import urllib.request
import urllib.error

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
