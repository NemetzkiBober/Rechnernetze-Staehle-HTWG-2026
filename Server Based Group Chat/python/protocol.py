"""
Gemeinsame Bausteine für Server und Peer.

Hier steht alles, was in Abschnitt 6.1 der Spezifikation festgelegt ist:
  - Jede Nachricht ist ein JSON-Objekt in UTF-8.
  - Über TCP endet jede Nachricht mit einem Zeilenumbruch (\n).
  - Über UDP steht genau eine Nachricht in einem Datagramm.
"""

import json
import re
import socket
import threading
import time


# ---------------------------------------------------------------------------
# Festgelegte Werte (Tabelle "Grenzen und Zeitwerte")
# ---------------------------------------------------------------------------

PROTOCOL_VERSION = 1

MAX_LINE_LENGTH = 4096        # Byte pro TCP-Nachricht, inklusive \n
MAX_DATAGRAM_SIZE = 512       # Byte pro UDP-Paket

REGISTER_TIMEOUT = 10         # Sekunden, bis REGISTER da sein muss
HELLO_TIMEOUT = 10            # Sekunden, bis HELLO da sein muss
PING_AFTER = 30               # Sekunden ohne eigene Nachricht -> PING senden
CONNECTION_DEAD_AFTER = 90    # Sekunden ohne empfangene Nachricht -> Verbindung tot

CHAT_REQUEST_RETRY_AFTER = 2  # Sekunden, bis CHAT_REQUEST erneut gesendet wird
CHAT_REQUEST_MAX_TRIES = 3    # Sendeversuche insgesamt


# ---------------------------------------------------------------------------
# Nachrichtentypen und ihre Pflichtfelder
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = {
    # Client <-> Server
    "REGISTER":      {"version": int, "nick": str, "ip": str, "udpPort": int},
    "REGISTER_OK":   {"users": list},
    "USER_JOINED":   {"nick": str, "ip": str, "udpPort": int},
    "USER_LEFT":     {"nick": str},
    "BROADCAST":     {"text": str},
    "BROADCAST_MSG": {"from": str, "text": str},
    "UNREGISTER":    {},

    # Peer -> Peer über UDP
    "CHAT_REQUEST":  {"version": int, "nick": str, "tcpPort": int},

    # Peer <-> Peer über TCP
    "HELLO":         {"nick": str},
    "MSG":           {"text": str},
    "BYE":           {},

    # überall erlaubt
    "PING":          {},
    "PONG":          {},
    "ERROR":         {"code": str},    # "message" ist nur ein Text für Menschen
}


# ---------------------------------------------------------------------------
# Fehler
# ---------------------------------------------------------------------------

class ProtocolError(Exception):
    """Ein Verstoß gegen das Protokoll. Wird mit  ERROR <code>  beantwortet."""

    def __init__(self, code, text=""):
        super().__init__(f"{code}: {text}")
        self.code = code
        self.text = text or code


# ---------------------------------------------------------------------------
# Umwandeln und Prüfen von Nachrichten
# ---------------------------------------------------------------------------

def to_bytes(message):
    """dict -> JSON-Bytes (ohne Zeilenumbruch)."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def from_bytes(data):
    """JSON-Bytes -> dict. Prüft nur, ob es ein Objekt mit Feld "type" ist."""
    try:
        message = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("INVALID_MESSAGE", "kein gültiges JSON")

    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        raise ProtocolError("INVALID_MESSAGE", 'JSON-Objekt mit Feld "type" erwartet')

    return message


def check_message(message, allowed_types):
    """Prüft, ob der Typ hier erlaubt ist und alle Pflichtfelder stimmen.

    Gibt den Nachrichtentyp zurück, damit man direkt damit weiterarbeiten kann.
    """
    message_type = message["type"]

    if message_type not in allowed_types:
        raise ProtocolError("UNKNOWN_TYPE", f"Typ {message_type} ist hier nicht erlaubt")

    for field_name, field_type in REQUIRED_FIELDS[message_type].items():
        value = message.get(field_name)

        if not has_type(value, field_type):
            raise ProtocolError("INVALID_MESSAGE", f'Feld "{field_name}" fehlt oder hat falschen Typ')

        if field_name in ("udpPort", "tcpPort") and not is_valid_port(value):
            raise ProtocolError("INVALID_MESSAGE", f'"{field_name}" muss zwischen 1 und 65535 liegen')

        if field_name == "text" and value == "":
            raise ProtocolError("INVALID_MESSAGE", "Text darf nicht leer sein")

    return message_type


def has_type(value, expected_type):
    # In Python ist True/False auch ein int. Das wollen wir nicht als Zahl zulassen.
    if isinstance(value, bool):
        return False
    return isinstance(value, expected_type)


def is_valid_port(port):
    return has_type(port, int) and 1 <= port <= 65535


def is_valid_nick(nick):
    """1 bis 20 Zeichen aus A-Z, a-z, 0-9, _ und -."""
    return isinstance(nick, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,20}", nick) is not None


def is_valid_user(entry):
    """Ein Eintrag aus der Nutzerliste: {"nick", "ip", "udpPort"}."""
    return (isinstance(entry, dict)
            and is_valid_nick(entry.get("nick"))
            and isinstance(entry.get("ip"), str)
            and is_valid_port(entry.get("udpPort")))


# ---------------------------------------------------------------------------
# TCP-Verbindung, die ganze Nachrichten sendet und empfängt
# ---------------------------------------------------------------------------

class MessageConnection:
    """Verpackt einen TCP-Socket.

    TCP liefert nur einen Bytestrom. Diese Klasse sammelt die Bytes, bis ein
    \n kommt, und gibt dann genau eine Nachricht als dict zurück.
    """

    def __init__(self, sock):
        self.sock = sock
        self.received_bytes = b""            # angekommen, aber noch keine ganze Zeile
        self.send_lock = threading.Lock()    # mehrere Threads dürfen senden
        self.last_send_time = time.monotonic()
        self.is_closed = False

    # --- Senden -------------------------------------------------------------

    def send(self, message):
        line = to_bytes(message) + b"\n"
        if len(line) > MAX_LINE_LENGTH:
            raise ValueError(f"Nachricht ist länger als {MAX_LINE_LENGTH} Byte")

        with self.send_lock:
            self.sock.sendall(line)
            self.last_send_time = time.monotonic()

    def send_error_and_close(self, error):
        """Laut Spezifikation: Wer ERROR sendet, schließt danach die Verbindung."""
        try:
            self.send({"type": "ERROR", "code": error.code, "message": error.text})
        except (OSError, ValueError):
            pass
        self.close()

    def ping_due(self):
        """True, wenn wir zu lange nichts gesendet haben und ein PING fällig ist."""
        return time.monotonic() - self.last_send_time >= PING_AFTER

    # --- Empfangen ----------------------------------------------------------

    def receive(self, timeout):
        """Wartet auf die nächste Nachricht.

        Rückgabe:  die Nachricht als dict, oder None, wenn die Gegenseite die
                   Verbindung geschlossen hat.
        Wirft:     socket.timeout, wenn in `timeout` Sekunden nichts kommt,
                   ProtocolError bei kaputten oder zu langen Zeilen.
        """
        self.sock.settimeout(timeout)

        while True:
            line = self._take_line_from_buffer()

            if line is None:                        # noch keine ganze Zeile da
                if not self._receive_more_bytes():
                    return None                     # Gegenseite hat geschlossen
                continue

            if line.strip() == b"":                 # leere Zeilen ignorieren
                continue

            return from_bytes(line)

    def _take_line_from_buffer(self):
        """Nimmt eine ganze Zeile aus dem Puffer, ohne \n bzw. \r\n."""
        end = self.received_bytes.find(b"\n")

        if end == -1:
            if len(self.received_bytes) >= MAX_LINE_LENGTH:
                raise ProtocolError("LINE_TOO_LONG", f"Zeile länger als {MAX_LINE_LENGTH} Byte")
            return None

        line = self.received_bytes[:end]
        self.received_bytes = self.received_bytes[end + 1:]

        if len(line) + 1 > MAX_LINE_LENGTH:
            raise ProtocolError("LINE_TOO_LONG", f"Zeile länger als {MAX_LINE_LENGTH} Byte")

        if line.endswith(b"\r"):
            line = line[:-1]
        return line

    def _receive_more_bytes(self):
        """Liest weitere Bytes vom Socket. False, wenn die Verbindung zu ist."""
        chunk = self.sock.recv(4096)
        if not chunk:
            return False
        self.received_bytes += chunk
        return True

    # --- Schließen ----------------------------------------------------------

    def close(self):
        self.is_closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
