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
    <div class="dashboard-grid">

      <div class="dash-card" id="resource-card">
        <h4><i class="fa-solid fa-gauge-high"></i> System Resources</h4>

        <div class="resource-row">
            <span class="label">CPU:</span>
            <span class="value" id="cpu-value">--%</span>
        </div>

        <div class="resource-row">
            <span class="label">RAM:</span>
            <span class="value" id="ram-value">--%</span>
        </div>

        <p class="note">Live usage updated every 10 sec</p>
    </div>

      <div class="dash-card" id="recording-card">
        <h4><i class="fa-solid fa-record-vinyl"></i> Recording Status</h4>
        <p class="value">--</p>
        <p class="note">Source: --</p>
      </div>

      <div class="dash-card" id="disk-card">
        <h4><i class="fa-solid fa-hard-drive"></i> Storage</h4>
        <p class="value">--%</p>
        <p class="note">Free: -- GB / Total: -- GB</p>
      </div>

      <div class="dash-card" id="network-card">
        <h4><i class="fa-solid fa-network-wired"></i> Network</h4>
        <p class="value">--</p>
        <p class="note">Upload / Download</p>
      </div>

    </div>
  `;

  updateDashboard();  // Run once after rendering
}


/* ---------- Menu Click Handler ---------- */
document.querySelectorAll('.sidebar nav a').forEach(link => {
  link.addEventListener('click', function () {

    document.querySelectorAll('.sidebar nav a')
      .forEach(a => a.classList.remove('active'));

    this.classList.add('active');

    currentPage = this.textContent.trim().toLowerCase();

    const showRightbarPages = ["home", "recordings"];

    if (showRightbarPages.includes(currentPage)) {
      rightbar.classList.remove('hidden');
      layout.classList.remove('rightbar-hidden');
      toggleBtn.querySelector('i').classList.remove('fa-chevron-left');
      toggleBtn.querySelector('i').classList.add('fa-chevron-right');
    } else {
      rightbar.classList.add('hidden');
      layout.classList.add('rightbar-hidden');
      toggleBtn.querySelector('i').classList.remove('fa-chevron-right');
      toggleBtn.querySelector('i').classList.add('fa-chevron-left');
    }

    handleDashboardRefresh(); // Start/Stop interval
  });
});


document.addEventListener("DOMContentLoaded", () => {
  loadHome();
  handleDashboardRefresh(); // start interval initially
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

    // System stats
    document.querySelector("#cpu-value").textContent = data.cpu + "%";
    document.querySelector("#ram-value").textContent = data.ram + "%";

    document.querySelector("#disk-card .value").textContent = data.disk_percent + "%";
    document.querySelector("#disk-card .note").textContent = 
      `Free: ${data.disk_free_gb} GB / Total: ${data.disk_total_gb} GB`;

    document.querySelector("#network-card .value").textContent = 
      `${data.upload_gb} GB ↑ / ${data.download_gb} GB ↓`;

    // ── Recording Status ───────────────────────────────────────────────
    const recordingCard = document.querySelector("#recording-card");
    const summary = data.recording_summary || { running: 0, error: 0, total_active: 0 };
    const activeSources = data.active_sources || [];

    // Update main recording card (summary)
    const statusElement = recordingCard.querySelector(".value");
    const noteElement = recordingCard.querySelector(".note");

    if (summary.total_active === 0) {
      statusElement.textContent = "Idle";
      noteElement.textContent = "No active recordings";
      statusElement.classList.remove("status-active", "status-error");
      statusElement.classList.add("status-idle");
    } else {
      statusElement.textContent = `${summary.running} Running`;
      if (summary.error > 0) {
        statusElement.textContent += ` / ${summary.error} Error`;
      }
      noteElement.textContent = `${summary.total_active} active schedule${summary.total_active > 1 ? 's' : ''}`;

      statusElement.classList.remove("status-active", "status-idle", "status-error");
      if (summary.error > 0) {
        statusElement.classList.add("status-error");
      } else {
        statusElement.classList.add("status-active");
      }
    }

    // ── Right Sidebar: Detailed badges ─────────────────────────────────
    rightbar.innerHTML = '<h3>Status</h3>';

    if (activeSources.length === 0) {
      rightbar.innerHTML += '<p>No active recordings</p>';
    } else {
      // Running section
      const running = activeSources.filter(s => s.status.toLowerCase() === 'running');
      if (running.length > 0) {
        rightbar.innerHTML += '<div class="status-section"><h4>Recording</h4>';
        running.forEach(s => {
          rightbar.innerHTML += `
            <span class="status-badge running" title="${s.status_msg || 'Running normally'}">
              ${s.name}
            </span>`;
        });
        rightbar.innerHTML += '</div>';
      }

      // Error section
      const errors = activeSources.filter(s => s.status.toLowerCase() === 'error');
      if (errors.length > 0) {
        rightbar.innerHTML += '<div class="status-section"><h4>Failed Schedules</h4>';
        errors.forEach(s => {
          rightbar.innerHTML += `
            <span class="status-badge error" title="${s.status_msg || 'Unknown error'}">
              ${s.name}
            </span>`;
        });
        rightbar.innerHTML += '</div>';
      }
    }

  } catch (err) {
    console.error("Failed to load system stats:", err);
  }
}

/* ---------- Expose Session ID ---------- */
window.SESSION_ID = getSessionId();