/*--------------------------Home section---------------------------*/
let dashboardInterval = null;
let currentPage = "home";

const layout   = document.querySelector('.layout');
const rightbar = document.getElementById('rightbar');
const toggleBtn = document.getElementById('toggle-rightbar');

async function loadHome() {
  hideChannelSidebar();

  const container = document.getElementById('content');
  container.innerHTML = `
    <div class="dash-header">
      <div>
        <div class="page-eyebrow"><i class="fa-solid fa-tower-broadcast"></i>&nbsp; Live Monitoring</div>
        <div class="page-title">FFmpeg Recording Dashboard</div>
      </div>
      <div class="dash-updated"><i class="fa-regular fa-clock"></i> <span id="dash-updated-time">—</span></div>
    </div>

    <div class="dashboard-grid">

      <div class="dash-card" id="resource-card">
        <h4><i class="fa-solid fa-microchip"></i> System Resources</h4>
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
        <p class="note"><i class="fa-solid fa-circle" style="color:var(--green-light);font-size:7px;vertical-align:middle"></i> Live &middot; updates every 10 s</p>
      </div>

      <div class="dash-card" id="recording-card">
        <h4><i class="fa-solid fa-circle-dot"></i> Recording Status</h4>
        <div class="rec-status-wrap">
          <div class="big-stat status-idle" id="rec-big">--</div>
          <div class="rec-status-pills" id="rec-status-pills"></div>
        </div>
        <p class="note" id="rec-note">Loading…</p>
      </div>

      <div class="dash-card" id="sources-card">
        <h4><i class="fa-solid fa-satellite-dish"></i> Sources</h4>
        <div class="sources-stat-grid" id="sources-stat-grid">
          <div class="src-stat-cell">
            <div class="src-stat-val" id="src-total">--</div>
            <div class="src-stat-label">Total</div>
          </div>
          <div class="src-stat-cell running">
            <div class="src-stat-val" id="src-running">--</div>
            <div class="src-stat-label"><i class="fa-solid fa-circle-play"></i> Recording</div>
          </div>
          <div class="src-stat-cell error">
            <div class="src-stat-val" id="src-error">--</div>
            <div class="src-stat-label"><i class="fa-solid fa-circle-exclamation"></i> Error</div>
          </div>
          <div class="src-stat-cell completed">
            <div class="src-stat-val" id="src-completed">--</div>
            <div class="src-stat-label"><i class="fa-solid fa-circle-check"></i> Completed</div>
          </div>
        </div>
      </div>

      <div class="dash-card" id="disk-card">
        <h4><i class="fa-solid fa-hard-drive"></i> Storage</h4>
        <div class="big-stat" id="disk-percent-val">--%</div>
        <div class="disk-bar-track"><div class="disk-bar-fill" id="disk-bar" style="width:0%"></div></div>
        <p class="note" id="disk-note">Free: -- GB / Total: -- GB</p>
      </div>

      <div class="dash-card" id="network-card">
        <h4><i class="fa-solid fa-wifi"></i> Network I/O</h4>
        <div class="net-row">
          <i class="fa-solid fa-arrow-up"></i>
          <div><div id="net-upload" style="font-size:14px;font-weight:700">-- GB</div><div class="net-label">Upload (sent)</div></div>
        </div>
        <div class="net-row">
          <i class="fa-solid fa-arrow-down"></i>
          <div><div id="net-download" style="font-size:14px;font-weight:700">-- GB</div><div class="net-label">Download (recv)</div></div>
        </div>
        <p class="note">Cumulative since boot</p>
      </div>

    </div>
  `;

  updateDashboard();
}


/* ---------- Central Navigation ---------- */
function navigateTo(page) {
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


/* ---------- Right Sidebar Toggle ---------- */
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
  if (channelSidebar) channelSidebar.classList.remove('visible');
}

function getSessionId() {
  const timestamp = Date.now();
  const random = Math.random().toString(36).substr(2, 9);
  return `sess_${timestamp}_${random}`;
}


/* ---------- Auto Refresh ---------- */
function handleDashboardRefresh() {
  if (currentPage === "home") {
    if (!dashboardInterval) {
      updateDashboard();
      dashboardInterval = setInterval(updateDashboard, 10000);
    }
  } else {
    if (dashboardInterval) {
      clearInterval(dashboardInterval);
      dashboardInterval = null;
    }
  }
}


/* ---------- Status config ---------- */
const STATUS_CFG = {
  running:       { label: 'Recording',    icon: 'fa-solid fa-circle-play',        cls: 'running',       tip: 'Recording normally' },
  restarting:    { label: 'Restarting',   icon: 'fa-solid fa-rotate',             cls: 'restarting',    tip: 'Restarting after crash' },
  error:         { label: 'Error',        icon: 'fa-solid fa-circle-exclamation', cls: 'error',         tip: 'Should be recording but failed' },
  completed:     { label: 'Completed',    icon: 'fa-solid fa-circle-check',       cls: 'completed',     tip: 'Outside scheduled slot' },
  'not scheduled': { label: 'No Schedule', icon: 'fa-regular fa-circle',          cls: 'not-scheduled', tip: 'No schedule configured' },
};
const STATUS_ORDER = ['running', 'restarting', 'error', 'completed', 'not scheduled'];


/* ---------- Dashboard Update ---------- */
async function updateDashboard() {
  try {
    const res = await fetch('/api/system_stats');
    const data = await res.json();

    // ── Timestamp ─────────────────────────────────────────────────────────
    const el = document.getElementById('dash-updated-time');
    if (el) {
      const now = new Date();
      el.textContent = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    }

    // ── System Resources ──────────────────────────────────────────────────
    const cpu = data.cpu, ram = data.ram;
    document.getElementById("cpu-value").textContent = cpu + "%";
    document.getElementById("ram-value").textContent = ram + "%";

    const cpuBar = document.getElementById("cpu-bar");
    cpuBar.style.width = cpu + "%";
    cpuBar.className = "stat-bar-fill" + (cpu >= 90 ? " alert" : cpu >= 70 ? " warn" : "");

    const ramBar = document.getElementById("ram-bar");
    ramBar.style.width = ram + "%";
    ramBar.className = "stat-bar-fill" + (ram >= 90 ? " alert" : ram >= 75 ? " warn" : "");

    // ── Storage ───────────────────────────────────────────────────────────
    const dp = data.disk_percent;
    document.getElementById("disk-percent-val").textContent = dp + "%";
    document.getElementById("disk-note").textContent =
      `Free: ${data.disk_free_gb} GB / Total: ${data.disk_total_gb} GB`;
    const diskBar = document.getElementById("disk-bar");
    diskBar.style.width = dp + "%";
    diskBar.className = "disk-bar-fill" + (dp >= 90 ? " alert" : dp >= 75 ? " warn" : "");

    // ── Network ───────────────────────────────────────────────────────────
    document.getElementById("net-upload").textContent   = data.upload_gb   + " GB";
    document.getElementById("net-download").textContent = data.download_gb + " GB";

    // ── Recording Status card ─────────────────────────────────────────────
    const summary = data.recording_summary || {};
    const allSources = data.all_sources || [];
    const running    = summary.running    || 0;
    const errors     = summary.error      || 0;
    const restarting = summary.restarting || 0;
    const total      = summary.total      || 0;

    const bigStat = document.getElementById("rec-big");
    const recNote = document.getElementById("rec-note");
    const pills   = document.getElementById("rec-status-pills");

    if (running === 0 && errors === 0 && restarting === 0) {
      bigStat.innerHTML = '<i class="fa-regular fa-circle-pause rec-card-icon idle"></i> Idle';
      bigStat.className = "big-stat status-idle";
      recNote.textContent = "No active recordings";
    } else {
      const icon = errors > 0
        ? '<i class="fa-solid fa-circle-exclamation rec-card-icon error"></i>'
        : '<i class="fa-solid fa-circle-play rec-card-icon running"></i>';
      bigStat.innerHTML = icon + running;
      bigStat.className = "big-stat " + (errors > 0 ? "status-error" : "status-active");
      const parts = [`${total} total`];
      if (restarting) parts.push(`${restarting} restarting`);
      if (errors)     parts.push(`${errors} error`);
      recNote.textContent = parts.join(' · ');
    }

    // Status pills inside the recording card
    if (pills) {
      let pillsHtml = '';
      if (running)    pillsHtml += `<span class="status-pill running"><i class="fa-solid fa-circle-play"></i> ${running} Recording</span>`;
      if (restarting) pillsHtml += `<span class="status-pill restarting"><i class="fa-solid fa-rotate"></i> ${restarting} Restarting</span>`;
      if (errors)     pillsHtml += `<span class="status-pill error"><i class="fa-solid fa-circle-exclamation"></i> ${errors} Error</span>`;
      pills.innerHTML = pillsHtml;
    }

    // ── Sources card ──────────────────────────────────────────────────────
    const completed = summary.completed || 0;
    const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
    setTxt('src-total',     total);
    setTxt('src-running',   running);
    setTxt('src-error',     errors);
    setTxt('src-completed', completed);

    // ── Right Sidebar ─────────────────────────────────────────────────────
    _renderSidebar(allSources, summary);

  } catch (err) {
    console.error("Failed to load system stats:", err);
  }
}


function _renderSidebar(allSources, summary) {
  const running    = summary.running    || 0;
  const errors     = summary.error      || 0;
  const restarting = summary.restarting || 0;
  const completed  = summary.completed  || 0;
  const total      = summary.total      || allSources.length;

  // Header with summary chips
  let html = `
    <div class="sb-header">
      <span class="sb-title">Sources</span>
      <span class="sb-count">${total} total</span>
    </div>
    <div class="sb-summary-chips">
      ${running    ? `<span class="sb-chip running"><i class="fa-solid fa-circle-play"></i> ${running}</span>` : ''}
      ${restarting ? `<span class="sb-chip restarting"><i class="fa-solid fa-rotate"></i> ${restarting}</span>` : ''}
      ${errors     ? `<span class="sb-chip error"><i class="fa-solid fa-circle-exclamation"></i> ${errors}</span>` : ''}
      ${completed  ? `<span class="sb-chip completed"><i class="fa-solid fa-circle-check"></i> ${completed}</span>` : ''}
    </div>
  `;

  if (allSources.length === 0) {
    html += '<p class="sb-empty">No sources configured</p>';
    rightbar.innerHTML = html;
    return;
  }

  // Group sources by status in priority order
  const grouped = {};
  STATUS_ORDER.forEach(k => { grouped[k] = []; });
  allSources.forEach(s => {
    const key = STATUS_ORDER.includes(s.status) ? s.status : 'not scheduled';
    grouped[key].push(s);
  });

  STATUS_ORDER.forEach(key => {
    const list = grouped[key];
    if (list.length === 0) return;
    const cfg = STATUS_CFG[key];

    html += `
      <div class="sb-group">
        <div class="sb-group-label">
          <i class="${cfg.icon} sb-group-icon ${cfg.cls}"></i>
          ${cfg.label}
          <span class="sb-group-count">${list.length}</span>
        </div>
    `;
    list.forEach(s => {
      const tip = s.status_msg || cfg.tip;
      html += `
        <div class="sb-source-row ${cfg.cls}" title="${tip}">
          <i class="${cfg.icon} sb-status-icon ${cfg.cls}"></i>
          <span class="sb-source-name">${s.name}</span>
        </div>`;
    });
    html += '</div>';
  });

  rightbar.innerHTML = html;
}


/* ---------- Expose Session ID ---------- */
window.SESSION_ID = getSessionId();
