#!/usr/bin/env python3
"""
Group-Chat-Client / Peer (Abschnitte 6.2 bis 6.4 der Spezifikation).

Der Peer meldet sich beim Server an und kann direkt mit anderen Peers chatten.

Start:
    python3 peer.py --nick luca --server 100.64.0.1:5000 --ip 100.64.0.2

Befehle:
    /users               angemeldete Nutzer anzeigen
    /msg <nick> <text>   Nachricht an einen Nutzer (Verbindung wird bei Bedarf aufgebaut)
    /all <text>          Broadcast über den Server an alle
    /bye <nick>          Chat mit einem Nutzer beenden
    /quit                abmelden und beenden
    /help                diese Hilfe

So läuft ein Chat zwischen A und B ab (A will mit B chatten):
    1. A öffnet einen TCP-Port und schickt B per UDP ein CHAT_REQUEST mit diesem Port.
    2. B verbindet sich per TCP zu A und schickt HELLO.
    3. Danach schicken sich beide MSG-Nachrichten, bis einer BYE sendet.
"""

import argparse
import socket
import sys
import threading
import time
from dataclasses import dataclass, field

from protocol import (
    PROTOCOL_VERSION, MAX_DATAGRAM_SIZE, REGISTER_TIMEOUT, HELLO_TIMEOUT,
    CONNECTION_DEAD_AFTER, CHAT_REQUEST_RETRY_AFTER, CHAT_REQUEST_MAX_TRIES,
    MessageConnection, ProtocolError, check_message, from_bytes, to_bytes,
    is_valid_nick, is_valid_user,
)

# Nachrichten, die vom Server kommen dürfen
MESSAGES_FROM_SERVER = {"REGISTER_OK", "USER_JOINED", "USER_LEFT", "BROADCAST_MSG",
                        "PING", "PONG", "ERROR"}

# Nachrichten, die von einem Chat-Partner kommen dürfen
MESSAGES_FROM_PEER = {"HELLO", "MSG", "BYE", "PING", "PONG", "ERROR"}


# ---------------------------------------------------------------------------
# Ein Chat mit einem Partner
# ---------------------------------------------------------------------------

# Die drei Zustände, die ein Chat haben kann:
REQUEST_SENT = "Anfrage gesendet"     # wir sind A: CHAT_REQUEST raus, warten auf HELLO
CONNECTING = "verbinde"               # wir sind B: Anfrage bekommen, bauen TCP auf
CONNECTED = "verbunden"               # Chat läuft


@dataclass
class Chat:
    partner: str
    state: str
    connection: MessageConnection = None
    # Nachrichten, die geschrieben wurden, bevor die Verbindung stand
    waiting_messages: list = field(default_factory=list)
    # wird gesetzt, wenn wir unsere eigene Anfrage abbrechen sollen
    request_cancelled: threading.Event = field(default_factory=threading.Event)


def show(text):
    print(text, flush=True)


class Peer:

    def __init__(self, nick, server_address, own_ip=None, udp_port=0, output=show):
        self.nick = nick
        self.server_address = server_address
        self.own_ip = own_ip
        self.udp_port = udp_port
        self.show = output

        self.users = {}         # nick -> (ip, udp_port), kommt vom Server
        self.chats = {}         # nick -> Chat
        self.lock = threading.Lock()

        self.server = None      # MessageConnection zum Server
        self.udp_socket = None
        self.running = True

    # =======================================================================
    # Start und Ende
    # =======================================================================

    def start(self):
        """Anmelden und die Hintergrund-Threads starten."""
        self.open_udp_socket()
        self.register_at_server()

        self.run_in_background(self.read_server_messages)
        self.run_in_background(self.read_udp_messages)
        self.run_in_background(self.send_pings_forever)

    def quit(self):
        for partner in list(self.chats):
            self.end_chat(partner)

        self.running = False
        try:
            self.server.send({"type": "UNREGISTER"})
        except OSError:
            pass
        self.server.close()
        self.udp_socket.close()

    @staticmethod
    def run_in_background(function, *args):
        threading.Thread(target=function, args=args, daemon=True).start()

    # =======================================================================
    # Client <-> Server
    # =======================================================================

    def open_udp_socket(self):
        self.udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp_socket.bind(("0.0.0.0", self.udp_port))
        self.udp_port = self.udp_socket.getsockname()[1]   # falls Port 0 = "irgendeiner"

    def register_at_server(self):
        sock = socket.create_connection(self.server_address, timeout=REGISTER_TIMEOUT)
        self.server = MessageConnection(sock)

        if not self.own_ip:
            # Die eigene Adresse, über die wir den Server erreichen
            self.own_ip = sock.getsockname()[0]

        self.server.send({
            "type": "REGISTER",
            "version": PROTOCOL_VERSION,
            "nick": self.nick,
            "ip": self.own_ip,
            "udpPort": self.udp_port,
        })

        answer = self.wait_for_register_answer()
        for user in answer["users"]:
            if is_valid_user(user) and user["nick"] != self.nick:
                self.users[user["nick"]] = (user["ip"], user["udpPort"])

        online = ", ".join(sorted(self.users)) or "niemand sonst"
        self.show(f"Angemeldet als {self.nick} ({self.own_ip}, UDP {self.udp_port}). Online: {online}")

    def wait_for_register_answer(self):
        try:
            answer = self.server.receive(timeout=REGISTER_TIMEOUT)
        except socket.timeout:
            self.server.close()
            raise RuntimeError("Server antwortet nicht auf REGISTER")

        if answer is None:
            raise RuntimeError("Server hat die Verbindung geschlossen")

        if answer["type"] == "ERROR":
            self.server.close()
            raise RuntimeError(f"Anmeldung abgelehnt: {answer['code']} {answer.get('message', '')}")

        check_message(answer, allowed_types={"REGISTER_OK"})
        return answer

    def read_server_messages(self):
        """Läuft im Hintergrund und bearbeitet alles, was vom Server kommt."""
        while self.running:
            try:
                message = self.server.receive(timeout=CONNECTION_DEAD_AFTER)
                if message is None:
                    break
                message_type = check_message(message, MESSAGES_FROM_SERVER)

            except socket.timeout:
                self.show(f"*** Server: {CONNECTION_DEAD_AFTER} s nichts gehört, Verbindung verloren")
                break
            except ProtocolError as error:
                if error.code == "LINE_TOO_LONG":
                    break
                continue    # kaputte oder unbekannte Nachricht vom Server: ignorieren
            except OSError:
                break

            self.handle_server_message(message_type, message)

        if self.running and not self.server.is_closed:
            self.show("*** Verbindung zum Server beendet")
        self.server.close()

    def handle_server_message(self, message_type, message):
        if message_type == "USER_JOINED":
            self.user_joined(message)

        elif message_type == "USER_LEFT":
            self.user_left(message["nick"])

        elif message_type == "BROADCAST_MSG":
            self.show(f"[an alle] {message['from']}: {message['text']}")

        elif message_type == "PING":
            self.server.send({"type": "PONG"})

        elif message_type == "ERROR":
            self.show(f"*** Fehler vom Server: {message['code']} {message.get('message', '')}")

    def user_joined(self, message):
        if not is_valid_user(message) or message["nick"] == self.nick:
            return
        with self.lock:
            self.users[message["nick"]] = (message["ip"], message["udpPort"])
        self.show(f"*** {message['nick']} ist jetzt online")

    def user_left(self, nick):
        with self.lock:
            was_known = self.users.pop(nick, None) is not None
            chat = self.chats.get(nick)

        if was_known:
            self.show(f"*** {nick} ist offline")
        if chat and chat.connection:
            chat.connection.close()

    def broadcast(self, text):
        self.server.send({"type": "BROADCAST", "text": text})

    # =======================================================================
    # Wir sind A: einen Chat anfragen (UDP) und auf HELLO warten (TCP)
    # =======================================================================

    def send_chat_message(self, partner, text):
        """Schickt eine Nachricht. Gibt es noch keinen Chat, wird er erst aufgebaut."""
        with self.lock:
            chat = self.chats.get(partner)

            if chat is None:
                chat = Chat(partner, state=REQUEST_SENT)
                self.chats[partner] = chat
                self.run_in_background(self.request_chat, chat)

            if chat.state != CONNECTED:
                chat.waiting_messages.append(text)   # wird nach dem Aufbau gesendet
                return

        self.send_to_partner(chat, {"type": "MSG", "text": text})

    def request_chat(self, chat):
        """Schickt CHAT_REQUEST bis zu 3-mal und wartet jeweils 2 s auf HELLO."""
        if chat.partner not in self.users:
            self.show(f"*** {chat.partner} ist nicht angemeldet")
            self.forget_chat(chat)
            return

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("0.0.0.0", 0))           # das Betriebssystem wählt einen freien Port
        listener.listen()
        my_tcp_port = listener.getsockname()[1]

        try:
            for attempt in range(CHAT_REQUEST_MAX_TRIES):
                self.send_chat_request(chat.partner, my_tcp_port)

                connection = self.wait_for_hello(listener, chat)

                if chat.request_cancelled.is_set():
                    # Der Partner hat den kleineren Nick und baut die Verbindung auf
                    if connection is not None:
                        connection.close()
                    return

                if connection is not None:
                    self.chat_connected(chat, connection)
                    return

            self.show(f"*** {chat.partner} antwortet nicht "
                      f"({CHAT_REQUEST_MAX_TRIES} Versuche), Chat nicht aufgebaut")
            self.forget_chat(chat)
        finally:
            listener.close()

    def send_chat_request(self, partner, my_tcp_port):
        ip, udp_port = self.users[partner]
        request = {"type": "CHAT_REQUEST", "version": PROTOCOL_VERSION,
                   "nick": self.nick, "tcpPort": my_tcp_port}
        try:
            self.udp_socket.sendto(to_bytes(request), (ip, udp_port))
        except OSError as error:
            self.show(f"*** UDP an {partner} fehlgeschlagen: {error}")

    def wait_for_hello(self, listener, chat):
        """Wartet bis zu 2 s auf eine Verbindung mit gültigem HELLO."""
        listener.settimeout(0.2)    # kurz, damit wir regelmäßig auf Abbruch prüfen
        deadline = time.monotonic() + CHAT_REQUEST_RETRY_AFTER

        while time.monotonic() < deadline and not chat.request_cancelled.is_set():
            try:
                sock, _ = listener.accept()
            except socket.timeout:
                continue

            connection = MessageConnection(sock)
            if self.received_valid_hello(connection, chat.partner):
                return connection

        return None

    def received_valid_hello(self, connection, expected_partner):
        """Die erste Nachricht muss HELLO vom erwarteten Partner sein."""
        try:
            try:
                message = connection.receive(timeout=HELLO_TIMEOUT)
            except socket.timeout:
                raise ProtocolError("TIMEOUT", f"kein HELLO innerhalb von {HELLO_TIMEOUT} s")

            if message is None:
                connection.close()
                return False

            if message["type"] in MESSAGES_FROM_PEER and message["type"] != "HELLO":
                raise ProtocolError("NO_HELLO", "zuerst HELLO senden")

            check_message(message, allowed_types={"HELLO"})

            if message["nick"] != expected_partner:
                raise ProtocolError("UNEXPECTED_NICK", f"erwartet {expected_partner}, nicht {message['nick']}")

            return True

        except ProtocolError as error:
            connection.send_error_and_close(error)
        except OSError:
            connection.close()
        return False

    # =======================================================================
    # Wir sind B: CHAT_REQUEST empfangen (UDP) und zu A verbinden (TCP)
    # =======================================================================

    def read_udp_messages(self):
        """Läuft im Hintergrund. Ungültige Pakete werden still verworfen."""
        while self.running:
            try:
                data, (sender_ip, _) = self.udp_socket.recvfrom(65535)
            except OSError:
                break

            if len(data) > MAX_DATAGRAM_SIZE:
                continue
            try:
                request = from_bytes(data.rstrip(b"\r\n"))
                check_message(request, allowed_types={"CHAT_REQUEST"})
            except ProtocolError:
                continue
            if request["version"] != PROTOCOL_VERSION or not is_valid_nick(request["nick"]):
                continue

            self.chat_request_received(request["nick"], sender_ip, request["tcpPort"])

    def chat_request_received(self, partner, ip, tcp_port):
        with self.lock:
            if partner == self.nick:
                return

            chat = self.chats.get(partner)

            if chat is None:
                chat = Chat(partner, state=CONNECTING)
                self.chats[partner] = chat

            elif chat.state in (CONNECTING, CONNECTED):
                return      # doppeltes CHAT_REQUEST: ignorieren

            elif chat.state == REQUEST_SENT:
                # Beide haben gleichzeitig angefragt.
                # Es bleibt nur die Anfrage des alphabetisch kleineren Nicks.
                if self.nick < partner:
                    return  # unsere Anfrage gewinnt, wir warten weiter auf HELLO
                chat.request_cancelled.set()
                chat.state = CONNECTING

        self.run_in_background(self.connect_to_partner, chat, ip, tcp_port)

    def connect_to_partner(self, chat, ip, tcp_port):
        try:
            sock = socket.create_connection((ip, tcp_port), timeout=5)
            connection = MessageConnection(sock)
            connection.send({"type": "HELLO", "nick": self.nick})
        except OSError as error:
            self.show(f"*** Verbindung zu {chat.partner} ({ip}:{tcp_port}) fehlgeschlagen: {error}")
            self.forget_chat(chat)
            return

        self.chat_connected(chat, connection)

    # =======================================================================
    # Chat Peer <-> Peer (gilt für A und B gleich)
    # =======================================================================

    def chat_connected(self, chat, connection):
        with self.lock:
            chat.connection = connection
            chat.state = CONNECTED
            waiting = chat.waiting_messages
            chat.waiting_messages = []

        self.show(f"*** Chat mit {chat.partner} verbunden")
        self.run_in_background(self.read_chat_messages, chat)

        for text in waiting:
            self.send_to_partner(chat, {"type": "MSG", "text": text})

    def read_chat_messages(self, chat):
        """Läuft im Hintergrund, solange der Chat besteht."""
        connection = chat.connection
        try:
            while True:
                try:
                    message = connection.receive(timeout=CONNECTION_DEAD_AFTER)
                except socket.timeout:
                    self.show(f"*** {chat.partner}: {CONNECTION_DEAD_AFTER} s nichts gehört, Chat beendet")
                    break

                if message is None:
                    if not connection.is_closed:
                        self.show(f"*** Chat mit {chat.partner} beendet")
                    break

                if not self.handle_chat_message(chat, message):
                    break

        except ProtocolError as error:
            self.show(f"*** {chat.partner} hat Ungültiges gesendet ({error.code}), Chat beendet")
            connection.send_error_and_close(error)
        except OSError:
            pass
        finally:
            connection.close()
            self.forget_chat(chat)

    def handle_chat_message(self, chat, message):
        """Bearbeitet eine Nachricht. Gibt False zurück, wenn der Chat zu Ende ist."""
        message_type = check_message(message, MESSAGES_FROM_PEER)

        if message_type == "MSG":
            self.show(f"{chat.partner}: {message['text']}")

        elif message_type == "BYE":
            self.show(f"*** {chat.partner} hat den Chat beendet")
            return False

        elif message_type == "PING":
            chat.connection.send({"type": "PONG"})

        elif message_type == "ERROR":
            self.show(f"*** Fehler von {chat.partner}: {message['code']} {message.get('message', '')}")
            return False

        elif message_type == "HELLO":
            raise ProtocolError("INVALID_MESSAGE", "HELLO wurde schon gesendet")

        return True

    def send_to_partner(self, chat, message):
        try:
            chat.connection.send(message)
        except OSError:
            self.show(f"*** Senden an {chat.partner} fehlgeschlagen")

    def end_chat(self, partner):
        with self.lock:
            chat = self.chats.pop(partner, None)

        if chat is None or chat.state != CONNECTED:
            if chat is not None:
                chat.request_cancelled.set()    # laufende Anfrage abbrechen
            self.show(f"*** kein Chat mit {partner}")
            return

        self.send_to_partner(chat, {"type": "BYE"})
        chat.connection.close()
        self.show(f"*** Chat mit {partner} beendet")

    def forget_chat(self, chat):
        with self.lock:
            if self.chats.get(chat.partner) is chat:
                del self.chats[chat.partner]

    # =======================================================================
    # Keep-alive
    # =======================================================================

    def send_pings_forever(self):
        """PING an Server und Chat-Partner, wenn wir 30 s nichts gesendet haben."""
        while self.running:
            time.sleep(5)

            with self.lock:
                connections = [self.server]
                connections += [chat.connection for chat in self.chats.values() if chat.state == CONNECTED]

            for connection in connections:
                if not connection.is_closed and connection.ping_due():
                    try:
                        connection.send({"type": "PING"})
                    except OSError:
                        pass


# ---------------------------------------------------------------------------
# Kommandozeile
# ---------------------------------------------------------------------------

def show_users(peer):
    if not peer.users:
        print("  niemand sonst online")
    for nick, (ip, udp_port) in sorted(peer.users.items()):
        chat = peer.chats.get(nick)
        status = f"  [{chat.state}]" if chat else ""
        print(f"  {nick:20} {ip}:{udp_port}{status}")


def run_command(peer, line):
    """Führt eine Eingabezeile aus. Gibt False zurück, wenn das Programm enden soll."""
    command, _, rest = line.partition(" ")

    if command == "/quit":
        return False

    elif command == "/users":
        show_users(peer)

    elif command == "/msg":
        partner, _, text = rest.partition(" ")
        if partner and text:
            peer.send_chat_message(partner, text)
        else:
            print("Benutzung: /msg <nick> <text>")

    elif command == "/all":
        if rest:
            peer.broadcast(rest)

    elif command == "/bye":
        peer.end_chat(rest.strip())

    elif command == "/help":
        print(__doc__)

    elif line.strip():
        print("Unbekannter Befehl. /help zeigt alle Befehle.")

    return True


def main():
    parser = argparse.ArgumentParser(description="Group-Chat-Client/Peer")
    parser.add_argument("--nick", required=True, help="eigener Nickname")
    parser.add_argument("--server", default="127.0.0.1:5000", help="Server als host:port")
    parser.add_argument("--ip", help="eigene IP für andere Peers (Standard: automatisch)")
    parser.add_argument("--udp-port", type=int, default=0, help="eigener UDP-Port (Standard: frei)")
    args = parser.parse_args()

    if not is_valid_nick(args.nick):
        sys.exit("Nickname: 1-20 Zeichen aus A-Z a-z 0-9 _ -")

    server_host, _, server_port = args.server.rpartition(":")
    peer = Peer(args.nick, (server_host, int(server_port)), args.ip, args.udp_port)

    try:
        peer.start()
    except (OSError, RuntimeError, ProtocolError) as error:
        sys.exit(f"Anmeldung fehlgeschlagen: {error}")

    print("Befehle: /users  /msg <nick> <text>  /all <text>  /bye <nick>  /quit  /help")

    try:
        for line in sys.stdin:
            try:
                if not run_command(peer, line.rstrip("\n")):
                    break
            except ValueError as error:          # z. B. Nachricht zu lang
                print(f"*** {error}")
            except OSError as error:
                print(f"*** Verbindungsfehler: {error}")
    except KeyboardInterrupt:
        pass

    peer.quit()
    print("Abgemeldet.")


if __name__ == "__main__":
    main()
