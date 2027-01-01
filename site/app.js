(() => {
  "use strict";

  // Theme: follow the system until the visitor picks the other one.
  const meta = document.querySelector('meta[name="color-scheme"]');
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  const apply = (value) => {
    meta.content = value === "light" || value === "dark" ? value : "light dark";
  };

  document.getElementById("theme-toggle").addEventListener("click", () => {
    const system = systemDark.matches ? "dark" : "light";
    const current = meta.content === "light dark" ? system : meta.content;
    const next = current === "dark" ? "light" : "dark";
    apply(next === system ? null : next);
    try {
      if (next === system) localStorage.removeItem("color-scheme");
      else localStorage.setItem("color-scheme", next);
    } catch {}
  });
  window.addEventListener("storage", (event) => {
    if (event.key === "color-scheme") apply(event.newValue);
  });

  // Copy buttons
  for (const button of document.querySelectorAll("[data-copy]")) {
    let timer;
    const label = button.getAttribute("aria-label");
    button.addEventListener("click", async () => {
      let message = "Copied";
      try {
        await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent);
      } catch {
        message = "Failed";
      }
      button.textContent = message;
      button.setAttribute("aria-label", message);
      clearTimeout(timer);
      timer = setTimeout(() => {
        button.textContent = "Copy";
        button.setAttribute("aria-label", label);
      }, 2000);
    });
  }

  // Routing demo. The ranking mirrors select_best_agent() in
  // src/session_bridge/quota.py for these example numbers.
  const agents = [
    { name: "Claude Code", left: 52, resets: 240 },
    { name: "Codex CLI", left: 64, resets: 100 },
    { name: "Antigravity", left: 88, resets: 180 },
    { name: "Gemini CLI", left: null, resets: null },
  ]; // in the default priority order
  const reasons = {
    most_headroom: "it has the most left.",
    burn_expiring: "its allowance resets soonest, so unused quota isn't wasted.",
    priority: "it is the first available agent in your order.",
  };
  const router = document.getElementById("router");
  const limitHit = document.getElementById("limit-hit");
  const rows = [...document.querySelectorAll("#gauges li")];
  const verdict = document.getElementById("verdict");

  function pick(policy, claudeLimited) {
    const ready = agents.filter((a) => !(claudeLimited && a.name === "Claude Code"));
    if (policy === "priority") return ready[0];
    const known = ready.filter((a) => a.left !== null);
    return known.sort((a, b) => (policy === "burn_expiring" ? a.resets - b.resets : b.left - a.left))[0];
  }

  function update() {
    const policy = router.querySelector("input[name=policy]:checked").value;
    const chosen = pick(policy, limitHit.checked);
    for (const row of rows) {
      row.classList.toggle("picked", row.querySelector(".who").textContent === chosen.name);
    }
    rows[0].querySelector("i").style.width = limitHit.checked ? "0%" : "52%";
    rows[0].querySelector(".left").textContent = limitHit.checked ? "Limit hit, back in 4 h" : "52% left, resets in 4 h";
    const name = document.createElement("strong");
    name.textContent = chosen.name;
    verdict.replaceChildren(name, ` takes it: ${reasons[policy]}`);
    document.getElementById("cmd-route").textContent =
      `session-bridge wake --target auto --policy ${policy} --prompt "Review PR #42"`;
  }
  router.addEventListener("change", update);
  router.querySelector("form").addEventListener("submit", (event) => event.preventDefault());
  update(); // the browser may restore earlier choices on reload
})();
