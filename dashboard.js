const dashKey = location.pathname.split("/").pop();
const filter = document.getElementById("hide-bots");
const users = document.getElementById("users");
const statusLine = document.getElementById("status");

function date(ms) {
  return ms ? new Date(ms).toLocaleString() : "—";
}

async function loadUsers() {
  const params = new URLSearchParams({ key: dashKey, min_events: filter.checked ? 2 : 0 });
  try {
    const resp = await fetch(`/api/users?${params}`);
    if (!resp.ok) throw new Error();
    const data = await resp.json();
    users.replaceChildren();
    for (const u of data) {
      const row = users.insertRow();
      for (const value of [u.uid.slice(0, 8), date(u.first_seen), date(u.consent_ts), u.events, date(u.last_ts)]) {
        row.insertCell().textContent = value;
      }
    }
    statusLine.textContent = data.length ? "" : "No activity to show.";
  } catch {
    statusLine.textContent = "Could not load activity. Check the dashboard link and try again.";
  }
}

document.getElementById("refresh-btn").addEventListener("click", loadUsers);
filter.addEventListener("change", loadUsers);
loadUsers();
