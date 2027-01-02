(() => {
  const note = document.getElementById("status-refresh-note");
  if (!note) return;
  const rows = [...document.querySelectorAll("[data-voter-id]")].map(cell => ({
    cell,
    id: cell.dataset.voterId.replace(/[^0-9]/gu, ""),
    method: cell.nextElementSibling,
  }));
  const fullSelection = note.dataset.fullSelection === "true";
  const summaryNote = document.getElementById("full-summary-note");
  const ids = [...new Set(rows.map(row => row.id).filter(Boolean))];
  const refreshInterval = 2000;
  let statusTimer;
  let statusInFlight = false;
  let sessionExpired = false;
  let failures = 0;
  let summaryInFlight = false;

  function updateCounts() {
    const stations = new Map();
    let voted = 0;
    for (const {cell} of rows) {
      const counts = stations.get(cell.dataset.stationIndex) || {total: 0, voted: 0};
      counts.total++;
      if (cell.textContent.trim() === "Voted") {
        counts.voted++;
        voted++;
      }
      stations.set(cell.dataset.stationIndex, counts);
    }
    for (const [id, counts] of stations) {
      const votedCount = document.getElementById("station-voted-" + id);
      const notVotedCount = document.getElementById("station-not-voted-" + id);
      if (votedCount) votedCount.textContent = counts.voted;
      if (notVotedCount) notVotedCount.textContent = counts.total - counts.voted;
    }
    if (fullSelection) {
      document.getElementById("voted-count").textContent = voted;
      document.getElementById("not-voted-count").textContent = rows.length - voted;
    }
  }

  async function refreshRows() {
    clearTimeout(statusTimer);
    if (document.hidden || statusInFlight || sessionExpired || !ids.length) return;
    statusInFlight = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(note.dataset.statusUrl, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({national_ids: ids}),
        signal: controller.signal,
      });
      if (response.status === 403) {
        sessionExpired = true;
        note.textContent = "Sign in again to resume live voting updates.";
        return;
      }
      if (!response.ok) throw new Error("Voting status unavailable");
      const data = await response.json();
      if (!data.ok || !data.statuses) throw new Error("Voting status unavailable");
      for (const {cell, id, method} of rows) {
        const status = data.statuses[id];
        if (status !== "Voted" && status !== "Not Voted") continue;
        if (cell.textContent.trim() !== status) {
          cell.textContent = status;
          cell.classList.toggle("vote-status-voted", status === "Voted");
          cell.classList.toggle("vote-status-not-voted", status === "Not Voted");
        }
        const label = data.methods?.[id] || "—";
        if (method && method.textContent !== label) method.textContent = label;
      }
      updateCounts();
      failures = 0;
      note.textContent = "Live voting status is on.";
    } catch {
      failures++;
      note.textContent = "Live voting status interrupted. Retrying automatically.";
    } finally {
      clearTimeout(timeout);
      statusInFlight = false;
      if (!document.hidden && !sessionExpired) {
        statusTimer = setTimeout(refreshRows, Math.min(30000, refreshInterval * 2 ** failures));
      }
    }
  }

  async function refreshFullSummary() {
    if (!summaryNote || document.hidden || summaryInFlight) return;
    summaryInFlight = true;
    try {
      const response = await fetch(note.dataset.summaryUrl + window.location.search, {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) throw new Error("Summary unavailable");
      const data = await response.json();
      if (!data.ok) throw new Error("Summary unavailable");
      document.getElementById("full-station-count").textContent = data.polling_stations;
      document.getElementById("voted-count").textContent = data.voted;
      document.getElementById("not-voted-count").textContent = data.not_voted;
      summaryNote.textContent = "Full-filter totals updated " + new Date().toLocaleTimeString() + ".";
    } catch {
      summaryNote.textContent = "Full-filter totals are temporarily unavailable. Retrying automatically.";
    } finally {
      summaryInFlight = false;
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearTimeout(statusTimer);
    } else {
      refreshRows();
      refreshFullSummary();
    }
  });
  window.addEventListener("focus", refreshRows);
  window.addEventListener("pageshow", refreshRows);
  window.addEventListener("online", () => {
    failures = 0;
    refreshRows();
    refreshFullSummary();
  });
  if (ids.length) refreshRows();
  else note.hidden = true;
  if (summaryNote) {
    refreshFullSummary();
    setInterval(refreshFullSummary, 60000);
  }
})();
