"""Worker PICS in WebSocket (dal 16/12/2026 Steam rifiuta il login sui server TCP). Nessuna rete."""
import pytest

from hlxwatch.sources import steam_pics_worker as w

pytest.importorskip("steam.client")
websocket = pytest.importorskip("websocket")


def test_only_websocket_servers_in_directory_order():
    data = {"response": {"serverlist": [
        {"endpoint": "cmp1-fra1.steamserver.net:27019", "type": "websockets"},
        {"endpoint": "155.133.248.38:27017", "type": "netfilter"},
        {"endpoint": "cmp2-fra1.steamserver.net:443", "type": "websockets"},
        {"endpoint": "cmp1-fra1.steamserver.net:27019", "type": "websockets"},   # doppione
        {"endpoint": "senza-porta", "type": "websockets"},
    ]}}
    assert w.ws_endpoints(data) == [("cmp1-fra1.steamserver.net", 27019), ("cmp2-fra1.steamserver.net", 443)]
    assert w.ws_endpoints(data, limit=1) == [("cmp1-fra1.steamserver.net", 27019)]
    assert w.ws_endpoints({}) == []
    assert w.ws_endpoints({"response": {"serverlist": None}}) == []


class FakeSocket:
    """Al posto del WebSocket vero: frame da leggere in coda, frame mandati in una lista."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.closed = False

    def settimeout(self, _):
        pass

    def send_binary(self, data):
        self.sent.append(data)

    def recv_data(self):
        import gevent
        while not self.frames:
            gevent.sleep(0.01)
        return self.frames.pop(0)

    def close(self):
        self.closed = True


def test_one_message_per_frame_and_close_disconnects(monkeypatch):
    import gevent
    binary, close = websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_CLOSE
    sock = FakeSocket([(binary, b"messaggio-1"), (binary, b"messaggio-2")])
    monkeypatch.setattr(websocket, "create_connection", lambda url, timeout: sock)
    client = w.websocket_client([("cm.example", 443)])
    conn = client.connection

    assert conn.connect(("cm.example", 443))
    conn.put_message(b"logon")
    gevent.sleep(0.1)
    assert sock.sent == [b"logon"]                   # senza l'intestazione VT01 del TCP
    assert [conn.recv_queue.get(timeout=1) for _ in range(2)] == [b"messaggio-1", b"messaggio-2"]
    sock.frames.append((close, b""))                 # Steam chiude: la connessione si chiude anche da qui
    gevent.sleep(0.1)
    assert sock.closed and not conn.event_connected.is_set()
    assert conn.recv_queue.get(timeout=1) is StopIteration


def test_text_frame_disconnects(monkeypatch):
    import gevent
    sock = FakeSocket([(websocket.ABNF.OPCODE_TEXT, "ciao")])
    monkeypatch.setattr(websocket, "create_connection", lambda url, timeout: sock)
    conn = w.websocket_client([("cm.example", 443)]).connection
    assert conn.connect(("cm.example", 443))
    gevent.sleep(0.1)
    assert sock.closed


def test_failed_connection_is_false(monkeypatch):
    def boom(url, timeout):
        raise OSError("rifiutata")
    monkeypatch.setattr(websocket, "create_connection", boom)
    assert w.websocket_client([("cm.example", 443)]).connection.connect(("cm.example", 443)) is False


def test_client_keeps_websocket_list_and_secures_channel(monkeypatch):
    import gevent
    from steam.core.cm import CMClient
    client = w.websocket_client([("a.example", 443), ("b.example", 27019)])
    assert sorted(client.cm_servers.list) == [("a.example", 443), ("b.example", 27019)]
    client._handle_cm_list(None)                     # la lista TCP mandata da Steam non sostituisce quella WebSocket
    assert len(client.cm_servers) == 2

    seen = {}
    monkeypatch.setattr(CMClient, "connect", lambda self, retry=None, delay=0: bool(seen.setdefault("retry", retry)))
    secured = []
    client.on(client.EVENT_CHANNEL_SECURED, lambda *a: secured.append(True))
    assert client.connect()
    assert seen["retry"] == 4                        # due giri dell'elenco, mai tentativi infiniti
    gevent.sleep(0.05)                               # gli eventi della libreria partono in un greenlet
    assert client.channel_secured and secured


def test_login_moves_on_after_try_another_cm():
    from steam.enums import EResult

    class Client:
        def __init__(self, answers):
            self.answers = list(answers)
            self.calls = 0

        def anonymous_login(self):
            self.calls += 1
            return self.answers.pop(0)

    c = Client([EResult.TryAnotherCM, EResult.ServiceUnavailable, EResult.OK])
    assert w.login(c) == EResult.OK and c.calls == 3
    c = Client([EResult.Fail, EResult.OK])
    assert w.login(c) == EResult.Fail and c.calls == 1   # un errore vero non si ripete
    c = Client([EResult.TryAnotherCM] * 5)
    assert w.login(c) == EResult.TryAnotherCM and c.calls == w.LOGIN_ATTEMPTS
