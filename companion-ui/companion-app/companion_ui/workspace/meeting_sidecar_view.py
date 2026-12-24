"""MCA-S8 rail card: the private, read-only meeting sidecar on the Companion shell (#6708).

The runtime owns the sidecar rules (``GET /api/companion/meeting-sidecar/<meeting_id>``,
``app.meeting_context.sidecar_cards``). This module renders the API's cards with textContent:
headline, a "Stale" marker on any card that is not live, the source/interpretation label and the
source links. Answers to the user's direct questions (MCA-S9, #6709) are listed first with their
status label, so an unsupported or withheld answer reads as such and never as fact. Cards
declare no action. The one input is the user's own direct question (#6763): it POSTs only to
``.../questions`` and its answer arrives read-only like any other. It speaks nothing and posts
nothing to the meeting. The meeting comes from the page's ``?meeting=`` parameter; without one the
card says there is no active meeting and makes no request.
"""

from __future__ import annotations

import re

MEETING_SIDECAR_ENDPOINT_PREFIX = "/api/companion/meeting-sidecar/"
MEETING_SIDECAR_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-sidecar/[A-Za-z0-9_.:-]{1,256}$"
)
MEETING_SIDECAR_QUESTION_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-sidecar/[A-Za-z0-9_.:-]{1,256}/questions$"
)
#: Same limit the runtime enforces (``app.meeting_context.sidecar_cards.MAX_QUESTION_CHARS``).
MEETING_QUESTION_MAX_CHARS = 500
#: How often the open card re-reads the sidecar (well inside the 20 s card limit, D4).
MEETING_SIDECAR_REFRESH_MS = 5000


def meeting_sidecar_markup() -> str:
    return f"""
        <section class="meeting-sidecar-card" data-testid="meeting-sidecar"
          data-endpoint-prefix="{MEETING_SIDECAR_ENDPOINT_PREFIX}" data-read-only="true"
          data-audience="private" aria-label="Meeting sidecar">
          <button type="button" class="meeting-sidecar-open" data-testid="meeting-sidecar-open"
            aria-expanded="false" aria-controls="meeting-sidecar-body">Meeting sidecar</button>
          <div id="meeting-sidecar-body" hidden>
            <p class="meeting-sidecar-hint">Private to you. Read-only; nothing is sent to the meeting.</p>
            <form class="meeting-sidecar-ask" data-testid="meeting-sidecar-ask">
              <label for="meeting-sidecar-question">Ask about this meeting</label>
              <input id="meeting-sidecar-question" name="question" type="text" autocomplete="off"
                maxlength="{MEETING_QUESTION_MAX_CHARS}" data-testid="meeting-sidecar-question">
              <button type="submit" data-testid="meeting-sidecar-ask-submit">Ask</button>
            </form>
            <p class="meeting-sidecar-state" data-testid="meeting-sidecar-state" aria-live="polite"></p>
            <ul class="meeting-sidecar-cards" data-testid="meeting-sidecar-cards"></ul>
          </div>
        </section>"""


def meeting_sidecar_style() -> str:
    return """
    /* ---- MCA-S8 meeting sidecar (private, read-only) ---- */
    .meeting-sidecar-card { font-size: var(--text-sm); }
    .meeting-sidecar-open { background: none; border: 0; color: var(--fg-2); cursor: pointer; font: inherit; padding: 0; }
    .meeting-sidecar-card [hidden] { display: none !important; }
    .meeting-sidecar-cards { list-style: none; margin: 8px 0 0; padding: 0; }
    .meeting-sidecar-cards li { border-top: 1px solid var(--border); padding: 6px 0; }
    .meeting-sidecar-cards li[data-state="stale"] { opacity: 0.6; }
    .meeting-sidecar-kind, .meeting-sidecar-stale { color: var(--fg-2); font-size: var(--text-xs, var(--text-sm)); margin-left: 6px; }
    .meeting-sidecar-hint, .meeting-sidecar-state { color: var(--fg-2); font-size: var(--text-sm); }
    .meeting-sidecar-state[data-tone="danger"] { color: var(--status-danger); }
    .meeting-sidecar-ask { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin: 6px 0; }
    .meeting-sidecar-ask label { color: var(--fg-2); flex-basis: 100%; }
    .meeting-sidecar-ask input { flex: 1; min-width: 0; font: inherit; }
"""


def meeting_sidecar_script() -> str:
    return f"""
  <script>
  /* meeting-sidecar-controller (private, read-only: GET only, no actions) */
  (function() {{
    var root = document.querySelector('[data-testid="meeting-sidecar"]');
    if (!root) {{ return; }}
    var list = root.querySelector('[data-testid="meeting-sidecar-cards"]');
    var state = root.querySelector('[data-testid="meeting-sidecar-state"]');
    var meetingId = new URLSearchParams(window.location.search).get('meeting') || '';
    var timer = null;
    function setState(message, tone) {{
      state.textContent = message || '';
      state.setAttribute('data-tone', tone || 'calm');
    }}
    function text(tag, className, value) {{
      var node = document.createElement(tag);
      if (className) {{ node.className = className; }}
      node.textContent = value == null ? '' : String(value);
      return node;
    }}
    function sourceHref(ref) {{
      /* Browsers strip controls/whitespace before parsing a URL: refuse them outright. An allowed
         absolute URL is kept; any other scheme gets no link; a vault path opens in the workspace. */
      var value = ref == null ? '' : String(ref);
      if (!value || /[\\u0000-\\u001f\\u007f]/.test(value) || value.trim() !== value) {{ return ''; }}
      if (/^(https?:|obsidian:)/i.test(value)) {{ return value; }}
      if (/^[a-z][a-z0-9+.-]*:/i.test(value)) {{ return ''; }}
      return '/workspace?note_path=' + encodeURIComponent(value);
    }}
    function appendSources(item, sourceList) {{
      var sources = document.createElement('p');
      sources.className = 'meeting-sidecar-sources';
      (sourceList || []).forEach(function(source) {{
        var link = text('a', 'meeting-sidecar-source', source.label);
        var href = sourceHref(source.ref);
        if (href) {{ link.setAttribute('href', href); }}
        link.setAttribute('data-source-ref', source.ref);
        sources.appendChild(link);
      }});
      item.appendChild(sources);
    }}
    function render(payload) {{
      list.textContent = '';
      var cards = payload.cards || [];
      var answers = payload.answers || [];
      if (!cards.length && !answers.length) {{ setState('No meeting cards right now.'); return; }}
      answers.forEach(function(answer) {{
        var item = document.createElement('li');
        item.setAttribute('data-state', answer.state);
        item.setAttribute('data-answer-status', answer.status);
        var head = text('p', 'meeting-sidecar-headline', 'Q: ' + answer.question);
        head.appendChild(text('span', 'meeting-sidecar-kind', answer.status_label));
        if (answer.state !== 'live') {{ head.appendChild(text('span', 'meeting-sidecar-stale', 'Stale')); }}
        item.appendChild(head);
        if (answer.text) {{ item.appendChild(text('p', 'meeting-sidecar-body', answer.text)); }}
        appendSources(item, answer.sources);
        list.appendChild(item);
      }});
      cards.forEach(function(card) {{
        var item = document.createElement('li');
        item.setAttribute('data-state', card.state);
        item.setAttribute('data-kind', card.kind);
        var head = text('p', 'meeting-sidecar-headline', card.headline);
        head.appendChild(text('span', 'meeting-sidecar-kind', card.kind_label));
        if (card.state !== 'live') {{ head.appendChild(text('span', 'meeting-sidecar-stale', 'Stale')); }}
        item.appendChild(head);
        if (card.body) {{ item.appendChild(text('p', 'meeting-sidecar-body', card.body)); }}
        appendSources(item, card.sources);
        list.appendChild(item);
      }});
      var parts = [];
      if (answers.length) {{ parts.push(answers.length + (answers.length === 1 ? ' answer' : ' answers')); }}
      if (cards.length) {{ parts.push(cards.length + (cards.length === 1 ? ' card' : ' cards')); }}
      setState(parts.join(', ') + '.');
    }}
    function load() {{
      if (!meetingId) {{ list.textContent = ''; setState('No active meeting.'); return; }}
      var url = '{MEETING_SIDECAR_ENDPOINT_PREFIX}' + encodeURIComponent(meetingId);
      return fetch(url, {{method: 'GET'}}).then(function(response) {{
        return response.json().catch(function() {{ return {{}}; }}).then(function(payload) {{
          if (!response.ok) {{ throw new Error('The sidecar could not be read.'); }}
          render(payload);
        }});
      }}).catch(function(error) {{
        list.textContent = '';
        setState('Meeting sidecar unavailable: ' + error.message, 'danger');
      }});
    }}
    var askForm = root.querySelector('[data-testid="meeting-sidecar-ask"]');
    var askInput = root.querySelector('[data-testid="meeting-sidecar-question"]');
    askForm.addEventListener('submit', function(event) {{
      event.preventDefault();
      var question = (askInput.value || '').trim();
      if (!meetingId) {{ setState('No active meeting.'); return; }}
      if (!question) {{ return; }}
      askInput.disabled = true;
      setState('Looking in your notes…');
      var url = '{MEETING_SIDECAR_ENDPOINT_PREFIX}' + encodeURIComponent(meetingId) + '/questions';
      fetch(url, {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{question: question}})
      }}).then(function(response) {{
        return response.json().catch(function() {{ return {{}}; }}).then(function(payload) {{
          if (!response.ok) {{ throw new Error('The question could not be asked.'); }}
          askInput.value = '';
          render(payload.view || {{}});
        }});
      }}).catch(function(error) {{
        setState(error.message, 'danger');
      }}).then(function() {{ askInput.disabled = false; }});
    }});
    var opener = root.querySelector('[data-testid="meeting-sidecar-open"]');
    var body = root.querySelector('#meeting-sidecar-body');
    opener.addEventListener('click', function() {{
      var open = opener.getAttribute('aria-expanded') !== 'true';
      opener.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
      if (timer) {{ window.clearInterval(timer); timer = null; }}
      if (open) {{ load(); timer = window.setInterval(load, {MEETING_SIDECAR_REFRESH_MS}); }}
    }});
  }})();
  </script>"""


__all__ = [
    "MEETING_SIDECAR_ENDPOINT_PREFIX",
    "MEETING_QUESTION_MAX_CHARS",
    "MEETING_SIDECAR_PATH_PATTERN",
    "MEETING_SIDECAR_QUESTION_PATH_PATTERN",
    "MEETING_SIDECAR_REFRESH_MS",
    "meeting_sidecar_markup",
    "meeting_sidecar_script",
    "meeting_sidecar_style",
]
