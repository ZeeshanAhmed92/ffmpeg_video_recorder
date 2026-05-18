/*--------------------------Schedules section---------------------------*/

// Global mode: "view" | "edit"
let scheduleMode = "view";

async function loadSchedules() {
  hideChannelSidebar();

  const res = await fetch('/api/sources');
  const sources = await res.json();

  const container = document.getElementById('content');

  let html = `
    <h2 style="color:white;margin-top:20px;">
      Weekly Recording Schedule
    </h2>

    <div id="schedule-container">
      <div class="schedule" id="schedule"></div>
    </div>

    <div class="actions">
      <button id="saveBtn" onclick="saveSchedule()" disabled style="display:none;">
        Save Schedule
      </button>
    </div>

    <div class="tooltip" id="tooltip"></div>

    <!-- Source header row with mode toggle -->
    <div style="display:flex;align-items:center;gap:16px;margin-bottom:10px;">
      <h3 style="color:white;margin:0;">Select Source</h3>

      <!-- Toggle switch -->
      <div id="mode-toggle" style="display:flex;align-items:center;gap:8px;background:#1a1a1a;border:1px solid #444;border-radius:20px;padding:4px 6px;cursor:pointer;" onclick="toggleScheduleMode()">
        <span id="mode-label-view" style="font-size:13px;font-weight:600;padding:3px 10px;border-radius:14px;transition:all 0.2s;background:#3a7bd5;color:white;">View</span>
        <span id="mode-label-edit" style="font-size:13px;font-weight:600;padding:3px 10px;border-radius:14px;transition:all 0.2s;color:#888;">Edit</span>
      </div>

      <span id="mode-hint" style="font-size:12px;color:#888;font-style:italic;">
        Click a source to view its schedule
      </span>
    </div>

    <input
      type="text"
      id="sourceSearch"
      placeholder="Search source..."
      oninput="filterSources(this.value)"
      style="
        width:150px;
        padding:8px 10px;
        margin-bottom:12px;
        border-radius:6px;
        border:none;
        background: #222;
        border-bottom: 1.5px solid #555;
        color: #eee;
        font-size: 14.5px;
        transition: all 0.25s ease;
      "
    >
    <div class="source-grid">
  `;

  sources.forEach(source => {
    html += `
      <label class="source-card">
        <input
          type="checkbox"
          class="source-checkbox"
          value="${source.id}"
          onchange="onSourcesChanged(event, this)"
        />
        <span class="source-name">${source.name}</span>
      </label>
    `;
  });

  html += `</div>`;

  container.innerHTML = html;
  schedule = document.getElementById("schedule");
  buildScheduleGrid();

  // Apply initial mode styling
  applyModeToGrid();
}

// ---- MODE TOGGLE ----

function toggleScheduleMode() {
  scheduleMode = scheduleMode === "view" ? "edit" : "view";

  const viewLabel = document.getElementById("mode-label-view");
  const editLabel = document.getElementById("mode-label-edit");
  const hint = document.getElementById("mode-hint");
  const saveBtn = document.getElementById("saveBtn");

  // Always reset everything on mode switch
  document.querySelectorAll('.source-checkbox').forEach(cb => cb.checked = false);
  selectedSourceIds = [];
  clearScheduleGrid();
  clearSourceHighlights();

  if (scheduleMode === "view") {
    viewLabel.style.background = "#3a7bd5";
    viewLabel.style.color = "white";
    editLabel.style.background = "transparent";
    editLabel.style.color = "#888";
    hint.textContent = "Click a source to view its schedule";
    saveBtn.disabled = true;
    saveBtn.style.display = "none";
  } else {
    editLabel.style.background = "#e87c2a";
    editLabel.style.color = "white";
    viewLabel.style.background = "transparent";
    viewLabel.style.color = "#888";
    hint.textContent = "Select sources, draw schedule, then save";
    saveBtn.disabled = true;
    saveBtn.style.display = "";
  }

  applyModeToGrid();
}

function applyModeToGrid() {
  const scheduleEl = document.getElementById("schedule");
  if (!scheduleEl) return;

  if (scheduleMode === "view") {
    scheduleEl.classList.add("readonly");
  } else {
    scheduleEl.classList.remove("readonly");
  }
}

// ---- SOURCE SELECTION ----

function onSourcesChanged(event, changedCheckbox) {
  if (scheduleMode === "view") {
    // --- VIEW MODE: only one checkbox allowed ---
    const allCheckboxes = document.querySelectorAll('.source-checkbox');

    if (changedCheckbox && changedCheckbox.checked) {
      // Uncheck all others
      allCheckboxes.forEach(cb => {
        if (cb !== changedCheckbox) cb.checked = false;
      });
      selectedSourceIds = [parseInt(changedCheckbox.value)];
    } else {
      selectedSourceIds = [];
    }

    clearSourceHighlights();
    clearScheduleGrid();

    const saveBtn = document.getElementById("saveBtn");
    saveBtn.disabled = true; // View mode never saves

    if (selectedSourceIds.length === 1) {
      highlightActiveSource(selectedSourceIds[0]);
      loadScheduleForSource(selectedSourceIds[0]);
    }

  } else {
    // --- EDIT MODE: multi-select, no schedule loading ---
    selectedSourceIds = [...document.querySelectorAll('.source-checkbox:checked')]
      .map(cb => parseInt(cb.value));

    const saveBtn = document.getElementById("saveBtn");
    saveBtn.disabled = selectedSourceIds.length === 0;

    clearSourceHighlights();
    if (selectedSourceIds.length > 0) {
      highlightActiveSource(selectedSourceIds[selectedSourceIds.length - 1]);
    }
    // Do NOT load/show any existing schedule in edit mode
  }
}


function clearScheduleGrid() {
  document.querySelectorAll(".slot.selected")
    .forEach(slot => slot.classList.remove("selected"));
}

function highlightActiveSource(sourceId) {
  const checkbox = document.querySelector(
    `.source-checkbox[value="${sourceId}"]`
  );
  if (!checkbox) return;
  checkbox.closest(".source-card").classList.add("active");
}

function clearSourceHighlights() {
  document.querySelectorAll(".source-card.active")
    .forEach(card => card.classList.remove("active"));
}

async function loadScheduleForSource(sourceId) {
  const container = document.getElementById("schedule-container");

  container.innerHTML = `
    <div class="schedule" id="schedule"></div>
  `;

  schedule = document.getElementById("schedule");
  buildScheduleGrid();
  applyModeToGrid(); // re-apply readonly after rebuild

  const res = await fetch(`/api/schedules/${sourceId}`);
  if (res.ok) {
    const data = await res.json();
    applySavedSchedule(data);
  }
}


function filterSources(query) {
  query = query.toLowerCase();
  document.querySelectorAll(".source-card").forEach(card => {
    const name = card.querySelector(".source-name").textContent.toLowerCase();
    card.style.display = name.includes(query) ? "" : "none";
  });
}


function buildScheduleGrid() {
  const days = ["sun","mon","tue","wed","thu","fri","sat"];
  const slotsPerDay = 96;
  const tooltip = document.getElementById("tooltip");

  let selectionBox = null;
  let startX = 0;
  let startY = 0;
  let dragMode = null;
  let initialSelection = new Map();

  // ---- HEADER ----
  schedule.appendChild(document.createElement("div")); // empty corner

  for (let h = 0; h < 24; h++) {
    const t = document.createElement("div");
    t.className = "time-header hour";
    t.textContent = formatHourLabel(h);
    t.style.gridColumn = "span 4";
    schedule.appendChild(t);
  }

  // ---- GRID ----
  days.forEach(day => {
    const d = document.createElement("div");
    d.className = "day";
    d.textContent = day;
    schedule.appendChild(d);

    for (let i = 0; i < slotsPerDay; i++) {
      const slot = document.createElement("div");
      slot.className = "slot";
      slot.dataset.day = day;
      slot.dataset.index = i;

      slot.addEventListener("click", () => {
        if (scheduleMode === "view") return; // 🔒 read-only
        if (!dragMode) slot.classList.toggle("selected");
      });

      slot.addEventListener("mousemove", e => {
        tooltip.style.display = "block";
        tooltip.innerHTML = `<b>${day}</b><br>${indexToTimeAMPM(i)} - ${indexToTimeAMPM(i + 1)}`;

        const padding = 12;
        const tooltipRect = tooltip.getBoundingClientRect();
        let x = e.clientX + padding;
        let y = e.clientY + padding;

        if (x + tooltipRect.width > window.innerWidth)  x = e.clientX - tooltipRect.width - padding;
        if (y + tooltipRect.height > window.innerHeight) y = e.clientY - tooltipRect.height - padding;

        tooltip.style.left = x + "px";
        tooltip.style.top  = y + "px";
      });

      slot.addEventListener("mouseleave", () => {
        tooltip.style.display = "none";
      });

      schedule.appendChild(slot);
    }
  });

  schedule.addEventListener("contextmenu", e => e.preventDefault());

  // ---- DRAG SELECT (edit mode only) ----
  schedule.addEventListener("mousedown", e => {
    if (scheduleMode === "view") return; // 🔒 read-only
    if (!e.target.classList.contains("slot")) return;

    document.body.classList.add("no-scroll");

    dragMode = e.button === 2 ? "unselect" : "select";
    startX = e.pageX;
    startY = e.pageY;

    initialSelection.clear();
    document.querySelectorAll(".slot").forEach(slot => {
      initialSelection.set(slot, slot.classList.contains("selected"));
    });

    selectionBox = document.createElement("div");
    selectionBox.className = "selection-box";
    document.body.appendChild(selectionBox);

    document.addEventListener("mousemove", onMouseMove);
    document.addEventListener("mouseup", onMouseUp);
  });

  function onMouseMove(e) {
    const x = Math.min(e.pageX, startX);
    const y = Math.min(e.pageY, startY);
    const w = Math.abs(e.pageX - startX);
    const h = Math.abs(e.pageY - startY);

    Object.assign(selectionBox.style, {
      left: x + "px", top: y + "px",
      width: w + "px", height: h + "px"
    });

    const rect = selectionBox.getBoundingClientRect();

    document.querySelectorAll(".slot").forEach(slot => {
      slot.classList.toggle("selected", initialSelection.get(slot));

      const r = slot.getBoundingClientRect();
      const hit =
        r.left < rect.right  && r.right  > rect.left &&
        r.top  < rect.bottom && r.bottom > rect.top;

      if (hit) slot.classList.toggle("selected", dragMode === "select");
    });
  }

  function onMouseUp() {
    if (selectionBox) selectionBox.remove();
    selectionBox = null;
    dragMode = null;
    initialSelection.clear();

    document.body.classList.remove("no-scroll");

    document.removeEventListener("mousemove", onMouseMove);
    document.removeEventListener("mouseup", onMouseUp);
  }
}

function applySavedSchedule(scheduleData) {
  Object.entries(scheduleData).forEach(([day, ranges]) => {
    ranges.forEach(range => {
      const start = time24ToIndex(range.from);
      const end   = time24ToIndex(range.to);

      for (let i = start; i < end; i++) {
        const slot = document.querySelector(
          `.slot[data-day="${day}"][data-index="${i}"]`
        );
        if (slot) slot.classList.add("selected");
      }
    });
  });
}


// ---------- TIME HELPERS ----------

function indexToTime24(i) {
  const h = Math.floor(i / 4);
  const m = (i % 4) * 15;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:00`;
}

function time24ToIndex(timeStr) {
  const [h, m] = timeStr.split(":").map(Number);
  return h * 4 + Math.floor(m / 15);
}

function indexToTimeAMPM(i) {
  let h = Math.floor(i / 4);
  let m = (i % 4) * 15;
  const ampm = h >= 12 ? "PM" : "AM";
  h = h % 12 || 12;
  return `${h}:${String(m).padStart(2, "0")} ${ampm}`;
}

function formatHourLabel(h) {
  const ampm = h >= 12 ? "PM" : "AM";
  const hour = h % 12 || 12;
  return `${hour} ${ampm}`;
}

function saveSchedule() {
  if (!selectedSourceIds.length) {
    alert("Please select at least one source");
    return;
  }

  const scheduleData = generateJSON();

  Promise.all(
    selectedSourceIds.map(sourceId =>
      fetch(`/api/schedules/${sourceId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(scheduleData)
      })
    )
  ).then(() => {
    alert("Schedule saved for selected sources");
  }).catch(() => {
    alert("Failed to save schedule");
  });
}

function generateJSON() {
  const days = ["sun","mon","tue","wed","thu","fri","sat"];
  const result = {};

  days.forEach(day => {
    const slots = [...document.querySelectorAll(`.slot[data-day="${day}"]`)];
    const selected = slots
      .filter(s => s.classList.contains("selected"))
      .map(s => parseInt(s.dataset.index))
      .sort((a, b) => a - b);

    if (!selected.length) return;

    result[day] = [];
    let start = selected[0];

    for (let i = 1; i <= selected.length; i++) {
      if (selected[i] !== selected[i - 1] + 1) {
        result[day].push({
          from: indexToTime24(start),
          to:   indexToTime24(selected[i - 1] + 1)
        });
        start = selected[i];
      }
    }
  });

  return result;
}