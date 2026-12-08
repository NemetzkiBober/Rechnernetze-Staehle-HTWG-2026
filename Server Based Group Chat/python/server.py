#!/usr/bin/env python3
"""Group-Chat-Server (Protokoll.md, Abschnitt 1).  Start: python3 server.py --port 5000"""
import argparse
import socket
import threading
import time

from protocol import BadLine, LineConnection, LineTooLong, build, parse


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


class User:
    """Ein angemeldeter Nutzer und seine TCP-Verbindung zum Server."""

    def __init__(self, nick, ip, udp_port, conn):
        self.nick = nick
        self.ip = ip
        self.udp_port = udp_port
        self.conn = conn


class ChatServer:
    def __init__(self):
        self.users = {}               # nick -> User
        self.lock = threading.Lock()  # jeder Client läuft in einem eigenen Thread

    def all_users(self):
        with self.lock:
            return list(self.users.values())

    # ------------------------------------------------------------------
    # Ablauf pro Client: anmelden, Nachrichten bearbeiten, abmelden
    # ------------------------------------------------------------------

    def handle(self, sock, address):
        conn = LineConnection(sock)
        user = None
        try:
            user = self.register(conn)
            if user is not None:
                self.serve(user)
        except LineTooLong:
            conn.try_send(build("ERROR", 413, "too long"))
        except socket.timeout:
            log(f"! {address[0]}: kein REGISTER innerhalb von 10 s")
        except OSError:
            pass
        finally:
            conn.close()
            if user is not None:
                self.remove(user)

    # ------------------------------------------------------------------
    # Anmelden
    # ------------------------------------------------------------------

    def register(self, conn):
        """Liest die erste Zeile und meldet den Client an.
        Gibt den neuen User zurück, oder None, wenn die Anmeldung scheitert."""
        line = conn.read_line(timeout=10)
        if line is None:
            return None

        # 1. Die erste Nachricht muss REGISTER sein
        keyword = line.split(" ")[0]
        if keyword != "REGISTER":
            conn.try_send(build("ERROR", 401, "not registered"))
            return None

        # 2. REGISTER muss richtig aufgebaut sein (Nick, IP, Port)
        try:
            kind, fields = parse(line)
        except BadLine:
            conn.try_send(build("ERROR", 400, "bad request"))
            return None
        new_user = User(fields["nick"], fields["ip"], fields["port"], conn)

        # 3. Nick prüfen und Nutzer eintragen. Das passiert unter dem Lock,
        #    damit niemand dazwischen JOINED oder LEFT an den neuen Nutzer schickt.
        with self.lock:
            if new_user.nick in self.users:
                conn.try_send(build("ERROR", 409, "nick in use"))
                return None

            others = list(self.users.values())
            self.send_userlist(new_user, others)
            self.announce_join(new_user, others)
            self.users[new_user.nick] = new_user

        log(f"+ {new_user.nick} angemeldet ({new_user.ip}, UDP {new_user.udp_port})")
        return new_user

    def send_userlist(self, new_user, others):
        """Antwort an den neuen Nutzer: USERLIST <n>, danach n Zeilen USER."""
        lines = [build("USERLIST", len(others))]
        for other in others:
            lines.append(build("USER", other.nick, other.ip, other.udp_port))
        new_user.conn.send(*lines)

    def announce_join(self, new_user, others):
        """Alle anderen erfahren: JOINED <nick> <ip> <udpport>."""
        joined = build("JOINED", new_user.nick, new_user.ip, new_user.udp_port)
        for other in others:
            other.conn.try_send(joined)

    # ------------------------------------------------------------------
    # Angemeldet: BROADCAST und UNREGISTER bearbeiten
    # ------------------------------------------------------------------

    def serve(self, user):
        while True:
            line = user.conn.read_line()
            if line is None:              # Verbindung ohne UNREGISTER beendet
                return

            try:
                kind, fields = parse(line)
            except BadLine:
                kind = None

            if kind == "BROADCAST":
                self.broadcast(user, fields["text"])
            elif kind == "UNREGISTER":
                user.conn.try_send("BYE")
                return
            else:
                # unbekannt, kaputt oder zweites REGISTER: Verbindung bleibt offen
                user.conn.try_send(build("ERROR", 400, "bad request"))

    def broadcast(self, sender, text):
        log(f"  Broadcast von {sender.nick}: {text!r}")
        message = build("BROADCASTFROM", sender.nick, text)
        for user in self.all_users():     # auch an den Absender selbst
            user.conn.try_send(message)

    # ------------------------------------------------------------------
    # Abmelden (UNREGISTER oder Verbindung weg)
    # ------------------------------------------------------------------

    def remove(self, user):
        with self.lock:
            if self.users.get(user.nick) is not user:
                return
            del self.users[user.nick]

        log(f"- {user.nick} abgemeldet")
        left = build("LEFT", user.nick)
        for other in self.all_users():
            other.conn.try_send(left)

    def run(self, port):
        listener = socket.create_server(("0.0.0.0", port))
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
