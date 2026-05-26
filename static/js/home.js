/*--------------------------Home section---------------------------*/
let dashboardInterval = null;
let currentPage = "home";

// Cache DOM elements once (better performance)
const layout   = document.querySelector('.layout');
const rightbar = document.getElementById('rightbar');
const toggleBtn = document.getElementById('toggle-rightbar');

async function loadHome() {
  hideChannelSidebar();

  const container = document.getElementById('content');
  container.innerHTML = `
    <div class="page-eyebrow">Overview</div>
    <div class="page-title">Dashboard</div>
    <div class="dashboard-grid">

      <div class="dash-card" id="resource-card">
        <h4><i class="fa-solid fa-microchip"></i> System</h4>
        <div class="resource-row">
          <span class="label">CPU</span>
          <div class="stat-bar-track"><div class="stat-bar-fill" id="cpu-bar" style="width:0%"></div></div>
          <span class="value" id="cpu-value">--%</span>
        </div>
        <div class="resource-row">
          <span class="label">RAM</span>
          <div class="stat-bar-track"><div class="stat-bar-fill" id="ram-bar" style="width:0%"></div></div>
          <span class="value" id="ram-value">--%</span>
        </div>
        <p class="note">Live · updates every 10 s</p>
      </div>

      <div class="dash-card" id="recording-card">
        <h4><i class="fa-solid fa-circle-dot"></i> Recording</h4>
        <div class="big-stat status-idle" id="rec-big">--</div>
        <p class="note" id="rec-note">Loading…</p>
      </div>

      <div class="dash-card" id="disk-card">
        <h4><i class="fa-solid fa-hard-drive"></i> Storage</h4>
        <div class="big-stat" id="disk-percent-val">--%</div>
        <div class="disk-bar-track"><div class="disk-bar-fill" id="disk-bar" style="width:0%"></div></div>
        <p class="note" id="disk-note">Free: -- GB / Total: -- GB</p>
      </div>

      <div class="dash-card" id="network-card">
        <h4><i class="fa-solid fa-wifi"></i> Network</h4>
        <div class="net-row">
          <i class="fa-solid fa-arrow-up"></i>
          <div><div id="net-upload" style="font-size:14px;font-weight:700">-- GB</div><div class="net-label">Upload</div></div>
        </div>
        <div class="net-row">
          <i class="fa-solid fa-arrow-down"></i>
          <div><div id="net-download" style="font-size:14px;font-weight:700">-- GB</div><div class="net-label">Download</div></div>
        </div>
        <p class="note">Cumulative since boot</p>
      </div>

    </div>
  `;

  updateDashboard();  // Run once after rendering
}


/* ---------- Central Navigation ---------- */
function navigateTo(page) {
  // Update active nav link
  document.querySelectorAll('.sidebar nav a').forEach(a => {
    a.classList.toggle('active', a.dataset.page === page);
  });

  currentPage = page;
  localStorage.setItem('ffdash_page', page);

  const showRightbarPages = ["home", "recordings"];
  if (showRightbarPages.includes(page)) {
    rightbar.classList.remove('hidden');
    layout.classList.remove('rightbar-hidden');
    toggleBtn.querySelector('i').className = 'fa-solid fa-chevron-right';
  } else {
    rightbar.classList.add('hidden');
    layout.classList.add('rightbar-hidden');
    toggleBtn.querySelector('i').className = 'fa-solid fa-chevron-left';
  }

  handleDashboardRefresh();

  // Dispatch to the correct page loader
  switch (page) {
    case 'home':       loadHome();           break;
    case 'sources':    loadSources();        break;
    case 'schedules':  loadSchedules();      break;
    case 'recordings': intRecordingPage();   break;
    case 'settings':   loadSettings();       break;
  }
}


document.addEventListener("DOMContentLoaded", () => {
  const saved = localStorage.getItem('ffdash_page') || 'home';
  navigateTo(saved);
});


/* ---------- Right Sidebar Toggle (manual button) ---------- */
toggleBtn.addEventListener('click', () => {
  const hidden = rightbar.classList.toggle('hidden');
  layout.classList.toggle('rightbar-hidden', hidden);

  const icon = toggleBtn.querySelector('i');
  icon.classList.toggle('fa-chevron-left', !hidden);
  icon.classList.toggle('fa-chevron-right', hidden);
});


/* ---------- Helpers ---------- */
function hideChannelSidebar() {
  const channelSidebar = document.getElementById('channel_sidebar');
  if (channelSidebar) {
    channelSidebar.classList.remove('visible');
  }
}

function getSessionId() {
  const timestamp = Date.now();
  const random = Math.random().toString(36).substr(2, 9);
  return `sess_${timestamp}_${random}`;
}


/* ---------- Auto Refresh Logic ---------- */
function handleDashboardRefresh() {
  if (currentPage === "home") {
    if (!dashboardInterval) {
      updateDashboard();
      dashboardInterval = setInterval(updateDashboard, 10000);
      console.log("Dashboard auto-refresh started");
    }
  } else {
    if (dashboardInterval) {
      clearInterval(dashboardInterval);
      dashboardInterval = null;
      console.log("Dashboard auto-refresh stopped");
    }
  }
}


/* ---------- Dashboard Update Function ---------- */
async function updateDashboard() {
  try {
    const res = await fetch('/api/system_stats');
    const data = await res.json();

    // ── System Resources ───────────────────────────────────────────────
    const cpu = data.cpu;
    const ram = data.ram;

    document.getElementById("cpu-value").textContent = cpu + "%";
    document.getElementById("ram-value").textContent = ram + "%";

    const cpuBar = document.getElementById("cpu-bar");
    cpuBar.style.width = cpu + "%";
    cpuBar.className = "stat-bar-fill" + (cpu >= 90 ? " alert" : cpu >= 70 ? " warn" : "");

    const ramBar = document.getElementById("ram-bar");
    ramBar.style.width = ram + "%";
    ramBar.className = "stat-bar-fill" + (ram >= 90 ? " alert" : ram >= 75 ? " warn" : "");

    // ── Storage ────────────────────────────────────────────────────────
    const dp = data.disk_percent;
    document.getElementById("disk-percent-val").textContent = dp + "%";
    document.getElementById("disk-note").textContent =
      `Free: ${data.disk_free_gb} GB / Total: ${data.disk_total_gb} GB`;
    const diskBar = document.getElementById("disk-bar");
    diskBar.style.width = dp + "%";
    diskBar.className = "disk-bar-fill" + (dp >= 90 ? " alert" : dp >= 75 ? " warn" : "");

    // ── Network ────────────────────────────────────────────────────────
    document.getElementById("net-upload").textContent   = data.upload_gb   + " GB";
    document.getElementById("net-download").textContent = data.download_gb + " GB";

    // ── Recording Status ───────────────────────────────────────────────
    const summary = data.recording_summary || { running: 0, error: 0, total_active: 0 };
    const activeSources = data.active_sources || [];

    const bigStat = document.getElementById("rec-big");
    const recNote = document.getElementById("rec-note");

    if (summary.total_active === 0) {
      bigStat.innerHTML = '<i class="fa-solid fa-circle-pause rec-card-icon idle"></i> Idle';
      bigStat.className = "big-stat status-idle";
      recNote.textContent = "No active recordings";
    } else {
      const icon = summary.error > 0
        ? '<i class="fa-solid fa-circle-exclamation rec-card-icon error"></i>'
        : '<i class="fa-solid fa-circle-play rec-card-icon running"></i>';
      bigStat.innerHTML = icon + summary.running;
      bigStat.className = "big-stat " + (summary.error > 0 ? "status-error" : "status-active");
      recNote.textContent = summary.total_active + " active schedule" + (summary.total_active > 1 ? "s" : "")
        + (summary.error > 0 ? ` · ${summary.error} error` : "");
    }

    // ── Right Sidebar: Detailed badges ─────────────────────────────────
    rightbar.innerHTML = '<h3>Status</h3>';

    if (activeSources.length === 0) {
      rightbar.innerHTML += '<p>No active recordings</p>';
    } else {
      const groups = [
        { key: 'running',    label: 'Recording',  icon: 'fa-solid fa-circle-play',        cls: 'running',    tip: 'Recording normally' },
        { key: 'restarting', label: 'Restarting', icon: 'fa-solid fa-rotate',              cls: 'restarting', tip: 'Restarting…'        },
        { key: 'error',      label: 'Failed',     icon: 'fa-solid fa-circle-exclamation',  cls: 'error',      tip: 'Recording error'    },
      ];

      let serial = 1;
      groups.forEach(({ key, label, icon, cls, tip }) => {
        const list = activeSources.filter(s => s.status.toLowerCase() === key);
        if (list.length === 0) return;

        rightbar.innerHTML += `<div class="status-section"><h4>${label} (${list.length})</h4>`;
        list.forEach(s => {
          rightbar.innerHTML += `
            <div class="sidebar-source-row ${cls}" title="${s.status_msg || tip}">
              <span class="src-num">${serial++}</span>
              <i class="${icon} status-icon ${cls}"></i>
              <span class="sidebar-source-name">${s.name}</span>
            </div>`;
        });
        rightbar.innerHTML += '</div>';
      });
    }

  } catch (err) {
    console.error("Failed to load system stats:", err);
  }
}

/* ---------- Expose Session ID ---------- */
window.SESSION_ID = getSessionId();