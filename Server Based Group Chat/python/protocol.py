"""Gemeinsame Bausteine für Server und Peer (Textprotokoll laut Protokoll.md).

Eine Nachricht ist eine Zeile "SCHLÜSSELWORT feld1 feld2 ...", Felder durch genau
ein Leerzeichen getrennt; nur das letzte Feld <text> darf Leerzeichen enthalten.
TCP: eine Nachricht pro Zeile mit \\n (max. 1024 Byte). UDP: eine pro Datagramm.
"""
import re
import socket
import threading

MAX_LINE = 1024
NUMBER = re.compile(r"[0-9]{1,5}")

# Schlüsselwort -> Felder. Der Feldname bestimmt die Prüfung (siehe check_field).
FORMATS = {
    "REGISTER": ("nick", "ip", "port"), "USERLIST": ("count",),
    "USER": ("nick", "ip", "port"),     "JOINED": ("nick", "ip", "port"),
    "LEFT": ("nick",),                  "BROADCAST": ("text",),
    "BROADCASTFROM": ("nick", "text"),  "UNREGISTER": (), "BYE": (),
    "ERROR": ("code", "text"),          "CONNECT": ("nick", "port"),
    "HELLO": ("nick",),                 "MSG": ("text",),
}


class BadLine(Exception):
    """Zeile passt nicht zum Protokoll (Server: ERROR 400, Peer: ignorieren)."""


class LineTooLong(Exception):
    """Zeile über MAX_LINE Byte (ERROR 413, Verbindung schließen)."""


def is_nick(s):
    return re.fullmatch(r"[A-Za-z0-9_]{1,20}", s) is not None


def check_field(name, raw):
    if name == "nick":
        ok = is_nick(raw)
    elif name == "ip":
        parts = raw.split(".")
        ok = len(parts) == 4 and all(NUMBER.fullmatch(p) and int(p) <= 255 for p in parts)
    elif name == "port":
        ok = NUMBER.fullmatch(raw) and 1 <= int(raw) <= 65535
    elif name in ("count", "code"):
        ok = re.fullmatch(r"[0-9]+", raw)
    else:
        ok = True  # text
    if not ok:
        raise BadLine(f"ungültiges Feld {name}: {raw!r}")
    return int(raw) if name in ("port", "count") else raw


def parse(line):
    """'JOINED anna 1.2.3.4 5002' -> ('JOINED', {'nick': 'anna', 'ip': '1.2.3.4', 'port': 5002})"""
    kind = line.split(" ", 1)[0]
    if kind not in FORMATS:
        raise BadLine(f"unbekanntes Schlüsselwort {kind!r}")
    names = FORMATS[kind]
    values = line.split(" ", len(names))[1:] if "text" in names else line.split(" ")[1:]
    if len(values) != len(names):
        raise BadLine(f"{kind} erwartet {len(names)} Felder")
    return kind, {n: check_field(n, v) for n, v in zip(names, values)}


def build(kind, *values):
    line = " ".join([kind, *map(str, values)])
    if "\n" in line or len(line.encode()) > MAX_LINE:
        raise ValueError("Nachricht zu lang oder enthält einen Zeilenumbruch")
    return line


class LineConnection:
    """TCP-Socket, der ganze Zeilen liefert und thread-sicher sendet."""

    def __init__(self, sock):
        self.sock, self.buffer, self.lock = sock, b"", threading.Lock()

    def send(self, *lines):
        with self.lock:
            self.sock.sendall(b"".join(line.encode() + b"\n" for line in lines))

    def try_send(self, *lines):
        try:
            self.send(*lines)
        except OSError:
            pass

    def read_line(self, timeout=None):
        """Nächste Zeile ohne \\r\\n, None bei EOF. Wirft LineTooLong / socket.timeout."""
        self.sock.settimeout(timeout)
        while b"\n" not in self.buffer:
            if len(self.buffer) > MAX_LINE:
                raise LineTooLong()
            chunk = self.sock.recv(4096)
            if not chunk:
                return None
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        line = line.removesuffix(b"\r")
        if len(line) > MAX_LINE:
            raise LineTooLong()
        return line.decode("utf-8", errors="replace")

    def read(self, timeout=None):
        """Wie read_line, aber geparst: (kind, fields) oder None. Wirft BadLine."""
        line = self.read_line(timeout)
        return None if line is None else parse(line)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
