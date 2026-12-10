"""Build a browser-readable search index from the exported post bodies."""
from html.parser import HTMLParser
import json
from pathlib import Path

ROWS_PER_FILE = 2500


class PostText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.quote_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "blockquote":
            self.quote_depth += 1
        elif not self.quote_depth and tag in {"br", "hr", "div", "pre", "li", "summary"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.quote_depth = max(self.quote_depth - 1, 0)
            if not self.quote_depth:
                self.parts.append(" ")
        elif not self.quote_depth and tag in {"div", "pre", "li", "summary"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.quote_depth:
            self.parts.append(data)


def searchable_text(html):
    parser = PostText()
    parser.feed(html)
    parser.close()
    return " ".join("".join(parser.parts).split())


class SearchIndex:
    def __init__(self, output):
        self.output = output
        (output / "search-data").mkdir()
        self.boards = {}
        self.rows = []
        self.files = []

    def start_board(self, key, name):
        self.flush()
        self.board = key
        self.boards[key] = {"name": name, "files": []}

    def add(self, path, title, author, subject, body):
        extra_subject = subject if subject not in {"", title, "Re: " + title} else ""
        self.rows.append((path, title, author, extra_subject, searchable_text(body)))
        if len(self.rows) >= ROWS_PER_FILE:
            self.flush()

    def flush(self):
        if not self.rows:
            return
        files = self.boards[self.board]["files"]
        path = f"search-data/board-{self.board}-{len(files) + 1}.js"
        self.write_script(path, "registerArchiveSearch", self.rows)
        files.append(path)
        self.rows.clear()

    def write_script(self, path, callback, data):
        value = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
        (self.output / path).write_text(f"{callback}({value});\n", encoding="utf-8")
        self.files.append(path)

    def finish(self):
        self.flush()
        self.write_script("search-data/boards.js", "registerArchiveBoards", list(self.boards.items()))
        return self.files


def browser_script(output, name):
    (output / name).write_bytes(Path(__file__).with_name(name).read_bytes())
    return name
