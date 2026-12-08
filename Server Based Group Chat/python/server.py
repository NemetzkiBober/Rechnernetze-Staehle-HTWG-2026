#!/usr/bin/env python3
# Group-Chat Server, Protokoll siehe Protokoll.md
# Start: python3 server.py --port 5000

import argparse
import socket
import threading
import time

from protocol import BadLine, LineConnection, LineTooLong, build, parse


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


class User:
    def __init__(self, nick, ip, udp_port, conn):
        self.nick = nick
        self.ip = ip
        self.udp_port = udp_port
        self.conn = conn


class ChatServer:
    def __init__(self):
        self.users = {}     # nick -> User
        self.lock = threading.Lock()

    def all_users(self):
        with self.lock:
            return list(self.users.values())

    def handle_client(self, sock, addr):
        conn = LineConnection(sock)
        user = None
        try:
            user = self.register(conn)
            if user:
                self.serve(user)
        except LineTooLong:
            conn.try_send(build("ERROR", 413, "too long"))
        except socket.timeout:
            log(f"{addr[0]} hat in 10 s kein REGISTER geschickt")
        except OSError:
            pass
        finally:
            conn.close()
            if user:
                self.remove(user)

    def register(self, conn):
        line = conn.read_line(timeout=10)
        if line is None:
            return None

        if line.split(" ")[0] != "REGISTER":
            conn.try_send(build("ERROR", 401, "not registered"))
            return None

        try:
            kind, fields = parse(line)
        except BadLine:
            conn.try_send(build("ERROR", 400, "bad request"))
            return None
        user = User(fields["nick"], fields["ip"], fields["port"], conn)

        # alles unter dem Lock, sonst koennte der neue User ein JOINED/LEFT
        # bekommen bevor seine USERLIST fertig ist
        with self.lock:
            if user.nick in self.users:
                conn.try_send(build("ERROR", 409, "nick in use"))
                return None

            others = list(self.users.values())
            self.send_userlist(user, others)
            for other in others:
                other.conn.try_send(build("JOINED", user.nick, user.ip, user.udp_port))
            self.users[user.nick] = user

        log(f"{user.nick} angemeldet ({user.ip}, UDP {user.udp_port})")
        return user

    def send_userlist(self, user, others):
        lines = [build("USERLIST", len(others))]
        for other in others:
            lines.append(build("USER", other.nick, other.ip, other.udp_port))
        user.conn.send(*lines)

    def serve(self, user):
        while True:
            line = user.conn.read_line()
            if line is None:
                return

            try:
                kind, fields = parse(line)
            except BadLine:
                kind = None

            if kind == "BROADCAST":
                log(f"Broadcast von {user.nick}: {fields['text']}")
                msg = build("BROADCASTFROM", user.nick, fields["text"])
                for u in self.all_users():
                    u.conn.try_send(msg)
            elif kind == "UNREGISTER":
                user.conn.try_send("BYE")
                return
            else:
                # Verbindung bleibt hier offen (so in Protokoll.md festgelegt)
                user.conn.try_send(build("ERROR", 400, "bad request"))

    def remove(self, user):
        with self.lock:
            if self.users.get(user.nick) is not user:
                return
            del self.users[user.nick]

        log(f"{user.nick} abgemeldet")
        for other in self.all_users():
            other.conn.try_send(build("LEFT", user.nick))

    def run(self, port):
        listener = socket.create_server(("0.0.0.0", port))
        log(f"Server läuft auf Port {port}")
        while True:
            sock, addr = listener.accept()
            t = threading.Thread(target=self.handle_client, args=(sock, addr), daemon=True)
            t.start()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    try:
        ChatServer().run(args.port)
    except KeyboardInterrupt:
        print()
