(() => {
  "use strict";

  const generation = document.currentScript.dataset.workspaceGeneration;
  const key = "fedorinov:active-workspace";
  // The legacy list and other views update the URL without loading a new
  // document. Preserve the generation in the referrer of future requests.
  for (const method of ["pushState", "replaceState"]) {
    const updateHistory = history[method].bind(history);
    history[method] = (state, unused, destination) => {
      if (destination == null) return updateHistory(state, unused, destination);
      const url = new URL(destination, location.href);
      if (url.origin === location.origin) url.searchParams.set("_workspace", generation);
      return updateHistory(state, unused, url);
    };
  }
  history.replaceState(history.state, "", location.href);

  // Other scripts may resume a draft, selection or import during startup.
  // Clear a tab's old database-dependent state before those scripts run.
  try {
    if (sessionStorage.getItem(key) !== generation) {
      for (const name of Object.keys(sessionStorage)) {
        if (name.startsWith("fedorinov")) sessionStorage.removeItem(name);
      }
      sessionStorage.setItem(key, generation);
    }
    localStorage.setItem(key, generation);
  } catch (_) {
    // The server still rejects requests from an old document.
  }

  const about = "/legacy?tab=about";

  function checkWorkspace(active) {
    if (active && active !== generation) {
      location.replace(about + "&workspace_notice=changed");
    }
  }

  addEventListener("storage", (event) => {
    if (event.key === key) checkWorkspace(event.newValue);
  });
  addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    try {
      checkWorkspace(localStorage.getItem(key));
    } catch (_) {}
  });

  async function send(action, values) {
    const endpoint = new URL("/legacy/about/workspace/" + action, location.origin);
    for (const [name, value] of Object.entries(values || {})) endpoint.searchParams.set(name, value);
    const response = await fetch(endpoint, {
      method: "POST",
      headers: { "X-Rewards-Workspace": generation, Accept: "application/json" },
      cache: "no-store",
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail);
    return data;
  }

  document.addEventListener("DOMContentLoaded", () => {
    const controls = document.querySelector("[data-workspace-controls]");
    const choose = controls?.querySelector("[data-workspace-choose]");
    if (!choose) return;
    const apply = controls.querySelector("[data-workspace-apply]");
    const recent = [...controls.querySelectorAll("[data-workspace-recent]:not([disabled])")];
    const selected = controls.querySelector("[data-workspace-selected]");
    const message = controls.querySelector("[data-workspace-message]");
    let selection = "";

    function status(text, error = false) {
      message.textContent = text;
      message.hidden = !text;
      message.classList.toggle("notice-error", error);
    }

    async function run(operation, progress) {
      choose.disabled = apply.disabled = true;
      recent.forEach(button => { button.disabled = true; });
      status(progress);
      try {
        await operation();
      } catch (error) {
        status(error.message || "Не удалось выполнить операцию. Повторите попытку.", true);
      } finally {
        choose.disabled = false;
        apply.disabled = !selection;
        recent.forEach(button => { button.disabled = false; });
      }
    }

    choose.addEventListener("click", () => {
      selection = "";
      selected.hidden = true;
      void run(async () => {
        const value = await send("choose");
        if (value.cancelled) {
          status("Выбор отменён.");
          return;
        }
        selection = value.selection;
        selected.querySelector("span").textContent = value.folder;
        selected.hidden = false;
        status("");
      }, "Ожидаем выбора в системном диалоге…");
    });

    function switchWorkspace(action, values) {
      void run(async () => {
        const value = await send(action, values);
        selection = "";
        try {
          localStorage.setItem(key, value.generation);
        } catch (_) {}
        location.replace(about);
      }, "Проверяем и применяем рабочую папку…");
    }

    apply.addEventListener("click", () => switchWorkspace("apply", { selection }));
    recent.forEach(button => {
      button.addEventListener("click", () => {
        switchWorkspace("recent", { position: button.dataset.workspaceRecent });
      });
    });
  });
})();
