"""Desktop meeting capture controls on the Companion shell (#6770, #6774).

The runtime owns capture (``/api/companion/meeting-capture`` and its start/pause/resume/stop
commands, ``app.meeting_context.capture_controller``). Until this device has acknowledged the
owner-approved participant notice, the card shows it and Start stays disabled until the user ticks
that the participants are informed; the acknowledgement sent is the hash of the exact notice shown,
and the runtime records it for the device. After that, Start is one click (#6774). Title and agenda
are optional and can be edited while the meeting runs and after it stops. While a meeting runs the
card shows its state and input source with only the controls the runtime offers, and links the
meeting sidecar. All text is set with textContent.
"""

from __future__ import annotations

import re

MEETING_CAPTURE_ENDPOINT = "/api/companion/meeting-capture"
MEETING_CAPTURE_CONTROL_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-capture/(?:start|pause|resume|stop|finalize|metadata)$"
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
              <div class="meeting-capture-notice-block" data-testid="meeting-capture-notice-block">
                <label for="meeting-capture-language">Notice language</label>
                <select id="meeting-capture-language" data-testid="meeting-capture-language">
                  <option value="sv">Svenska</option>
                  <option value="en">English</option>
                </select>
                <blockquote class="meeting-capture-notice" data-testid="meeting-capture-notice"></blockquote>
                <label class="meeting-capture-ack">
                  <input type="checkbox" data-testid="meeting-capture-acknowledge">
                  I inform the participants of this notice. Asked once on this device.
                </label>
              </div>
              <label for="meeting-capture-title">Title (optional)</label>
              <input id="meeting-capture-title" type="text" maxlength="200" autocomplete="off"
                data-testid="meeting-capture-title">
              <label for="meeting-capture-agenda">Agenda (optional)</label>
              <textarea id="meeting-capture-agenda" rows="3" maxlength="2000"
                data-testid="meeting-capture-agenda"></textarea>
              <button type="submit" data-testid="meeting-capture-start-submit" disabled>Start meeting</button>
            </form>
            <form class="meeting-capture-details" data-testid="meeting-capture-details" hidden>
              <label for="meeting-capture-edit-title">Title</label>
              <input id="meeting-capture-edit-title" type="text" maxlength="200" autocomplete="off"
                data-testid="meeting-capture-edit-title">
              <label for="meeting-capture-edit-agenda">Agenda</label>
              <textarea id="meeting-capture-edit-agenda" rows="2" maxlength="2000"
                data-testid="meeting-capture-edit-agenda"></textarea>
              <button type="submit" data-testid="meeting-capture-details-save">Save details</button>
            </form>
            <div class="meeting-capture-controls" data-testid="meeting-capture-controls">
              <button type="button" data-command="pause" hidden>Pause</button>
              <button type="button" data-command="resume" hidden>Resume</button>
              <button type="button" data-command="stop" hidden>Stop</button>
              <button type="button" data-command="finalize" hidden>Save transcript</button>
            </div>
            <div class="meeting-capture-unsaved" data-testid="meeting-capture-unsaved" hidden></div>
            <a class="meeting-capture-sidecar" data-testid="meeting-capture-sidecar" hidden>Open the meeting sidecar</a>
          </div>
        </section>"""


def meeting_capture_controls_style() -> str:
    return """
    /* ---- #6770 desktop meeting capture controls ---- */
    .meeting-capture-card { font-size: var(--text-sm); }
    .meeting-capture-open { background: none; border: 0; color: var(--fg-2); cursor: pointer; font: inherit; padding: 0; }
    .meeting-capture-card [hidden] { display: none !important; }
    .meeting-capture-start, .meeting-capture-details, .meeting-capture-notice-block { display: grid; gap: 4px; margin: 6px 0; }
    .meeting-capture-start label, .meeting-capture-details label { color: var(--fg-2); }
    .meeting-capture-notice { border-left: 2px solid var(--border); margin: 4px 0; padding-left: 8px; }
    .meeting-capture-unsaved { display: grid; gap: 4px; margin: 6px 0; }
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
    var noticeBlock = root.querySelector('[data-testid="meeting-capture-notice-block"]');
    var details = root.querySelector('[data-testid="meeting-capture-details"]');
    var editTitle = root.querySelector('[data-testid="meeting-capture-edit-title"]');
    var editAgenda = root.querySelector('[data-testid="meeting-capture-edit-agenda"]');
    var acknowledged = false;
    var shownMeeting = null;
    var shownNoticeSha = null;  // the hash of the text on screen; only this is ever acknowledged
    var unsaved = root.querySelector('[data-testid="meeting-capture-unsaved"]');
    var shownUnsaved = null;
    var buttons = root.querySelectorAll('[data-command]');
    var notices = {{}};
    var timer = null;
    var busy = false;

    function setState(text, tone) {{
      state.textContent = text;
      if (tone) {{ state.setAttribute('data-tone', tone); }} else {{ state.removeAttribute('data-tone'); }}
    }}
    function resetAcknowledgement() {{
      // Until this device has acknowledged the notice, each start needs the tick again.
      ack.checked = false;
      submit.disabled = !acknowledged;
    }}
    function showNotice() {{
      var shown = notices[language.value];
      notice.textContent = shown ? shown.text : '';
      shownNoticeSha = shown ? shown.sha256 : null;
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
      if (capture.waiting_segments) {{
        text += ' · Audio is not being saved right now (' + capture.waiting_segments + ' waiting). The hub keeps trying.';
      }}
      if (capture.lost_segments) {{ text += ' · Audio lost: ' + capture.lost_segments + ' part(s).'; }}
      if (capture.transcription_failing) {{
        text += ' · The audio is saved, but transcription is failing.';
      }} else if (capture.processing_error && !capture.lost_segments) {{
        text += ' · Some audio could not be transcribed.';
      }}
      return text;
    }}
    function renderUnsaved(meetings) {{
      // Rebuilt only when the list changes, so a refresh never takes a button from under a click.
      var key = JSON.stringify(meetings);
      if (key === shownUnsaved) {{ return; }}
      shownUnsaved = key;
      unsaved.textContent = '';
      unsaved.hidden = !meetings.length;
      meetings.forEach(function(meeting) {{
        var row = document.createElement('div');
        var name = document.createElement('span');
        name.textContent = 'Not saved: ' + (meeting.title || '(untitled)') + ' ';
        var save = document.createElement('button');
        save.type = 'button';
        save.textContent = 'Save transcript';
        save.addEventListener('click', function() {{
          command('finalize', {{meeting_id: meeting.meeting_id}});
        }});
        row.appendChild(name);
        row.appendChild(save);
        unsaved.appendChild(row);
      }});
    }}
    function render(capture) {{
      renderUnsaved(capture.unsaved_meetings || []);
      var controls = capture.controls || [];
      var startOffered = controls.indexOf('start') >= 0;
      if (startOffered && form.hidden) {{ resetAcknowledgement(); }}  // a new meeting's form
      form.hidden = !startOffered;
      noticeBlock.hidden = acknowledged;
      submit.disabled = !(acknowledged || ack.checked);
      details.hidden = !capture.meeting_id;
      if (capture.meeting_id && capture.meeting_id !== shownMeeting) {{
        // Fill the details once per meeting so a refresh never overwrites the user's typing.
        shownMeeting = capture.meeting_id;
        editTitle.value = capture.title || '';
        editAgenda.value = capture.agenda || '';
      }}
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
      var trouble = capture.error || capture.waiting_segments || capture.lost_segments || capture.transcription_failing;
      setState(describe(capture), trouble ? 'danger' : '');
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
        notices = body.notice.texts || {{}};
        acknowledged = !!body.notice_acknowledgement;
        var current = notices[language.value];
        // First load, or the notice text changed: show the new text and ask again.
        if (!current || current.sha256 !== shownNoticeSha) {{ showNotice(); }}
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
        if (name === 'start') {{ title.value = ''; agenda.value = ''; return load(); }}
        if (name === 'stop' && (body.capture.controls || []).indexOf('finalize') >= 0) {{
          return command('finalize', {{meeting_id: body.capture.meeting_id}});
        }}
        return true;
      }}).catch(function(error) {{
        busy = false;
        setState(error.message, 'danger');
        load();
        return false;
      }});
    }}
    language.addEventListener('change', showNotice);
    ack.addEventListener('change', function() {{ submit.disabled = !ack.checked; }});
    form.addEventListener('submit', function(event) {{
      event.preventDefault();
      var payload = {{explicit_user_start: true, title: title.value, agenda: agenda.value}};
      if (!acknowledged) {{
        if (!ack.checked || !shownNoticeSha) {{ return; }}
        payload.notice_language = language.value;
        payload.acknowledged_notice_sha256 = shownNoticeSha;
        resetAcknowledgement();  // spent on this start, whether it succeeds or not
      }}
      command('start', payload);
    }});
    details.addEventListener('submit', function(event) {{
      event.preventDefault();
      command('metadata', {{title: editTitle.value, agenda: editAgenda.value}}).then(function(saved) {{
        if (!saved) {{ return; }}  // refused: keep what the user typed
        shownMeeting = null;  // show what the runtime kept (a cleared title gets its default)
        return load();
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
