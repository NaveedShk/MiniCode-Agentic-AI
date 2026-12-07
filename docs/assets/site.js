// MiniCode documentation site: theme toggle, table-of-contents highlight, Q&A search
(function () {
  const root = document.documentElement;
  const saved = localStorage.getItem("mc-docs-theme");
  if (saved ? saved === "dark" : matchMedia("(prefers-color-scheme: dark)").matches) root.classList.add("dark");

  document.addEventListener("DOMContentLoaded", () => {
    const btn = document.getElementById("themeBtn");
    const label = () => { if (btn) btn.textContent = root.classList.contains("dark") ? "Light theme" : "Dark theme"; };
    label();
    if (btn) btn.onclick = () => {
      root.classList.toggle("dark");
      localStorage.setItem("mc-docs-theme", root.classList.contains("dark") ? "dark" : "light");
      label();
    };

    // highlight the section being read in the table of contents
    const links = [...document.querySelectorAll(".toc a[href^='#']")];
    const targets = links.map(a => document.querySelector(a.getAttribute("href"))).filter(Boolean);
    if (targets.length) {
      const onScroll = () => {
        let current = targets[0];
        for (const t of targets) if (t.getBoundingClientRect().top < 120) current = t;
        links.forEach(a => a.classList.toggle("on", a.getAttribute("href") === "#" + current.id));
      };
      addEventListener("scroll", onScroll, { passive: true });
      onScroll();
    }

    // Q&A: live search + expand / collapse all
    const box = document.getElementById("qaSearch");
    const items = [...document.querySelectorAll("details.qa")];
    const count = document.getElementById("qaCount");
    const update = () => {
      const q = (box ? box.value : "").trim().toLowerCase();
      let shown = 0;
      items.forEach(d => {
        const hit = !q || d.textContent.toLowerCase().includes(q);
        d.classList.toggle("hidden", !hit);
        if (hit) shown++;
        if (q && hit) d.open = true;
      });
      document.querySelectorAll(".qa-group").forEach(g => {
        g.classList.toggle("hidden", !g.querySelector("details.qa:not(.hidden)"));
      });
      if (count) count.textContent = q ? `${shown} of ${items.length} questions` : `${items.length} questions`;
    };
    if (box) box.addEventListener("input", update);
    const openAll = document.getElementById("qaOpen"), closeAll = document.getElementById("qaClose");
    if (openAll) openAll.onclick = () => items.forEach(d => { if (!d.classList.contains("hidden")) d.open = true; });
    if (closeAll) closeAll.onclick = () => items.forEach(d => (d.open = false));
    update();
  });
})();
