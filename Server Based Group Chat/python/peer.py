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
        self.partner = partner
        self.state = state                   # REQUESTED, CONNECTING oder CONNECTED
        self.conn = None                     # LineConnection, sobald verbunden
        self.queue = []                      # Nachrichten vor dem Verbindungsaufbau
        self.cancelled = threading.Event()   # eigene Anfrage abbrechen


class Peer:
    def __init__(self, nick, server, own_ip=None):
        self.nick = nick
        self.users = {}                  # nick -> (ip, udp_port), kommt vom Server
        self.chats = {}                  # nick -> Chat
        self.lock = threading.Lock()
        self.running = True
        self.bye = threading.Event()     # Server hat unser UNREGISTER bestätigt
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("0.0.0.0", 0))
        sock = socket.create_connection(server, timeout=10)
        self.server = LineConnection(sock)
        self.ip = own_ip or sock.getsockname()[0]

    def bg(self, target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    # ---------------- Server ----------------

    def register(self):
        # 1. REGISTER <nick> <ip> <udpport> senden
        udp_port = self.udp.getsockname()[1]
        self.server.send(build("REGISTER", self.nick, self.ip, udp_port))

        # 2. Antwort muss USERLIST <n> sein (sonst z. B. ERROR 409 nick in use)
        reply = self.server.read(timeout=10)
        if reply is None:
            raise RuntimeError("Server hat die Verbindung geschlossen")
        kind, fields = reply
        if kind != "USERLIST":
            raise RuntimeError(f"Server antwortet {kind} {fields}")

        # 3. Danach kommen genau n Zeilen USER <nick> <ip> <udpport>
        for _ in range(fields["count"]):
            try:
                reply = self.server.read(timeout=10)
            except BadLine:
                continue                       # kaputte Zeile überspringen
            if reply is None:
                raise RuntimeError("Server hat die Verbindung geschlossen")
            kind, user = reply
            if kind == "USER":
                self.users[user["nick"]] = (user["ip"], user["port"])
        print(f"Angemeldet als {self.nick}. Online: {', '.join(self.users) or 'niemand sonst'}")
        self.bg(self.server_loop)
        self.bg(self.udp_loop)

    def server_loop(self):
        """Läuft im Hintergrund: JOINED, LEFT, BROADCASTFROM, ERROR, BYE vom Server."""
        while True:
            try:
                message = self.server.read()
            except BadLine:
                continue                       # unbekannt / kaputt: ignorieren
            except (LineTooLong, OSError):
                break
            if message is None:                # Server hat die Verbindung geschlossen
                break

            kind, fields = message
            if kind == "BYE":                  # Bestätigung unseres UNREGISTER
                break
            elif kind == "JOINED":
                with self.lock:
                    self.users[fields["nick"]] = (fields["ip"], fields["port"])
                print(f"*** {fields['nick']} ist online")
            elif kind == "LEFT":
                self.user_left(fields["nick"])
            elif kind == "BROADCASTFROM":
                print(f"[an alle] {fields['nick']}: {fields['text']}")
            elif kind == "ERROR":
                print(f"*** Server-Fehler {fields['code']}: {fields['text']}")

        self.bye.set()
        if self.running:  # Server weg, ohne dass wir /quit getippt haben
            print("*** Verbindung zum Server verloren, beende")
            os._exit(1)

    def user_left(self, nick):
        with self.lock:
            if nick not in self.users:         # unbekannter Nick: ignorieren
                return
            del self.users[nick]
        print(f"*** {nick} ist offline")
        self.end_chat(nick, quiet=True)        # laufenden Chat mit ihm schließen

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
                print(f"*** {partner} ist nicht angemeldet")
                return
            chat = self.chats.get(partner)
            if chat is None:                   # noch kein Chat: Anfrage starten
                chat = Chat(partner, REQUESTED)
                self.chats[partner] = chat
                self.bg(self.request, chat)
            if chat.state != CONNECTED:        # später senden, wenn verbunden
                chat.queue.append(text)
                return
        chat.conn.try_send(build("MSG", text))

    def request(self, chat):
        listener = socket.create_server(("0.0.0.0", 0))
        listener.settimeout(0.2)
        connect = build("CONNECT", self.nick, listener.getsockname()[1]).encode()
        for attempt in range(3):  # höchstens 3 Versuche im Abstand von 1 s
            address = self.users.get(chat.partner)
            if address is None:      # Partner hat sich inzwischen abgemeldet
                break
            self.udp.sendto(connect, address)
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and not chat.cancelled.is_set():
                try:
                    conn = LineConnection(listener.accept()[0])
                except socket.timeout:
                    continue
                if self.hello_ok(conn, chat.partner):
                    listener.close()
                    self.connected(chat, conn)
                    return
            if chat.cancelled.is_set():    # Partner verbindet sich selbst / /bye
                listener.close()
                return
        listener.close()
        print(f"*** {chat.partner} antwortet nicht, Chat nicht aufgebaut")
        self.forget(chat)

    def hello_ok(self, conn, partner):
        """Erste Zeile muss innerhalb von 5 s "HELLO <partner>" sein, sonst schließen."""
        try:
            message = conn.read(timeout=5)
            if message is not None:
                kind, fields = message
                if kind == "HELLO" and fields["nick"] == partner:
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
                data = self.udp.recv(2048)
                kind, fields = parse(data.decode("utf-8").rstrip("\r\n"))
            except (BadLine, UnicodeDecodeError, OSError):
                continue                       # ungültige Datagramme still verwerfen
            if kind == "CONNECT":
                self.on_connect(fields["nick"], fields["port"])

    def on_connect(self, partner, tcp_port):
        with self.lock:
            if partner not in self.users:      # unbekannter Absender: ignorieren
                return
            chat = self.chats.get(partner)

            if chat is None:
                chat = Chat(partner, CONNECTING)
                self.chats[partner] = chat
            elif chat.state != REQUESTED:
                return                         # Duplikat oder Session besteht schon
            elif self.nick < partner:
                return                         # beide fragen gleichzeitig: der kleinere Nick wartet
            else:
                chat.cancelled.set()           # wir sind größer: eigene Anfrage abbrechen
                chat.state = CONNECTING

            ip = self.users[partner][0]        # IP von A aus der Nutzerliste
        self.bg(self.connect_to, chat, ip, tcp_port)

    def connect_to(self, chat, ip, port):
        try:
            conn = LineConnection(socket.create_connection((ip, port), timeout=3))
            conn.sock.settimeout(None)
            conn.send(build("HELLO", self.nick))
        except OSError:
            self.forget(chat)          # A merkt das an seinen Wiederholungen
            return
        self.connected(chat, conn)

    # ---------------- Chat (A und B gleich) ----------------

    def connected(self, chat, conn):
        with self.lock:
            if self.chats.get(chat.partner) is not chat:   # inzwischen abgebrochen
                conn.close()
                return
            chat.conn = conn
            chat.state = CONNECTED
            queue = chat.queue
            chat.queue = []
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
                    message = chat.conn.read()
                except BadLine:
                    continue                   # unbekannt / kaputt: ignorieren
                if message is None:            # Verbindung abgebrochen
                    break
                kind, fields = message
                if kind == "BYE":
                    break
                if kind == "MSG":
                    print(f"{chat.partner}: {fields['text']}")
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
                del self.chats[chat.partner]
                return True
        return False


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
                for nick, (ip, port) in sorted(peer.users.items()):
                    chat = peer.chats.get(nick)
                    state = chat.state if chat else ""
                    print(f"  {nick:20} {ip}:{port}  {state}")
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
