/*--------------------------Settings section---------------------------*/
async function loadSettings() {
  hideChannelSidebar();
  const res = await fetch('/api/settings');
  const data = await res.json();
  const container = document.getElementById('content');
  const savedBrowser = data.ytdlp_cookies_from_browser || '';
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
      <select id="ytdlpCookiesFromBrowser" style="width:300px;">
        <option value="">— None (public streams only) —</option>
        <option value="chrome">Chrome</option>
        <option value="firefox">Firefox</option>
      </select>
      <p style="font-size:0.9em; color:#bbb;">Optional. Browser to extract cookies from for age-gated / member-only YouTube content.</p>
    </div>
    <h3 class="headerWhite">YouTube Cookies — File Path</h3>
    <div style="margin-top:10px;">
      <input id="ytdlpCookiesFile" value="${data.ytdlp_cookies_file || ''}" placeholder="e.g., /path/to/cookies.txt" style="width:300px;">
      <p style="font-size:0.9em; color:#bbb;">Optional. Path to a Netscape-format cookies.txt file. Ignored if "Browser" is set.</p>
    </div>
    <button onclick="saveSettings()" style="margin-top:20px;">Save Settings</button>
  `;

  // Set the saved browser selection after rendering
  const browserSelect = document.getElementById('ytdlpCookiesFromBrowser');
  if (browserSelect) browserSelect.value = savedBrowser;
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