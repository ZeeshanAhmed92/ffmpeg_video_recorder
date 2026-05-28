/*--------------------------Source section---------------------------*/
async function loadSources() {
  hideChannelSidebar();
  const res = await fetch('/api/sources');
  const data = await res.json();
  const container = document.getElementById('content');
  container.innerHTML = `
  <div class="source-page">

    <!-- Fixed header / form -->
    <div class="source-header">
      <h3 class="headerWhite">Add New Source</h3>
      <div class="add-source-form">
        <input id="newName" placeholder="TV Name">
        <input id="newUrl" placeholder="rtsp://...">
        <button onclick="addSource()">Add</button>
      </div>
    </div>
    <br>
    <div class="source-list-header">
      <h3 class="headerWhite">Source List</h3>
      <div class="filter-bar">
        <h4 class="headerWhite">Filter:</h4>
        <select id="statusFilter" onchange="filterSources()">
          <option value="all">All</option>
          <option value="dot-green">Running</option>
          <option value="dot-teal">Completed</option>
          <option value="dot-yellow">Restarting</option>
          <option value="dot-red">Error</option>
          <option value="dot-gray">Not Scheduled</option>
        </select>
      </div>
    </div>
    <!-- Scrollable table -->

    <div class="source-table-wrapper">
      <table>
        <tr>
          <th>Name</th>
          <th>URL</th>
          <th>Status</th>
          <th>Action</th>
        </tr>
        ${data.map(s => `
          <tr data-dot="${getDotClass(s.current_status)}">
            <td class="name-cell">
              <span class="status-dot ${getDotClass(s.current_status)}"></span>
              <span>${s.name}</span>
            </td>
            <td>${s.url}</td>
            <td>
              <span class="status-badge ${getStatusClass(s.current_status)}"
                    title="${s.status_msg || 'No message'}">
                <i class="${getStatusIcon(s.current_status)}"></i>
                ${s.current_status}
              </span>
            </td>
            <td style="display:flex;gap:6px;flex-wrap:wrap;">
              ${isStuckError(s.current_status, s.status_msg) ? `<button class="btn-reset" onclick="resetSourceErrors(${s.id})" title="${s.status_msg || ''}">Reset</button>` : ''}
              <button class="btn-delete" onclick="deleteSource(${s.id})">Delete</button>
            </td>
          </tr>`).join('')}
      </table>
    </div>

  </div>
`;

}

async function addSource() {
  const name = document.getElementById('newName').value;
  const url = document.getElementById('newUrl').value;
  if (!name || !url) return alert("Enter both name and URL");
  await fetch('/api/sources', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name, url})
  });
  loadSources();
}

async function deleteSource(id) {
  await fetch('/api/sources?id=' + id, {method: 'DELETE'});
  loadSources();
}

function getStatusIcon(status) {
  switch ((status || '').toLowerCase()) {
    case 'running':       return 'fa-solid fa-person-running';
    case 'completed':     return 'fa-solid fa-circle-check';
    case 'restarting':    return 'fa-solid fa-rotate fa-spin';
    case 'error':         return 'fa-solid fa-triangle-exclamation';
    case 'not scheduled': return 'fa-regular fa-clock';
    default:              return 'fa-solid fa-circle-question';
  }
}

function getStatusClass(status) {
  switch ((status || '').toLowerCase()) {
    case 'running':       return 'running';
    case 'completed':     return 'completed';
    case 'restarting':    return 'restarting';
    case 'error':         return 'error';
    case 'not scheduled': return 'not-scheduled';
    default:              return 'unknown';
  }
}

function getDotClass(status) {
  switch ((status || '').toLowerCase()) {
    case 'running':       return 'dot-green';
    case 'completed':     return 'dot-teal';
    case 'restarting':    return 'dot-yellow';
    case 'error':         return 'dot-red';
    default:              return 'dot-gray';
  }
}

function isStuckError(status, msg) {
  const m = (msg || '').toLowerCase();
  return (status || '').toLowerCase() === 'error' &&
    (m.includes('max_restart') || m.includes('crashed') || m.includes('auto-restart disabled'));
}

async function resetSourceErrors(id) {
  await fetch(`/api/sources/${id}/reset_errors`, { method: 'POST' });
  loadSources();
}

function filterSources() {
  const filter = document.getElementById('statusFilter').value;
  const rows = document.querySelectorAll('.source-table-wrapper table tr[data-dot]');

  rows.forEach(row => {
    if (filter === 'all') {
      row.style.display = '';
    } else {
      row.style.display = row.dataset.dot === filter ? '' : 'none';
    }
  });
}
