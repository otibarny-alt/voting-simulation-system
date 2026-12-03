(() => {
  const form = document.getElementById("stream-purchase");
  const selects = Array.from(form.querySelectorAll("select"));
  const submit = form.querySelector("button[type=submit]");
  const status = document.getElementById("stream-selection-status");
  const email = form.elements.email;
  const confirmation = form.elements.confirm_email;
  const confirmationLabel = document.getElementById("confirm-delivery-email");
  const phone = form.elements.phone;
  const action = form.elements.action;
  const stream = selects[selects.length - 1];
  const saved = JSON.parse(form.dataset.selection);
  let generation = 0;

  function validateConfirmation() {
    const mismatch = confirmation.value && confirmation.value.trim().toLowerCase() !== email.value.trim().toLowerCase();
    confirmation.setCustomValidity(!confirmation.disabled && mismatch ? "Enter the same email address in both fields." : "");
  }

  email.addEventListener("input", validateConfirmation);
  confirmation.addEventListener("input", validateConfirmation);

  function updateStreamAction() {
    const label = stream.selectedOptions[0]?.dataset.status || "";
    const existing = Boolean(label && label !== "Available");
    action.value = existing ? "status" : "pay";
    confirmationLabel.hidden = existing;
    confirmation.disabled = existing;
    confirmation.required = !existing;
    validateConfirmation();
    phone.disabled = existing;
    phone.required = !existing;
    submit.disabled = !stream.value;
    submit.textContent = existing ? "Open existing checkout" : submit.dataset.payLabel;
    if (label) status.dataset.status = label;
    else delete status.dataset.status;
    status.textContent = label;
  }

  function clearFrom(index) {
    for (const select of selects.slice(index)) {
      select.options.length = 1;
      select.disabled = true;
    }
    updateStreamAction();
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
        const label = data.statuses?.[key];
        const option = new Option(label ? `${name} — ${label}` : name, key);
        if (label) option.dataset.status = label;
        select.add(option);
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
      if (select.value && select !== stream) {
        await load(index + 1, select.value, version);
      } else if (select === stream) {
        updateStreamAction();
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
    updateStreamAction();
  })();
})();
