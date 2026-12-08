"""Extract v2ray config URIs from a Telegram channel preview page.

Channels publish configs in <code> tags, in <pre> blocks or as plain message
text, so the whole visible text is scanned instead of only <code> tags.
Shared by config.py and check_sources.py so both count the same things.
"""
import re

from bs4 import BeautifulSoup

CONFIG_RE = re.compile(r"(?:vless|vmess|ss|trojan)://[^\s<>\"']+", re.IGNORECASE)
TRAILING_JUNK = ".,)"


def extract_configs(html):
    """Return unique, fragment-free config URIs in page order."""
    soup = BeautifulSoup(html, "html.parser")
    configs = []
    seen = set()
    for text in soup.stripped_strings:
        for match in CONFIG_RE.findall(text):
            uri = match.rstrip(TRAILING_JUNK).split("#")[0]
            scheme, separator, body = uri.partition("://")
            if not separator or not body or uri in seen:
                continue
            seen.add(uri)
            configs.append(uri)
    return configs
