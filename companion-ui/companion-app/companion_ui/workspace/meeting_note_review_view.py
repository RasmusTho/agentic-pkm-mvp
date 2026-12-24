"""Post-meeting note review on the Companion shell (#6764).

The runtime owns the rules (``app.meeting_context.note_review``). This card:

1. reads an editable draft from the finalized transcript (GET ``.../note-draft``);
2. lets the user keep, drop or reword each line, then sends the edited lines to build a proposal
   (POST ``.../note-proposals``), which the runtime verifies and stores; nothing is written;
3. shows the proposal's preview, and on the user's explicit "Save note" accepts it **by id**
   (POST ``.../note-proposals/<id>/accept``). The runtime runs the governed write path and returns
   the outcome; a blocked or conflicting save keeps the proposal.

Every value is rendered with textContent. The meeting comes from the page's ``?meeting=``
parameter; without one the card says there is no meeting and makes no request.
"""

from __future__ import annotations

import re

MEETING_NOTE_ENDPOINT_PREFIX = "/api/companion/meeting-sidecar/"
MEETING_NOTE_DRAFT_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-sidecar/[A-Za-z0-9_.:-]{1,256}/note-draft$"
)
MEETING_NOTE_PROPOSAL_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-sidecar/[A-Za-z0-9_.:-]{1,256}/note-proposals$"
)
MEETING_NOTE_ACCEPT_PATH_PATTERN = re.compile(
    r"^/api/companion/meeting-sidecar/[A-Za-z0-9_.:-]{1,256}/note-proposals/meeting-note-[0-9a-f]{12}/accept$"
)

_SECTION_LABELS = {"summary": "Summary", "decision": "Decision", "open_question": "Open question"}


def meeting_note_review_markup() -> str:
    return """
        <section class="meeting-note-review-card" data-testid="meeting-note-review"
          aria-label="Meeting note review">
          <button type="button" class="meeting-note-review-open" data-testid="meeting-note-review-open"
            aria-expanded="false" aria-controls="meeting-note-review-body">Meeting note</button>
          <div id="meeting-note-review-body" hidden>
            <p class="meeting-note-review-hint">Nothing is saved until you choose Save note.</p>
            <ul class="meeting-note-review-items" data-testid="meeting-note-review-items"></ul>
            <button type="button" data-testid="meeting-note-review-propose" hidden>Preview note</button>
            <pre class="meeting-note-review-preview" data-testid="meeting-note-review-preview" hidden></pre>
            <button type="button" data-testid="meeting-note-review-accept" hidden>Save note</button>
            <p class="meeting-note-review-state" data-testid="meeting-note-review-state" aria-live="polite"></p>
          </div>
        </section>"""


def meeting_note_review_style() -> str:
    return """
    /* ---- #6764 post-meeting note review ---- */
    .meeting-note-review-card { font-size: var(--text-sm); }
    .meeting-note-review-open { background: none; border: 0; color: var(--fg-2); cursor: pointer; font: inherit; padding: 0; }
    .meeting-note-review-card [hidden] { display: none !important; }
    .meeting-note-review-items { list-style: none; margin: 8px 0; padding: 0; }
    .meeting-note-review-items li { border-top: 1px solid var(--border); display: flex; gap: 6px; padding: 6px 0; }
    .meeting-note-review-items input[type="text"] { flex: 1; min-width: 0; font: inherit; }
    .meeting-note-review-section { color: var(--fg-2); white-space: nowrap; }
    .meeting-note-review-preview { white-space: pre-wrap; font-size: var(--text-xs, var(--text-sm)); }
    .meeting-note-review-hint, .meeting-note-review-state { color: var(--fg-2); }
    .meeting-note-review-state[data-tone="danger"] { color: var(--status-danger); }
"""


def meeting_note_review_script() -> str:
    labels = ", ".join(f"{key}: '{value}'" for key, value in _SECTION_LABELS.items())
    return f"""
  <script>
  /* meeting-note-review-controller (nothing is written until the user saves) */
  (function() {{
    var root = document.querySelector('[data-testid="meeting-note-review"]');
    if (!root) {{ return; }}
    var list = root.querySelector('[data-testid="meeting-note-review-items"]');
    var proposeButton = root.querySelector('[data-testid="meeting-note-review-propose"]');
    var preview = root.querySelector('[data-testid="meeting-note-review-preview"]');
    var acceptButton = root.querySelector('[data-testid="meeting-note-review-accept"]');
    var state = root.querySelector('[data-testid="meeting-note-review-state"]');
    var meetingId = new URLSearchParams(window.location.search).get('meeting') || '';
    var labels = {{{labels}}};
    var rows = [];
    var proposalId = '';
    function base() {{ return '{MEETING_NOTE_ENDPOINT_PREFIX}' + encodeURIComponent(meetingId); }}
    function setState(message, tone) {{
      state.textContent = message || '';
      state.setAttribute('data-tone', tone || 'calm');
    }}
    function request(url, method, body) {{
      var init = {{method: method}};
      if (body !== undefined) {{
        init.headers = {{'Content-Type': 'application/json'}};
        init.body = JSON.stringify(body);
      }}
      return fetch(url, init).then(function(response) {{
        return response.json().catch(function() {{ return {{}}; }}).then(function(payload) {{
          if (!response.ok) {{
            var detail = payload && payload.detail;
            throw new Error((detail && detail.message) || 'The meeting note could not be prepared.');
          }}
          return payload;
        }});
      }});
    }}
    function resetProposal() {{
      proposalId = '';
      preview.hidden = true;
      preview.textContent = '';
      acceptButton.hidden = true;
    }}
    function renderDraft(draft) {{
      list.textContent = '';
      rows = [];
      resetProposal();
      (draft.items || []).forEach(function(item) {{
        var li = document.createElement('li');
        var keep = document.createElement('input');
        keep.type = 'checkbox';
        keep.checked = true;
        keep.setAttribute('aria-label', 'Keep this line');
        var section = document.createElement('span');
        section.className = 'meeting-note-review-section';
        section.textContent = labels[item.section] || item.section;
        var text = document.createElement('input');
        text.type = 'text';
        text.maxLength = 1000;
        text.value = item.text;
        li.appendChild(keep);
        li.appendChild(section);
        li.appendChild(text);
        list.appendChild(li);
        rows.push({{item: item, keep: keep, text: text}});
        keep.addEventListener('change', resetProposal);
        text.addEventListener('input', resetProposal);
      }});
      proposeButton.hidden = rows.length === 0;
      setState(rows.length ? rows.length + ' lines from the transcript.' : 'No decisions or open questions found.');
    }}
    function load() {{
      if (!meetingId) {{ list.textContent = ''; setState('No meeting selected.'); return; }}
      setState('Reading the finalized transcript…');
      request(base() + '/note-draft', 'GET').then(renderDraft).catch(function(error) {{
        list.textContent = '';
        proposeButton.hidden = true;
        setState(error.message, 'danger');
      }});
    }}
    proposeButton.addEventListener('click', function() {{
      var items = rows.filter(function(row) {{ return row.keep.checked && row.text.value.trim(); }})
        .map(function(row) {{
          return {{section: row.item.section, text: row.text.value.trim(),
            first_seq: row.item.first_seq, last_seq: row.item.last_seq}};
        }});
      if (!items.length) {{ setState('Keep at least one line.'); return; }}
      request(base() + '/note-proposals', 'POST', {{items: items}}).then(function(proposal) {{
        proposalId = proposal.proposal_id;
        preview.textContent = proposal.preview;
        preview.hidden = false;
        acceptButton.hidden = false;
        setState('Preview only. Choose Save note to write it to your vault.');
      }}).catch(function(error) {{ setState(error.message, 'danger'); }});
    }});
    acceptButton.addEventListener('click', function() {{
      if (!proposalId) {{ return; }}
      acceptButton.disabled = true;
      request(base() + '/note-proposals/' + encodeURIComponent(proposalId) + '/accept', 'POST', {{}})
        .then(function(outcome) {{
          if (outcome.status === 'applied' || outcome.status === 'already_applied') {{
            acceptButton.hidden = true;
            setState('Saved to ' + outcome.target_path + '.');
          }} else {{
            setState('Not saved (' + outcome.status + '): ' + (outcome.blocked_reason || '') +
              ' The proposal is kept; you can try again.', 'danger');
          }}
        }}).catch(function(error) {{ setState(error.message, 'danger'); }})
        .then(function() {{ acceptButton.disabled = false; }});
    }});
    var opener = root.querySelector('[data-testid="meeting-note-review-open"]');
    var body = root.querySelector('#meeting-note-review-body');
    opener.addEventListener('click', function() {{
      var open = opener.getAttribute('aria-expanded') !== 'true';
      opener.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
      if (open) {{ load(); }}
    }});
  }})();
  </script>"""


__all__ = [
    "MEETING_NOTE_ACCEPT_PATH_PATTERN",
    "MEETING_NOTE_DRAFT_PATH_PATTERN",
    "MEETING_NOTE_ENDPOINT_PREFIX",
    "MEETING_NOTE_PROPOSAL_PATH_PATTERN",
    "meeting_note_review_markup",
    "meeting_note_review_script",
    "meeting_note_review_style",
]
