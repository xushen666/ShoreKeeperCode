const views = document.querySelectorAll("[data-view]");
const topics = [...document.querySelectorAll("[data-topic]")];
const topicIds = new Set(topics.map((topic) => topic.id));
const routeLinks = document.querySelectorAll("[data-route]");
const topicLinks = document.querySelectorAll("[data-topic-link]");
const menuButton = document.getElementById("menu-button");
const siteNav = document.getElementById("site-nav");
const themeButton = document.getElementById("theme-toggle");
const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");
const themeKey = "shorekeeper-prototype-theme";
const motionButton = document.getElementById("motion-button");
const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
const motionImages = [...document.querySelectorAll("[data-motion-src]")].map((image) => ({
  image,
  still: image.getAttribute("src"),
  animation: image.dataset.motionSrc,
}));
let motionPlaying = false;

function setTheme(theme) {
  const dark = theme === "dark";
  document.documentElement.dataset.theme = theme;
  themeButton.setAttribute("aria-pressed", String(dark));
  themeButton.title = dark ? "切换到浅色模式" : "切换到深色模式";
}

function applyPreferredTheme() {
  const savedTheme = localStorage.getItem(themeKey);
  if (savedTheme === "dark" || savedTheme === "light") {
    setTheme(savedTheme);
    return;
  }
  setTheme(systemTheme.matches ? "dark" : "light");
}

function setMotion(playing) {
  motionPlaying = playing;
  for (const { image, still, animation } of motionImages) {
    image.src = playing ? animation : still;
  }
  motionButton.textContent = playing ? "暂停动图" : "播放动图";
}

function setMenuOpen(open) {
  siteNav.toggleAttribute("data-open", open);
  menuButton.setAttribute("aria-expanded", String(open));
}

function setCurrent(link, current) {
  if (current) {
    link.setAttribute("aria-current", "page");
  } else {
    link.removeAttribute("aria-current");
  }
}

function renderRoute(moveFocus) {
  const fragment = window.location.hash.slice(1);
  const hasTopic = topicIds.has(fragment);
  const viewId = hasTopic || fragment === "docs"
    ? "docs"
    : fragment === "quickstart" ? "quickstart" : "home";
  const topicId = hasTopic ? fragment : "docs-index";

  for (const view of views) {
    view.hidden = view.id !== viewId;
  }
  for (const topic of topics) {
    topic.hidden = topic.id !== topicId;
  }
  for (const link of routeLinks) {
    setCurrent(link, link.dataset.route === viewId);
  }
  for (const link of topicLinks) {
    const linkTopic = link.hash === "#docs" ? "docs-index" : link.hash.slice(1);
    setCurrent(link, viewId === "docs" && linkTopic === topicId);
  }

  const content = document.getElementById(viewId === "docs" ? topicId : viewId);
  const heading = content.querySelector("[data-page-title]");
  document.title = viewId === "home" ? "ShoreKeeperCode" : `${heading.textContent.trim()} · ShoreKeeperCode`;

  setMenuOpen(false);
  if (moveFocus) {
    heading.focus({ preventScroll: true });
    window.scrollTo({ top: 0, left: 0, behavior: "instant" });
  }
}

menuButton.addEventListener("click", () => {
  setMenuOpen(!siteNav.hasAttribute("data-open"));
});

themeButton.addEventListener("click", () => {
  const selectedTheme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  localStorage.setItem(themeKey, selectedTheme);
  setTheme(selectedTheme);
});

systemTheme.addEventListener("change", applyPreferredTheme);

motionButton.addEventListener("click", () => setMotion(!motionPlaying));
reducedMotion.addEventListener("change", (event) => setMotion(!event.matches));

document.addEventListener("click", (event) => {
  if (event.target.closest("#site-nav a, [data-route]") && siteNav.hasAttribute("data-open")) {
    setMenuOpen(false);
    menuButton.focus();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && siteNav.hasAttribute("data-open")) {
    setMenuOpen(false);
    menuButton.focus();
  }
});

document.getElementById("skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  document.getElementById("main").focus();
});

for (const button of document.querySelectorAll("[data-copy]")) {
  const command = document.getElementById(button.dataset.copy);
  const status = button.parentElement.querySelector("[data-copy-status]");

  button.addEventListener("click", async () => {
    status.textContent = "";
    try {
      await navigator.clipboard.writeText(command.textContent.trim());
    } catch {
      status.textContent = "复制失败，请选中命令后复制。";
      return;
    }
    status.textContent = "已复制";
  });
}

window.addEventListener("hashchange", () => renderRoute(true));
applyPreferredTheme();
setMotion(!reducedMotion.matches);
renderRoute(false);
