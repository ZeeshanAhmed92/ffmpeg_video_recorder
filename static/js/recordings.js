/*--------------------------Recordings section---------------------------*/
// Enforce 2-hour (7200 seconds) maximum gap
const MAX_RANGE = 7200; // 2 hours in seconds

function localDateStr() {
  const d = new Date();
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}


 function secondsToAmPm(sec) {
    sec = Math.max(0, Math.min(sec, 86400));
    const h24 = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = Math.floor(sec % 60);
    const h12 = h24 % 12 || 12;
    const ampm = h24 < 12 ? 'AM' : 'PM';
    return `${String(h12).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')} ${ampm}`;
  }

  // Utility: HH:MM → seconds
  function timeToSeconds(time) {
    if (!time) return null;
    const [h, m] = time.split(':').map(Number);
    return h * 3600 + m * 60;
  }
function timeStringToSeconds(t) {
  if (typeof t === 'number') return t;
  if (!t) return 0;

  const parts = t.split(':').map(n => Number(n));

  if (parts.some(isNaN)) return 0;

  // hh:mm
  if (parts.length === 2) {
    const [hh, mm] = parts;
    return hh * 3600 + mm * 60;
  }

  // hh:mm:ss
  if (parts.length === 3) {
    const [hh, mm, ss] = parts;
    return hh * 3600 + mm * 60 + ss;
  }

  return 0;
}



function initSlider() {
  const sliderEl = document.getElementById('time-range-slider');
  const leftLabel = document.getElementById('slider-left-label');
const rightLabel = document.getElementById('slider-right-label');

  if (!sliderEl) return;

  // Utility: seconds → 12-hour AM/PM
 
  noUiSlider.create(sliderEl, {
    start: [0, MAX_RANGE], // 00:00 to 02:00
    connect: true,
    range: { min: 0, max: 86400 },
    step: 60,
   /* tooltips: [
      { to: v => secondsToAmPm(v) },
      { to: v => secondsToAmPm(v) }
    ],*/
    format: { to: v => Math.round(v), from: v => Number(v) }
  });

 
  // Store slider reference
  window.timeSlider = sliderEl.noUiSlider;
   // Sync slider → load on change
// Sync slider → update labels
window.timeSlider.on('update', (values) => {
  leftLabel.textContent = secondsToAmPm(values[0]);
  rightLabel.textContent = secondsToAmPm(values[1]);
});

let isAdjusting = false; // Prevent feedback loop

window.timeSlider.on('change', (values, handle) => {
  if (isAdjusting) return; // Skip if we're the ones setting

  isAdjusting = true;

  let [start, end] = values.map(v => Math.round(v));
  const diff = end - start;

  if (diff > MAX_RANGE) {
    if (handle === 0) {
      // User dragged START too far right → move END forward
      end = start + MAX_RANGE;
    } else {
      // User dragged END too far left → move START backward
      start = end - MAX_RANGE;
    }

    // Clamp to valid bounds
    start = Math.max(0, start);
    end = Math.min(86400, end);

    window.timeSlider.set([start, end]);
  }

  isAdjusting = false;
});
}

async function intRecordingPage() {
  const res = await fetch('/api/settings');
  const data = await res.json();
  let skipDuration = parseInt(data.skip_duration, 10);
  // Validate: must be a positive number
if (isNaN(skipDuration) || skipDuration <= 0) {
  skipDuration = 10; // default fallback
}

window.skip_duration = skipDuration;

  const container = document.getElementById('content');
  container.innerHTML = `
    <div class="video-container">
      <video id="video-player" class="video-js vjs-theme-fantasy" controls preload="auto" data-setup='{"playbackRates": [0.5, 1, 1.5, 2]}'>
        <p class="vjs-no-js">To view this video, enable JavaScript and consider upgrading to a web browser that supports HTML5 video.</p>
      </video>
    </div>
    <div class="bottom-panel">
      
    </div>
  `;

  if (window.player) {
    window.player.dispose();
    window.player = null;
  }

  // Initialize Video.js player. We replace the default progress bar with a
  // custom hour-long timeline rendered below the video (see mountHourTimeline).
  // liveTracker thresholds are set to Infinity so the player NEVER auto-snaps
  // the playhead to the live edge — otherwise our user-initiated seek-back
  // on a live HLS source gets immediately yanked forward.
  const player = videojs('video-player', {
    fluid: true,
    aspectRatio: '16:9',
    liveui: true,
    liveTracker: {
      trackingThreshold: Infinity,
      liveTolerance: Infinity
    },
    controlBar: {
      timeDivider: true,
      durationDisplay: true,
      currentTimeDisplay: true,
      progressControl: false,
      fullscreenToggle: true,
      playbackRateMenuButton: true,
      skipButtons: {
        forward: window.skip_duration,
        backward: window.skip_duration
      }
    },
    userActions: {
      hotkeys: true
    }
  });

  player.ready(function() {
  this.hotkeys({
    volumeStep: 0.1,
    seekStep: 5,
    enableModifiersForNumbers: false,
    alwaysCaptureHotkeys: true,
    enableFullscreen: true,
    enableVolumeScroll: true,
    enableNumbers: true,

    playPauseKey: function(e) {
    if (e.which === 32 || e.which === 75) { // space or K
      const player = videojs.getPlayer('video-player');
      if (player.paused()) {
        player.play();
      } else {
        player.pause();
      }
      return true;
    }
    return false;
  },
    fullscreenKey: function(e) {
      // 'f'
      return e.which === 70;
    },
    seekStep: window.skip_duration, // seconds per arrow press
    rewindKey: function(e) {
      // Left arrow
      return e.which === 37;
    },
    forwardKey: function(e) {
      // Right arrow
      return e.which === 39;
    }
  });

  // -----------------------------------------------------
    //  LOW-LATENCY / SMOOTH SEEK SETTINGS FOR VIDEO.JS VHS
    // -----------------------------------------------------
    const tech = player.tech({ IWillNotUseThisInPlugins: true });

    if (tech && tech.vhs) {
        tech.vhs.xhr.beforeRequest = function (opt) {
            delete opt.timeout;  // no timeout — large .ts files need time to download
            return opt;
        };
    }
});

  // Force control bar to always be visible
  player.controlBar.show();
  player.controlBar.el().style.display = 'flex';
  player.on('userinactive', function() {
    player.controlBar.show();
  });

  window.player = player;

  // Define custom Source Dropdown component
  const Component = videojs.getComponent('Component');
  
 
  
  
  // Define custom Overlay Message component
  class OverlayMessage extends Component {
    constructor(player, options) {
      super(player, options);
      this.addClass('vjs-overlay-message');
      this.el().id = 'overlay-message';
      this.el().style.cssText = `
        position: absolute;
        top: 35%;
        left: 50%;
        transform: translate(-50%, -50%);
        background: rgba(0, 0, 0, 0.7);
        color: white;
        padding: 10px 20px;
        border-radius: 5px;
        font-size: 1.5em;
        z-index: 100;
        display: none;
      `;
      this.el().textContent = 'Select source and date to load recordings';
    }
    
    setMessage(message) {
      this.el().textContent = message;
      this.el().style.display = 'block';
    }
    
    hideMessage() {
      this.el().style.display = 'none';
    }


  }
  
  // Register components
  videojs.registerComponent('OverlayMessage', OverlayMessage);
  
  // Add to control bar and player
  player.addChild('OverlayMessage', {}, 0);

  // Hide overlay when video plays
  player.on('play', () => {
    player.getChild('OverlayMessage').hideMessage();
  });


  const controlBar = player.getChild('controlBar');
  // Remove SourceDropdown and DatePicker from control bar
if (controlBar.getChildById('SourceDropdown')) {
  controlBar.removeChild('SourceDropdown');
}
if (controlBar.getChildById('DatePicker')) {
  controlBar.removeChild('DatePicker');
}

// Create bottom panel and insert after video container
const videoContainer = document.querySelector('.video-container');
const bottomPanel = document.createElement('div');
bottomPanel.className = 'bottom-panel';
bottomPanel.innerHTML = `
  <div class="bottom-row top-row">
    <div class="control-group">
      <span class="control-label">Date</span>
      <input type="date" id="date-picker" value="${localDateStr()}" />
    </div>

    <div class="control-group">
        
        <label class="white-label" style="display:flex;align-items:center;gap:6px;margin-bottom:6px;font-size:12px;">
            <input type="checkbox" id="capture-from-input-time" />
            Manual Input Time
          </label>
        <div class="button-group trim-group">
          
          <!-- Capture Mode Group (buttons + labels) -->
          <div id="capture-mode-group" style="display: none;">
            <button id="trim-start-btn"
                    onclick="trim_start_btn_clicked(this)"
                    class="quick-load-btn">
              Trim Start
            </button>
            <span id="trim-start-label" class="trim-time-label">--:--</span>

            <button id="trim-stop-btn"
                    onclick="trim_stop_btn_clicked(this)"
                    class="quick-load-btn">
              Trim Stop
            </button>
            <span id="trim-stop-label" class="trim-time-label">--:--</span>
          </div>

          <!-- Manual Input Mode Group (time inputs) -->
          <div id="manual-input-group">
            <label class="trim-time-label" >Start Time:</label>
            <input type="time" id="trim-start-time" oninput="onManualTimeInputChange()"  class="time-input" step="1" />

            <label class="trim-time-label" >End Time:</label>
            <input type="time" id="trim-end-time" oninput="onManualTimeInputChange()" class="time-input" step="1" />
          </div>

          <button id="add-to-download-btn"
                  onclick="add_to_download_btn_clicked()"
                  class="quick-load-btn">
            Add to Download
          </button>

        </div>
      </div>
  </div>

  <div style="margin-top:5px;" class="bottom-row bottom-row-controls">
    <div class="control-group time-slider-group">
      <span class="control-label">Choose slider to play Specific time</span>
      <div class="slider-wrapper">
        <span id="slider-left-label">12:00 AM</span>
        <div id="time-range-slider"></div>
        <span id="slider-right-label">11:59 PM</span>
      </div>
    </div>

    <div style="padding-top:12px;" class="button-group">
      <button id="quick-load-btn" class="quick-load-btn">
        Play Selected Time
      </button>
    </div>
  </div>
`;

videoContainer.parentNode.insertBefore(bottomPanel, videoContainer.nextSibling);

//document.getElementById('source-select').addEventListener('change', loadRecordingSlots);

// Re-attach event listeners
const loadRecording = () => window.loadRecordingForTimeRange();

/*document.getElementById('source-select').addEventListener('change', loadList);
document.getElementById('date-picker').addEventListener('change', loadList);
document.getElementById('time-from').addEventListener('change', loadList);
document.getElementById('time-to').addEventListener('change', loadList);*/
document.getElementById('quick-load-btn').addEventListener('click', loadRecording);
/*document.getElementById('quick-download-btn').addEventListener('click', async () => {
  const source = document.getElementById('source-select').value;
  const date = document.getElementById('date-picker').value;
  const values = window.timeSlider ? window.timeSlider.get() : [0, 86340];
  const fromSec = Math.round(values[0]);
  const toSec = Math.round(values[1]);

  const overlay = window.player.getChild('OverlayMessage');
  const rightbar = document.querySelector('.rightbar');

  if (!source || !date) {
    overlay.setMessage('⚠️ Please select a source and date first');
    return;
  }

  overlay.setMessage('⏳ Preparing download...');

  try {
    const response = await fetch(`/api/download_video?source=${source}&date=${date}&from=${fromSec}&to=${toSec}&session_id=${window.SESSION_ID}`);
    const result = await response.json();

    if (response.ok && result.download_url) {
      overlay.setMessage('✅ Download ready — starting...');
      const a = document.createElement('a');
      a.href = result.download_url;
      a.download = result.download_url.split('/').pop();
      document.body.appendChild(a);
      a.click();
      a.remove();
    } else {
      overlay.setMessage(`❌ ${result.error || 'Failed to prepare video'}`);
    }

  } catch (error) {
    console.error('Download error:', error);
    overlay.setMessage(`❌ Error: ${error.message}`);
  }
});*/

  // toggle enable/disable of time inputs
  // Toggle between capture mode and manual input mode
const captureCheckbox = document.getElementById('capture-from-input-time');
const captureModeGroup = document.getElementById('capture-mode-group');
const manualInputGroup = document.getElementById('manual-input-group');

function updateTimeInputState() {
  const manualTime = captureCheckbox.checked;
  
  if (manualTime) {
    // Manual input mode → show time inputs, hide buttons
    manualInputGroup.style.display = '';
    captureModeGroup.style.display = 'none';
  } else {
    // Capture mode → show buttons, hide time inputs
    manualInputGroup.style.display = 'none';
    captureModeGroup.style.display = '';
  }
}

captureCheckbox.addEventListener('change', updateTimeInputState);
updateTimeInputState(); // init




  updateTrimButtonStates();

  initSlider();

  intCahnnelSideBar();

  const rightbar = document.querySelector('.rightbar');
  rightbar.innerHTML = '<h3>Recordings</h3><p>Select source and date</p>';
    
}

async function loadRecordingForTimeRange() {
  const source = window.selectedSource;
  const date = document.getElementById('date-picker').value;
  const values = window.timeSlider ? window.timeSlider.get() : [0, 86340];
  const fromSec = Math.round(values[0]);
  const toSec = Math.round(values[1]);



  const overlay = window.player.getChild('OverlayMessage');
  const rightbar = document.querySelector('.rightbar');
  
  if (!source || !date) {
    overlay.setMessage('Select source and date to load recordings');
    rightbar.innerHTML = '<h3>Recordings</h3><p>Select source and date</p>';
    return;
  }

  loadAndPlaySlot(source,date,fromSec,toSec);
  highlightCurrentlyPlayingSlotOnGallery(fromSec,toSec);
}
function highlightCurrentlyPlayingSlotOnGallery(fromSec, toSec) {
  const cards = document.querySelectorAll('.thumbnail-card');

  cards.forEach(card => {
    const slot = JSON.parse(card.getAttribute('data-slot'));
    const start = slot.from_sec || 0;
    const end = slot.to_sec || 0;

    // Highlight if any overlap with current play range
    // (start of slot <= end of play range) && (end of slot >= start of play range)
    const overlaps = start <= toSec && end >= fromSec;

    if (overlaps) {
      card.classList.add('active');
    } else {
      card.classList.remove('active');
    }
  });
}

async function loadRecordingSlots(opts = {}) {
  // opts.silent=true → background refresh: don't disturb overlay/active card.
  const source = window.selectedSource;
  const date = document.getElementById('date-picker').value;

  const overlay = window.player.getChild('OverlayMessage');
  const rightbar = document.querySelector('.rightbar');

  if (!source || !date) {
    if (!opts.silent) {
      overlay.setMessage('⚠️ Please select source and date first');
      rightbar.innerHTML = '<h3>Recording Slots</h3><p>Select source and date</p>';
    }
    stopLiveSlotPolling();
    return;
  }

  if (!opts.silent) {
    overlay.setMessage('🔍 Loading recording slots...');
    rightbar.innerHTML = '<h3>Recording Slots</h3><p>Loading...</p>';
  }

  try {
    const response = await fetch(
      `/api/recording_slots?source=${source}&date=${date}&session_id=${window.SESSION_ID}`
    );
    const slots = await response.json();

    if (!Array.isArray(slots) || slots.length === 0) {
      if (!opts.silent) {
        overlay.setMessage('❌ No slots found');
        rightbar.innerHTML = '<h3>Recording Slots</h3><p>No slots found</p>';
      }
      stopLiveSlotPolling();
      return;
    }

    // Sort by start time
    slots.sort((a, b) => (a.from_sec || 0) - (b.from_sec || 0));

    // Preserve which card is currently active across a silent refresh.
    const activeFromSec = (() => {
      const el = document.querySelector('.thumbnail-card.active');
      if (!el) return null;
      try { return JSON.parse(el.getAttribute('data-slot')).from_sec; }
      catch { return null; }
    })();

    if (!opts.silent) {
      overlay.setMessage(`✅ Found ${slots.length} slot(s)`);
    }

    buildRecordingSlotsGallery(slots, rightbar);

    if (activeFromSec !== null) {
      document.querySelectorAll('.thumbnail-card').forEach(c => {
        try {
          const s = JSON.parse(c.getAttribute('data-slot'));
          if (s.from_sec === activeFromSec) c.classList.add('active');
        } catch {}
      });
    }

    // Gallery rebuild wipes the trim section — re-mount it if we had clips.
    if (typeof trimClips !== 'undefined' && trimClips.length > 0) {
      updateTrimListUI();
    }

    // Refresh the mounted hour timeline so its yellow shrinks / green grows
    // as the recording extends.
    refreshActiveTimelineFromSlots(slots);

    // Keep polling while any live slot is present so its end time keeps
    // moving with wallclock.
    if (slots.some(s => s.is_live)) {
      startLiveSlotPolling();
    } else {
      stopLiveSlotPolling();
    }

  } catch (error) {
    if (!opts.silent) {
      overlay.setMessage(`❌ Error loading slots: ${error.message}`);
      rightbar.innerHTML = '<h3>Recording Slots</h3><p>Error loading slots</p>';
    }
    console.error('Slot load error:', error);
  }
}

function startLiveSlotPolling() {
  if (window._liveSlotPollTimer) return;
  window._liveSlotPollTimer = setInterval(() => {
    loadRecordingSlots({ silent: true });
  }, 10000);
}

function stopLiveSlotPolling() {
  if (window._liveSlotPollTimer) {
    clearInterval(window._liveSlotPollTimer);
    window._liveSlotPollTimer = null;
  }
}

function buildRecordingSlotsGallery(slots, container) {
  let html = '';

  function formatTime(seconds) {
    if (seconds == null || isNaN(seconds)) return '--:-- --';
    const date = new Date(seconds * 1000); // convert sec → ms
    return date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true, timeZone: 'UTC' });
  }

  // HH:MM:SS in 12-hour format — used for missing-segment ranges where second
  // precision matters.
  function formatTimePrecise(seconds) {
    if (seconds == null || isNaN(seconds)) return '--:--:--';
    return secondsToAmPm(seconds);
  }

  function formatDuration(seconds) {
    seconds = Math.max(0, Math.round(seconds));
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    if (m && s) return `${m}m ${s}s`;
    if (m) return `${m}m`;
    return `${s}s`;
  }

  slots.forEach(slot => {
    const start = formatTime(slot.from_sec);
    const end = formatTime(slot.to_sec);
    const missing = slot.missing_sec || 0;
    const gaps = Array.isArray(slot.gaps) ? slot.gaps : [];
    const isLive = !!slot.is_live;

    let missingHtml = '';
    if (missing > 0) {
      const gapsList = gaps.map(g => {
        const reasonStr = g.reason ? ` — ${g.reason}` : '';
        return `<div class="gap-item">Missing: ${formatTimePrecise(g.from_sec)} → ${formatTimePrecise(g.to_sec)} (${formatDuration(g.to_sec - g.from_sec)})${reasonStr}</div>`;
      }).join('');
      missingHtml = `
        <div class="slot-missing">⚠ ${formatDuration(missing)} missing</div>
        ${gapsList}
      `;
    }

    const liveBadge = isLive ? `<span class="live-badge">● LIVE</span>` : '';
    const classes = ['thumbnail-card'];
    if (missing > 0) classes.push('has-gaps');
    if (isLive) classes.push('is-live');

    html += `
      <div class="${classes.join(' ')}"
           data-slot='${JSON.stringify(slot)}'
           onclick="playSlotCliked(this)">
        <div class="time-info">
          <span class="time-range">${start} - ${end} ${liveBadge}</span>
          ${missingHtml}
        </div>
      </div>
    `;
  });

  container.innerHTML = `<h3>Recording Slots</h3><div class="gallery">${html}</div>`;
}

/*--------------------- Hour Timeline (custom playbar) ---------------------*/
const HOUR_SECS = 3600;

// Wall-clock seconds within today, derived from local clock.
function nowSecOfDay() {
  const d = new Date();
  return d.getHours() * 3600 + d.getMinutes() * 60 + d.getSeconds();
}

// Returns [[from_w, to_w], ...] in wall-clock seconds — the recorded
// (non-gap) intervals within the slot, sorted.
function computeRecordedIntervals(slot) {
  const out = [];
  let cursor = slot.from_sec;
  const gaps = (slot.gaps || []).slice().sort((a, b) => a.from_sec - b.from_sec);
  for (const g of gaps) {
    if (g.from_sec > cursor) out.push([cursor, g.from_sec]);
    cursor = Math.max(cursor, g.to_sec);
  }
  if (cursor < slot.to_sec) out.push([cursor, slot.to_sec]);
  return out;
}

function unmountHourTimeline() {
  const el = document.getElementById('hour-timeline');
  if (el && el.parentNode) el.parentNode.removeChild(el);
  if (window.player) {
    const map = {
      _timelineTimeUpdateHandler: 'timeupdate',
      _timelineEndedHandler:      'ended',
      _timelineDurChangeHandler:  'durationchange',
      _timelineErrorHandler:      'error',
    };
    Object.entries(map).forEach(([k, evt]) => {
      if (window.player[k]) {
        window.player.off(evt, window.player[k]);
        window.player[k] = null;
      }
    });
    window.player.timelineMeta = null;
  }
}

function mountHourTimeline(slot, recording, player) {
  const videoContainer = document.querySelector('.video-container');
  if (!videoContainer) return;

  let el = document.getElementById('hour-timeline');
  if (!el) {
    el = document.createElement('div');
    el.id = 'hour-timeline';
    el.className = 'hour-timeline';
    videoContainer.parentNode.insertBefore(el, videoContainer.nextSibling);
  }

  const hourStart = Math.floor(slot.from_sec / HOUR_SECS) * HOUR_SECS;
  // Extend to cover the full slot range (supports multi-hour slider plays).
  const rawEnd = Math.max(slot.to_sec, hourStart + HOUR_SECS);
  const hourEnd = Math.ceil(rawEnd / HOUR_SECS) * HOUR_SECS;

  // The backend now hands us one source descriptor per recorded interval.
  // Each is independently playable — clicking the bar finds the right source
  // and swaps; reaching `ended` auto-advances to the next source (skipping
  // gaps). If the slot is live and the recording's live HLS is available,
  // the last source is the live HLS.
  const sources = (recording.sources && recording.sources.length)
    ? recording.sources.map(s => ({
        wallStart: s.wallStart,
        wallEnd:   s.wallEnd,
        url:       s.url,
        type:      s.type,
        isLive:    !!s.isLive,
      }))
    : [{
        wallStart: slot.from_sec,
        wallEnd:   slot.to_sec,
        url:       recording.playlist_url,
        type:      recording.type || 'video/mp4',
        isLive:    !!recording.is_live,
      }];

  player.timelineMeta = {
    el,
    slot,
    hourStart,
    hourEnd,
    totalSecs: hourEnd - hourStart,
    recordedIntervals: computeRecordedIntervals(slot),
    sources,
    currentSourceIdx: 0,
    pendingSeekWall: null,
  };

  renderTimelineBands();
  installTimelineHandlers(player);
}

function renderTimelineBands() {
  const meta = window.player && window.player.timelineMeta;
  if (!meta || !meta.el) return;

  const { slot, hourStart, hourEnd, totalSecs } = meta;
  meta.recordedIntervals = computeRecordedIntervals(slot);

  const now = nowSecOfDay();
  const bands = [];
  const push = (kind, sW, eW) => { if (eW > sW) bands.push({ kind, sW, eW }); };

  // Pre-slot: red filler from hour start to actual recording start.
  push('red', hourStart, slot.from_sec);

  // Walk recorded vs gap inside [from_sec, to_sec].
  let cursor = slot.from_sec;
  const gaps = (slot.gaps || []).slice().sort((a, b) => a.from_sec - b.from_sec);
  for (const g of gaps) {
    push('green', cursor, g.from_sec);
    push('red',   g.from_sec, g.to_sec);
    cursor = g.to_sec;
  }
  push('green', cursor, slot.to_sec);

  // After slot end: live=yellow future, non-live=red unrecorded tail.
  if (slot.is_live) {
    if (now > slot.to_sec) push('green', slot.to_sec, now);
    push('yellow', Math.max(slot.to_sec, now), hourEnd);
  } else {
    push('red', slot.to_sec, hourEnd);
  }

  const html = bands.map(b => {
    const left  = ((b.sW - hourStart) / totalSecs) * 100;
    const width = ((b.eW - b.sW)       / totalSecs) * 100;
    const minW  = b.kind === 'red' ? 'min-width:3px;' : '';
    return `<div class="band ${b.kind}" data-from="${b.sW}" data-to="${b.eW}" `
         + `title="${fmtAMPM(b.sW)} – ${fmtAMPM(b.eW)}" `
         + `style="left:${left}%;width:${width}%;${minW}"></div>`;
  }).join('');

  meta.el.innerHTML =
    html
    + `<div class="playhead" id="hour-timeline-playhead">`
    +   `<span class="playhead-label" id="hour-timeline-playhead-label"></span>`
    + `</div>`
    + renderTimelineTicks(hourStart, totalSecs);

  updatePlayhead();
}

function fmtHHMMSS(sec) {
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function renderTimelineTicks(hourStart, totalSecs) {
  // Scale tick interval to always produce ~12 ticks, rounded to nearest minute.
  const rawInterval = totalSecs / 12;
  const tickSec = Math.max(60, Math.round(rawInterval / 60) * 60);
  const tickCount = Math.round(totalSecs / tickSec);
  let html = '';
  for (let i = 0; i <= tickCount; i++) {
    const pct = (i * tickSec / totalSecs) * 100;
    const sec = hourStart + i * tickSec;
    const major = (i % 3 === 0);
    const label = major ? fmtTickLabel(sec) : '';
    html += `<span class="tick ${major ? 'major' : ''}" style="left:${pct}%">${label}</span>`;
  }
  return html;
}

function fmtTickLabel(sec) {
  const h24 = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const h12 = h24 % 12 || 12;
  const ampm = h24 < 12 ? 'AM' : 'PM';
  return `${h12}:${String(m).padStart(2, '0')} ${ampm}`;
}

function fmtAMPM(sec) {
  return secondsToAmPm(Math.max(0, Math.min(86400, Math.round(sec))));
}

function installTimelineHandlers(player) {
  const meta = player.timelineMeta;
  if (!meta || !meta.el) return;

  meta.el.onclick = (e) => onTimelineClick(e, player);

  // Remove prior bindings before re-attaching.
  if (player._timelineTimeUpdateHandler) player.off('timeupdate',     player._timelineTimeUpdateHandler);
  if (player._timelineEndedHandler)      player.off('ended',          player._timelineEndedHandler);
  if (player._timelineDurChangeHandler)  player.off('durationchange', player._timelineDurChangeHandler);
  if (player._timelineErrorHandler)      player.off('error',          player._timelineErrorHandler);

  player._timelineTimeUpdateHandler = () => {
    updatePlayhead();
    // Belt-and-suspenders auto-advance: if we're within 0.3 s of the current
    // (non-live) source's wallEnd, switch to the next one. Some files have
    // an unreliable `ended` event (fragmented MP4 with empty_moov, browser
    // stalls before reaching the last frame), and that would otherwise leave
    // playback frozen at the gap edge.
    const m = player.timelineMeta;
    if (!m) return;
    const src = m.sources[m.currentSourceIdx];
    if (!src || src.isLive) return;
    const wallNow = playerTimeToWall(player.currentTime(), m);
    if (wallNow === null) return;
    if (src.wallEnd !== null && src.wallEnd !== undefined
        && wallNow >= src.wallEnd - 0.3
        && m.currentSourceIdx + 1 < m.sources.length) {
      onSourceEnded(player);
    }
  };
  player._timelineEndedHandler      = () => onSourceEnded(player);
  player._timelineDurChangeHandler  = () => onTimelineDurationChange(player);
  // Auto-skip on playback error too. Without this, a bad fragment in one
  // archive file leaves the player frozen and the rest of the slot can't
  // be played. Advancing past the broken file is the safer default — the
  // user can always click the bar to revisit.
  player._timelineErrorHandler = () => {
    // Clear the Video.js error state immediately so its "unplayable" overlay
    // never appears — we handle the bad fragment by auto-advancing instead.
    player.error(null);
    const m = player.timelineMeta;
    if (!m) return;
    const next = m.currentSourceIdx + 1;
    if (next < m.sources.length) {
      const nextSrc = m.sources[next];
      switchToSource(next, nextSrc.wallStart, player);
    }
  };

  player.on('timeupdate',     player._timelineTimeUpdateHandler);
  player.on('ended',          player._timelineEndedHandler);
  player.on('durationchange', player._timelineDurChangeHandler);
  player.on('error',          player._timelineErrorHandler);
}

// Locate the source covering a given wall-clock time. Returns the index in
// meta.sources or -1 if no source covers that time (gap / future / pre-slot).
function findSourceIdxForWall(wall, sources) {
  for (let i = 0; i < sources.length; i++) {
    const s = sources[i];
    const end = (s.wallEnd === null || s.wallEnd === undefined) ? Infinity : s.wallEnd;
    if (s.wallStart <= wall && wall < end) return i;
  }
  return -1;
}

function onTimelineClick(e, player) {
  const meta = player.timelineMeta;
  if (!meta || !meta.el) return;

  const band = e.target.closest('.band');
  if (!band) return;
  if (band.classList.contains('red') || band.classList.contains('yellow')) return;

  const rect = meta.el.getBoundingClientRect();
  const x = e.clientX - rect.left;
  const wall = meta.hourStart + Math.max(0, Math.min(1, x / rect.width)) * meta.totalSecs;

  const idx = findSourceIdxForWall(wall, meta.sources);
  if (idx < 0) return;

  if (idx === meta.currentSourceIdx) {
    seekWithinCurrentSource(wall, player);
  } else {
    switchToSource(idx, wall, player);
  }
}

function seekWithinCurrentSource(wall, player) {
  const meta = player.timelineMeta;
  const src = meta.sources[meta.currentSourceIdx];
  if (!src) return;

  const target = wallToPlayerTime(wall, meta);
  if (target === null || isNaN(target)) return;

  const dur = player.duration();
  if (!src.isLive && (isNaN(dur) || dur <= 0 || target > dur - 0.1)) {
    // Defer if metadata not yet loaded (NaN/0) or target is beyond written
    // duration (growing live-archive file).  onTimelineDurationChange retries.
    meta.pendingSeekWall = wall;
    return;
  }
  meta.pendingSeekWall = null;

  const wasPaused = player.paused();

  if (src.isLive) {
    // Live HLS: VHS races our seek with its playlist-update cycle. Pause
    // first, seek via the underlying HTML5 element directly (bypasses the
    // VideoJS wrapper's live-tracking logic), then verify-and-retry on a
    // short timer so a transient drift back to live edge gets reverted.
    try { player.pause(); } catch (e) {}
    const tech = player.tech && player.tech({ IWillNotUseThisInPlugins: true });
    const el = tech && tech.el_;
    const setT = (t) => {
      if (el) el.currentTime = t;
      else player.currentTime(t);
    };
    setT(target);
    setTimeout(() => {
      if (Math.abs(player.currentTime() - target) > 1.0) setT(target);
      if (!wasPaused) {
        try { player.play(); } catch (e) {}
      }
    }, 80);
    return;
  }

  player.currentTime(target);
  if (wasPaused) player.play();
}

function switchToSource(idx, seekToWall, player) {
  const meta = player.timelineMeta;
  if (!meta) return;
  const src = meta.sources[idx];
  if (!src) return;

  meta.currentSourceIdx = idx;
  meta.pendingSeekWall = seekToWall;

  // Pause first so VideoJS doesn't auto-resume the new src at time 0
  // before our seek lands.
  try { player.pause(); } catch (e) {}

  // Re-evaluate the player-time target each time we try — it depends on
  // the new source's seekable range for live HLS, which only becomes
  // available after the source loads.
  const applySeek = () => {
    const tgt = wallToPlayerTime(seekToWall, meta);
    if (tgt === null || isNaN(tgt) || tgt <= 0.05) return;
    if (Math.abs(player.currentTime() - tgt) > 0.5) {
      player.currentTime(tgt);
    }
  };

  const onReady = () => {
    player.off('canplay', onReady);
    applySeek();
    // Verify the seek stuck — VideoJS sometimes resets it during the
    // post-load settle.
    setTimeout(applySeek, 60);
    meta.pendingSeekWall = null;
    player.play();
    updatePlayhead();
  };
  player.on('canplay', onReady);

  // Earlier hint — apply the seek as soon as the metadata is in. This
  // catches browsers that finalize the seek before `canplay`.
  player.one('loadedmetadata', applySeek);

  // For HTML5 MP4, append a media-fragment (#t=<sec>) so the browser opens
  // the file already positioned at the target — eliminates the brief flash
  // of "play from 0" between src change and our JS seek. Native MP4 honors
  // this; VHS/HLS doesn't, so omit it for HLS sources.
  let srcUrl = src.url;
  if (src.type === 'video/mp4') {
    const preTarget = Math.max(0, seekToWall - src.wallStart);
    if (preTarget > 0.05) srcUrl = `${src.url}#t=${preTarget.toFixed(3)}`;
  }

  player.src({ src: srcUrl, type: src.type });
}

function onSourceEnded(player) {
  const meta = player.timelineMeta;
  if (!meta) return;
  const next = meta.currentSourceIdx + 1;
  if (next >= meta.sources.length) return;
  // Auto-advance to the next recorded interval. The wall-clock gap between
  // the previous source's wallEnd and the next's wallStart is the recorded
  // gap — by jumping straight to the next source's wallStart we effectively
  // "skip" that red region in playback.
  const nextSrc = meta.sources[next];
  switchToSource(next, nextSrc.wallStart, player);
}

function onTimelineDurationChange(player) {
  const meta = player.timelineMeta;
  if (!meta || meta.pendingSeekWall === null) return;
  const target = wallToPlayerTime(meta.pendingSeekWall, meta);
  if (target === null || isNaN(target)) return;
  const dur = player.duration();
  if (!isNaN(dur) && dur >= target - 0.1) {
    meta.pendingSeekWall = null;
    player.currentTime(target);
    if (player.paused()) player.play();
  }
}

function wallToPlayerTime(wall, meta) {
  const src = meta.sources[meta.currentSourceIdx];
  if (!src) return null;
  if (src.isLive) {
    const seek = window.player.seekable();
    if (!seek || !seek.length) return null;
    const target = seek.end(0) - (nowSecOfDay() - wall);
    return Math.max(seek.start(0), Math.min(target, seek.end(0)));
  }
  return Math.max(0, wall - src.wallStart);
}

function playerTimeToWall(playerT, meta) {
  const src = meta.sources[meta.currentSourceIdx];
  if (!src) return null;
  if (src.isLive) {
    const seek = window.player.seekable();
    if (!seek || !seek.length) return null;
    return nowSecOfDay() - (seek.end(0) - playerT);
  }
  return src.wallStart + playerT;
}

function updatePlayhead() {
  const meta = window.player && window.player.timelineMeta;
  if (!meta || !meta.el) return;
  const head = meta.el.querySelector('#hour-timeline-playhead');
  if (!head) return;
  const wall = playerTimeToWall(window.player.currentTime(), meta);
  if (wall === null || isNaN(wall)) return;
  const pct = ((wall - meta.hourStart) / meta.totalSecs) * 100;
  const clamped = Math.max(0, Math.min(100, pct));
  head.style.left = `${clamped}%`;
  const label = head.querySelector('#hour-timeline-playhead-label');
  if (label) {
    label.textContent = fmtHHMMSS(wall);
    // Keep the label inside the bar at the edges so it doesn't clip out of view.
    label.style.transform =
      clamped < 6  ? 'translateX(0)'
    : clamped > 94 ? 'translateX(-100%)'
    :                'translateX(-50%)';
  }
}

// Called after silent slot poll: find the matching slot and re-render bands
// so yellow shrinks / green grows as the recording extends.
function refreshActiveTimelineFromSlots(slots) {
  const meta = window.player && window.player.timelineMeta;
  if (!meta || !meta.slot) return;
  const match = (slots || []).find(s =>
    s.from_sec === meta.slot.from_sec &&
    s.source   === meta.slot.source   &&
    s.date     === meta.slot.date
  );
  if (!match) return;
  meta.slot = match;
  renderTimelineBands();
}
/*------------------------ end Hour Timeline section -----------------------*/

 function playSlotCliked(element) {
  const slot = JSON.parse(element.getAttribute('data-slot'));

  // Remove highlight from all
  document.querySelectorAll('.thumbnail-card').forEach(c => c.classList.remove('active'));

  // Highlight clicked slot
  element.classList.add('active');

  const source = slot.source;
  const date = slot.date;
  const fromSec = Math.round(slot.from_sec);
  const toSec = Math.round(slot.to_sec);

  const overlay = window.player.getChild('OverlayMessage');

  if (!source || !date) {
    overlay.setMessage('No Valid chennel and date to load recordings');
    return;
  }

  overlay.setMessage('🔍 Loading recordings...');

  loadAndPlaySlot(source, date, fromSec, toSec, slot);
}

async function loadAndPlaySlot(source, date, fromSec, toSec, slotForTimeline){

    const overlay = window.player.getChild('OverlayMessage');

try {
    const response = await fetch(`/api/recordings?source=${source}&date=${date}&from=${fromSec}&to=${toSec}&session_id=${window.SESSION_ID}`);
    const recordings = await response.json();

    if (recordings.length === 0) {
      overlay.setMessage('❌ No recordings found');
      return;
    }

    overlay.setMessage(`✅ Found ${recordings.length} recording(s)`);

    // Determine playlist URL based on transcode requirement
    let playlistUrl = recordings[0].playlist_url;

    if (recordings[0].transcode) {
      // Add transcode parameter to playlist URL
      playlistUrl = `${recordings[0].playlist_url}?transcode=true`;
      overlay.setMessage(`▶️ Playing (transcoding) from ${recordings[0].from_time}`);
    } else {
      overlay.setMessage(`▶️ Playing recording from ${recordings[0].from_time}`);
    }

    // Server picks between direct MP4 (single-file slot, instant load) and HLS
    // (multi-file concat). Fall back to HLS mime if the server didn't say.
    const mimeType = recordings[0].type || 'application/x-mpegURL';

    window.player.src({
      src: playlistUrl,
      type: mimeType,
    });

    window.player.play();
    overlay.hideMessage();
    window.player.trimMeta = {
      source,
      date,
      fromSec,
      toSec
    };

    // Mount the timeline for both slot clicks and slider plays.
    // For slider plays slotForTimeline is absent, so build a synthetic slot
    // covering the full selected range so the seek bar spans multiple hours.
    const slotToMount = slotForTimeline || {
      from_sec: fromSec,
      to_sec:   toSec,
      source,
      date,
      gaps:     [],
      is_live:  recordings.some(r => r.is_live),
    };
    mountHourTimeline(slotToMount, recordings[0], window.player);

     // Update trim button states after video is loaded
    updateTrimButtonStates();

  } catch (error) {
    overlay.setMessage(`❌ Error: ${error.message}`);
    console.error('Recording load error:', error);
  }
}

function buildPlayListGallery(recordings, container, append = false) {
  let html = '';

  recordings.forEach(rec => {
    const startTime = rec.from_time 
      ? new Date(`1970-01-01T${rec.from_time}`).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true }) 
      : '--:-- --';
    const endTime = rec.to_time 
      ? new Date(`1970-01-01T${rec.to_time}`).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true }) 
      : '--:-- --';    
    html += `
      <div class="thumbnail-card" data-recording='${JSON.stringify(rec)}' onclick="playRecordingFromGallery(this)">
        <div class="time-info">
          <span class="time-range">${startTime} - ${endTime}</span>
        </div>
      </div>
    `;
  });

  if (append) {
    container.querySelector('.gallery').insertAdjacentHTML('beforeend', html);
  } else {
    container.innerHTML = `<h3>Recordings</h3><div class="gallery">${html}</div>`;
  }
}

function playRecordingFromGallery(element) {
  const recording = JSON.parse(element.getAttribute('data-recording'));
  
  // Remove active class from all cards
  document.querySelectorAll('.thumbnail-card').forEach(card => card.classList.remove('active'));
  
  // Add active class to clicked card
  element.classList.add('active');
  
  // Determine playlist URL based on transcode requirement
  let playlistUrl = recording.playlist_url;
  const overlay = window.player.getChild('OverlayMessage');
  
  if (recording.transcode) {
    // Add transcode parameter to playlist URL
    playlistUrl = `${recording.playlist_url}?transcode=true`;
    overlay.setMessage(`▶️ Playing (transcoding) from ${recording.from_time}`);
  } else {
    overlay.setMessage(`▶️ Playing recording from ${recording.from_time}`);
  }
  
  // Load recording into player
  window.player.src({
    src: playlistUrl,
    type: 'application/x-mpegURL'
  });
  
  window.player.play();
  overlay.hideMessage();   

}

async function loadNextRecordings(source, date, lastEndSec, durationSec) {
  try {
    const overlay = window.player.getChild('OverlayMessage');
    const rightbar = document.querySelector('.rightbar');

    // Compute next 3 segments
    const nextRanges = [
      [lastEndSec, lastEndSec + durationSec],
      [lastEndSec + durationSec, lastEndSec + durationSec * 2],
      [lastEndSec + durationSec * 2, lastEndSec + durationSec * 3]
    ];

    let allNext = [];
    for (const [from, to] of nextRanges) {
      const res = await fetch(`/api/recordings?source=${source}&date=${date}&from=${Math.round(from)}&to=${Math.round(to)}&session_id=${window.SESSION_ID}`);
      const recs = await res.json();
      allNext = allNext.concat(recs);
    }

    if (allNext.length > 0) {
      overlay.setMessage(`📺 Loaded ${allNext.length} more recordings`);
      allNext.sort((a, b) => parseInt(a.id) - parseInt(b.id));
      buildPlayListGallery(allNext, rightbar, true); // append new recordings
    }

  } catch (err) {
    console.error('Next recordings load error:', err);
  }
}


/*--------------------------trim section----------------------------*/
let trimStartTime = null;
let trimClips = [];


function updateTrimButtonStates1() {
  const startBtn = document.getElementById('trim-start-btn');
  const stopBtn = document.getElementById('trim-stop-btn');
  
  if (!startBtn || !stopBtn) return;
  
  // Enable trim start only if video is loaded
  const videoLoaded = window.player && window.player.trimMeta;
  startBtn.disabled = !videoLoaded;
  
  // Enable trim stop only if video is loaded
  stopBtn.disabled = !videoLoaded ;
}
function updateTrimButtonStates() {
  const startBtn  = document.getElementById('trim-start-btn');
  const stopBtn   = document.getElementById('trim-stop-btn');
  const addBtn    = document.getElementById('add-to-download-btn');
  const startTime = document.getElementById('trim-start-time');
  const endTime   = document.getElementById('trim-end-time');

  if (!startBtn || !stopBtn) return;

  const videoLoaded      = window.player && window.player.trimMeta;
  const sourceSelected   = !!window.selectedSource;
  const trimInProgress   = trimStartTime !== null;
  const trimStopCaptured = window._trimStopTime !== undefined;

  // Capture mode buttons
  startBtn.disabled = !videoLoaded;
  stopBtn.disabled  = !videoLoaded;

  // Manual input fields — disabled if no source selected
  if (startTime) startTime.disabled = !sourceSelected;
  if (endTime)   endTime.disabled   = !sourceSelected;

  // Add to Download — disabled if no source, or times not captured
  if (addBtn) addBtn.disabled = !sourceSelected || !trimStopCaptured || trimStartTime === null;
}

function trim_start_btn_clicked() {
  if (!window.player) return;
  const meta = window.player.trimMeta;
  const timelineMeta = window.player.timelineMeta;

  let absStart;
  if (timelineMeta && timelineMeta.sources) {
    absStart = Math.round(playerTimeToWall(window.player.currentTime(), timelineMeta));
    trimStartTime = absStart - (meta.fromSec || 0);
  } else {
    trimStartTime = window.player.currentTime();
    absStart = Math.round((meta.fromSec || 0) + trimStartTime);
  }
  document.getElementById('trim-start-label').textContent = secondsToAmPm(absStart % 86400);
  updateTrimButtonStates();
}

function trim_stop_btn_clicked() {
  if (!window.player || trimStartTime === null) return;
  const meta = window.player.trimMeta;
  const timelineMeta = window.player.timelineMeta;

  window._trimDate = meta.date;
  window._trimFromSec = meta.fromSec || 0;

  let absStop;
  if (timelineMeta && timelineMeta.sources) {
    absStop = Math.round(playerTimeToWall(window.player.currentTime(), timelineMeta));
    window._trimStopTime = absStop - window._trimFromSec;
  } else {
    window._trimStopTime = window.player.currentTime();
    absStop = Math.round(window._trimFromSec + window._trimStopTime);
  }
  document.getElementById('trim-stop-label').textContent = secondsToAmPm(absStop % 86400);
  updateTrimButtonStates();
}

function onManualTimeInputChange() {
  trimStartTime = timeStringToSeconds(document.getElementById('trim-start-time').value);
  window._trimStopTime = timeStringToSeconds(document.getElementById('trim-end-time').value);
  window._trimFromSec = 0;
  window._trimDate = document.getElementById('date-picker').value;
  updateTrimButtonStates();
}

function add_to_download_btn_clicked() {
  if (trimStartTime === null || window._trimStopTime === undefined) {
    alert('Please set both Trim Start and Trim Stop time first');
    return;
  }

  if (window._trimStopTime <= trimStartTime) {
    alert('Stop time must be greater than start time');
    return;
  }


  const source = window.selectedSource;
  const date = window._trimDate;
  const fromSec = window._trimFromSec || 0;

  const absStart = Math.round(fromSec + trimStartTime);
  const absStop  = Math.round(fromSec + window._trimStopTime);

  const trimObj = {
    start_sec: absStart,
    stop_sec: absStop,
    source,
    date
  };

  trimClips.push(trimObj);

  // Reset state
  trimStartTime = null;
  window._trimStopTime = undefined;
  window._trimDate = undefined;
  window._trimFromSec = undefined;

  // Reset labels
  document.getElementById('trim-start-label').textContent = '--:--';
  document.getElementById('trim-stop-label').textContent = '--:--';

  console.log('Trim added:', trimObj);
  updateTrimListUI();
  updateTrimButtonStates(); 

}

function updateTrimListUI() {
  let rightbar = document.querySelector('.rightbar');
  if (!rightbar) return;

  let trimSection = rightbar.querySelector('.trim-section');
  if (!trimSection) {
    // Create trim section container if missing
    trimSection = document.createElement('div');
    trimSection.className = 'trim-section';
    trimSection.innerHTML = `
      <h3>Trim Clips</h3>
      <div class="trim-list"></div>
      <div class="trim-actions-bottom">
        <button id="download-all-trims">Download All</button>
        <button id="clear-all-trims">Clear All</button>
      </div>
    `;
    rightbar.appendChild(trimSection);

    // Add event listeners for buttons
    trimSection.querySelector('#download-all-trims').addEventListener('click', downloadAllTrims);
    trimSection.querySelector('#clear-all-trims').addEventListener('click', clearAllTrims);
  }

  const trimListDiv = trimSection.querySelector('.trim-list');
  trimListDiv.innerHTML = '';

  trimClips.forEach((clip, idx) => {
     const startLabel = secondsToAmPm(clip.start_sec % 86400); // keep within 24h
     const stopLabel = secondsToAmPm(clip.stop_sec % 86400);


    const clipEl = document.createElement('div');
    clipEl.className = 'trim-item';
    clipEl.innerHTML = `
      <div class="trim-info">
        <div><b>${clip.source}</b> — ${clip.date}</div>
        <div>[${startLabel} - ${stopLabel}]</div>
      </div>

      <div class="trim-actions">
        <button class="download-trim" data-idx="${idx}">
          <span class="btn-text">Download</span>
          <span class="btn-spinner"></span>
        </button>
        <button class="close-trim" data-idx="${idx}" title="Remove this trim">×</button>
      </div>
    `;


    trimListDiv.appendChild(clipEl);
  });

  // Attach download handlers
  trimListDiv.querySelectorAll('.download-trim').forEach(btn => {
    btn.addEventListener('click', e => {
      const idx = e.currentTarget.dataset.idx; // ✅ FIX
      downloadTrim(Number(idx));
    });
  });


  // Attach close (remove) handlers
  trimListDiv.querySelectorAll('.close-trim').forEach(btn => {
    btn.addEventListener('click', e => {
      const idx = e.target.dataset.idx;
      removeTrim(idx);
    });
  });
}
function clearAllTrims() {
  if (trimClips.length === 0) return;

  if (!confirm('Are you sure you want to clear all trimmed clips?')) return;

  trimClips = [];
  updateTrimListUI();
}

function removeTrim(idx) {
  trimClips.splice(idx, 1);
  updateTrimListUI();
}
/*
async function downloadTrim(idx) {
  const clip = trimClips[idx];
  if (!clip) return;
  const url = `/api/download_video?source=${clip.source}&date=${clip.date}&from=${clip.start_sec}&to=${clip.stop_sec}&session_id=${window.SESSION_ID}`;

  try {
    const res = await fetch(url);
    const data = await res.json();

    if (!res.ok) {
      alert(`Error: ${data.error || 'Failed to download'}`);
      return;
    }

    // Trigger browser download
    const link = document.createElement('a');
    link.href = data.download_url;
    link.download = `${clip.source}_${clip.date}_${clip.start_sec}-${clip.stop_sec}.mp4`;
    document.body.appendChild(link);
    link.click();
    link.remove();

  } catch (err) {
    console.error("Download failed", err);
  }
}*/
async function downloadTrim(idx) {
  const clip = trimClips[idx];
  if (!clip) { console.warn('downloadTrim: no clip at idx', idx); return; }

  const btn    = document.querySelector(`.download-trim[data-idx="${idx}"]`);
  const textEl = btn?.querySelector('.btn-text');

  const setLabel = (txt) => { if (textEl) textEl.textContent = txt; };

  if (btn) { btn.disabled = true; btn.classList.add('loading'); }
  setLabel('Preparing…');

  const apiUrl =
    `/api/download_video?source=${encodeURIComponent(clip.source)}` +
    `&date=${encodeURIComponent(clip.date)}` +
    `&from=${clip.start_sec}` +
    `&to=${clip.stop_sec}` +
    `&session_id=${window.SESSION_ID}`;

  console.log('[download] calling API:', apiUrl);

  try {
    const res  = await fetch(apiUrl);
    const text = await res.text();
    let data;
    try { data = JSON.parse(text); }
    catch(e) { throw new Error(`Server error (${res.status}): ${text.slice(0,200)}`); }

    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);

    console.log('[download] API ok, download_url:', data.download_url);
    setLabel('Downloading…');

    await downloadFile(data.download_url,
      `${clip.source}_${clip.date}_${clip.start_sec}-${clip.stop_sec}.mp4`
    );

    if (btn) { btn.classList.remove('loading'); btn.classList.add('done'); }
    setLabel('✓ Done');

  } catch (err) {
    console.error('[download] failed:', err);
    if (btn) { btn.disabled = false; btn.classList.remove('loading'); }
    setLabel('Download');
    alert('Download failed: ' + err.message);
  }
}

function downloadFile(url, filename) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('GET', url, true);
    xhr.responseType = 'blob';

    xhr.onload = () => {
      if (xhr.status === 200) {
        const blobUrl = URL.createObjectURL(xhr.response);
        const a = document.createElement('a');
        a.href = blobUrl;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(blobUrl);
        resolve();
      } else {
        reject(new Error(`File fetch returned HTTP ${xhr.status}`));
      }
    };

    xhr.onerror = () => reject(new Error('Network error fetching file'));
    xhr.send();
  });
}



async function downloadAllTrims() {
  if (trimClips.length === 0) return;
   for (const [i, clip] of trimClips.entries()) {
    await downloadTrim(i); // sequential (keeps FFmpeg load controlled)
  }
}
/*------------------------------------------------------------------------------------------*/


/*---------------------channel serach sidebar------------------ */
window.selectedSource = null;   // will hold the record_folder_name

async function loadChannelList() {
  try {
    const [sourcesRes] = await Promise.all([fetch('/api/sources')]);
    const sources = await sourcesRes.json();

    const channelListEl = document.getElementById('channel_list');
    channelListEl.innerHTML = '';                     // clear previous

    sources.forEach(s => {
      const li = document.createElement('li');
      li.innerHTML = `
        <div class="channel-item" data-source="${s.record_folder_name}">
          <div class="channel-item-name">
            <i class="fa-solid fa-tv"></i> ${s.name}
          </div>
          <div class="channel-item-info">
            Folder: ${s.record_folder_name}
          </div>
        </div>
      `;
      li.dataset.source = s.record_folder_name;      // store the key
      li.title = s.name;

      li.addEventListener('click', () => selectChannel(li, s));
      channelListEl.appendChild(li);
    });
  } catch (err) {
    console.error('Failed to load channels:', err);
  }
}

function selectChannel(liElement, sourceObj) {

 if (window.player) {
    window.player.pause();

    // Reset player without triggering MEDIA_ERR_SRC_NOT_SUPPORTED
    window.player.reset();

    // Clear trim state
    window.player.trimMeta = null;
    trimStartTime = null;
    trimClips = [];
    updateTrimListUI();
// Disable trim buttons when no video is loaded
    updateTrimButtonStates();

    // Tear down the per-slot hour timeline.
    unmountHourTimeline();
    // Show overlay message
    const overlay = window.player.getChild('OverlayMessage');
    if (overlay) {
      overlay.setMessage('Select source and date to load recordings');
    }
  }

  
  // Remove active from **all .channel-item** (not the <li>)
  document.querySelectorAll('.channel-item').forEach(el => el.classList.remove('active'));


  const channelItem = liElement.querySelector('.channel-item');   // <-- get the inner div
  if (channelItem) channelItem.classList.add('active');

  // Store globally
  window.selectedSource = sourceObj.record_folder_name;

  // Auto-jump to the most recent date that has recordings for this source
  autoLoadLatestDate(sourceObj.record_folder_name);
}

async function autoLoadLatestDate(source) {
  try {
    const res = await fetch(`/api/recording_dates?source=${encodeURIComponent(source)}`);
    const dates = await res.json();
    if (Array.isArray(dates) && dates.length > 0) {
      document.getElementById('date-picker').value = dates[0]; // most recent first
    }
  } catch (e) {
    console.warn('Could not fetch recording dates:', e);
  }
  loadRecordingSlots();
}

// Function to show channel sidebar
function showChannelSidebar() {
    const channelSidebar = document.getElementById('channel_sidebar');
    if (channelSidebar) {
        channelSidebar.classList.add('visible');
    }
}


// Function to handle channel selection
function onChannelSelected(channel) {
    console.log('Channel selected:', channel);
    // Add your custom logic here
    // For example, load recordings for this channel
}



function intCahnnelSideBar() {
    
    // Show channel sidebar
    showChannelSidebar();
    
   loadChannelList();
}
/* --------------------------------------------------------------
   Search filter (optional – keep it if you want live search)
   -------------------------------------------------------------- */
// Search: filter channels as user types
document.getElementById('channelSearchInput')?.addEventListener('input', e => {
  const term = e.target.value.toLowerCase().trim();
  document.querySelectorAll('#channel_list li').forEach(li => {
    const text = li.textContent.toLowerCase();
    li.style.display = text.includes(term) ? '' : 'none';
  });
});
/*------------------------------------------------------------------------------------------*/


// Global arrow key seek — works even when player doesn't have focus
document.addEventListener('keydown', function(e) {
  const player = window.player;
  if (!player || !player.el()) return;

  // Ignore if user is typing in an input/textarea/select
  const tag = document.activeElement?.tagName?.toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;

  if (e.which === 37) {
    // Left arrow → seek backward
    e.preventDefault();
    player.currentTime(Math.max(0, player.currentTime() - window.skip_duration));
  } else if (e.which === 39) {
    // Right arrow → seek forward
    e.preventDefault();
    player.currentTime(Math.min(player.duration() || Infinity, player.currentTime() + window.skip_duration));
  } else if (e.which === 32 || e.which === 75) {
    // Space or K → play/pause
    e.preventDefault();
    player.paused() ? player.play() : player.pause();
  } else if (e.which === 70) {
    // F → fullscreen
    e.preventDefault();
    player.isFullscreen() ? player.exitFullscreen() : player.requestFullscreen();
  }
});



