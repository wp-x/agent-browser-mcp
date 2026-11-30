import ipaddress
import json, os, sys, threading, time, uuid, queue, socket, traceback
from typing import Any
from urllib.parse import urlsplit

import bottle
import requests
from bottle import request
from simple_websocket_server import WebSocketServer, WebSocket

BRIDGE_PROTOCOL = "agent-browser-tmwd"
BRIDGE_PROTOCOL_VERSION = 1
REMOTE_DISCOVERY_TIMEOUT = 1.0
REMOTE_DISCOVERY_ATTEMPTS = 3
ALLOW_LEGACY_BRIDGE = os.environ.get("AGENT_BROWSER_ALLOW_LEGACY_BRIDGE") == "1"

def validate_navigation_url(url: str) -> str:
    if not isinstance(url, str) or any(ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("URL must be a string without control characters")
    try:
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("URL is invalid") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must be an absolute http:// or https:// URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials")
    return url


def is_allowed_websocket_origin(origin: str | None) -> bool:
    """Only the extension may connect as a browser; originless legacy clients remain supported."""
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (
        parsed.scheme == "chrome-extension"
        and bool(parsed.netloc)
        and parsed.username is None
        and parsed.password is None
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


def validate_loopback_host(host: str) -> None:
    """Reject wildcard or remotely reachable bind hosts, including mixed DNS results."""
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, None)}
    except socket.gaierror as exc:
        raise ValueError(f"TMWebDriver host does not resolve: {host}") from exc
    if not addresses or any(not ipaddress.ip_address(address).is_loopback for address in addresses):
        raise ValueError(f"TMWebDriver host must resolve only to loopback addresses: {host}")


def safe_print(*args, **kwargs):
    try:
        kwargs.setdefault("file", sys.stderr)
        print(*args, **kwargs)
    except Exception:
        pass

class Session:
    def __init__(self, session_id, info, client=None):
        self.id = session_id
        self.info = info
        self.connect_at = time.time()
        self.disconnect_at = None
        self.type = info.get('type', 'ws')
        self.ws_client = client if self.type in ('ws', 'ext_ws') else None
        self.http_queue = client if self.type == 'http' else None
    @property
    def url(self): return self.info.get('url', '')
    def is_active(self):
        if self.type == 'http' and time.time() - self.connect_at > 60: self.mark_disconnected()
        return self.disconnect_at is None
    def reconnect(self, client, info):
        self.info = info
        self.type = info.get('type', 'ws')
        if self.type in ('ws', 'ext_ws'):
            self.ws_client = client
            self.http_queue = None
        elif self.type == 'http':
            self.http_queue = client
        self.connect_at = time.time()
        self.disconnect_at = None
    def mark_disconnected(self):
        if self.disconnect_at is None:
            safe_print(f"Tab disconnected: {self.url} (Session: {self.id})")
            self.disconnect_at = time.time()


class TMWebDriver:  
    def __init__(self, host: str = '127.0.0.1', port: int = 18765):
        validate_loopback_host(host)
        self.host, self.port = host, port
        self.sessions, self.results, self.acks = {}, {}, {}
        self.waiters = {}
        self.session_event = threading.Event()
        self.default_session_id = None
        self.latest_session_id = None
        self.extension_client_ids = {}
        self.extension_active_clients = {}
        self.extension_client_generations = {}
        self.extension_connection_sequence = 0
        self.remote_only = os.environ.get("AGENT_BROWSER_TMWD_REMOTE_ONLY") == "1"
        remote_host = f"[{self.host}]" if ":" in self.host else self.host
        self.remote = f'http://{remote_host}:{self.port+1}/link'
        self.bridge_info = None
        probe_attempts = 30 if self.remote_only else REMOTE_DISCOVERY_ATTEMPTS

        for attempt in range(probe_attempts):
            try:
                probe = socket.create_connection((host, port + 1), timeout=0.25)
            except OSError:
                if attempt + 1 < probe_attempts:
                    time.sleep(0.1 if self.remote_only else 0.1 * (attempt + 1))
                continue
            probe.close()
            self.bridge_info = self._discover_remote_bridge()
            self.is_remote = self.bridge_info is not None
            if self.is_remote:
                return
            raise RuntimeError(
                f"Port {port + 1} is occupied by an incompatible service; "
                "expected an agent-browser TMWebDriver bridge"
            )

        if self.remote_only:
            raise ConnectionError(
                f"No standalone TMWebDriver bridge became available at {self.remote}; "
                "start `agent-browser-mcp bridge`"
            )
        self.is_remote = False
        self.start_ws_server()
        self.start_http_server()

    def _discover_remote_bridge(self):
        for attempt in range(REMOTE_DISCOVERY_ATTEMPTS):
            try:
                response = requests.post(
                    self.remote,
                    headers={"Content-Type": "application/json"},
                    json={"cmd": "bridge_info"},
                    timeout=REMOTE_DISCOVERY_TIMEOUT,
                )
                response.raise_for_status()
                payload = response.json()
                info = payload.get("r") if isinstance(payload, dict) else None
                if isinstance(info, dict) and info.get("protocol") == BRIDGE_PROTOCOL:
                    version = info.get("protocol_version")
                    if version == BRIDGE_PROTOCOL_VERSION:
                        return info
                    raise RuntimeError(
                        f"Unsupported TMWebDriver bridge protocol version {version}; "
                        f"expected {BRIDGE_PROTOCOL_VERSION}"
                    )
                break
            except RuntimeError:
                raise
            except (requests.exceptions.RequestException, TypeError, ValueError):
                if attempt + 1 < REMOTE_DISCOVERY_ATTEMPTS:
                    time.sleep(0.1 * (attempt + 1))

        if not ALLOW_LEGACY_BRIDGE:
            return None

        try:
            response = requests.post(
                self.remote,
                headers={"Content-Type": "application/json"},
                json={"cmd": "get_all_sessions"},
                timeout=REMOTE_DISCOVERY_TIMEOUT,
            )
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("r"), list):
                return {
                    "protocol": BRIDGE_PROTOCOL,
                    "protocol_version": 0,
                    "legacy": True,
                    "host": self.host,
                    "ws_port": self.port,
                    "http_port": self.port + 1,
                }
        except (requests.exceptions.RequestException, TypeError, ValueError):
            pass
        return None

    def _get_waiter(self, exec_id: str) -> threading.Event:
        waiters = getattr(self, "waiters", None)
        if waiters is None:
            waiters = self.waiters = {}
        ev = waiters.get(exec_id)
        if ev is None:
            ev = waiters[exec_id] = threading.Event()
        return ev

    def _notify_waiter(self, exec_id: str | None = None) -> None:
        waiters = getattr(self, "waiters", None)
        if not waiters:
            return
        if exec_id is not None:
            ev = waiters.get(exec_id)
            if ev is not None:
                ev.set()
            return
        for ev in list(waiters.values()):
            ev.set()

    def _notify_session_change(self) -> None:
        sev = getattr(self, "session_event", None)
        if sev is not None:
            sev.set()
        self._notify_waiter()

    def _session_snapshot(self):
        # Session updates arrive on WebSocket/HTTP threads. Retry a best-effort
        # snapshot if a tab connects while the dictionary is being copied.
        for _ in range(3):
            try:
                return list(self.sessions.values())
            except RuntimeError:
                time.sleep(0)
        return []

    def _local_bridge_info(self):
        active_sessions = [session for session in self._session_snapshot() if session.is_active()]
        return {
            "protocol": BRIDGE_PROTOCOL,
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "pid": os.getpid(),
            "host": self.host,
            "ws_port": self.port,
            "http_port": self.port + 1,
            "active_sessions": len(active_sessions),
            "extension_connections": len(self.extension_client_ids),
        }

    def get_bridge_info(self, timeout=2.0):
        if not self.is_remote:
            return self._local_bridge_info()
        if self.bridge_info.get("protocol_version") == BRIDGE_PROTOCOL_VERSION:
            try:
                info = self._remote_cmd({"cmd": "bridge_info"}, timeout=timeout).get("r")
                if isinstance(info, dict):
                    self.bridge_info = info
            except (ConnectionError, TimeoutError, ValueError):
                pass
        return dict(self.bridge_info)

    def start_http_server(self):
        self.app = app = bottle.Bottle()

        @app.hook('before_request')
        def reject_web_origin():
            if request.headers.get('Origin') is not None:
                bottle.abort(403)

        @app.route('/api/longpoll', method=['GET', 'POST'])
        def long_poll():
            data = request.json
            session_id = data.get('sessionId')  
            session_info = {'url': data.get('url'), 'title': data.get('title', ''), 'type': 'http'}  
            if session_id not in self.sessions: 
                session = Session(session_id, session_info, queue.Queue())
                safe_print(f"Browser http connected: {session.url} (Session: {session_id})")
                self.sessions[session_id] = session
            session = self.sessions[session_id]
            if session.disconnect_at is not None and session.type != 'http': session.reconnect(queue.Queue(), session_info)
            session.disconnect_at = None
            if session.type == 'http': msgQ = session.http_queue
            else: return json.dumps({"id": "", "ret": "use ws"})
            session.connect_at = start_time = time.time()
            while time.time() - start_time < 5:
                try:
                    msg = msgQ.get(timeout=0.2)
                    try:
                        ack_id = json.loads(msg).get('id', '')
                        self.acks[ack_id] = True
                        self._notify_waiter(ack_id)
                    except (TypeError, ValueError): traceback.print_exc()
                    return msg
                except queue.Empty: continue
            return json.dumps({"id": "", "ret": "next long-poll"})

        @app.route('/api/result', method=['GET','POST'])
        def result():
            data = request.json
            rid = data.get('id')
            waiters = getattr(self, "waiters", None)
            if waiters is not None and rid not in waiters:
                return 'ok'
            if data.get('type') == 'result':  
                self.results[rid] = {'success': True, 'data': data.get('result'), 'newTabs': data.get('newTabs', [])}
                self._notify_waiter(rid)
            elif data.get('type') == 'error':  
                self.results[rid] = {'success': False, 'data': data.get('error'), 'newTabs': data.get('newTabs', [])}
                self._notify_waiter(rid)
            return 'ok'

        @app.route('/health', method='GET')
        def health():
            bottle.response.content_type = 'application/json'
            return json.dumps(self._local_bridge_info(), ensure_ascii=False)

        @app.route('/link', method=['GET','POST'])
        def link():
            data = request.json or {}
            if data.get('cmd') == 'bridge_info': return json.dumps({'r': self._local_bridge_info()}, ensure_ascii=False)
            if data.get('cmd') == 'get_all_sessions': return json.dumps({'r': self.get_all_sessions()}, ensure_ascii=False)  
            if data.get('cmd') == 'find_session': 
                url_pattern = data.get('url_pattern', '')
                return json.dumps({'r': self.find_session(url_pattern)}, ensure_ascii=False)
            if data.get('cmd') == 'execute_js':
                session_id = data.get('sessionId')
                explicit_session = bool(data.get('explicitSession', False))
                code = data.get('code')
                timeout = float(data.get('timeout', 10.0))
                try:
                    result = self.execute_js(
                        code,
                        timeout=timeout,
                        session_id=session_id,
                        _explicit_session=explicit_session,
                    )
                    safe_print('[remote result]', (str(code)[:50] + ' RESULT:' +str(result)[:50]).replace('\n', ' '))
                    return json.dumps({'r': result}, ensure_ascii=False)
                except Exception as e:
                    return json.dumps({'r': {'error': str(e)}}, ensure_ascii=False)
            return 'ok'
        def run():
            from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler
            from socketserver import ThreadingMixIn
            class _T(ThreadingMixIn, WSGIServer): pass
            class _H(WSGIRequestHandler):
                def log_request(self, *a): pass
                def address_string(self): return self.client_address[0]
            make_server(self.host, self.port+1, app, server_class=_T, handler_class=_H).serve_forever()
        http_thread = threading.Thread(target=run, daemon=True)
        http_thread.start()  

    def clean_sessions(self):
        sids = list(self.sessions.keys())
        for sid in sids:
            session = self.sessions[sid]
            if not session.is_active() and time.time() - session.disconnect_at > 600:
                del self.sessions[sid]
    
    def start_ws_server(self) -> None:  
        driver = self  
        class JSExecutor(WebSocket):  
            def handle(self) -> None:
                if not getattr(self, 'origin_allowed', is_allowed_websocket_origin(
                    self.request.headers.get('Origin') if self.request else None
                )):
                    self.close(1008, "WebSocket Origin not allowed")
                    return
                try:
                    data = json.loads(self.data)  
                    if data.get('type') == 'ready':  
                        session_id = data.get('sessionId')  
                        session_info = {'url': data.get('url'), 'title': data.get('title', ''),
                            'connected_at': time.time(), 'type': 'ws'}  
                        driver._register_client(session_id, self, session_info)  
                    elif data.get('type') in ['ext_ready', 'tabs_update']:
                        driver._sync_extension_tabs(
                            self,
                            data.get('tabs', []),
                            client_id=data.get('clientId'),
                            authoritative=data.get('type') == 'ext_ready',
                            generation=getattr(self, 'connection_generation', 0),
                        )
                    elif data.get('type') == 'ack':
                        ack_id = data.get('id', '')
                        waiters = getattr(driver, 'waiters', None)
                        if waiters is None or ack_id in waiters:
                            driver.acks[ack_id] = True
                            driver._notify_waiter(ack_id)
                    elif data.get('type') == 'result':  
                        rid = data.get('id')
                        waiters = getattr(driver, 'waiters', None)
                        if waiters is None or rid in waiters:
                            driver.results[rid] = {'success': True, 'data': data.get('result'), 'newTabs': data.get('newTabs', [])}
                            driver._notify_waiter(rid)
                    elif data.get('type') == 'error':  
                        rid = data.get('id')
                        waiters = getattr(driver, 'waiters', None)
                        if waiters is None or rid in waiters:
                            driver.results[rid] = {'success': False, 'data': data.get('error'), 'newTabs': data.get('newTabs', [])}
                            driver._notify_waiter(rid)
                except Exception as e:  
                    safe_print(f"Error handling message: {e}")
                    if hasattr(self, 'data'): safe_print(self.data)
            def connected(self):
                origin = self.request.headers.get('Origin')
                self.origin_allowed = is_allowed_websocket_origin(origin)
                driver.extension_connection_sequence += 1
                self.connection_generation = driver.extension_connection_sequence
                if not self.origin_allowed:
                    safe_print(f"Rejected WebSocket Origin: {origin}")
                    self.close(1008, "WebSocket Origin not allowed")
            def handle_close(self):
                safe_print(f"WS Connection closed: {self.address}")
                driver._unregister_client(self)
                client_id = driver.extension_client_ids.pop(self, None)
                if client_id and driver.extension_active_clients.get(client_id) is self:
                    driver.extension_active_clients.pop(client_id, None)
        
        self.server = WebSocketServer(self.host, self.port, JSExecutor)  
        server_thread = threading.Thread(target=self.server.serve_forever)  
        server_thread.daemon = True  
        server_thread.start()  
        safe_print(f"WebSocket server running on ws://{self.host}:{self.port}")

    def _sync_extension_tabs(
        self,
        client: WebSocket,
        tabs,
        client_id=None,
        authoritative=False,
        generation=0,
    ) -> None:
        if not hasattr(self, 'extension_active_clients'):
            self.extension_active_clients = {}
        if not hasattr(self, 'extension_client_generations'):
            self.extension_client_generations = {}
        if not isinstance(client_id, str) or not (8 <= len(client_id) <= 128) or not all(
            char.isalnum() or char in "-_" for char in client_id
        ):
            client_id = self.extension_client_ids.get(client) or uuid.uuid4().hex[:12]
        current_generation = self.extension_client_generations.get(client_id, -1)
        active_client = self.extension_active_clients.get(client_id)
        if authoritative:
            if generation < current_generation:
                return
            self.extension_client_generations[client_id] = generation
            self.extension_active_clients[client_id] = client
        elif active_client is not None and active_client is not client:
            return
        self.extension_client_ids[client] = client_id
        current_session_ids = {f"{client_id}:{tab['id']}" for tab in tabs}
        safe_print(f"Received tabs update from {client_id}: {current_session_ids}")
        for session in self._session_snapshot():
            if (
                session.type == 'ext_ws'
                and session.info.get('extension_client_id') == client_id
                and session.id not in current_session_ids
            ):
                session.mark_disconnected()
        for tab in tabs:
            session_id = f"{client_id}:{tab['id']}"
            session_info = {
                'url': tab.get('url'),
                'title': tab.get('title', ''),
                'connected_at': time.time(),
                'type': 'ext_ws',
                'tab_id': int(tab['id']),
                'extension_client_id': client_id,
            }
            self._register_client(session_id, client, session_info)
    
    def _register_client(self, session_id: str, client: WebSocket, session_info) -> None:  
        is_new_session = session_id not in self.sessions

        if is_new_session:
            session = Session(session_id, session_info, client)
            self.sessions[session_id] = session            
            safe_print(f"New tab connected: {session.url} (Session: {session_id})")
        else:
            session = self.sessions[session_id]
            session.reconnect(client, session_info)
            safe_print(f"Tab reconnected: {session.url} (Session: {session_id})")

        self.latest_session_id = session_id
        default_session = self.sessions.get(self.default_session_id)
        if self.default_session_id is None or not default_session or not default_session.is_active():
            self.default_session_id = session_id
        self._notify_session_change()
    
    def _unregister_client(self, client: WebSocket) -> None:  
        for session in self._session_snapshot():
            if session.ws_client == client: session.mark_disconnected()
        self._notify_session_change()

    def _lookup_session(self, session_id: str | None):
        if session_id is None:
            return None
        sid = str(session_id)
        session = self.sessions.get(sid)
        if session is not None:
            return session
        # Support bare numeric tab_id lookup (upstream 71cf559 compatibility)
        if sid.isdigit():
            suffix = f":{sid}"
            for cand in self._session_snapshot():
                if cand.is_active() and (str(cand.id).endswith(suffix) or str(cand.info.get('tab_id')) == sid):
                    return cand
        return None
    
    def execute_js(self, code, timeout=15, session_id=None, _explicit_session: bool | None = None) -> Any:  
        explicit_session = (session_id is not None) if _explicit_session is None else bool(_explicit_session)
        if session_id is None:
            session_id = str(self.default_session_id) if self.default_session_id is not None else None
        else:
            session_id = str(session_id)
        if self.is_remote:
            safe_print('remote_execute_js')
            response = self._remote_cmd(
                {
                    "cmd": "execute_js",
                    "sessionId": session_id,
                    "explicitSession": explicit_session,
                    "code": code,
                    "timeout": str(timeout),
                }
            ).get('r', {})
            if response.get('error'): raise RuntimeError(response['error'])
            return response
 
        session = self._lookup_session(session_id)
        if not session or not session.is_active():
            if session_id is not None:
                deadline = time.time() + 0.5
                sev = getattr(self, "session_event", None)
                while time.time() < deadline:
                    if sev is not None:
                        sev.clear()
                    session = self._lookup_session(session_id)
                    if session and session.is_active():
                        break
                    if sev is not None:
                        sev.wait(timeout=min(0.05, max(0.001, deadline - time.time())))
                    else:
                        time.sleep(0.05)
            if not session or not session.is_active():
                if explicit_session:
                    raise RuntimeError(f"Session {session_id} not found")
                alive_sessions = [s for s in self._session_snapshot() if s.is_active()]
                if alive_sessions:
                    session = alive_sessions[0]  
                    safe_print(f"会话 {session_id} 未连接，自动切换到最新活动会话: {session.id}")
                    session_id = self.default_session_id = session.id
                if not session or not session.is_active(): 
                    raise ValueError(f"会话ID {session_id} 未连接")
        else:
            session_id = session.id
            if explicit_session:
                self.default_session_id = session_id

        tp = session.type
        if tp not in ('ws', 'http', 'ext_ws'):
            raise ValueError(f"Unsupported session type: {tp}")
        exec_id = str(uuid.uuid4())  
        payload_dict = {'id': exec_id, 'code': code}
        if tp == 'ext_ws': payload_dict['tabId'] = int(session.info.get('tab_id', session.id))
        payload = json.dumps(payload_dict)

        waiter = self._get_waiter(exec_id)
        try:
            if tp in ['ws', 'ext_ws']: session.ws_client.send_message(payload)  
            elif tp == 'http': session.http_queue.put(payload)

            start_time = time.time()  
            self.clean_sessions() 
            hasjump = acked = False

            while exec_id not in self.results:
                waiter.clear()
                if exec_id in self.results:
                    break
                if not acked and exec_id in self.acks:
                    acked = True; start_time = time.time()
                if tp in ['ws', 'ext_ws']:
                    if not session.is_active(): hasjump = True
                    if hasjump and session.is_active():
                        return {'result': f"Session {session_id} reloaded.", "closed":1}
                elapsed = time.time() - start_time
                if elapsed > timeout:  
                    if tp in ['ws', 'ext_ws']:
                        if hasjump: return {'result': f"Session {session_id} reloaded and new page is loading...", 'closed':1}
                        if acked: return {"result": f"No response data in {timeout}s (ACK received, script may still be running)"}
                        return {"result": f"No response data in {timeout}s (no ACK, script may not have been delivered)"}
                    elif tp == 'http':
                        if acked: return {"result": f"Session {session_id} no response in {timeout}s (delivered but no result)"}
                        return {"result": f"Session {session_id} no response in {timeout}s (script not polled)"}
                waiter.wait(timeout=min(0.05, max(0.001, timeout - elapsed)))
            result = self.results.pop(exec_id)
        finally:
            if hasattr(self, "waiters"):
                self.waiters.pop(exec_id, None)
            self.acks.pop(exec_id, None)
            self.results.pop(exec_id, None)
        if not result['success']: raise Exception(result['data'])  
        rr = {'data': result['data']}
        newtabs = result.get('newTabs', []); [x.pop('ts', None) for x in newtabs]
        if newtabs: rr['newTabs'] = newtabs
        return rr
    
    def _remote_cmd(self, cmd, timeout=30):
        try:
            response = requests.post(
                self.remote,
                headers={"Content-Type": "application/json"},
                json=cmd,
                timeout=timeout,
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.Timeout as exc:
            raise TimeoutError(
                f"Timed out after {timeout:g}s contacting the standalone TMWebDriver bridge at {self.remote}"
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise ConnectionError(
                f"Cannot connect to the standalone TMWebDriver bridge at {self.remote}; "
                "start agent-browser-mcp or check AGENT_BROWSER_TMWD_HOST/PORT"
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise ConnectionError(f"Standalone TMWebDriver request failed: {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise ValueError("Standalone TMWebDriver returned an invalid JSON response") from exc

    def _repair_default_session(self, sessions):
        active_ids = {str(session.get('id')) for session in sessions}
        if str(self.default_session_id) not in active_ids:
            self.default_session_id = str(sessions[0]['id']) if sessions else None
        return sessions

    def get_all_sessions(self, timeout=30):
        if self.is_remote:
            sessions = self._remote_cmd({"cmd": "get_all_sessions"}, timeout=timeout).get('r', [])
            return self._repair_default_session(sessions)
        sessions = [{'id': session.id, **session.info} for session in self._session_snapshot()
                    if session.is_active()]
        return self._repair_default_session(sessions)

    def get_session_dict(self):
        return {session['id']: session['url'] for session in self.get_all_sessions()}
        
    def find_session(self, url_pattern: str):
        if url_pattern == '': 
            session = self.sessions.get(self.latest_session_id)
            return [(session.id, session.info)] if session else []
        matching_sessions = []  
        for session in self._session_snapshot():
            if not session.is_active(): continue
            if 'url' in session.info and url_pattern in session.info['url']:  
                matching_sessions.append((session.id, session.info))  
        return matching_sessions

    def set_session(self, url_pattern: str) -> bool:  
        if self.is_remote:
            matched = self._remote_cmd({"cmd": "find_session", "url_pattern": url_pattern}).get('r', [])
        else:
            matched = self.find_session(url_pattern)
        if not matched: return safe_print(f"警告: 未找到URL包含 '{url_pattern}' 的会话")
        if len(matched) > 1: safe_print(f"警告: 找到多个URL包含 '{url_pattern}' 的会话，选择第一个")
        self.default_session_id, info = matched[0]
        safe_print(f"成功设置默认会话: {self.default_session_id}: {info['url']}")
        return self.default_session_id  
    
    def jump(self, url, timeout=10):
        self.execute_js(f"window.location.href={json.dumps(url)}", timeout=timeout)
    def newtab(self, url=None):
        if url is None:
            url = "http://www.baidu.com/robots.txt"
        return self.execute_js(json.dumps({"cmd": "tabs", "method": "create", "url": url}))
    
if __name__ == "__main__":
    driver = TMWebDriver(host='127.0.0.1', port=18765)