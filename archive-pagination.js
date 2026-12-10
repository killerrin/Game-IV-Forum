"use strict";

function topicPage(topic, page) {
  return page === 1 ? "topic-" + topic + ".html" : "topic-" + topic + "-" + page + ".html";
}

for (const gap of document.querySelectorAll(".page-gap")) {
  const links = gap.querySelector(".gap-links");
  const more = gap.querySelector("button");
  const last = Number(gap.dataset.last);
  let next = Number(gap.dataset.first);

  function showPages() {
    const end = Math.min(next + 4, last);
    for (; next <= end; next += 1) {
      const link = document.createElement("a");
      link.href = topicPage(gap.dataset.topic, next);
      link.textContent = String(next);
      links.append(link);
    }
    more.hidden = next > last;
  }

  gap.addEventListener("toggle", () => {
    if (gap.open && !links.children.length) {
      showPages();
    }
  });
  more.addEventListener("click", showPages);
}

for (const form of document.querySelectorAll(".page-jump form")) {
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const page = form.elements.page;
    if (form.reportValidity() && Number.isInteger(page.valueAsNumber)) {
      window.location.assign(topicPage(form.dataset.topic, page.valueAsNumber));
    }
  });
  form.closest("details").addEventListener("toggle", (event) => {
    if (event.target.open) {
      form.elements.page.focus();
    }
  });
}
