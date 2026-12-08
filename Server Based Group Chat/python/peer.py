#!/usr/bin/env python3
"""Group-Chat-Peer (Protokoll.md).  Start: python3 peer.py --nick luca --server 100.64.0.1:5000

Befehle: /users  /msg <nick> <text>  /all <text>  /bye <nick>  /quit

Chat-Aufbau (A will mit B chatten): A öffnet einen TCP-Port und schickt per UDP
"CONNECT <A> <port>"; B verbindet sich dorthin und schickt "HELLO <B>"; danach MSG/BYE.
"""
import argparse
import os
import socket
import sys
import threading
import time

from protocol import BadLine, LineConnection, LineTooLong, build, is_nick, parse

REQUESTED, CONNECTING, CONNECTED = "angefragt", "verbinde", "verbunden"


class Chat:
    def __init__(self, partner, state):
        self.partner, self.state, self.conn = partner, state, None
        self.queue = []                      # Nachrichten vor dem Verbindungsaufbau
        self.cancelled = threading.Event()   # eigene Anfrage abbrechen


class Peer:
    def __init__(self, nick, server, own_ip=None):
        self.nick, self.users, self.chats = nick, {}, {}  # users: nick -> (ip, udp_port)
        self.lock, self.running, self.bye = threading.Lock(), True, threading.Event()
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("0.0.0.0", 0))
        sock = socket.create_connection(server, timeout=10)
        self.server = LineConnection(sock)
        self.ip = own_ip or sock.getsockname()[0]

    def bg(self, target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    # ---------------- Server ----------------

    def register(self):
        self.server.send(build("REGISTER", self.nick, self.ip, self.udp.getsockname()[1]))
        reply = self.server.read(timeout=10)
        if reply is None or reply[0] != "USERLIST":
            raise RuntimeError(f"Anmeldung abgelehnt: {reply[1] if reply else 'Verbindung zu'}")
        for _ in range(reply[1]["count"]):
            try:
                kind, f = self.server.read(timeout=10) or ("", {})
            except BadLine:
                continue
            if kind == "USER":
                self.users[f["nick"]] = (f["ip"], f["port"])
        print(f"Angemeldet als {self.nick}. Online: {', '.join(self.users) or 'niemand sonst'}")
        self.bg(self.server_loop)
        self.bg(self.udp_loop)

    def server_loop(self):
        while True:
            try:
                msg = self.server.read()
            except BadLine:
                continue  # unbekannt / kaputt: ignorieren
            except (LineTooLong, OSError):
                break
            if msg is None or msg[0] == "BYE":
                break
            kind, f = msg
            if kind == "JOINED":
                with self.lock:
                    self.users[f["nick"]] = (f["ip"], f["port"])
                print(f"*** {f['nick']} ist online")
            elif kind == "LEFT" and self.users.pop(f["nick"], None):
                print(f"*** {f['nick']} ist offline")
                self.end_chat(f["nick"], quiet=True)
            elif kind == "BROADCASTFROM":
                print(f"[an alle] {f['nick']}: {f['text']}")
            elif kind == "ERROR":
                print(f"*** Server-Fehler {f['code']}: {f['text']}")
        self.bye.set()
        if self.running:  # Server weg, ohne dass wir /quit getippt haben
            print("*** Verbindung zum Server verloren, beende")
            os._exit(1)

    def quit(self):
        for partner in list(self.chats):
            self.end_chat(partner, quiet=True)
        self.running = False
        self.server.try_send("UNREGISTER")
        self.bye.wait(2)  # Server bestätigt mit BYE
        self.server.close()

    # ---------------- Wir sind A: CONNECT senden, auf HELLO warten ----------------

    def send_msg(self, partner, text):
        with self.lock:
            if partner not in self.users:
                return print(f"*** {partner} ist nicht angemeldet")
            chat = self.chats.get(partner)
            if chat is None:
                chat = self.chats[partner] = Chat(partner, REQUESTED)
                self.bg(self.request, chat)
            if chat.state != CONNECTED:
                return chat.queue.append(text)
        chat.conn.try_send(build("MSG", text))

    def request(self, chat):
        listener = socket.create_server(("0.0.0.0", 0))
        listener.settimeout(0.2)
        connect = build("CONNECT", self.nick, listener.getsockname()[1]).encode()
        for _ in range(3):  # höchstens 3 Versuche im Abstand von 1 s
            self.udp.sendto(connect, self.users.get(chat.partner, ("0.0.0.0", 9)))
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not chat.cancelled.is_set():
                try:
                    conn = LineConnection(listener.accept()[0])
                except socket.timeout:
                    continue
                if self.hello_ok(conn, chat.partner):
                    listener.close()
                    return self.connected(chat, conn)
            if chat.cancelled.is_set():
                return listener.close()
        listener.close()
        print(f"*** {chat.partner} antwortet nicht, Chat nicht aufgebaut")
        self.forget(chat)

    def hello_ok(self, conn, partner):
        """Erste Zeile muss innerhalb von 5 s "HELLO <partner>" sein, sonst schließen."""
        try:
            if conn.read(timeout=5) == ("HELLO", {"nick": partner}):
                conn.sock.settimeout(None)
                return True
        except (BadLine, LineTooLong, OSError):
            pass
        conn.close()
        return False

    # ---------------- Wir sind B: CONNECT empfangen, zu A verbinden ----------------

    def udp_loop(self):
        while self.running:
            try:
                kind, f = parse(self.udp.recv(2048).decode("utf-8").rstrip("\r\n"))
            except (BadLine, UnicodeDecodeError, OSError):
                continue  # ungültige Datagramme still verwerfen
            if kind != "CONNECT":
                continue
            with self.lock:
                if f["nick"] not in self.users:
                    continue
                chat = self.chats.get(f["nick"])
                if chat is None:
                    chat = self.chats[f["nick"]] = Chat(f["nick"], CONNECTING)
                elif chat.state != REQUESTED or self.nick < f["nick"]:
                    continue  # Duplikat / Session besteht / gleichzeitig: kleinerer Nick wartet
                chat.cancelled.set()
                chat.state = CONNECTING
                ip = self.users[f["nick"]][0]  # IP aus der Nutzerliste
            self.bg(self.connect_to, chat, ip, f["port"])

    def connect_to(self, chat, ip, port):
        try:
            conn = LineConnection(socket.create_connection((ip, port), timeout=3))
            conn.sock.settimeout(None)
            conn.send(build("HELLO", self.nick))
        except OSError:
            return self.forget(chat)  # A merkt das an seinen Wiederholungen
        self.connected(chat, conn)

    # ---------------- Chat (A und B gleich) ----------------

    def connected(self, chat, conn):
        with self.lock:
            if self.chats.get(chat.partner) is not chat:
                return conn.close()
            chat.conn, chat.state, queue, chat.queue = conn, CONNECTED, chat.queue, []
        print(f"*** Chat mit {chat.partner} verbunden")
        self.bg(self.chat_loop, chat)
        if queue:
            time.sleep(0.2)  # HELLO und erste MSG nicht im selben TCP-Segment
        for text in queue:
            conn.try_send(build("MSG", text))

    def chat_loop(self, chat):
        try:
            while True:
                try:
                    msg = chat.conn.read()
                except BadLine:
                    continue  # unbekannt / kaputt: ignorieren
                if msg is None or msg[0] == "BYE":
                    break
                if msg[0] == "MSG":
                    print(f"{chat.partner}: {msg[1]['text']}")
        except (LineTooLong, OSError):
            pass
        chat.conn.close()
        if self.forget(chat):
            print(f"*** Chat mit {chat.partner} beendet")

    def end_chat(self, partner, quiet=False):
        with self.lock:
            chat = self.chats.pop(partner, None)
        if chat and chat.state == CONNECTED:
            chat.conn.try_send("BYE")
            chat.conn.close()
            print(f"*** Chat mit {partner} beendet")
        else:
            if chat:
                chat.cancelled.set()
            if not quiet:
                print(f"*** kein Chat mit {partner}")

    def forget(self, chat):
        with self.lock:
            if self.chats.get(chat.partner) is chat:
                return self.chats.pop(chat.partner)


def main():
    parser = argparse.ArgumentParser(description="Group-Chat-Peer")
    parser.add_argument("--nick", required=True)
    parser.add_argument("--server", default="127.0.0.1:5000", help="host:port")
    parser.add_argument("--ip", help="eigene IP für andere Peers (Standard: automatisch)")
    args = parser.parse_args()
    if not is_nick(args.nick):
        sys.exit("Nickname: 1-20 Zeichen aus A-Z a-z 0-9 _")
    host, _, port = args.server.rpartition(":")
    try:
        peer = Peer(args.nick, (host, int(port)), args.ip)
        peer.register()
    except (OSError, RuntimeError, BadLine) as error:
        sys.exit(f"Anmeldung fehlgeschlagen: {error}")

    try:
        for line in sys.stdin:
            cmd, _, rest = line.strip().partition(" ")
            target, _, text = rest.partition(" ")
            if cmd == "/quit":
                break
            elif cmd in ("/msg", "/all") and len(rest.encode()) > 1000:
                print("*** Nachricht zu lang")
            elif cmd == "/users":
                for n, (ip, p) in sorted(peer.users.items()):
                    print(f"  {n:20} {ip}:{p}  {getattr(peer.chats.get(n), 'state', '')}")
            elif cmd == "/msg" and text:
                peer.send_msg(target, text)
            elif cmd == "/all" and rest:
                peer.server.send(build("BROADCAST", rest))
            elif cmd == "/bye" and rest:
                peer.end_chat(rest)
            elif cmd:
                print(__doc__)
    except KeyboardInterrupt:
        pass
    peer.quit()
    print("Abgemeldet.")


if __name__ == "__main__":
    main()
