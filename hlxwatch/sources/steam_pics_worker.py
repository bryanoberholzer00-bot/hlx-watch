"""Worker isolato per Steam PICS.

Fa login ANONIMO a Steam con la libreria `steam` (ValvePython), chiede le informazioni
prodotto delle app richieste e, se richiesto, l'elenco delle app cambiate da un change number.
Stampa una sola riga JSON su stdout. Gira in un sottoprocesso separato perché la libreria
usa gevent: così un blocco o un crash non tocca il processo principale.

Connessione: dal 16/12/2026 i server di Steam su TCP (gli unici che la libreria sa usare) rifiutano
il login (TryAnotherCM / ServiceUnavailable) e l'indirizzario pubblico di Steam
(ISteamDirectory/GetCMListForConnect, senza chiave) elenca solo server WebSocket. Il worker quindi
si collega in WebSocket (wss://server/cmsocket/, un messaggio per frame, niente cifratura del canale
perché c'è già TLS) e usa il resto della libreria così com'è. Se l'indirizzario non risponde si
torna al TCP della libreria.

Uso:  python -m hlxwatch.sources.steam_pics_worker --apps 730,570 --since 12345678
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Any

DIRECTORY = "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/?cellid=0&maxcount=20"
MAX_SERVERS = 10          # i primi dell'indirizzario, che li ordina per carico
LOGIN_ATTEMPTS = 3        # un server che risponde TryAnotherCM viene scartato e si prova il successivo


def ws_endpoints(data: dict[str, Any], limit: int = MAX_SERVERS) -> list[tuple[str, int]]:
    """I server WebSocket dalla risposta di GetCMListForConnect, nell'ordine dato, senza doppioni."""
    out: list[tuple[str, int]] = []
    for s in ((data or {}).get("response") or {}).get("serverlist") or []:
        if s.get("type") != "websockets":
            continue
        host, _, port = str(s.get("endpoint") or "").rpartition(":")
        if not host or not port.isdigit():
            continue
        ep = (host, int(port))
        if ep not in out:
            out.append(ep)
    return out[:limit]


def fetch_ws_endpoints(timeout: int = 15) -> list[tuple[str, int]]:
    import urllib.request
    req = urllib.request.Request(DIRECTORY, headers={"User-Agent": "hlx-watch"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return ws_endpoints(json.loads(resp.read().decode("utf-8")))


def websocket_client(endpoints: list[tuple[str, int]]):
    """Un SteamClient che parla con Steam in WebSocket invece che in TCP."""
    import gevent
    import websocket
    from steam.client import SteamClient
    from steam.core.connection import Connection

    class WSConnection(Connection):
        @property
        def local_address(self):
            return self.socket.sock.getsockname()[0]

        def connect(self, server_addr):
            host, port = server_addr
            try:
                self.socket = websocket.create_connection(f"wss://{host}:{port}/cmsocket/", timeout=10)
            except Exception:
                return False
            self.socket.settimeout(None)
            self.server_addr = server_addr
            self.recv_queue.queue.clear()
            self._reader = gevent.spawn(self._reader_loop)
            self._writer = gevent.spawn(self._writer_loop)
            self.event_connected.set()
            return True

        def _writer_loop(self):
            while True:
                message = self.send_queue.get()
                try:
                    self.socket.send_binary(message)   # nessuna intestazione VT01: un messaggio per frame
                except Exception:
                    self.disconnect()
                    return

        def _reader_loop(self):
            while True:
                try:
                    opcode, data = self.socket.recv_data()
                except Exception:
                    opcode, data = None, None
                if opcode != websocket.ABNF.OPCODE_BINARY or not data:   # chiusura, errore o frame di testo
                    self.disconnect()
                    return
                self.recv_queue.put(data)

    class WSSteamClient(SteamClient):
        def __init__(self):
            super().__init__()
            self.connection = WSConnection()
            self.cm_servers.clear()
            self.cm_servers.merge_list(endpoints)

        def connect(self, retry=None, delay=0):
            # niente tentativi infiniti: due giri dell'elenco, poi il login fallisce con un errore chiaro
            ok = super().connect(retry=retry or 2 * max(1, len(self.cm_servers)), delay=delay)
            if ok:
                # in WebSocket il canale è già cifrato da TLS: Steam non manda ChannelEncryptRequest
                self.channel_secured = True
                self.emit(self.EVENT_CHANNEL_SECURED)
            return ok

        def _handle_cm_list(self, msg):
            pass   # la lista che manda Steam dopo il login è di server TCP: si tiene quella WebSocket

    return WSSteamClient()


def login(client, attempts: int = LOGIN_ATTEMPTS):
    from steam.enums import EResult
    res = EResult.Fail
    for _ in range(attempts):
        res = client.anonymous_login()
        if res not in (EResult.TryAnotherCM, EResult.ServiceUnavailable):
            break   # il server che ha detto di provarne un altro è già segnato come cattivo dalla libreria
    return res


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apps", default="", help="appid separati da virgola")
    parser.add_argument("--since", type=int, default=-1,
                        help="change number da cui chiedere le modifiche (-1 = non chiedere, 0 = solo il numero attuale)")
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args(argv)

    result: dict = {"ok": False, "apps": {}, "changes": None, "error": None}
    try:
        import steam.monkey
        steam.monkey.patch_minimal()   # socket e ssl cooperativi con gevent, per websocket-client
        from steam.client import SteamClient
        from steam.enums import EResult
    except ImportError as exc:  # pragma: no cover - dipende dall'ambiente
        result["error"] = f"libreria 'steam' non installata ({exc}): pip install \"steam[client]\""
        print(json.dumps(result))
        return 2

    via = "websocket"
    try:
        endpoints = fetch_ws_endpoints()
        client = websocket_client(endpoints) if endpoints else None
    except Exception as exc:
        endpoints, client = [], None
        result["note"] = f"indirizzario WebSocket non disponibile ({type(exc).__name__}: {exc})"
    if client is None:
        via = "tcp"
        client = SteamClient()
    result["via"] = via
    try:
        res = login(client)
        if res != EResult.OK:
            result["error"] = f"login anonimo fallito: {res!r} (via {via})"
            print(json.dumps(result))
            return 3

        appids = [int(x) for x in args.apps.split(",") if x.strip()]
        if appids:
            info = client.get_product_info(apps=appids, timeout=args.timeout) or {}
            result["apps"] = {str(k): v for k, v in (info.get("apps") or {}).items()}

        if args.since >= 0:
            changes = client.get_changes_since(args.since, app_changes=True, package_changes=False)
            if changes is None:
                result["error"] = "timeout su get_changes_since"
            else:
                result["changes"] = {
                    "current": int(changes.current_change_number),
                    "since": int(changes.since_change_number),
                    "force_full": bool(changes.force_full_update) or bool(getattr(changes, "force_full_app_update", False)),
                    "apps": [{"appid": int(a.appid), "change_number": int(a.change_number)}
                             for a in changes.app_changes],
                }
        result["ok"] = True
    except Exception as exc:  # qualunque cosa succeda, riportala al processo padre
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["trace"] = traceback.format_exc()
    finally:
        for closer in (client.logout, client.disconnect):
            try:
                closer()
            except Exception:
                pass

    sys.stdout.write(json.dumps(result, default=str))
    sys.stdout.write("\n")
    sys.stdout.flush()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
