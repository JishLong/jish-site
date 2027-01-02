// Shared behavior for craft.jish.site: navigation, admin session, and API helpers.
(function () {
  const SECTIONS = [
    { href: "/", label: "Home", key: "home" },
    { href: "/status/", label: "Status", key: "status" },
    { href: "/backups/", label: "Backups", key: "backups" },
    { href: "/info/", label: "Server Info", key: "info" },
    { href: "/map/", label: "Map", key: "map" },
    { href: "/players/", label: "Players", key: "players" },
  ];

  const page = document.body.dataset.page || "";

  async function api(path, options = {}) {
    const res = await fetch("/api" + path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    let data = {};
    try { data = await res.json(); } catch (_) {}
    return { ok: res.ok, status: res.status, data };
  }

  function buildNav(admin) {
    const header = document.querySelector("header.topbar");
    if (!header) return;
    const links = SECTIONS.map(s =>
      `<a href="${s.href}" class="${s.key === page ? "active" : ""}">${s.label}</a>`
    ).join("");
    header.innerHTML = `
      <div class="inner">
        <a class="brand" href="/">PETECRAFT</a>
        <nav id="site-nav">${links}</nav>
        <button id="auth-btn" type="button"></button>
        <button class="menu-btn" type="button" aria-expanded="false" aria-controls="site-nav">Menu</button>
      </div>`;
    const menu = header.querySelector(".menu-btn");
    menu.addEventListener("click", () => {
      const open = header.classList.toggle("open");
      menu.setAttribute("aria-expanded", String(open));
      menu.textContent = open ? "Close" : "Menu";
    });
    const btn = document.getElementById("auth-btn");
    btn.textContent = admin ? "Log out" : "Admin log in";
    btn.addEventListener("click", async () => {
      if (admin) {
        await api("/logout", { method: "POST" });
        location.reload();
      } else {
        location.href = "/login/";
      }
    });
  }

  async function init() {
    const session = await api("/session");
    const admin = !!(session.ok && session.data.admin);
    document.body.classList.toggle("is-admin", admin);
    buildNav(admin);
    window.SITE = { admin, api };
    document.dispatchEvent(new CustomEvent("site:ready", { detail: { admin } }));
  }

  window.addEventListener("DOMContentLoaded", init);
})();
