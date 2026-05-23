/*--------------------------Settings section---------------------------*/
async function loadSettings() {
  hideChannelSidebar();
  // Load settings + browser availability in parallel — the dropdown is
  // built only from browsers that actually have a cookie DB on disk, so
  // the user can't pick one that will silently fail.
  const [settingsRes, browsersRes] = await Promise.all([
    fetch('/api/settings'),
    fetch('/api/cookies/browsers'),
  ]);
  const data = await settingsRes.json();
  const browsers = await browsersRes.json();
  const container = document.getElementById('content');
  const savedBrowser = data.ytdlp_cookies_from_browser || '';

  const browserOptions = [
    '<option value="">— None (public streams only, ads inserted) —</option>',
    ...browsers.map(b => {
      const tag = b.installed ? '' : ' — not installed';
      const disabled = b.installed ? '' : ' disabled';
      return `<option value="${b.value}"${disabled}>${b.label}${tag}</option>`;
    }),
  ].join('');

  container.innerHTML = `
    <h1 class="headerWhite">Settings</h1>
    <h3 class="headerWhite">Recording Folder Path</h3>
    <div style="margin-top:10px;">
      <input id="recordingFolder" value="${data.recording_folder}" placeholder="e.g., C:/Users/Videos/recordings or F:/recordings" style="width:300px;">
      <p style="font-size:0.9em; color:#bbb;">Enter the full path to the folder where recordings will be saved. Ensure the server has write access.</p>
    </div>
    <br>
    <h3 class="headerWhite" >Recording Chunk Duration (seconds)</h3>
    <div style="margin-top:10px;">
      <input id="chunkDuration" type="number" value="${data.chunk_duration}" min="1" max="300" style="width:100px;">
      <p style="font-size:0.9em; color:#bbb;">Duration of each video segment file (e.g., 30 seconds). Used in FFmpeg -segment_time.</p>
    </div>
    <h3 class="headerWhite" >Video Forward/Backward Skip Duration(seconds)</h3>
    <div style="margin-top:10px;">
      <input id="skipDuration" type="number" value="${data.skip_duration}" min="1" max="300" style="width:100px;">
      <p style="font-size:0.9em; color:#bbb;">Duration of Video Forward/Backward using Keyboard  (e.g., 5 seconds). Used in Video Player Forward/Backward .</p>
    </div>
    <h3 class="headerWhite">YouTube Cookies — Browser</h3>
    <div style="margin-top:10px;">
      <select id="ytdlpCookiesFromBrowser" style="width:300px;">${browserOptions}</select>
      <p style="font-size:0.9em; color:#bbb;">Only browsers with a cookie database on this host are selectable.
        Premium-authenticated cookies give an ad-free CDN playlist for YouTube live recordings.</p>
      <div style="margin-top:8px;">
        <input id="cookieTestUrl" type="text" style="width:420px;"
               placeholder="https://www.youtube.com/watch?v=...  (optional — uses first configured YouTube source if blank)">
        <button type="button" onclick="testCookies()" style="margin-left:8px;">Test cookies</button>
      </div>
      <div id="cookieTestResult" style="margin-top:8px; font-family:monospace; font-size:0.85em;"></div>
    </div>
    <h3 class="headerWhite">YouTube Cookies — File Path</h3>
    <div style="margin-top:10px;">
      <input id="ytdlpCookiesFile" value="${data.ytdlp_cookies_file || ''}" placeholder="e.g., /path/to/cookies.txt" style="width:300px;">
      <p style="font-size:0.9em; color:#bbb;">Optional. Path to a Netscape-format cookies.txt file. Used only if "Browser" is "None".</p>
    </div>
    <button onclick="saveSettings()" style="margin-top:20px;">Save Settings</button>
  `;

  // Set the saved browser selection after rendering. If the previously-saved
  // browser is no longer installed, the dropdown will fall back to "None".
  const browserSelect = document.getElementById('ytdlpCookiesFromBrowser');
  if (browserSelect) {
    const opt = browserSelect.querySelector(`option[value="${savedBrowser}"]:not([disabled])`);
    browserSelect.value = opt ? savedBrowser : '';
  }
}

async function testCookies() {
  const browser = document.getElementById('ytdlpCookiesFromBrowser').value.trim();
  const cookiefile = document.getElementById('ytdlpCookiesFile').value.trim();
  const test_url = (document.getElementById('cookieTestUrl')?.value || '').trim();
  const result = document.getElementById('cookieTestResult');
  result.innerHTML = '<span style="color:#999;">Testing… (yt-dlp probe, up to ~30 s)</span>';

  let res;
  try {
    res = await fetch('/api/cookies/test', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({browser, cookiefile, test_url}),
    });
  } catch (e) {
    result.innerHTML = `<span style="color:#f55;">Request failed: ${e.message}</span>`;
    return;
  }
  const r = await res.json();
  const ok = (b) => b ? '<span style="color:#10b981;">✓</span>'
                       : '<span style="color:#f55;">✗</span>';
  const lines = [];
  if (r.error) {
    lines.push(`<span style="color:#f55;">✗ ${escapeHtml(r.error)}</span>`);
  }
  if (r.cookies_extracted !== null && r.cookies_extracted !== undefined) {
    const decErr = r.decryption_errors || 0;
    lines.push(`${decErr === 0 ? ok(true) : ok(false)} Cookies extracted: ${r.cookies_extracted}` +
               (decErr ? ` <span style="color:#f55;">(${decErr} could not be decrypted — install secretstorage?)</span>` : ''));
  }
  if (browser || cookiefile) {
    lines.push(`${ok(r.found_account_cookies)} YouTube account cookies recognized`);
    lines.push(`${ok(r.premium)} YouTube Premium subscription detected`);
  }
  lines.push(`${ok(!!r.js_runtime)} JS runtime: ${r.js_runtime || 'none (install node)'}`);
  lines.push(`${ok(r.n_challenge_solved)} n-challenge solved (needs node + yt-dlp-ejs)`);
  if (r.resolved_format) {
    lines.push(`${ok(true)} Resolved format: ${escapeHtml(r.resolved_format)}`);
  }
  if (r.test_url) {
    lines.push(`<span style="color:#999;">test url: ${escapeHtml(r.test_url)}</span>`);
  }
  result.innerHTML = lines.join('<br>');
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function saveSettings() {
  const recording_folder = document.getElementById('recordingFolder').value;
  const chunk_duration = parseInt(document.getElementById('chunkDuration').value);
  const skip_duration = parseInt(document.getElementById('skipDuration').value);
  const ytdlp_cookies_from_browser = document.getElementById('ytdlpCookiesFromBrowser').value.trim();
  const ytdlp_cookies_file = document.getElementById('ytdlpCookiesFile').value.trim();

  if (!recording_folder || isNaN(chunk_duration)) return alert("Fill all fields correctly");
  await fetch('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({recording_folder, chunk_duration, skip_duration, ytdlp_cookies_from_browser, ytdlp_cookies_file})
  });
  alert("Settings saved!");
}