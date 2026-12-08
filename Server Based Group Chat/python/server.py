#!/usr/bin/env python3
"""Group-Chat-Server (Protokoll.md, Abschnitt 1).  Start: python3 server.py --port 5000"""
import argparse
import socket
import threading
import time

from protocol import BadLine, LineConnection, LineTooLong, build, parse


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


class ChatServer:
    def __init__(self):
        self.users = {}  # nick -> (ip, udp_port, LineConnection)
        self.lock = threading.Lock()

    def others(self, nick):
        with self.lock:
            return [(n, u) for n, u in self.users.items() if n != nick]

    def handle(self, sock, address):
        conn, nick = LineConnection(sock), None
        try:
            nick = self.register(conn)
            if nick:
                self.serve(nick, conn)
        except LineTooLong:
            conn.try_send(build("ERROR", 413, "too long"))
        except socket.timeout:
            log(f"! {address[0]}: kein REGISTER innerhalb von 10 s")
        except OSError:
            pass
        finally:
            conn.close()
            if nick:
                self.remove(nick, conn)

    def register(self, conn):
        """Erste Zeile muss REGISTER sein (sonst 401), korrekt (sonst 400), Nick frei (sonst 409)."""
        line = conn.read_line(timeout=10)
        if line is None:
            return None
        if line.split(" ", 1)[0] != "REGISTER":
            return conn.try_send(build("ERROR", 401, "not registered"))
        try:
            _, f = parse(line)
        except BadLine:
            return conn.try_send(build("ERROR", 400, "bad request"))

        with self.lock:  # USERLIST muss raus sein, bevor JOINED/LEFT kommen kann
            if f["nick"] in self.users:
                return conn.try_send(build("ERROR", 409, "nick in use"))
            others = list(self.users.items())
            conn.send(build("USERLIST", len(others)),
                      *(build("USER", n, ip, port) for n, (ip, port, _) in others))
            for _, (_, _, other) in others:
                other.try_send(build("JOINED", f["nick"], f["ip"], f["port"]))
            self.users[f["nick"]] = (f["ip"], f["port"], conn)
        log(f"+ {f['nick']} angemeldet ({f['ip']}, UDP {f['port']})")
        return f["nick"]

    def serve(self, nick, conn):
        while (line := conn.read_line()) is not None:
            try:
                kind, f = parse(line)
            except BadLine:
                kind = None
            if kind == "BROADCAST":
                log(f"  Broadcast von {nick}: {f['text']!r}")
                with self.lock:
                    receivers = [c for _, _, c in self.users.values()]
                for c in receivers:  # auch an den Absender
                    c.try_send(build("BROADCASTFROM", nick, f["text"]))
            elif kind == "UNREGISTER":
                conn.try_send("BYE")
                return
            else:  # unbekannt, kaputt, zweites REGISTER: Verbindung bleibt offen
                conn.try_send(build("ERROR", 400, "bad request"))

    def remove(self, nick, conn):
        with self.lock:
            if self.users.get(nick, (0, 0, None))[2] is not conn:
                return
            del self.users[nick]
        log(f"- {nick} abgemeldet")
        for _, (_, _, other) in self.others(nick):
            other.try_send(build("LEFT", nick))

    def run(self, port):
        listener = socket.create_server(("0.0.0.0", port), reuse_port=False)
        log(f"Server läuft auf Port {port}")
        while True:
            sock, address = listener.accept()
            threading.Thread(target=self.handle, args=(sock, address), daemon=True).start()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Group-Chat-Server")
    parser.add_argument("--port", type=int, default=5000)
    try:
        ChatServer().run(parser.parse_args().port)
    except KeyboardInterrupt:
        log("Server beendet")
