"""R0-5 rail card: a read-only list of retention candidates with rationale (#6718).

The runtime owns the candidate derivation (``GET /api/companion/retention-candidates``). This
module renders API text with textContent in a table of class, band, confidence, rationale and
evidence ids. Owner decision (option B): the list is read-only, so the card declares no Keep, Hold,
write or delete action and only ever issues a GET. Nothing is deleted in v1 (D5).
A failed read is shown as unavailable and an unconfigured ledger as not configured, never as an
empty list. The list loads when the owner opens the card, so a plain page load makes no request.
"""

from __future__ import annotations

RETENTION_CANDIDATES_ENDPOINT = "/api/companion/retention-candidates"

#: Column order of the candidate table; the first four are the issue's required fields.
RETENTION_CANDIDATE_COLUMNS = (
    ("artifact_class", "Class"),
    ("band", "Band"),
    ("confidence", "Confidence"),
    ("rationale", "Rationale"),
    ("evidence_ids", "Evidence"),
    ("artifact", "Artifact"),
)


def retention_candidates_markup() -> str:
    header = "".join(
        f'<th scope="col" data-column="{key}">{label}</th>'
        for key, label in RETENTION_CANDIDATE_COLUMNS
    )
    return f"""
        <section class="retention-candidates-card" data-testid="retention-candidates"
          data-endpoint="{RETENTION_CANDIDATES_ENDPOINT}" data-read-only="true"
          aria-label="Retention candidates">
          <button type="button" class="retention-candidates-open" data-testid="retention-candidates-open"
            aria-expanded="false" aria-controls="retention-candidates-body">Retention candidates</button>
          <div id="retention-candidates-body" hidden>
            <p class="retention-candidates-hint">Marked for review only. Nothing is deleted.</p>
            <p class="retention-candidates-state" data-testid="retention-candidates-state" aria-live="polite"></p>
            <table class="retention-candidates-table" data-testid="retention-candidates-table" hidden>
              <thead><tr>{header}</tr></thead>
              <tbody data-testid="retention-candidates-rows"></tbody>
            </table>
          </div>
        </section>"""


def retention_candidates_style() -> str:
    return """
    /* ---- R0-5 retention candidates (read-only) ---- */
    .retention-candidates-card { font-size: var(--text-sm); }
    .retention-candidates-open { background: none; border: 0; color: var(--fg-2); cursor: pointer; font: inherit; padding: 0; }
    .retention-candidates-card [hidden] { display: none !important; }
    .retention-candidates-table { border-collapse: collapse; margin-top: 8px; width: 100%; }
    .retention-candidates-table th, .retention-candidates-table td {
      border-top: 1px solid var(--border); padding: 6px 4px; text-align: left; vertical-align: top; }
    .retention-candidates-table th { color: var(--fg-2); font-weight: var(--weight-semibold); }
    .retention-candidates-table td { color: var(--fg-1); }
    .retention-candidates-table td[data-column="rationale"] { white-space: pre-wrap; }
    .retention-candidates-hint, .retention-candidates-state { color: var(--fg-2); font-size: var(--text-sm); }
    .retention-candidates-state[data-tone="danger"] { color: var(--status-danger); }
"""


def retention_candidates_script() -> str:
    return f"""
  <script>
  /* retention-candidates-controller (read-only: GET only, no actions) */
  (function() {{
    var root = document.querySelector('[data-testid="retention-candidates"]');
    if (!root) {{ return; }}
    var table = root.querySelector('[data-testid="retention-candidates-table"]');
    var rows = root.querySelector('[data-testid="retention-candidates-rows"]');
    var state = root.querySelector('[data-testid="retention-candidates-state"]');
    function setState(message, tone) {{
      state.textContent = message || '';
      state.setAttribute('data-tone', tone || 'calm');
    }}
    function cell(column, value) {{
      var node = document.createElement('td');
      node.setAttribute('data-column', column);
      node.textContent = value == null ? '' : String(value);
      return node;
    }}
    function render(payload) {{
      rows.textContent = '';
      var items = payload.candidates || [];
      if (payload.state === 'not_configured') {{
        table.hidden = true;
        setState('Retention assessment is not configured.');
        return;
      }}
      var pending = payload.unassessed ? ' ' + payload.unassessed + ' not assessed yet.' : '';
      if (!items.length) {{ table.hidden = true; setState('No retention candidates.' + pending); return; }}
      items.forEach(function(item) {{
        var row = document.createElement('tr');
        row.appendChild(cell('artifact_class', item.artifact_class));
        row.appendChild(cell('band', item.band));
        row.appendChild(cell('confidence', item.confidence == null ? '' : Number(item.confidence).toFixed(2)));
        row.appendChild(cell('rationale', item.rationale));
        row.appendChild(cell('evidence_ids', (item.evidence_ids || []).join(', ')));
        row.appendChild(cell('artifact', item.artifact_id + ' @ ' + item.version));
        rows.appendChild(row);
      }});
      table.hidden = false;
      setState(items.length + (items.length === 1 ? ' candidate.' : ' candidates.') + pending);
    }}
    function load() {{
      setState('Loading candidates…');
      return fetch('{RETENTION_CANDIDATES_ENDPOINT}', {{method: 'GET'}}).then(function(response) {{
        return response.json().catch(function() {{ return {{}}; }}).then(function(payload) {{
          if (!response.ok) {{
            var detail = payload && payload.detail;
            throw new Error((detail && (detail.message || detail.error)) || 'The candidate list could not be read.');
          }}
          render(payload);
        }});
      }}).catch(function(error) {{
        rows.textContent = '';
        table.hidden = true;
        setState('Retention candidates unavailable: ' + error.message, 'danger');
      }});
    }}
    var opener = root.querySelector('[data-testid="retention-candidates-open"]');
    var body = root.querySelector('#retention-candidates-body');
    opener.addEventListener('click', function() {{
      var open = opener.getAttribute('aria-expanded') !== 'true';
      opener.setAttribute('aria-expanded', open ? 'true' : 'false');
      body.hidden = !open;
      if (open) {{ load(); }}
    }});
  }})();
  </script>"""
