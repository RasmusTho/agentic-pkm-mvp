"""Exercise real HTTP admission and proxying without a tailnet or credentials."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.builderops import openhands_owner_access as owner

_GATEWAY_STARTUP_DEADLINE_SECONDS = 15.0
_GATEWAY_PROBE_TIMEOUT_SECONDS = 3.0
_GATEWAY_DIAGNOSTIC_BYTES = 4096


def _wait_for_gateway_readiness(process, probe, *, deadline, clock=time.monotonic, sleep=time.sleep):
    """Wait for the exact synthetic upstream response without hiding child exits."""
    while True:
        returncode = process.poll()
        if returncode is not None:
            return False, f"gateway child exited before readiness (returncode={returncode})"
        remaining = deadline - clock()
        if remaining <= 0:
            return False, "gateway readiness deadline expired"
        try:
            response = probe(min(_GATEWAY_PROBE_TIMEOUT_SECONDS, remaining))
        except OSError:
            response = None
        remaining = deadline - clock()
        if remaining <= 0:
            return False, "gateway readiness deadline expired"
        if response == (200, b"upstream"):
            return True, ""
        sleep(min(0.02, remaining))


def _bounded_redacted_output(raw, secret: bytes) -> str:
    if not isinstance(raw, bytes):
        raw = str(raw).encode()
    return raw.replace(secret, b"[redacted]")[:_GATEWAY_DIAGNOSTIC_BYTES].decode(
        errors="replace"
    )


def _finish_gateway_process(
    process, secret: bytes
) -> tuple[int | None, str, str, bool, str | None]:
    cleanup_error = None
    try:
        if process.poll() is None:
            process.terminate()
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
    except Exception as error:  # pragma: no cover - only cleanup failures
        cleanup_error = f"gateway cleanup failed ({type(error).__name__})"
        stdout = stderr = b""
    secret_present = secret in stdout or secret in stderr
    return (
        process.poll(),
        _bounded_redacted_output(stdout, secret),
        _bounded_redacted_output(stderr, secret),
        secret_present,
        cleanup_error,
    )


def test_gateway_admission_and_secret_boundary(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for the owner gateway integration test")
    seen = []

    class Backend(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("X-Session-API-Key")))
            self.send_response(200)
            if self.path == f"/api/conversations/{cid}":
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"partial")
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.end_headers()
            self.wfile.write(b"upstream")

        def log_message(self, *args):
            pass

        def do_PATCH(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))) )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = tmp_path / "key"
    key.write_text("synthetic-private-key")
    key.chmod(0o600)
    cid = "12345678-1234-1234-1234-123456789abc"
    config = tmp_path / "config.json"
    config.write_text(json.dumps(dict(port=port, backend=f"http://127.0.0.1:{backend.server_port}",
                                     canvas=f"http://127.0.0.1:{backend.server_port}", keyFile=str(key),
                                     publicOrigin="https://owner.example:9443", ownerLogin="owner@example.test",
                                     conversationId=cid)))
    script = Path(__file__).resolve().parents[2] / "scripts/openhands_owner_gateway.mjs"
    process = subprocess.Popen([node, str(script), str(config)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def call(path, method="GET", body=None, timeout=3, **override):
        headers = {"Host": "owner.example:9443", "Tailscale-User-Login": "owner@example.test"}
        headers.update(override)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            reply = conn.getresponse()
            return reply.status, reply.read()
        finally:
            conn.close()

    ready = False
    readiness_reason = "gateway readiness was not attempted"
    cleanup_error = None
    try:
        ready, readiness_reason = _wait_for_gateway_readiness(
            process,
            lambda timeout: call("/", timeout=timeout),
            deadline=time.monotonic() + _GATEWAY_STARTUP_DEADLINE_SECONDS,
        )
        if ready:
            seen.clear()
            assert call("/", **{"Tailscale-User-Login": ""})[0] == 403
            assert call("/", **{"Tailscale-User-Login": "someone@example.test"})[0] == 403
            assert call("/", Origin="https://evil.example")[0] == 403
            assert call("/", Host="other.example")[0] == 403
            assert call("/api/conversations/search?session_api_key=leak")[0] == 403
            assert call("/api/bash/execute_bash_command", "POST", Origin="https://owner.example:9443")[0] == 403
            assert call("/api/conversations", "POST", Origin="https://owner.example:9443")[0] == 403
            assert call(f"/api/conversations?ids={cid}&ids=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")[0] == 403
            assert call("/api/conversations?ids=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")[0] == 403
            assert call("/api/settings/secrets/private")[0] == 403
            assert call("/api/agent-profiles/private/secrets")[0] == 403
            assert call(f"/api/conversations/{cid}/run", "POST")[0] == 403
            assert seen == []
            assert call("/") == (200, b"upstream")
            assert seen[-1] == ("/", None)
            assert call("/api/conversations/search", **{"X-Session-API-Key": "attacker"}) == (200, b"upstream")
            assert seen[-1] == ("/api/conversations/search", "synthetic-private-key")
            assert call(f"/api/conversations?ids={cid}")[0] == 200
            assert call("/api/settings") == (200, b"upstream")
            assert seen[-1] == ("/api/settings", "synthetic-private-key")
            with pytest.raises((http.client.IncompleteRead, http.client.RemoteDisconnected)):
                call(f"/api/conversations/{cid}")
            assert call("/")[0] == 200
            preference = {"misc_settings_diff": {"app_preferences": {"user_consents_to_analytics": False}}}
            assert call("/api/settings", "PATCH", body=json.dumps(preference), Origin="https://owner.example:9443")[0] == 200
            preference["misc_settings_diff"]["app_preferences"]["user_consents_to_analytics"] = True
            assert call("/api/settings", "PATCH", body=json.dumps(preference), Origin="https://owner.example:9443")[0] == 403
            key.chmod(0o644)
            assert call("/api/conversations/search")[0] == 503
    finally:
        returncode, stdout, stderr, secret_present, process_cleanup_error = _finish_gateway_process(
            process, b"synthetic-private-key"
        )
        cleanup_errors = [process_cleanup_error] if process_cleanup_error else []
        for cleanup_name, cleanup_action in (
            ("backend shutdown", backend.shutdown),
            ("backend close", backend.server_close),
            ("backend thread join", lambda: thread.join(timeout=5)),
        ):
            try:
                cleanup_action()
            except Exception as error:  # pragma: no cover - only cleanup failures
                cleanup_errors.append(f"{cleanup_name} failed ({type(error).__name__})")
        cleanup_error = "; ".join(cleanup_errors) or None
    if not ready:
        assert secret_present is False
        pytest.fail(
            f"{readiness_reason}; returncode={returncode}; stderr={stderr!r}"
            + (f"; {cleanup_error}" if cleanup_error else "")
        )
    if cleanup_error:
        pytest.fail(cleanup_error)
    assert secret_present is False


def test_gateway_readiness_wait_admits_delayed_exact_response():
    now = [0.0]
    timeouts = []

    class Process:
        def poll(self):
            return None

    def probe(timeout):
        timeouts.append(timeout)
        if now[0] <= 2.1:
            raise OSError("not ready")
        return 200, b"upstream"

    def sleep(duration):
        now[0] += duration

    ready, reason = _wait_for_gateway_readiness(
        Process(), probe, deadline=15.0, clock=lambda: now[0], sleep=sleep
    )
    assert ready is True
    assert reason == ""
    assert len(timeouts) > 1
    assert now[0] > 2.1


def test_gateway_diagnostics_redact_and_bound_complete_output():
    secret = b"synthetic-private-key"
    raw = b"x" * 100 + secret + b"y" * 5000 + secret + b"z"

    class Process:
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def communicate(self, timeout):
            return raw, raw

    returncode, stdout, stderr, secret_present, cleanup_error = _finish_gateway_process(
        Process(), secret
    )
    assert returncode == 0
    assert secret_present is True
    assert secret not in stdout.encode() + stderr.encode()
    assert len(stdout.encode()) <= _GATEWAY_DIAGNOSTIC_BYTES
    assert len(stderr.encode()) <= _GATEWAY_DIAGNOSTIC_BYTES
    assert cleanup_error is None


def test_gateway_early_exit_diagnostics_detect_secret_beyond_bound():
    secret = b"synthetic-private-key"
    raw = b"x" * (_GATEWAY_DIAGNOSTIC_BYTES + 100) + secret

    class Process:
        returncode = 17

        def poll(self):
            return self.returncode

        def communicate(self, timeout):
            return raw, raw

    returncode, stdout, stderr, secret_present, cleanup_error = _finish_gateway_process(
        Process(), secret
    )
    assert returncode == 17
    assert secret_present is True
    assert secret not in stdout.encode() + stderr.encode()
    assert len(stdout.encode()) <= _GATEWAY_DIAGNOSTIC_BYTES
    assert len(stderr.encode()) <= _GATEWAY_DIAGNOSTIC_BYTES
    assert cleanup_error is None


def test_gateway_readiness_wait_rejects_response_after_deadline():
    class Process:
        def poll(self):
            return None

    now = [0.0]

    def probe(timeout):
        now[0] = 1.1
        return 200, b"upstream"

    ready, reason = _wait_for_gateway_readiness(
        Process(), probe, deadline=1.0, clock=lambda: now[0], sleep=lambda _: None
    )
    assert ready is False
    assert reason == "gateway readiness deadline expired"


def test_gateway_readiness_wait_reports_early_child_exit():
    probes = []

    class Process:
        def poll(self):
            return 17

    ready, reason = _wait_for_gateway_readiness(
        Process(), lambda timeout: probes.append(timeout), deadline=15.0, clock=lambda: 0.0
    )
    assert ready is False
    assert reason == "gateway child exited before readiness (returncode=17)"
    assert probes == []


def test_gateway_readiness_wait_stops_at_deadline():
    now = [0.0]
    timeouts = []

    class Process:
        def poll(self):
            return None

    def probe(timeout):
        timeouts.append(timeout)
        raise OSError("not ready")

    def sleep(duration):
        now[0] += duration

    ready, reason = _wait_for_gateway_readiness(
        Process(), probe, deadline=0.05, clock=lambda: now[0], sleep=sleep
    )
    assert ready is False
    assert reason == "gateway readiness deadline expired"
    assert timeouts
    assert max(timeouts) <= 0.05


def test_missing_identity_configuration_refuses():
    script = Path(__file__).resolve().parents[2] / "scripts/openhands_owner_gateway.mjs"
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    code = ("import {admitted} from " + json.dumps(script.as_uri()) + ";"
            "const req={method:'GET',url:'/',socket:{remoteAddress:'127.0.0.1'},headers:{host:'owner.example'}};"
            "if(admitted(req,{publicOrigin:'https://owner.example'}))process.exit(1);")
    subprocess.run([node, "--input-type=module", "-e", code], check=True)


def _fake_sandbox_controller(tmp_path):
    # The gateway launches the real controller checks in a child. Substitute only the
    # controller's local state and external auth/endpoint effects.
    (tmp_path / "sitecustomize.py").write_text('''import contextlib,json,os,time
from pathlib import Path
from app.builderops import epic_workspace as e

def load(l):
 return json.loads((l.root/'state.json').read_text())
def http(method,port,key,path,body,timeout):
 root=Path(__file__).parent
 if path.startswith('/agent-profiles/'):
  (root/'profile-engaged').touch()
  raise AssertionError('profile reached before proof')
 state=load(e.Layout(root,6630))
 c=state['issue_mappings']['6630']['conversation']
 selector=c.get('acp_selector',c['model'])
 live=state.get('live') or selector
 return 200,{'id':c['id'],'workspace':{'working_dir':'/workspace'},
             'tags':{'epic':'6630','issue':'6630','worker':'owner-sandbox'},
             'agent':{'kind':'ACPAgent','acp_server':c['engine'],'acp_model':selector,
                      'acp_command':[e._INSTALLED_ACP[c['engine']]],'acp_effort':c.get('effort')},
             'current_model_id':live,'current_effort':c.get('effort'),
             'agent_state':{'acp_session_id':state['session'],'acp_session_cwd':'/workspace',
                            'acp_current_model_id':live}}
@contextlib.contextmanager
def endpoint(l,*args):
 (l.root/'holder.pid').write_text(str(os.getpid()))
 with (l.root/'holders.log').open('a') as history: history.write(f'{os.getpid()}\\n')
 if (l.root/'pause-verification').exists():
  (l.root/'verification-waiting').write_text(str(os.getpid()))
  while (l.root/'pause-verification').exists(): time.sleep(.02)
 yield 18840,'synthetic-private-key'
e._load_state=load
e._http=http
e._endpoint_session=endpoint
e.verify_codex_subscription=e.verify_claude_subscription=lambda *args:None
''')
    script = Path(__file__).resolve().parents[2] / "scripts/openhands_owner_gateway.mjs"
    return script, os.pathsep.join((str(tmp_path), str(script.parents[1])))


@pytest.mark.parametrize("state", ["ended_with_container", "creating", "unknown", "created"])
@pytest.mark.parametrize("engine,model,effort,selector,live,catalog,changed_session", [
    ("codex", "gpt-6.1-terra", None, None, None, False, False),
    ("codex", "gpt-6.1-sol", "high", None, None, False, False),
    ("codex", "gpt-6.1-terra", "high", None, None, True, True),
    ("claude-code", "claude-sonnet-6-2", None, None, None, True, False),
    ("claude-code", "claude-sonnet-6-2", None, None, None, True, True),
    ("claude-code", "claude-sonnet-5-5", None, "sonnet", "sonnet", True, False),
    ("claude-code", "claude-sonnet-5-5", None, "sonnet", "default", True, False),
])
def test_endpoint_holder_generation_and_loss(tmp_path, monkeypatch, state, engine, model, effort, selector, live,
                                             catalog, changed_session):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    script, fixture_path = _fake_sandbox_controller(tmp_path)
    cid = "12345678-1234-1234-1234-123456789abc"
    conversation = {"id": cid, "engine": engine, "model": model, "effort": effort, "status": state}
    if catalog:
        conversation.update(selection_policy="catalog", selection_proof={"conversation_id": cid, "engine": engine,
                            "model": model, "effort": effort, "session_id": "fixture-session"})
    if selector:
        conversation["acp_selector"] = selector
        conversation["selection_proof"]["acp_selector"] = selector
    session = "replacement-session" if changed_session else "fixture-session"
    (tmp_path / "state.json").write_text(json.dumps({"live": live, "session": session, "issue_mappings": {"6630": {
        "worker": "owner-sandbox", "conversation": conversation}}}))
    config = {"sandbox": True, "runner": str(tmp_path), "root": str(tmp_path), "sandboxEpic": 6630}
    code = "import {endpoint} from " + json.dumps(script.as_uri()) + ";import {readFileSync} from 'node:fs';"
    code += "const config=" + json.dumps(config) + ";"
    if state != "created" or live != selector or changed_session:
        code += "try{await endpoint(config);process.exit(1)}catch{}"
    else:
        code += ("const binding=await endpoint(config);"
                 "await new Promise(resolve=>{binding.onLost(resolve);"
                 "process.kill(Number(readFileSync(config.root+'/holder.pid','utf8')),'SIGTERM')});"
                 "binding.release();binding.release();")
    subprocess.run([node, "--input-type=module", "-e", code], check=True, timeout=15, capture_output=True,
                   env={**os.environ, "PYTHONPATH": fixture_path})
    if state == "created" and changed_session:
        monkeypatch.setenv("PYTHONPATH", fixture_path)
        with pytest.raises(owner.OwnerAccessError, match="ACP profile is not verified"):
            owner._sandbox_profile({"runner": str(tmp_path), "root": str(tmp_path), "sandbox_epic": 6630},
                                   engine, model, effort)
        assert not (tmp_path / "profile-engaged").exists()


def test_concurrent_canvas_requests_share_only_a_live_endpoint_check(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    script, fixture_path = _fake_sandbox_controller(tmp_path)
    cid = "12345678-1234-1234-1234-123456789abc"
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"session": "original", "issue_mappings": {"6630": {
        "worker": "owner-sandbox", "conversation": {"id": cid, "engine": "codex", "model": "gpt-6.2-sol",
        "effort": "high", "status": "created", "selection_policy": "catalog", "selection_proof": {
            "conversation_id": cid, "engine": "codex", "model": "gpt-6.2-sol", "effort": "high",
            "session_id": "original"}}}}}))
    config = {"sandbox": True, "runner": str(tmp_path), "root": str(tmp_path), "sandboxEpic": 6630}
    code = "import {endpoint} from " + json.dumps(script.as_uri()) + ";\n"
    code += "const config=" + json.dumps(config) + ";\n"
    code += """
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
const pids = () => readFileSync(config.root+'/holders.log','utf8').trim().split('\\n');
const cancelled = new AbortController();
const first = endpoint(config);
const second = endpoint(config);
const gone = assert.rejects(endpoint(config,cancelled.signal), /disconnected/);
cancelled.abort();
await gone;
const [a,b] = await Promise.all([first,second]);
assert.equal(pids().length,1);
assert.equal(a.config.conversationId,b.config.conversationId);

// The sealed holder is still in use. A newly queued client can leave without running a check.
const queued = new AbortController();
const abandoned = assert.rejects(endpoint({...config},queued.signal), /disconnected/);
queued.abort();
await abandoned;
a.release();
assert.doesNotThrow(() => process.kill(Number(pids()[0]),0));
let nextAcquired = false;
const next = endpoint(config).then(result => { nextAcquired = true; return result; });
await new Promise(resolve => setImmediate(resolve));
assert.equal(nextAcquired,false);
b.release();
const newest = await next;
assert.equal(pids().length,2);
newest.release();

// A later request must recheck the real session, even when the conversation ID is unchanged.
const file = config.root+'/state.json';
const state = JSON.parse(readFileSync(file,'utf8'));
state.session = 'replacement';
writeFileSync(file,JSON.stringify(state));
await assert.rejects(endpoint(config), /sandbox unavailable/);
assert.equal(pids().length,3);
"""
    subprocess.run([node, "--input-type=module", "-e", code], check=True, timeout=12, capture_output=True,
                   env={**os.environ, "PYTHONPATH": fixture_path})


@pytest.mark.parametrize("disconnect", ["fin", "reset"])
def test_disconnected_canvas_upgrade_releases_inflight_endpoint_check(tmp_path, disconnect):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required")
    script, fixture_path = _fake_sandbox_controller(tmp_path)
    cid = "12345678-1234-1234-1234-123456789abc"
    (tmp_path / "state.json").write_text(json.dumps({"session": "original", "issue_mappings": {"6630": {
        "worker": "owner-sandbox", "conversation": {"id": cid, "engine": "codex", "model": "gpt-6.2-sol",
        "effort": "high", "status": "created", "selection_policy": "catalog", "selection_proof": {
            "conversation_id": cid, "engine": "codex", "model": "gpt-6.2-sol", "effort": "high",
            "session_id": "original"}}}}}))
    (tmp_path / "pause-verification").touch()
    config = {"sandbox": True, "runner": str(tmp_path), "root": str(tmp_path), "sandboxEpic": 6630,
              "port": 0, "conversationId": cid, "ownerLogin": "owner@example.test",
              "publicOrigin": "https://owner.example:9444", "backend": "http://127.0.0.1:18840/",
              "canvas": "http://127.0.0.1:18821/"}
    code = "import {endpoint, start} from " + json.dumps(script.as_uri()) + ";\n"
    code += "const config=" + json.dumps(config) + ";\n"
    code += "const disconnect=" + json.dumps(disconnect) + ";\n"
    code += r"""
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createConnection } from 'node:net';
import { existsSync, readFileSync, unlinkSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';
const marker = config.root+'/verification-waiting';
const server = start(config);
await once(server,'listening');
const client = createConnection(server.address().port,'127.0.0.1');
await once(client,'connect');
client.write(`GET /sockets/events/${config.conversationId} HTTP/1.1\r\n`
  + 'Host: owner.example:9444\r\nOrigin: https://owner.example:9444\r\n'
  + 'Tailscale-User-Login: owner@example.test\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n');
for (let i=0; i<100 && !existsSync(marker); i++) await delay(20);
assert.ok(existsSync(marker),'the endpoint check must be in flight');
const abandoned = Number(readFileSync(marker,'utf8'));
const closed = once(client,'close');
if (disconnect === 'reset') client.resetAndDestroy();
else client.end();
await Promise.race([closed, delay(2000).then(()=>{throw Error('upgrade was left half-open');})]);
for (let i=0; i<100; i++) {
  try { process.kill(abandoned,0); } catch (error) { if (error.code==='ESRCH') break; throw error; }
  await delay(20);
}
assert.throws(()=>process.kill(abandoned,0), {code:'ESRCH'});
unlinkSync(config.root+'/pause-verification');
const next = await endpoint(config);
assert.notEqual(Number(readFileSync(config.root+'/holder.pid','utf8')),abandoned);
next.release();
server.close();
"""
    try:
        subprocess.run([node, "--input-type=module", "-e", code], check=True, timeout=12, capture_output=True,
                       env={**os.environ, "PYTHONPATH": fixture_path})
    finally:
        (tmp_path / "pause-verification").unlink(missing_ok=True)
