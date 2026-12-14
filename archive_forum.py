"""Generate a local, guest-visible Game-IV forum archive from its backups."""
import argparse
from collections import Counter, defaultdict
from functools import lru_cache, partial
from hashlib import sha256
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from shutil import rmtree
from uuid import uuid4
from urllib.parse import quote, unquote, urlsplit
from zipfile import ZipFile

from archive_markup import Markup, legacy_destination, plain_html, privacy_text, timestamp
from archive_media import DIRECTORY, RecoveredMedia
from archive_search import SearchIndex, browser_script
from smf_dump import read_rows

FIELDS = {table: columns.split() for table, columns in {
    "settings": "variable value",
    "categories": "id_cat cat_order name",
    "boards": "id_board id_cat id_parent board_order member_groups id_profile name redirect",
    "permission_profiles": "id_profile",
    "permissions": "id_group permission add_deny",
    "board_permissions": "id_group id_profile permission add_deny",
    "topics": "id_topic id_board id_first_msg is_sticky approved",
    "messages": "id_msg id_topic id_board id_member subject poster_name poster_time body approved smileys_enabled",
    "smileys": "code filename description",
    "members": "id_member avatar",
    "attachments": "id_attach id_thumb id_msg id_member attachment_type id_folder filename file_hash size mime_type approved",
}.items()}
BACKUP_ROOT = "game-iv/public_html/"
THEME_IMAGES = ("mylogo.png", "main_block.png", "quote.png")
IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                    "image/x-ms-bmp": ".bmp", "image/bmp": ".bmp"}
MANIFEST = "archive-manifest.json"
SCHEMA = "game-iv-guest-archive-v1"


def guest_boards(boards, profiles, settings, maintenance):
    if settings.get("allow_guestAccess") != "1" or maintenance != 0:
        return set()
    return {key for key, row in boards.items()
            if "-1" in row["member_groups"].split(",")
            and row["id_profile"] in profiles and not row["redirect"]}


def guest_attachment_permission(permissions, profile, settings):
    decisions = [row["add_deny"] for row in permissions
                 if row["id_group"] == "-1" and row["permission"] == "view_attachments"
                 and row.get("id_profile", profile) == profile]
    return "1" in decisions and not (settings.get("permission_enable_deny") == "1" and "0" in decisions)


def backup_config(backup):
    # Read only these scalar assignments from Settings.php. It also contains credentials.
    raw = backup.read(BACKUP_ROOT + "Settings.php").decode("utf-8-sig")
    maintenance = re.search(r"(?m)^\s*\$maintenance\s*=\s*([012])\s*;", raw)
    url = re.search(r"(?m)^\s*\$boardurl\s*=\s*['\"](https?://[^'\"]+)['\"]\s*;", raw)
    if not maintenance or not url:
        raise ValueError("Could not verify the archive's SMF settings")
    host = urlsplit(url[1]).hostname
    if host not in {"game-iv.com", "www.game-iv.com"}:
        raise ValueError("Unexpected host in the Game-IV backup")
    return int(maintenance[1]), {"game-iv.com", "www.game-iv.com"}


def image_signature(data, extension):
    return {
        ".jpg": data.startswith(b"\xff\xd8\xff"),
        ".png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        ".gif": data.startswith((b"GIF87a", b"GIF89a")),
        ".bmp": data.startswith(b"BM"),
    }[extension]


def copy_theme_assets(backup, dest, settings, smileys):
    images = {f"theme/{name}": f"Themes/Game-IV/images/theme/{name}" for name in THEME_IMAGES}
    codes = {}
    if settings.get("smiley_enable") == "1":
        smiley_set = settings["smiley_sets_default"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", smiley_set):
            raise ValueError("Invalid default smiley set")
        for code, row in smileys.items():
            name = row["filename"]
            if not code or not re.fullmatch(r"[a-zA-Z0-9_.-]+\.(?:png|gif)", name):
                raise ValueError("Invalid smiley configuration")
            path = f"theme/smileys/{name}"
            images[path] = f"Smileys/{smiley_set}/{name}"
            codes[code] = (path, privacy_text(row["description"]))
    for path, source in images.items():
        try:
            data = backup.read(BACKUP_ROOT + source)
        except KeyError:
            raise ValueError(f"Missing theme image in the ZIP: {source}") from None
        if not image_signature(data, Path(path).suffix):
            raise ValueError(f"Invalid theme image in the ZIP: {source}")
        target = dest / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return list(images), codes


def copy_image(backup, directory, dest, row, topic, errors, mismatches):
    key = row["id_attach"]
    extension = IMAGE_EXTENSIONS.get(row["mime_type"])
    if not extension or row["id_folder"] != "1" or not re.fullmatch(r"[0-9a-f]{40}", row["file_hash"]):
        errors.append(f"{key}: unsupported image type or storage reference")
        return None
    member = f"{directory}{key}_{row['file_hash']}"
    try:
        if sum(info.filename == member for info in backup.infolist()) != 1:
            raise ValueError("missing or duplicate ZIP file")
        data = backup.read(member)
        if not image_signature(data, extension):
            raise ValueError("invalid image signature")
    except (KeyError, OSError, ValueError) as error:
        errors.append(f"{key}: {error}")
        return None
    if len(data) != int(row["size"]):
        mismatches.append({"id": key, "sql_bytes": int(row["size"]), "zip_bytes": len(data)})
    original = privacy_text(row["filename"])
    filename = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", original).rstrip(". ")
    if not filename.lower().endswith(extension):
        filename = (filename or "attachment") + extension
    relative = Path("assets") / key / filename
    target = dest / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": quote(relative.as_posix(), safe="/"), "topic": topic, "name": original}


def collect_avatars(rows, members, posts, settings, backup, dest):
    if settings.get("custom_avatar_enabled") != "1":
        return {}
    authors = {post["id_member"] for post in posts.values()}
    candidates = defaultdict(list)
    for row in rows.values():
        member = row["id_member"]
        if (member != "0" and member in authors and member in members
                and members[member]["avatar"] == "" and row["id_msg"] == "0"
                and row["approved"] == "1" and row["attachment_type"] == "1"):
            candidates[member].append(row)

    avatars = {}
    for member, entries in candidates.items():
        if len(entries) != 1:
            continue
        row = entries[0]
        extension = IMAGE_EXTENSIONS.get(row["mime_type"])
        name = row["filename"]
        if not extension or not re.fullmatch(r"[A-Za-z0-9_.-]+\.(?:png|gif|jpe?g|bmp)", name, re.I):
            continue
        try:
            data = backup.read(BACKUP_ROOT + "user_avatars/" + name)
        except KeyError:
            continue
        if not image_signature(data, extension):
            continue
        path = f"avatars/{sha256(data).hexdigest()[:24]}{extension}"
        target = dest / path
        target.parent.mkdir(exist_ok=True)
        if not target.exists():
            target.write_bytes(data)
        avatars[member] = path
    return avatars


def collect_assets(rows, posts, eligible_boards, board_rows, permissions, settings, backup, dest):
    assets, originals = {}, defaultdict(list)
    thumbnails, errors, mismatches = {}, [], []
    counts = Counter()
    directory = settings.get("attachmentUploadDir", "")
    if directory.rstrip("/").rsplit("/", 2)[-2:] != ["public_html", "attachments"]:
        raise ValueError("Unsupported Game-IV attachment directory configuration")
    directory = BACKUP_ROOT + "attachments/"
    for key, row in sorted(rows.items(), key=lambda pair: int(pair[0])):
        if row["attachment_type"] != "0" or row["id_msg"] == "0":
            continue
        post = posts.get(row["id_msg"])
        if not post:
            counts["outside selected posts"] += 1
            continue
        if (row["approved"] != "1" or row["id_member"] != "0"
                or settings.get("attachmentEnable") != "1" or post["id_board"] not in eligible_boards
                or not guest_attachment_permission(permissions, board_rows[post["id_board"]]["id_profile"], settings)):
            counts["not guest accessible"] += 1
            continue
        originals[row["id_msg"]].append(key)
        asset = copy_image(backup, directory, dest, row, post["id_topic"], errors, mismatches)
        if not asset:
            continue
        assets[key] = asset
        thumb_id = row["id_thumb"]
        if thumb_id == "0":
            continue
        thumb = rows.get(thumb_id)
        if (not thumb or thumb["attachment_type"] != "3" or thumb["approved"] != "1"
                or thumb["id_member"] != "0" or thumb["id_msg"] not in {"0", row["id_msg"]}):
            errors.append(f"{key}: thumbnail association unavailable")
            continue
        if thumb_id not in assets:
            image = copy_image(backup, directory, dest, thumb, post["id_topic"], errors, mismatches)
            if image:
                assets[thumb_id] = image
        if thumb_id in assets:
            thumbnails[key] = thumb_id
    return assets, originals, thumbnails, errors, mismatches, counts


def read_data(sql):
    data = {table: {} for table in FIELDS}
    keys = {
        "settings": ("variable",), "categories": ("id_cat",), "boards": ("id_board",),
        "permission_profiles": ("id_profile",), "permissions": ("id_group", "permission"),
        "board_permissions": ("id_group", "id_profile", "permission"), "topics": ("id_topic",),
        "messages": ("id_msg",), "attachments": ("id_attach",), "smileys": ("code",), "members": ("id_member",),
    }
    for table, row in read_rows(sql, FIELDS):
        columns = keys[table]
        key = row[columns[0]] if len(columns) == 1 else tuple(row[c] for c in columns)
        if key in data[table]:
            raise ValueError(f"Duplicate key in {table}")
        if len(columns) == 1 and columns[0].startswith("id_") and not re.fullmatch(r"[1-9]\d*", key):
            raise ValueError(f"Invalid numeric ID in {table}")
        data[table][key] = row
    return data


FRONTIER_GM_BOARD = "4"
FRONTIER_GM_PAGE = "frontier-the-void-2-gm-talk.html"
FRONTIER_GM_TITLE = "Frontier the Void 2.0 GM Talk"
FRONTIER_GM_BYLINE = 'Archive addition · <time datetime="2026-12-14">December 14, 2026</time>'


def write_page(dest, name, title, breadcrumb, body, scripts=()):
    script_tags = "".join(f'<script src="{script}" defer></script>' for script in scripts)
    script_policy = "script-src 'self' file:; " if scripts else ""
    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'self' file:; img-src 'self' file:; {script_policy}base-uri 'none'; form-action 'none'">
<title>{title} · Game-IV Forum</title>
<link rel="stylesheet" href="archive.css">
{script_tags}
</head>
<body>
<header class="masthead">
<a class="brand" href="index.html"><img src="theme/mylogo.png" alt="Game-IV Forum" width="200" height="100"></a>
</header>
<nav class="archive-nav" aria-label="Archive"><div><a href="index.html">Forum</a><a href="search.html">Search</a><a href="https://killerrin.github.io/Game-IV-Wikis/">Wiki</a></div><span>Read-only archive</span></nav>
<main>
{breadcrumb}
<h1>{title}</h1>
{body}
</main>
<footer class="archive-footer"><a href="https://github.com/killerrin/Game-IV-Forum">GitHub repository</a></footer>
</body>
</html>
"""
    (dest / name).write_text(document, encoding="utf-8")


def write_frontier_gm_thread(dest, breadcrumb, search, topic_paths, excerpts=()):
    source = Path(__file__).with_name("frontier-gm")
    (dest / source.name).mkdir()
    files = [f"{source.name}/{name}" for name in ("gm-map.png", "star-sector.txt", "star-sector.xml")]
    for path in files:
        (dest / path).write_bytes((source / Path(path).name).read_bytes())
    map_path, text_path, xml_path = files
    related = []
    for key, label in (("703", "Frontier the Void 2.0 OOC thread"), ("704", "Frontier the Void 2.0 game thread")):
        if key in topic_paths:
            related.append(f'<li><a href="{topic_paths[key][0]}">{label}</a></li>')
    related_html = '<h3>Related threads</h3><ul>' + "".join(related) + "</ul>" if related else ""
    body = f"""
<h3>GM Map</h3>
<p><a href="{map_path}"><img src="{map_path}" alt="Frontier the Void 2.0 GM map" width="2000" height="1084"></a></p>
<h3>Generated Sector</h3>
<ul>
<li><a href="{text_path}" download>Star Sector (plain text)</a></li>
<li><a href="{xml_path}" download>Star Sector (XML)</a></li>
</ul>
<h3>GM tools</h3>
<ul>
<li><a href="https://github.com/killerrin/Frontier-The-Void-GMTools">Frontier the Void GM Tools</a></li>
<li><a href="https://github.com/killerrin/Fotiv-Automator">Fotiv Automator</a></li>
</ul>
{related_html}"""
    search.add(FRONTIER_GM_PAGE + "#gm-materials", FRONTIER_GM_TITLE, "killerrin", "", body)
    article = f"""<article class="post" id="gm-materials">
<div class="poster"><strong>killerrin</strong></div>
<div class="post-content">
<header><h2>GM materials</h2><span>{FRONTIER_GM_BYLINE}</span></header>
<div class="post-body">{body}</div>
</div>
</article>"""
    if excerpts:
        article += '<h2>GM correspondence</h2><p>Game-related excerpts from private correspondence.</p>'
    for number, post in enumerate(excerpts, 1):
        anchor = f"gm-correspondence-{number}"
        author = plain_html(post["author"])
        title = plain_html(post["title"])
        paragraphs = "".join(f'<p>{plain_html(p).replace(chr(10), "<br>")}</p>'
                             for p in post["body"].split("\n\n"))
        search.add(FRONTIER_GM_PAGE + "#" + anchor, FRONTIER_GM_TITLE, post["author"], post["title"], paragraphs)
        article += f"""<article class="post" id="{anchor}">
<div class="poster"><strong>{author}</strong></div>
<div class="post-content">
<header><h2>{title}</h2><span>{timestamp(post["time"])} · <a href="#{anchor}">Post link</a></span></header>
<div class="post-body">{paragraphs}</div>
</div>
</article>"""
    write_page(dest, FRONTIER_GM_PAGE, FRONTIER_GM_TITLE, breadcrumb, article)
    return [FRONTIER_GM_PAGE, *files]


def page_links(pages, current, topic_id):
    if len(pages) < 2:
        return ""
    choices = sorted({0, len(pages) - 1} | set(range(max(0, current - 2), min(current + 3, len(pages)))))
    links = []
    for index in choices:
        if links and index > previous + 1:
            links.append(
                f'<details class="page-gap" data-topic="{topic_id}" data-first="{previous + 2}" data-last="{index}">'
                f'<summary aria-label="Pages {previous + 2} through {index}">…</summary>'
                '<div class="page-popup"><span class="gap-links"></span>'
                '<button type="button">Show next 5</button></div></details>')
        links.append(f'<span aria-current="page">{index + 1}</span>' if index == current
                     else f'<a href="{pages[index]}">{index + 1}</a>')
        previous = index
    jump = (f'<details class="page-jump"><summary>Go To</summary><div class="page-popup">'
            f'<form data-topic="{topic_id}"><label>Page <input name="page" type="number" '
            f'min="1" max="{len(pages)}" step="1" required></label><button type="submit">Go</button>'
            '</form></div></details>')
    return '<nav class="pages" aria-label="Topic pages">' + "".join(links) + jump + "</nav>"


def render_attachment(key, assets, thumbnails):
    entry = assets[key]
    label = escape(entry["name"])
    url = escape(entry["path"])
    preview = assets[thumbnails[key]]["path"] if key in thumbnails else entry["path"]
    return (f'<figure><a href="{url}"><img src="{escape(preview)}" alt="{label}" loading="lazy"></a>'
            f'<figcaption><a href="{url}" download="{label}">{label}</a></figcaption></figure>')


def topic_page_names(topic_id, size, page_size):
    return [f"topic-{topic_id}.html" if i == 0 else f"topic-{topic_id}-{i + 1}.html"
            for i in range((size + page_size - 1) // page_size)]


def generate(sql, backup, dest, selected, gm_excerpts=()):
    data = read_data(sql)
    settings = {key: row["value"] for key, row in data["settings"].items()}
    maintenance, hosts = backup_config(backup)
    boards = data["boards"]
    eligible = guest_boards(boards, set(data["permission_profiles"]), settings, maintenance)
    if not eligible or (selected and not set(selected) <= eligible):
        raise ValueError("The requested boards lack confirmed guest access")
    included = set(selected) if selected else eligible
    topics = {key: row for key, row in data["topics"].items()
              if row["id_board"] in included and row["approved"] == "1"}
    posts = {key: row for key, row in data["messages"].items()
             if row["id_topic"] in topics and row["approved"] == "1"
             and row["id_board"] == topics[row["id_topic"]]["id_board"]}
    by_topic = defaultdict(list)
    for post in sorted(posts.values(), key=lambda row: int(row["id_msg"])):
        by_topic[post["id_topic"]].append(post)
    topics = {key: row for key, row in topics.items() if row["id_first_msg"] in posts
              and posts[row["id_first_msg"]]["id_topic"] == key}
    posts = {key: row for key, row in posts.items() if row["id_topic"] in topics}
    page_size = int(settings.get("defaultMaxMessages", "25"))
    if not 1 <= page_size <= 1000:
        raise ValueError("Unsupported SMF page size")
    topic_paths = {key: topic_page_names(key, len(by_topic[key]), page_size) for key in topics}
    post_paths = {
        post["id_msg"]: (key, f'{topic_paths[key][i // page_size]}#msg{post["id_msg"]}')
        for key in topics for i, post in enumerate(by_topic[key])
    }
    permissions = [*data["permissions"].values(), *data["board_permissions"].values()]
    assets, originals, thumbnails, errors, mismatches, skipped_files = collect_assets(
        data["attachments"], posts, eligible, boards, permissions, settings, backup, dest)
    avatars = collect_avatars(data["attachments"], data["members"], posts, settings, backup, dest)
    search = SearchIndex(dest)
    theme_assets, smileys = copy_theme_assets(backup, dest, settings, data["smileys"])
    media = RecoveredMedia(Path(__file__).with_name(DIRECTORY))
    markup = Markup(hosts, included, topic_paths, post_paths, assets, page_size,
                    smileys=smileys, recover_image=media.get)
    board_urls = {}
    supplemental_files = []
    topic_lists = defaultdict(list)
    for key, topic in topics.items():
        topic_lists[topic["id_board"]].append(key)

    def board_item(key):
        label = plain_html(boards[key]["name"])
        count = len(topic_lists[key]) + (key == FRONTIER_GM_BOARD)
        return f'<li><a href="board-{key}.html">{label}</a><span>{count:,} topics</span></li>'

    top_crumb = '<nav class="crumb" aria-label="Breadcrumb"><a href="index.html">All boards</a></nav>'
    for board_id in sorted(included, key=lambda key: int(boards[key]["board_order"])):
        board = boards[board_id]
        board_name = plain_html(board["name"])
        search.start_board(board_id, privacy_text(board["name"]))
        board_urls[board_id] = f"board-{board_id}.html"
        subboards = [board_item(key) for key in sorted(included, key=int) if boards[key]["id_parent"] == board_id]
        children = '<h2>Subboards</h2><ul class="index-list">' + "".join(subboards) + "</ul>" if subboards else ""
        ordered = sorted(topic_lists[board_id], key=lambda key: (
            int(topics[key]["is_sticky"]), int(by_topic[key][-1]["id_msg"])), reverse=True)
        breadcrumb = (f'<nav class="crumb" aria-label="Breadcrumb"><a href="index.html">All boards</a>'
                      f' / <a href="{board_urls[board_id]}">{board_name}</a></nav>')
        rows = []
        if board_id == FRONTIER_GM_BOARD:
            supplemental_files = write_frontier_gm_thread(dest, breadcrumb, search, topic_paths, gm_excerpts)
            post_count = len(gm_excerpts) + 1
            post_label = "post" if post_count == 1 else "posts"
            rows.append(f'<li><div><a href="{FRONTIER_GM_PAGE}">{FRONTIER_GM_TITLE}</a>'
                        f'<small>killerrin · {FRONTIER_GM_BYLINE}</small></div><span>{post_count:,} {post_label}</span></li>')
        for key in ordered:
            first = posts[topics[key]["id_first_msg"]]
            topic_title = privacy_text(first["subject"]) or "Untitled topic"
            subject = escape(topic_title)
            count = len(by_topic[key])
            rows.append(f'<li><div><a href="{topic_paths[key][0]}">{subject}</a>'
                        f'<small>{plain_html(first["poster_name"])} · {timestamp(first["poster_time"])}</small>'
                        f'</div><span>{count:,} posts</span></li>')
            for index, page in enumerate(topic_paths[key]):
                articles = []
                for post in by_topic[key][index * page_size:(index + 1) * page_size]:
                    post_id = post["id_msg"]
                    keys = originals[post_id]
                    image_paths = [assets[att]["path"] if att in assets else None for att in keys]
                    body = markup.render(
                        post["body"], image_paths, smileys_enabled=post["smileys_enabled"] == "1")
                    author = privacy_text(post["poster_name"])
                    post_subject = privacy_text(post["subject"])
                    search.add(post_paths[post_id][1], topic_title, author, post_subject, body)
                    avatar = avatars.get(post["id_member"])
                    portrait = f'<img class="avatar" src="{avatar}" alt="" loading="lazy">' if avatar else ""
                    files = "".join(render_attachment(att, assets, thumbnails) for att in keys if att in assets)
                    attachments = f'<div class="attachments">{files}</div>' if files else ""
                    articles.append(
                        f'<article id="msg{post_id}" class="post"><div class="poster">'
                        f'<strong>{escape(author)}</strong>{portrait}</div><div class="post-content">'
                        f'<header><h2>{escape(post_subject)}</h2><span>{timestamp(post["poster_time"])}'
                        f' · <a href="#msg{post_id}">#{post_id}</a></span></header>'
                        f'<div class="post-body">{body}</div>{attachments}</div></article>')
                nav = page_links(topic_paths[key], index, key)
                scripts = ("archive-pagination.js",) if nav else ()
                related = (f'<p><a href="{FRONTIER_GM_PAGE}">{FRONTIER_GM_TITLE}</a></p>'
                           if board_id == FRONTIER_GM_BOARD and key in {"703", "704"} and index == 0 else "")
                write_page(dest, page, subject, breadcrumb, related + nav + "".join(articles) + nav, scripts)
        table = '<ul class="index-list">' + "".join(rows) + "</ul>" if rows else "<p>No archived topics.</p>"
        write_page(dest, board_urls[board_id], board_name, top_crumb, children + "<h2>Topics</h2>" + table)

    sections = []
    for category in sorted(data["categories"].values(), key=lambda row: int(row["cat_order"])):
        members = [key for key in board_urls if boards[key]["id_cat"] == category["id_cat"]]
        if members:
            sections.append(f'<section><h2>{plain_html(category["name"])}</h2><ul class="index-list">'
                            + "".join(board_item(key) for key in members) + "</ul></section>")
    write_page(dest, "index.html", "Forum archive", "", "".join(sections))
    search_files = search.finish()
    search_ui = """<form class="search-form">
<label>Search posts <input name="query" type="search" required></label>
<label>Board <select name="board"><option value="">All boards</option></select></label>
<button type="submit">Search</button>
</form>
<noscript>Search requires JavaScript in your browser.</noscript>
<p class="search-status" role="status"></p>
<ol class="search-results"></ol>
<button class="search-more" type="button" hidden>Show more results</button>"""
    write_page(dest, "search.html", "Search the forum", top_crumb, search_ui,
               ("archive-search.js", "search-data/boards.js"))
    browser_files = ["search.html", *search_files,
                     *(browser_script(dest, name) for name in ("archive-search.js", "archive-pagination.js"))]
    (dest / "archive.css").write_bytes(Path(__file__).with_name("archive.css").read_bytes())
    recovered_files = media.write_used(dest)
    manifest = {"schema": SCHEMA, "boards": board_urls, "topics": topic_paths,
                "recovered_files": recovered_files, "supplemental_files": supplemental_files,
                "posts": post_paths, "theme_assets": theme_assets, "browser_files": browser_files,
                "avatar_files": sorted(set(avatars.values())), "assets": {key: {field: value[field] for field in ("topic", "path")}
                                               for key, value in assets.items()}, "page_size": page_size}
    (dest / MANIFEST).write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")

    return {
        "source": {table: len(data[table]) for table in ("boards", "topics", "messages", "attachments")},
        "guest_visible_board_ids": sorted(eligible, key=int),
        "excluded_board_ids": sorted(set(boards) - eligible, key=int),
        "exported": {"boards": len(included), "topics": len(topics), "posts": len(posts),
                     "topic_pages": sum(map(len, topic_paths.values())),
                     "attachments": len(assets) - len(set(thumbnails.values())),
                     "thumbnails": len(set(thumbnails.values())), "quotes": markup.quotes, "smiley_codes": len(smileys),
                     "authors_with_avatars": len(avatars), "recovered_images": len(recovered_files),
                     "recovered_embeds": markup.recovered_embeds,
                     "supplemental_topics": int(bool(supplemental_files))},
        "excluded_post_attachments": dict(skipped_files),
        "attachment_errors": errors,
        "attachment_size_mismatches": mismatches,
        "unresolved_references": dict(markup.unresolved),
        "unrepresented_bbcode_formatting": dict(markup.unsupported),
    }


def output_files(manifest):
    return {"index.html", "archive.css", MANIFEST, *manifest.get("theme_assets", ()),
            *manifest.get("browser_files", ()), *manifest.get("avatar_files", ()),
            *manifest.get("recovered_files", ()), *manifest.get("supplemental_files", ()),
            *manifest["boards"].values(),
            *(name for names in manifest["topics"].values() for name in names),
            *(info["path"] for info in manifest["assets"].values())}


def check_replace(output, replace):
    if output.is_symlink() or getattr(output, "is_junction", lambda: False)():
        raise ValueError("Output cannot be a symlink or junction")
    if not output.exists():
        return
    if not replace or not output.is_dir():
        raise ValueError("Output exists. Use --replace for an archive produced by this generator.")
    existing = json.loads((output / MANIFEST).read_text(encoding="utf-8"))
    if existing.get("schema") != SCHEMA:
        raise ValueError("Existing output is not a recognized Game-IV archive")
    expected = {unquote(name) for name in output_files(existing)}
    expected_directories = {parent.as_posix() for name in expected
                            for parent in Path(name).parents if parent != Path(".")}
    for entry in output.rglob("*"):
        relative = entry.relative_to(output).as_posix()
        if (entry.is_symlink() or getattr(entry, "is_junction", lambda: False)()
                or relative not in (expected_directories if entry.is_dir() else expected)):
            raise ValueError("Output contains files or directories outside the archive manifest")


def publish(sql, archive, output, selected, replace, gm_excerpts=()):
    if output.is_symlink() or getattr(output, "is_junction", lambda: False)():
        raise ValueError("Output cannot be a symlink or junction")
    output = output.resolve()
    if output == Path(output.anchor) or any(output == p or output in p.parents
                                            for p in (sql.resolve(), archive.resolve(), Path(__file__).resolve())):
        raise ValueError("Choose a dedicated archive output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    lock = output.with_name(output.name + ".build-lock")
    with lock.open("x"):
        pass
    temporary = output.parent / (".game-iv-build-" + uuid4().hex)
    previous = temporary / "previous"
    try:
        check_replace(output, replace)
        temporary.mkdir()
        dest = temporary / "new"
        dest.mkdir()
        with ZipFile(archive) as backup:
            report = generate(sql, backup, dest, selected, gm_excerpts)
        if report["attachment_errors"]:
            raise ValueError(json.dumps(report, indent=2))
        check_replace(output, replace)
        if output.exists():
            output.rename(previous)
        try:
            dest.rename(output)
        except OSError:
            if previous.exists() and not output.exists():
                previous.rename(output)
            raise
        if previous.exists():
            rmtree(previous)
        return report
    finally:
        lock.unlink()
        if temporary.exists() and not previous.exists():
            rmtree(temporary)


def serve(output, port):
    manifest_path = output / MANIFEST

    @lru_cache(maxsize=1)
    def load_manifest(_version):
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("schema") != SCHEMA:
            raise ValueError("Expected a generated Game-IV archive")
        allowed = {"/" + name for name in output_files(manifest) - {MANIFEST}}
        return manifest, allowed

    def current_manifest():
        # A rebuild publishes a new directory and replaces the manifest atomically.
        stat = manifest_path.stat()
        return load_manifest((stat.st_ino, stat.st_mtime_ns, stat.st_size))

    current_manifest()

    class Handler(SimpleHTTPRequestHandler):
        def send_head(self):
            try:
                manifest, allowed = current_manifest()
            except (OSError, ValueError):
                self.send_error(503, "Archive temporarily unavailable")
                return None
            url = urlsplit(self.path)
            if url.path == "/index.php":
                target = legacy_destination(url.query, url.fragment, manifest["boards"], manifest["topics"],
                                            manifest["posts"], manifest["assets"], manifest["page_size"])
                if not target:
                    self.send_error(404, "Unavailable in this archive")
                    return None
                self.send_response(302)
                self.send_header("Location", "/" + target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if url.path == "/":
                self.path = "/index.html"
            elif url.path not in allowed:
                self.send_error(404)
                return None
            return super().send_head()

    with ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=output)) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Generate static HTML")
    build.add_argument("--sql", type=Path, required=True)
    build.add_argument("--zip", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--board", action="append", help="Export only this guest-visible board ID")
    build.add_argument("--replace", action="store_true", help="Replace a previously generated archive directory")
    build.add_argument("--gm-excerpts", type=Path, help="Include reviewed Frontier GM correspondence from a local JSON file")
    server = commands.add_parser("serve", help="Serve the archive on loopback with legacy SMF redirects")
    server.add_argument("--output", type=Path, required=True)
    server.add_argument("--port", type=int, default=8000)
    args = cli.parse_args()
    try:
        if args.command == "build":
            gm_excerpts = json.loads(args.gm_excerpts.read_text(encoding="utf-8")) if args.gm_excerpts else ()
            print(json.dumps(publish(args.sql, args.zip, args.output.absolute(), args.board, args.replace,
                                     gm_excerpts), indent=2))
        else:
            serve(args.output, args.port)
    except (OSError, ValueError) as error:
        cli.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
