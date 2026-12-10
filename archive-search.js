"use strict";

const form = document.querySelector(".search-form");
const statusBox = document.querySelector(".search-status");
const results = document.querySelector(".search-results");
const moreResults = document.querySelector(".search-more");
const pageSize = 50;
let boards = new Map();
let receiveRows;
let matches = [];
let displayed = 0;

function registerArchiveBoards(entries) {
  boards = new Map(entries);
  for (const [id, board] of boards) {
    form.elements.board.add(new Option(board.name, id));
  }
}

function registerArchiveSearch(rows) {
  receiveRows(rows);
}

function loadRows(path) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    let rows;
    receiveRows = (value) => { rows = value; };
    function finish() {
      script.remove();
      receiveRows = undefined;
      if (rows) {
        resolve(rows);
      } else {
        reject(new Error("Search data could not be loaded"));
      }
    }
    script.onload = finish;
    script.onerror = finish;
    script.src = path;
    document.head.append(script);
  });
}

function normalize(value) {
  return value.normalize("NFKC").toLowerCase();
}

function snippet(text, term) {
  const position = normalize(text).indexOf(term);
  const start = Math.max(0, position - 70);
  const end = Math.min(text.length, start + 210);
  return (start ? "…" : "") + text.slice(start, end).trim() + (end < text.length ? "…" : "");
}

function showMatches() {
  const next = Math.min(displayed + pageSize, matches.length);
  const batch = document.createDocumentFragment();
  for (; displayed < next; displayed += 1) {
    const [path, title, author, excerpt] = matches[displayed];
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = path;
    link.textContent = title;
    const byline = document.createElement("small");
    byline.textContent = author;
    item.append(link, byline);
    if (excerpt) {
      const text = document.createElement("p");
      text.textContent = excerpt;
      item.append(text);
    }
    batch.append(item);
  }
  results.append(batch);
  moreResults.hidden = displayed >= matches.length;
  statusBox.textContent = matches.length
    ? "Showing " + displayed.toLocaleString() + " of " + matches.length.toLocaleString() + " matching posts."
    : "No matching posts.";
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const terms = normalize(form.elements.query.value).trim().split(/\s+/).filter(Boolean);
  if (!terms.length) {
    statusBox.textContent = "Enter words to search.";
    return;
  }
  const button = form.querySelector("button");
  button.disabled = true;
  results.replaceChildren();
  moreResults.hidden = true;
  matches = [];
  displayed = 0;
  statusBox.textContent = "Searching the archive…";
  let focused = [];
  try {
    if (!boards.size) {
      throw new Error("Search board list could not be loaded");
    }
    const selected = form.elements.board.value;
    const searchBoards = selected ? [boards.get(selected)] : boards.values();
    for (const board of searchBoards) {
      for (const path of board.files) {
        const rows = await loadRows(path);
        for (const [url, title, author, subject, body] of rows) {
          const labels = normalize(title + " " + author + " " + subject);
          const searchable = normalize(body) + " " + labels;
          if (terms.every((term) => searchable.includes(term))) {
            const result = [url, subject || title, author, snippet(body, terms[0])];
            if (terms.every((term) => labels.includes(term))) {
              focused.push(result);
            } else {
              matches.push(result);
            }
          }
        }
      }
    }
    matches = focused.concat(matches);
    showMatches();
  } catch (error) {
    statusBox.textContent = "Some archive search files could not be loaded.";
  } finally {
    button.disabled = false;
  }
});

moreResults.addEventListener("click", showMatches);
