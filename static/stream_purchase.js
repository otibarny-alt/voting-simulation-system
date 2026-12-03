(() => {
  const form = document.getElementById("stream-purchase");
  const selects = Array.from(form.querySelectorAll("select"));
  const submit = form.querySelector("button[type=submit]");
  const status = document.getElementById("stream-selection-status");
  const saved = JSON.parse(form.dataset.selection);
  let generation = 0;

  function clearFrom(index) {
    for (const select of selects.slice(index)) {
      select.options.length = 1;
      select.disabled = true;
    }
    submit.disabled = true;
  }

  async function load(index, parent, version) {
    const url = new URL(form.dataset.locations, window.location.href);
    url.searchParams.set("parent", parent);
    status.textContent = "Loading locations…";
    try {
      const response = await fetch(url);
      if (!response.ok) throw new Error("Locations unavailable");
      const data = await response.json();
      if (version !== generation) return false;
      const select = selects[index];
      for (const [key, name] of data.options) {
        select.add(new Option(name, key));
      }
      select.disabled = !data.options.length;
      status.textContent = data.options.length ? "" : "No options available for this selection.";
      return !select.disabled;
    } catch {
      if (version === generation) {
        status.textContent = "Could not load locations. Try selecting the preceding location again or reload this page.";
      }
      return false;
    }
  }

  selects.forEach((select, index) => {
    select.addEventListener("change", async () => {
      const version = ++generation;
      clearFrom(index + 1);
      status.textContent = "";
      if (!select.value) return;
      if (index === selects.length - 1) {
        submit.disabled = false;
      } else {
        await load(index + 1, select.value, version);
      }
    });
  });

  form.addEventListener("submit", () => {
    submit.disabled = true;
  });

  (async () => {
    const version = ++generation;
    let parent = "";
    for (const [index, select] of selects.entries()) {
      if (!await load(index, parent, version) || version !== generation) return;
      select.value = saved[select.name] || "";
      if (!select.value) return;
      parent = select.value;
    }
    submit.disabled = false;
  })();
})();
