"""Desktop meeting capture controls on the Companion shell (#6770).

The runtime owns capture (``/api/companion/meeting-capture`` and its start/pause/resume/stop
commands, ``app.meeting_context.capture_controller``). This card shows the owner-approved
participant notice before anything starts, and Start stays disabled until the user ticks that the
participants were informed; the acknowledgement sent is the hash of the exact notice shown. The
user types the meeting's title and agenda (D7). While a meeting runs the card shows its state and
input source with only the controls the runtime offers, and links the meeting sidecar. All text is
set with textContent.
"""

from __future__ import annotations

import re

MEETING_CAPTURE_ENDPOINT = "/api/companion/meeting-capture"
MEETING_CAPTURE_CONTROL_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-capture/(?:start|pause|resume|stop|finalize)$"
)
#: How often the card re-reads the capture state while it is open.
MEETING_CAPTURE_REFRESH_MS = 3000


def meeting_capture_controls_markup() -> str:
    return f"""
        <section class="meeting-capture-card" data-testid="meeting-capture"
          data-endpoint="{MEETING_CAPTURE_ENDPOINT}" aria-label="Meeting capture">
          <button type="button" class="meeting-capture-open" data-testid="meeting-capture-open"
            aria-expanded="false" aria-controls="meeting-capture-body">Meeting capture</button>
          <div id="meeting-capture-body" hidden>
            <p class="meeting-capture-state" data-testid="meeting-capture-state" aria-live="polite"></p>
            <form class="meeting-capture-start" data-testid="meeting-capture-start">
              <label for="meeting-capture-language">Notice language</label>
              <select id="meeting-capture-language" data-testid="meeting-capture-language">
                <option value="sv">Svenska</option>
                <option value="en">English</option>
              </select>
              <blockquote class="meeting-capture-notice" data-testid="meeting-capture-notice"></blockquote>
              <label class="meeting-capture-ack">
                <input type="checkbox" data-testid="meeting-capture-acknowledge">
                I have shown this notice to the participants.
              </label>
              <label for="meeting-capture-title">Title</label>
              <input id="meeting-capture-title" type="text" maxlength="200" autocomplete="off"
                data-testid="meeting-capture-title">
              <label for="meeting-capture-agenda">Agenda</label>
              <textarea id="meeting-capture-agenda" rows="3" maxlength="2000"
                data-testid="meeting-capture-agenda"></textarea>
              <button type="submit" data-testid="meeting-capture-start-submit" disabled>Start meeting</button>
            </form>
            <div class="meeting-capture-controls" data-testid="meeting-capture-controls">
              <button type="button" data-command="pause" hidden>Pause</button>
              <button type="button" data-command="resume" hidden>Resume</button>
              <button type="button" data-command="stop" hidden>Stop</button>
              <button type="button" data-command="finalize" hidden>Save transcript</button>
            </div>
            <a class="meeting-capture-sidecar" data-testid="meeting-capture-sidecar" hidden>Open the meeting sidecar</a>
          </div>
        </section>"""


def meeting_capture_controls_style() -> str:
    return """
    /* ---- #6770 desktop meeting capture controls ---- */
    .meeting-capture-card { font-size: var(--text-sm); }
    .meeting-capture-open { background: none; border: 0; color: var(--fg-2); cursor: pointer; font: inherit; padding: 0; }
    .meeting-capture-card [hidden] { display: none !important; }
    .meeting-capture-start { display: grid; gap: 4px; margin: 6px 0; }
    .meeting-capture-start label { color: var(--fg-2); }
    .meeting-capture-notice { border-left: 2px solid var(--border); margin: 4px 0; padding-left: 8px; }
    .meeting-capture-controls { display: flex; gap: 6px; margin: 6px 0; }
    .meeting-capture-state { color: var(--fg-2); }
    .meeting-capture-state[data-tone="danger"] { color: var(--status-danger); }
"""


def meeting_capture_controls_script() -> str:
    return f"""
  <script>
  /* meeting-capture-controller (explicit start behind the notice; pause, resume, stop) */
  (function() {{
    var root = document.querySelector('[data-testid="meeting-capture"]');
    if (!root) {{ return; }}
    var endpoint = '{MEETING_CAPTURE_ENDPOINT}';
    var state = root.querySelector('[data-testid="meeting-capture-state"]');
    var form = root.querySelector('[data-testid="meeting-capture-start"]');
    var language = root.querySelector('[data-testid="meeting-capture-language"]');
    var notice = root.querySelector('[data-testid="meeting-capture-notice"]');
    var ack = root.querySelector('[data-testid="meeting-capture-acknowledge"]');
    var title = root.querySelector('[data-testid="meeting-capture-title"]');
    var agenda = root.querySelector('[data-testid="meeting-capture-agenda"]');
    var submit = root.querySelector('[data-testid="meeting-capture-start-submit"]');
    var sidecar = root.querySelector('[data-testid="meeting-capture-sidecar"]');
    var buttons = root.querySelectorAll('[data-command]');
    var notices = {{}};
    var timer = null;
    var busy = false;

    function setState(text, tone) {{
      state.textContent = text;
      if (tone) {{ state.setAttribute('data-tone', tone); }} else {{ state.removeAttribute('data-tone'); }}
    }}
    function resetAcknowledgement() {{
      // Each meeting needs its own confirmation that the participants were informed.
      ack.checked = false;
      submit.disabled = true;
    }}
    function showNotice() {{
      var shown = notices[language.value];
      notice.textContent = shown ? shown.text : '';
      resetAcknowledgement();
    }}
    function describe(capture) {{
      var text = capture.active ? 'Meeting ' + (capture.title || '(untitled)') + ': ' + capture.state : 'No meeting running.';
      if (capture.input_source && capture.active) {{ text += ' · ' + capture.input_source; }}
      if (capture.closed && !capture.finalization) {{
        text += ' · Stopped. Select the meeting vault and save the transcript.';
      }} else if (capture.finalization && capture.finalization.receipt) {{
        text += ' · Transcript saved.';
      }}
      if (capture.error) {{ text += ' · ' + capture.error; }}
      if (capture.processing_error) {{ text += ' · Some audio could not be transcribed.'; }}
      return text;
    }}
    function render(capture) {{
      var controls = capture.controls || [];
      var startOffered = controls.indexOf('start') >= 0;
      if (startOffered && form.hidden) {{ resetAcknowledgement(); }}  // a new meeting's form
      form.hidden = !startOffered;
      buttons.forEach(function(button) {{
        button.hidden = controls.indexOf(button.getAttribute('data-command')) < 0;
        button.disabled = busy;
      }});
      if (capture.meeting_id) {{
        sidecar.hidden = false;
        sidecar.setAttribute('href', '?meeting=' + encodeURIComponent(capture.meeting_id));
      }} else {{
        sidecar.hidden = true;
      }}
      setState(describe(capture), capture.error ? 'danger' : '');
    }}
    function refusal(response) {{
      return response.json().catch(function() {{ return {{}}; }}).then(function(body) {{
        var detail = body && body.detail;
        var message = detail && (detail.message || detail.error) || ('Request failed (' + response.status + ')');
        if (detail && detail.refusals) {{ message += ': ' + detail.refusals.join(', '); }}
        throw new Error(message);
      }});
    }}
    function load() {{
      return fetch(endpoint, {{credentials: 'same-origin'}}).then(function(response) {{
        if (!response.ok) {{ return refusal(response); }}
        return response.json();
      }}).then(function(body) {{
        var first = !Object.keys(notices).length;
        notices = body.notice.texts || {{}};
        if (first) {{ showNotice(); }}
        render(body.capture);
      }}).catch(function(error) {{ setState(error.message, 'danger'); }});
    }}
    function command(name, payload) {{
      busy = true;
      return fetch(endpoint + '/' + name, {{
        method: 'POST', credentials: 'same-origin',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(payload || {{}})
      }}).then(function(response) {{
        if (!response.ok) {{ return refusal(response); }}
        return response.json();
      }}).then(function(body) {{
        busy = false;
        render(body.capture);
        // Stopping never writes; saving the transcript is the separate governed step.
        if (name === 'stop' && (body.capture.controls || []).indexOf('finalize') >= 0) {{
          return command('finalize');
        }}
      }}).catch(function(error) {{
        busy = false;
        setState(error.message, 'danger');
        load();
      }});
    }}
    language.addEventListener('change', showNotice);
    ack.addEventListener('change', function() {{ submit.disabled = !ack.checked; }});
    form.addEventListener('submit', function(event) {{
      event.preventDefault();
      var shown = notices[language.value];
      if (!ack.checked || !shown) {{ return; }}
      var acknowledged = shown.sha256;
      resetAcknowledgement();  // spent on this start, whether it succeeds or not
      command('start', {{
        explicit_user_start: true,
        notice_language: language.value,
        acknowledged_notice_sha256: acknowledged,
        title: title.value,
        agenda: agenda.value
      }});
    }});
    buttons.forEach(function(button) {{
      button.addEventListener('click', function() {{ command(button.getAttribute('data-command')); }});
    }});
    var opener = root.querySelector('[data-testid="meeting-capture-open"]');
    var body = root.querySelector('#meeting-capture-body');
    opener.addEventListener('click', function() {{
      var open = opener.getAttribute('aria-expanded') !== 'true';
      opener.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
      if (timer) {{ window.clearInterval(timer); timer = null; }}
      if (open) {{ load(); timer = window.setInterval(load, {MEETING_CAPTURE_REFRESH_MS}); }}
    }});
  }})();
  </script>"""


__all__ = [
    "MEETING_CAPTURE_CONTROL_PATH_PATTERN",
    "MEETING_CAPTURE_ENDPOINT",
    "MEETING_CAPTURE_REFRESH_MS",
    "meeting_capture_controls_markup",
    "meeting_capture_controls_script",
    "meeting_capture_controls_style",
]
