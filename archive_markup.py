"""Render the backed-up forum's BBCode into inert HTML."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
from html import escape, unescape
from ipaddress import ip_address
import re
from urllib.parse import unquote, urlsplit

from archive_media import dropbox_image_key

EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_{|}~-]+@(?:[\w-]+\.)+[\w-]+", re.I)
IP = re.compile(r"(?<![\w.])(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-f:.]*:[0-9a-f:.]*:[0-9a-f:.]*)(?!\w|\.\d)", re.I)
URL = re.compile(r"(?:https?://|www\.|(?<![\w/])(?:\./|/)?index\.php\?)[^\s<>\"'\[\]]+", re.I)
TOKEN = re.compile(r"\[(/?)([a-z]+|\*)([^\]\r\n]*)\]", re.I)
BREAK = re.compile(r"<br\s*/?>|\r\n|\r|\n", re.I)
SIMPLE = dict(b="strong", i="em", u="u", s="s", sub="sub", sup="sup", li="li",
              blockquote="blockquote", tt="code")
MEDIA = {"img", "flash", "youtube", "soundcloud", "video"}
TAGS = set(SIMPLE) | MEDIA | {
    "quote", "url", "iurl", "email", "attach", "br", "hr", "spoiler", "code",
    "list", "*", "center", "left", "right", "float", "color", "size", "font",
    "glow", "shadow", "nobbc",
}
MISSING = '<span class="unavailable">Unavailable in this archive</span>'


def remove_ip(match):
    value = match[0]
    if value == "::" and match.string[match.end():match.end() + 1] == ")":
        return value
    try:
        ip_address(value.rstrip("."))
    except ValueError:
        return value
    return "[IP address removed]" + ("." if value.endswith(".") else "")


def privacy_text(value):
    return IP.sub(remove_ip, EMAIL.sub("[email removed]", unescape(value or "")))


def plain_html(value):
    return escape(privacy_text(value))


def timestamp(value):
    dt = datetime.fromtimestamp(int(value), timezone.utc)
    return f'<time datetime="{dt.isoformat()}">{dt:%Y-%m-%d %H:%M:%S} UTC</time>'


def parameters(query):
    result = defaultdict(list)
    for part in re.split(r"[&;]", query):
        key, sep, value = part.partition("=")
        if sep:
            result[unquote(key).lower()].append(unquote(value))
    return {key: vals[0] for key, vals in result.items() if len(vals) == 1}


def legacy_destination(query, fragment, boards, topics, posts, assets, page_size):
    """Resolve only routes backed by the exported objects."""
    params = parameters(query)
    topic_value = params.get("topic", "")
    topic = re.fullmatch(r"(\d+)(?:\.(msg\d+|\d+|new))?", topic_value)
    topic_id = topic[1] if topic else ""
    action = params.get("action", "").lower()
    if action == "dlattach":
        asset = assets.get(params.get("attach", ""))
        if not asset or (topic_value and topic_id != asset["topic"]):
            return None
        return asset["path"]
    if action and action != "findpost":
        return None
    message = re.fullmatch(r"msg(\d+)", fragment) if fragment else None
    if not message and topic and topic[2]:
        message = re.fullmatch(r"msg(\d+)", topic[2])
    post_id = message[1] if message else params.get("msg", params.get("p"))
    if post_id:
        post = posts.get(post_id)
        return post[1] if post and (not topic_value or post[0] == topic_id) else None
    if topic:
        pages = topics.get(topic_id)
        if not pages:
            return None
        page = int(topic[2]) // page_size if topic[2] and topic[2].isdigit() else 0
        return pages[page] if page < len(pages) else None
    board = re.fullmatch(r"(\d+)(?:\.\d+)?", params.get("board", ""))
    if board:
        return f"board-{board[1]}.html" if board[1] in boards else None
    return "index.html" if not query and not fragment else None


class Markup:
    def __init__(self, hosts, boards, topics, posts, assets, page_size=25, *, smileys=None, recover_image=None):
        self.hosts = hosts
        self.routes = (boards, topics, posts, assets, page_size)
        self.unresolved = Counter()
        self.unsupported = Counter()
        self.quotes = 0
        self.recover_image = recover_image or {}.get
        self.recovered_embeds = 0
        self.smileys = smileys or {}
        self.smiley_pattern = None
        if self.smileys:
            codes = sorted(self.smileys, key=len, reverse=True)
            variants = "|".join(re.escape(code) for code in codes)
            # Match the punctuation and whitespace boundaries used by SMF.
            self.smiley_pattern = re.compile(r"(?:^|(?<=[>:?.\s\[\]()*\\;]))(" + variants + r")(?![^\W_])")

    def text_with_smileys(self, raw, enabled):
        clean = privacy_text(raw)
        if not enabled or self.smiley_pattern is None:
            return escape(clean)
        parts = []
        start = 0
        for match in self.smiley_pattern.finditer(clean):
            path, description = self.smileys[match[0]]
            parts.append(escape(clean[start:match.start()]))
            parts.append(f'<img class="smiley" src="{escape(path)}" alt="{escape(match[0])}" title="{escape(description)}">')
            start = match.end()
        parts.append(escape(clean[start:]))
        return "".join(parts)

    def resolve(self, raw, record=True):
        def unavailable(reason):
            if record:
                self.unresolved[reason] += 1
            return None

        value = unescape(raw).strip()
        if re.match(r"^(topic|board|msg|action)=", value, re.I):
            value = "index.php?" + value
        elif value.lower().startswith("www."):
            value = "https://" + value
        elif value.startswith("//"):
            value = "https:" + value
        try:
            url = urlsplit(value)
            host = url.hostname
        except ValueError:
            return unavailable("invalid URL")
        if (url.scheme in ("", "http", "https") and (not host or host in self.hosts)
                and url.path.rstrip("/") in ("", "index.php", "./index.php", "/index.php")):
            destination = legacy_destination(url.query, url.fragment, *self.routes)
            if not destination:
                return unavailable("legacy target unavailable")
            return destination
        if host in self.hosts or not host:
            return unavailable("forum asset or unsupported local path")
        if (url.scheme not in ("https", "http") or url.username or url.password
                or re.search(r"[\x00-\x20\x7f\\]", value)
                or privacy_text(unquote(value)) != unescape(unquote(value))):
            return unavailable("contact or unsupported URL")
        return value

    def link(self, raw, label=None):
        image = self.recover_image(dropbox_image_key(raw))
        if image:
            return f'<a href="{escape(image.path)}">{plain_html(label or image.label)}</a>'
        href = self.resolve(raw)
        if href is None:
            if label and unescape(label).strip() != unescape(raw).strip():
                return f"{plain_html(label)} <small>({MISSING})</small>"
            return MISSING
        if not href.startswith(("https://", "http://")) and (label is None or unescape(label).strip() == unescape(raw).strip()):
            label = "Archived forum link"
        return f'<a href="{escape(href, quote=True)}">{plain_html(raw if label is None else label)}</a>'

    def text(self, raw, autolink=True, smileys_enabled=True):
        parts = BREAK.split(raw)
        result = []
        for part in parts:
            if not autolink:
                result.append(plain_html(part))
                continue
            start = 0
            output = []
            for match in URL.finditer(part):
                value = match[0].rstrip(".,!?:)")
                output.extend((self.text_with_smileys(part[start:match.start()], smileys_enabled), self.link(value),
                               plain_html(match[0][len(value):])))
                start = match.end()
            output.append(self.text_with_smileys(part[start:], smileys_enabled))
            result.append("".join(output))
        return "<br>\n".join(result)

    def render(self, raw, inline_assets=(), *, smileys_enabled=True):
        tokens = list(TOKEN.finditer(raw))
        closing = {}
        opened = defaultdict(list)
        for i, token in enumerate(tokens):
            slash, name, _ = token.groups()
            name = name.lower()
            if slash and opened[name]:
                closing[opened[name].pop()] = i
            elif not slash and name in TAGS - {"hr", "br", "attach", "*"}:
                opened[name].append(i)

        def fragment(first, last, start, stop, depth=0):
            if depth >= 80:
                self.unsupported["excessive BBCode nesting"] += 1
                return MISSING
            parts = []
            i = first
            while i < last:
                token = tokens[i]
                parts.append(self.text(raw[start:token.start()], smileys_enabled=smileys_enabled))
                start = token.end()
                slash, name, args = token.groups()
                name = name.lower()
                arg = args.strip().removeprefix("=").strip().strip('"')
                end = closing.get(i)
                if slash or name not in TAGS:
                    parts.append(plain_html(token[0]))
                elif name in {"br", "hr"}:
                    parts.append(f"<{name}>")
                elif name == "*":
                    parts.append("<br>• ")
                elif name == "attach":
                    number = int(arg) if re.fullmatch(r"\d{1,6}", arg) else 0
                    if 0 < number <= len(inline_assets):
                        asset = inline_assets[number - 1]
                        parts.append(f'<img src="{escape(asset)}" loading="lazy" alt="Attached image">' if asset else MISSING)
                    else:
                        self.unresolved["inline attachment unavailable"] += 1
                        parts.append(MISSING)
                elif end is None or end >= last:
                    if name in {"quote", "email"}:
                        parts.append(MISSING)
                        self.unresolved[f"unclosed {name}"] += 1
                        return "".join(parts)
                    parts.append(plain_html(token[0]))
                else:
                    end_token = tokens[end]
                    inner = raw[start:end_token.start()]
                    if name == "quote":
                        parts.append(self.quote(args, lambda: fragment(i + 1, end, start, end_token.start(), depth + 1)))
                    elif name == "email":
                        parts.append("[email removed]")
                    elif name in {"url", "iurl"}:
                        parts.append(self.link(arg or inner.strip(), inner if arg else None))
                    elif name == "img" and (image := self.recover_image(dropbox_image_key(inner))):
                        self.recovered_embeds += 1
                        parts.append(
                            f'<a class="recovered-image" href="{escape(image.path)}">'
                            f'<img src="{escape(image.path)}" alt="{plain_html(image.label)}" '
                            f'width="{image.width}" height="{image.height}" loading="lazy" decoding="async"></a>')
                    elif name in MEDIA:
                        # Keep other historical media as links.
                        parts.append(self.link(inner.strip(), "Linked image" if name == "img" else "Linked media"))
                    elif name in {"code", "nobbc"}:
                        tag = "pre" if name == "code" else "span"
                        parts.append(f"<{tag}>{self.text(inner, autolink=False)}</{tag}>")
                    else:
                        body = fragment(i + 1, end, start, end_token.start(), depth + 1)
                        if name == "spoiler":
                            parts.append(f"<details><summary>{plain_html(arg or 'Spoiler')}</summary>{body}</details>")
                        elif name in {"center", "left", "right"}:
                            parts.append(f'<div class="align-{name}">{body}</div>')
                        elif name == "list":
                            parts.append(f"<div class=\"bb-list\">{body}</div>")
                        elif name in SIMPLE:
                            tag = SIMPLE[name]
                            parts.append(f"<{tag}>{body}</{tag}>")
                        else:
                            self.unsupported[name] += 1
                            parts.append(body)
                    i = end
                    start = end_token.end()
                i += 1
            parts.append(self.text(raw[start:stop], smileys_enabled=smileys_enabled))
            return "".join(parts)

        return fragment(0, len(tokens), 0, len(raw))

    def quote(self, args, body):
        self.quotes += 1
        source = re.search(r"(?:^|\s)link=(?P<link>.+?)(?=\s+date=\d+\s*$|$)", args, re.I)
        author = re.search(r"(?:^|\s)author=(.+?)(?=\s+link=|\s+date=|$)", args, re.I)
        date = re.search(r"(?:^|\s)date=(\d{1,10})\s*$", args)
        label = "Quote"
        if source:
            href = self.resolve(source["link"].strip('"'), record=False)
            if not href or not re.fullmatch(r"topic-\d+(?:-\d+)?\.html(?:#msg\d+)?", href):
                self.unresolved["quote source unavailable"] += 1
                return '<blockquote><div class="quote-source">Quoted post unavailable</div></blockquote>'
        if author:
            label = "Quote from " + plain_html(author[1].strip('"'))
        elif args.strip().startswith("="):
            label = "Quote from " + plain_html(args.strip()[1:].strip('"'))
        if source:
            label = f'<a href="{escape(href, quote=True)}">{label}</a>'
        if date:
            label += " · " + timestamp(date[1])
        return f'<blockquote><div class="quote-source">{label}</div>{body()}</blockquote>'
