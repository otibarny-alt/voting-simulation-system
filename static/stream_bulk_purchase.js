(() => {
  const form = document.getElementById("bulk-purchase");
  const {county, constituency, ward} = form.elements;
  const list = document.getElementById("bulk-stream-list");
  const status = document.getElementById("bulk-status");
  const retry = document.getElementById("reload-bulk");
  const checkAll = document.getElementById("bulk-check-all");
  const clearAll = document.getElementById("bulk-clear-all");
  const submit = document.getElementById("bulk-pay");
  const total = document.getElementById("bulk-total");
  const saved = JSON.parse(form.dataset.selection);
  const savedKeys = new Set(JSON.parse(form.dataset.keys));
  const price = Number(form.dataset.price);
  const streamsPerPayment = Number(form.dataset.streamsPerPayment);
  let refreshTimer;
  let generation = 0;
  let blocked = false;
  let retryAction;

  const availableStreams = () => Array.from(list.querySelectorAll('input[name="streams"]:enabled'));

  function updateTotal() {
    const streams = availableStreams();
    const count = streams.filter(stream => stream.checked).length;
    checkAll.disabled = blocked || count === streams.length;
    clearAll.disabled = blocked || count === 0;
    const amount = "KES " + (price * count).toLocaleString("en-KE");
    total.textContent = count + (count === 1 ? " stream selected · " : " streams selected · ") + amount;
    const batches = Math.ceil(count / streamsPerPayment);
    submit.textContent = batches > 1
      ? "Review " + batches + " M-PESA payments"
      : count ? "Send " + amount + " M-PESA prompt" : "Send M-PESA prompt";
    submit.disabled = !count || blocked;
  }

  async function getJSON(endpoint, params) {
    const url = new URL(endpoint, location.href);
    url.search = new URLSearchParams(params);
    const result = await fetch(url, {cache: "no-store"});
    if (!result.ok) throw new Error("Could not load this selection.");
    return result.json();
  }

  async function loadChoices(select, parent, version, selectedValue = "") {
    const {options} = await getJSON(form.dataset.locations, {parent});
    if (version !== generation) return false;
    for (const [key, name] of options) select.add(new Option(name, key));
    select.disabled = !options.length;
    select.value = selectedValue;
    return Boolean(select.value);
  }

  async function loadStreams(version, restore = false, refresh = false) {
    if (!constituency.value) return;
    if (!refresh) status.textContent = "Loading streams…";
    const {streams} = await getJSON(form.dataset.streams, {
      county: county.value, constituency: constituency.value, ward: ward.value
    });
    if (version !== generation || blocked) return;
    const selected = refresh
      ? new Set(availableStreams().filter(stream => stream.checked).map(stream => stream.value))
      : restore ? savedKeys : new Set();
    const scrollPosition = list.scrollTop;
    const fragment = document.createDocumentFragment();
    for (const stream of streams) {
      const label = document.createElement("label");
      label.className = "bulk-stream";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.name = "streams";
      checkbox.value = stream.key;
      checkbox.disabled = stream.status !== "Available";
      checkbox.checked = !checkbox.disabled && selected.has(stream.key);
      const details = document.createElement("span");
      const area = document.createElement("small");
      const badge = document.createElement("small");
      area.textContent = stream.ward + " · " + stream.station;
      badge.textContent = stream.status;
      badge.className = "stream-status";
      badge.dataset.status = stream.status;
      details.append(stream.name, area, badge);
      label.append(checkbox, details);
      fragment.append(label);
    }
    list.replaceChildren(fragment);
    if (refresh) list.scrollTop = scrollPosition;
    list.hidden = !streams.length;
    status.textContent = streams.length ? "Tick the streams you want to purchase." : "No streams found in this area.";
    updateTotal();
    if (streams.some(stream => stream.status === "Payment pending")) {
      refreshTimer = setTimeout(() => {
        if (!blocked && version === generation) {
          loadStreams(version, false, true).catch(() => {
            retryAction = () => loadStreams(version, false, true);
            retry.hidden = false;
          });
        }
      }, 15000);
    }
  }

  function clear(select) {
    select.options.length = 1;
    select.disabled = true;
  }

  async function update(level, restore = false) {
    clearTimeout(refreshTimer);
    const version = ++generation;
    retryAction = () => update(level, restore);
    retry.hidden = true;
    list.replaceChildren();
    list.hidden = true;
    updateTotal();
    status.textContent = "Loading locations…";
    try {
      if (level === "initial") {
        clear(county);
        clear(constituency);
        clear(ward);
        if (!await loadChoices(county, "", version, saved.county) || version !== generation) return;
      }
      if (level === "initial" || level === "county") {
        clear(constituency);
        clear(ward);
        if (!county.value || !await loadChoices(constituency, county.value, version, restore ? saved.constituency : "") || version !== generation) return;
      }
      if (level !== "ward") {
        clear(ward);
        if (!constituency.value) return;
        await loadChoices(ward, constituency.value, version, restore ? saved.ward : "");
      }
      if (version === generation) await loadStreams(version, restore);
    } catch {
      if (version !== generation) return;
      status.textContent = "Could not load locations or stream availability. Try again.";
      retry.hidden = false;
    } finally {
      if (version === generation && status.textContent === "Loading locations…") {
        status.textContent = "Select a county and constituency.";
      }
    }
  }

  county.addEventListener("change", () => update("county"));
  constituency.addEventListener("change", () => update("constituency"));
  ward.addEventListener("change", () => update("ward"));
  retry.addEventListener("click", async () => {
    retry.hidden = true;
    try {
      await retryAction();
    } catch {
      retry.hidden = false;
    }
  });
  function setAllStreams(checked) {
    if (blocked) return;
    for (const stream of availableStreams()) stream.checked = checked;
    updateTotal();
  }

  checkAll.addEventListener("click", () => setAllStreams(true));
  clearAll.addEventListener("click", () => setAllStreams(false));
  list.addEventListener("change", updateTotal);
  form.addEventListener("submit", event => {
    if (submit.disabled) {
      event.preventDefault();
      return;
    }
    blocked = true;
    updateTotal();
  });
  update("initial", true);
})();
