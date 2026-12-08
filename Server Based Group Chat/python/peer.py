#!/usr/bin/env python3
# Group-Chat Peer, Protokoll siehe Protokoll.md
# Start: python3 peer.py --nick luca --server 100.64.0.1:5000

import argparse
import os
import socket
import sys
import threading
import time

from protocol import BadLine, LineConnection, LineTooLong, build, is_nick, parse

HELP = """Befehle:
  /users              wer ist online
  /msg <nick> <text>  Nachricht an einen Nutzer
  /all <text>         Nachricht an alle (über den Server)
  /bye <nick>         Chat beenden
  /quit               abmelden"""


class Peer:
    def __init__(self, nick, server_addr, my_ip=None):
        self.nick = nick
        self.users = {}           # nick -> (ip, udp_port)
        self.chats = {}           # nick -> LineConnection, nur fertige Chats
        self.asked = set()        # an diese Nicks haben wir CONNECT geschickt
        self.connecting = set()   # zu diesen Nicks bauen wir gerade TCP auf
        self.lock = threading.Lock()
        self.running = True
        self.got_bye = threading.Event()

        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("0.0.0.0", 0))

        sock = socket.create_connection(server_addr, timeout=10)
        self.server = LineConnection(sock)
        self.my_ip = my_ip or sock.getsockname()[0]

    def start_thread(self, func, *args):
        threading.Thread(target=func, args=args, daemon=True).start()

    # --- Server ---

    def register(self):
        udp_port = self.udp.getsockname()[1]
        self.server.send(build("REGISTER", self.nick, self.my_ip, udp_port))

        answer = self.server.read(timeout=10)
        if answer is None:
            raise RuntimeError("Server hat die Verbindung geschlossen")
        kind, fields = answer
        if kind != "USERLIST":
            raise RuntimeError(f"{kind} {fields}")   # z.B. ERROR 409 nick in use

        for i in range(fields["count"]):
            kind, user = self.server.read(timeout=10)
            if kind == "USER":
                self.users[user["nick"]] = (user["ip"], user["port"])

        others = ", ".join(self.users) or "niemand"
        print(f"Angemeldet als {self.nick}, online: {others}")
        self.start_thread(self.listen_server)
        self.start_thread(self.listen_udp)

    def listen_server(self):
        while True:
            try:
                msg = self.server.read()
            except BadLine:
                continue        # unbekannte Nachrichten ignorieren
            except (LineTooLong, OSError):
                break
            if msg is None:
                break

            kind, fields = msg
            if kind == "BYE":
                break
            elif kind == "JOINED":
                self.users[fields["nick"]] = (fields["ip"], fields["port"])
                print(f"* {fields['nick']} ist online")
            elif kind == "LEFT":
                if self.users.pop(fields["nick"], None):
                    print(f"* {fields['nick']} ist offline")
                    self.end_chat(fields["nick"])
            elif kind == "BROADCASTFROM":
                print(f"[alle] {fields['nick']}: {fields['text']}")
            elif kind == "ERROR":
                print(f"Fehler vom Server: {fields['code']} {fields['text']}")

        self.got_bye.set()
        if self.running:
            # Server ist weg, ohne dass wir /quit gemacht haben -> beenden
            print("Verbindung zum Server verloren")
            os._exit(1)

    def quit(self):
        self.running = False
        for nick in list(self.chats):
            self.end_chat(nick)
        self.server.try_send("UNREGISTER")
        self.got_bye.wait(2)
        self.server.close()

    # --- Chat aufbauen: wir sind A ---

    def open_chat(self, partner):
        """Schickt CONNECT (max. 3x, je 1 s warten) und wartet auf HELLO.
        Gibt True zurück, wenn der Chat steht."""
        listener = socket.create_server(("0.0.0.0", 0))
        listener.settimeout(0.2)
        tcp_port = listener.getsockname()[1]
        self.asked.add(partner)

        try:
            for attempt in range(3):
                if partner not in self.users:
                    return False
                request = build("CONNECT", self.nick, tcp_port)
                self.udp.sendto(request.encode(), self.users[partner])

                end = time.monotonic() + 1
                while time.monotonic() < end:
                    # haben gleichzeitig angefragt und der andere hat verbunden
                    if partner in self.chats:
                        return True
                    try:
                        sock, addr = listener.accept()
                    except socket.timeout:
                        continue
                    conn = LineConnection(sock)
                    if self.check_hello(conn, partner):
                        self.chat_started(partner, conn)
                        return True

            print(f"{partner} antwortet nicht")
            return partner in self.chats
        finally:
            self.asked.discard(partner)
            listener.close()

    def check_hello(self, conn, partner):
        # erste Zeile muss innerhalb von 5 s "HELLO <partner>" sein
        try:
            msg = conn.read(timeout=5)
            if msg == ("HELLO", {"nick": partner}):
                conn.sock.settimeout(None)
                return True
        except (BadLine, LineTooLong, OSError):
            pass
        conn.close()
        return False

    # --- Chat aufbauen: wir sind B ---

    def listen_udp(self):
        while self.running:
            try:
                data = self.udp.recv(2048)
                kind, fields = parse(data.decode().strip())
            except (BadLine, UnicodeDecodeError, OSError):
                continue        # kaputte Pakete einfach verwerfen
            if kind == "CONNECT":
                self.got_connect(fields["nick"], fields["port"])

    def got_connect(self, partner, tcp_port):
        with self.lock:
            if partner not in self.users:
                return
            if partner in self.chats or partner in self.connecting:
                return      # doppeltes CONNECT
            if partner in self.asked and self.nick < partner:
                return      # beide gleichzeitig: nur der groessere Nick verbindet sich
            self.connecting.add(partner)

        ip = self.users[partner][0]
        self.start_thread(self.connect_to, partner, ip, tcp_port)

    def connect_to(self, partner, ip, tcp_port):
        try:
            sock = socket.create_connection((ip, tcp_port), timeout=3)
            sock.settimeout(None)
            conn = LineConnection(sock)
            conn.send(build("HELLO", self.nick))
            self.chat_started(partner, conn)
        except OSError:
            pass            # A merkt das selbst und probiert es nochmal
        finally:
            self.connecting.discard(partner)

    # --- laufender Chat ---

    def chat_started(self, partner, conn):
        self.chats[partner] = conn
        print(f"* Chat mit {partner} gestartet")
        self.start_thread(self.listen_chat, partner, conn)

    def listen_chat(self, partner, conn):
        while True:
            try:
                msg = conn.read()
            except BadLine:
                continue
            except (LineTooLong, OSError):
                break
            if msg is None or msg[0] == "BYE":
                break
            if msg[0] == "MSG":
                print(f"{partner}: {msg[1]['text']}")

        conn.close()
        if self.chats.get(partner) is conn:
            del self.chats[partner]
            print(f"* Chat mit {partner} beendet")

    def send_msg(self, partner, text):
        if partner not in self.users:
            print(f"{partner} ist nicht online")
            return
        if partner not in self.chats and not self.open_chat(partner):
            return
        self.chats[partner].try_send(build("MSG", text))

    def end_chat(self, partner):
        conn = self.chats.pop(partner, None)
        if conn:
            conn.try_send("BYE")
            conn.close()
            print(f"* Chat mit {partner} beendet")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--nick", required=True)
    parser.add_argument("--server", default="127.0.0.1:5000", help="host:port")
    parser.add_argument("--ip", help="eigene IP, falls die automatische nicht passt")
    args = parser.parse_args()

    if not is_nick(args.nick):
        sys.exit("Nick: 1-20 Zeichen, nur A-Z a-z 0-9 _")
    host, port = args.server.rsplit(":", 1)

    try:
        peer = Peer(args.nick, (host, int(port)), args.ip)
        peer.register()
    except (OSError, RuntimeError, BadLine, TypeError) as e:
        sys.exit(f"Anmeldung fehlgeschlagen: {e}")
    print(HELP)

    try:
        for line in sys.stdin:
            line = line.strip()
            if line == "/quit":
                break
            try:
                run_command(peer, line)
            except ValueError:
                print("Nachricht zu lang")
    except KeyboardInterrupt:
        pass
    peer.quit()


def run_command(peer, line):
    words = line.split(" ", 2)
    cmd = words[0]

    if cmd == "/users":
        for nick, (ip, udp_port) in peer.users.items():
            status = "(Chat offen)" if nick in peer.chats else ""
            print(f"  {nick} {ip}:{udp_port} {status}")
    elif cmd == "/msg" and len(words) == 3:
        peer.send_msg(words[1], words[2])
    elif cmd == "/all" and len(words) >= 2:
        peer.server.try_send(build("BROADCAST", line[5:]))
    elif cmd == "/bye" and len(words) == 2:
        peer.end_chat(words[1])
    elif cmd:
        print(HELP)


if __name__ == "__main__":
    main()
