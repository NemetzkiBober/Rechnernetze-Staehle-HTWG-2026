#!/usr/bin/env python3
"""
Group-Chat-Server (Abschnitt 6.2 der Spezifikation).

Der Server merkt sich alle angemeldeten Nutzer, schickt neuen Nutzern die
Liste der anderen, meldet Zu- und Abgänge und leitet Broadcasts weiter.

Start:
    python3 server.py --port 5000
"""

import argparse
import socket
import threading
import time
from dataclasses import dataclass

from protocol import (
    PROTOCOL_VERSION, REGISTER_TIMEOUT, CONNECTION_DEAD_AFTER,
    MessageConnection, ProtocolError, check_message, is_valid_nick,
)

# Nachrichten, die ein Client an den Server schicken darf
MESSAGES_FROM_CLIENT = {"REGISTER", "BROADCAST", "UNREGISTER", "PING", "PONG"}


@dataclass
class User:
    nick: str
    ip: str
    udp_port: int
    connection: MessageConnection

    def as_dict(self):
        """So steht der Nutzer in REGISTER_OK und USER_JOINED."""
        return {"nick": self.nick, "ip": self.ip, "udpPort": self.udp_port}


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


class ChatServer:

    def __init__(self):
        self.users = {}                    # nick -> User
        self.users_lock = threading.Lock() # jeder Client hat einen eigenen Thread

    # =======================================================================
    # Ablauf für einen Client
    # =======================================================================

    def handle_client(self, sock, address):
        """Läuft in einem eigenen Thread, solange der Client verbunden ist."""
        connection = MessageConnection(sock)
        user = None

        try:
            user = self.register(connection)
            if user is not None:
                self.serve(user)

        except ProtocolError as error:
            name = user.nick if user else f"{address[0]}:{address[1]}"
            log(f"! {name}: sende ERROR {error.code} ({error.text})")
            connection.send_error_and_close(error)

        except (OSError, ValueError) as error:
            log(f"! Verbindungsfehler: {error}")

        finally:
            connection.close()
            if user is not None:
                self.remove_user(user)

    # -----------------------------------------------------------------------
    # Schritt 1 und 2: Anmelden
    # -----------------------------------------------------------------------

    def register(self, connection):
        """Wartet auf REGISTER und meldet den Nutzer an.

        Gibt den neuen User zurück, oder None, wenn der Client einfach wieder geht.
        """
        try:
            message = connection.receive(timeout=REGISTER_TIMEOUT)
        except socket.timeout:
            raise ProtocolError("TIMEOUT", f"kein REGISTER innerhalb von {REGISTER_TIMEOUT} s")

        if message is None:
            return None

        # Eine bekannte Nachricht, aber nicht REGISTER -> noch nicht angemeldet
        if message["type"] in MESSAGES_FROM_CLIENT and message["type"] != "REGISTER":
            raise ProtocolError("NOT_REGISTERED", "zuerst REGISTER senden")

        check_message(message, allowed_types={"REGISTER"})

        if message["version"] != PROTOCOL_VERSION:
            raise ProtocolError("BAD_VERSION", f"Server kann nur Version {PROTOCOL_VERSION}")

        if not is_valid_nick(message["nick"]):
            raise ProtocolError("INVALID_NICK", "1-20 Zeichen aus A-Z a-z 0-9 _ -")

        new_user = User(message["nick"], message["ip"], message["udpPort"], connection)
        self.add_user(new_user)
        return new_user

    def add_user(self, new_user):
        # Alles unter dem Lock, damit der neue Nutzer kein USER_JOINED oder
        # USER_LEFT bekommt, bevor er sein REGISTER_OK hat.
        with self.users_lock:
            if new_user.nick in self.users:
                raise ProtocolError("NICK_TAKEN", f'"{new_user.nick}" ist schon angemeldet')

            other_users = [user.as_dict() for user in self.users.values()]
            new_user.connection.send({"type": "REGISTER_OK", "users": other_users})

            joined = {"type": "USER_JOINED", **new_user.as_dict()}
            for user in self.users.values():
                self.try_send(user, joined)

            self.users[new_user.nick] = new_user

        log(f"+ {new_user.nick} angemeldet ({new_user.ip}, UDP {new_user.udp_port})")

    # -----------------------------------------------------------------------
    # Schritt 3: angemeldet, Nachrichten bearbeiten
    # -----------------------------------------------------------------------

    def serve(self, user):
        """Bearbeitet Nachrichten, bis der Nutzer sich abmeldet oder wegfällt."""
        while True:
            try:
                message = user.connection.receive(timeout=CONNECTION_DEAD_AFTER)
            except socket.timeout:
                log(f"  {user.nick}: {CONNECTION_DEAD_AFTER} s nichts gehört, Verbindung tot")
                return

            if message is None:
                log(f"  {user.nick}: Verbindung ohne UNREGISTER beendet")
                return

            if message["type"] == "REGISTER":
                raise ProtocolError("ALREADY_REGISTERED", "bereits angemeldet")

            message_type = check_message(message, MESSAGES_FROM_CLIENT)

            if message_type == "BROADCAST":
                self.broadcast(user, message["text"])

            elif message_type == "PING":
                user.connection.send({"type": "PONG"})

            elif message_type == "PONG":
                pass    # nur ein Lebenszeichen, nichts zu tun

            elif message_type == "UNREGISTER":
                log(f"  {user.nick}: UNREGISTER")
                return

    def broadcast(self, sender, text):
        log(f"  Broadcast von {sender.nick}: {text!r}")
        message = {"type": "BROADCAST_MSG", "from": sender.nick, "text": text}

        # an alle, auch an den Absender selbst
        for user in self.all_users():
            self.try_send(user, message)

    # -----------------------------------------------------------------------
    # Schritt 4: Abmelden
    # -----------------------------------------------------------------------

    def remove_user(self, user):
        with self.users_lock:
            # Nur entfernen, wenn es wirklich dieser Nutzer ist
            if self.users.get(user.nick) is not user:
                return
            del self.users[user.nick]

        log(f"- {user.nick} abgemeldet")
        for other in self.all_users():
            self.try_send(other, {"type": "USER_LEFT", "nick": user.nick})

    # =======================================================================
    # Hilfsfunktionen
    # =======================================================================

    def all_users(self):
        with self.users_lock:
            return list(self.users.values())

    @staticmethod
    def try_send(user, message):
        """Senden an einen anderen Nutzer. Klappt es nicht, räumt dessen
        eigener Thread die Verbindung auf."""
        try:
            user.connection.send(message)
        except (OSError, ValueError):
            pass

    def send_pings_forever(self):
        """Keep-alive: PING an jeden, dem wir 30 s nichts geschickt haben."""
        while True:
            time.sleep(5)
            for user in self.all_users():
                if user.connection.ping_due():
                    self.try_send(user, {"type": "PING"})

    def run(self, host, port):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen()
        log(f"Server läuft auf {host}:{port}")

        threading.Thread(target=self.send_pings_forever, daemon=True).start()

        try:
            while True:
                sock, address = listener.accept()
                threading.Thread(target=self.handle_client, args=(sock, address), daemon=True).start()
        except KeyboardInterrupt:
            log("Server beendet")
        finally:
            listener.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Group-Chat-Server")
    parser.add_argument("--host", default="0.0.0.0", help="Adresse, auf der gelauscht wird")
    parser.add_argument("--port", type=int, default=5000, help="TCP-Port des Servers")
    args = parser.parse_args()

    ChatServer().run(args.host, args.port)
