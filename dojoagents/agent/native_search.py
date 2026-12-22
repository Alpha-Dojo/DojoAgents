"""Shared boundaries for provider-hosted search. Never dispatch hosted calls locally."""

from urllib.parse import urlsplit


def search_tools(tools, metadata):
    enabled = (metadata or {}).get("_dojo_search_enabled", True)
    if type(enabled) is not bool:
        raise ValueError("Invalid search policy")
    return enabled, [t for t in tools if t["name"] != "web_search"]


def citation(url, title, span=None):
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None:
            return None
    except ValueError:
        return None
    item = {"url": url, "title": title if isinstance(title, str) else ""}
    if span:
        item.update(start=span[0], end=span[1])
    return item


def google_search_result(candidate, parts):
    grounding = candidate.get("groundingMetadata") or {}
    chunks = grounding.get("groundingChunks") or []
    offsets = {}
    length = 0
    for i, part in enumerate(parts):
        if isinstance(part.get("text"), str) and not part.get("thought"):
            offsets[i] = (length, part["text"])
            length += len(part["text"])
    links = []
    used = set()

    def add(index, span=None):
        if type(index) is not int or not 0 <= index < len(chunks):
            return
        web = chunks[index].get("web") or {}
        link = citation(web.get("uri"), web.get("title"), span)
        if link and link not in links:
            links.append(link)
        used.add(index)

    for support in grounding.get("groundingSupports") or []:
        segment = support.get("segment") or {}
        prefix, text = offsets.get(segment.get("partIndex", 0), (0, ""))
        raw = text.encode()
        start, end = segment.get("startIndex", 0), segment.get("endIndex")
        span = None
        if type(start) is int and type(end) is int and 0 <= start < end <= len(raw):
            try:
                if not segment.get("text") or segment["text"] == raw[start:end].decode():
                    span = (prefix + len(raw[:start].decode()), prefix + len(raw[:end].decode()))
            except UnicodeDecodeError:
                span = None
        for index in support.get("groundingChunkIndices") or []:
            add(index, span)
    for index in range(len(chunks)):
        if index not in used:
            add(index)
    observed = bool(chunks or grounding.get("webSearchQueries") or any("toolCall" in p or "toolResponse" in p for p in parts))
    result = {"provider": "gemini_search", "enabled": True, "observed": observed, "citations": links}
    suggestions = (grounding.get("searchEntryPoint") or {}).get("renderedContent")
    if isinstance(suggestions, str) and suggestions:
        result["search_suggestions"] = suggestions
    return result
