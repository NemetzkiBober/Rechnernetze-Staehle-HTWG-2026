"""Gemeinsame Bausteine für Server und Peer (Textprotokoll laut Protokoll.md).

Eine Nachricht ist eine Zeile "SCHLÜSSELWORT feld1 feld2 ...", Felder durch genau
ein Leerzeichen getrennt; nur das letzte Feld <text> darf Leerzeichen enthalten.
TCP: eine Nachricht pro Zeile mit \\n (max. 1024 Byte). UDP: eine pro Datagramm.
"""
import re
import socket
import threading

MAX_LINE = 1024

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


def is_number(raw, maximum):
    """True, wenn raw nur aus Ziffern besteht und höchstens `maximum` ist."""
    return raw.isascii() and raw.isdigit() and int(raw) <= maximum


def is_ip(raw):
    parts = raw.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not is_number(part, 255) or len(part) > 3:
            return False
    return True


def check_field(name, raw):
    """Prüft ein Feld anhand seines Namens. Ports und Anzahlen werden zu int."""
    if name == "nick":
        ok = is_nick(raw)
    elif name == "ip":
        ok = is_ip(raw)
    elif name == "port":
        ok = is_number(raw, 65535) and int(raw) >= 1
    elif name == "count" or name == "code":
        ok = is_number(raw, 10**9)
    else:
        ok = True          # text: alles erlaubt

    if not ok:
        raise BadLine(f"ungültiges Feld {name}: {raw!r}")

    if name == "port" or name == "count":
        return int(raw)
    return raw


def parse(line):
    """Zerlegt eine Zeile in (Schlüsselwort, Felder).

    Beispiel: 'JOINED anna 1.2.3.4 5002'
           -> ('JOINED', {'nick': 'anna', 'ip': '1.2.3.4', 'port': 5002})
    """
    keyword = line.split(" ")[0]
    if keyword not in FORMATS:
        raise BadLine(f"unbekanntes Schlüsselwort {keyword!r}")
    names = FORMATS[keyword]

    # Ein text-Feld ist immer das letzte und darf Leerzeichen enthalten.
    # Deshalb wird dann nur so oft getrennt, wie es Felder gibt.
    if "text" in names:
        parts = line.split(" ", len(names))
    else:
        parts = line.split(" ")
    values = parts[1:]                  # ohne das Schlüsselwort

    if len(values) != len(names):
        raise BadLine(f"{keyword} erwartet {len(names)} Felder")

    fields = {}
    for i in range(len(names)):
        fields[names[i]] = check_field(names[i], values[i])
    return keyword, fields


def build(keyword, *values):
    """Baut eine Zeile, z. B. build("LEFT", "anna") -> "LEFT anna"."""
    parts = [keyword]
    for value in values:
        parts.append(str(value))
    line = " ".join(parts)

    if "\n" in line or len(line.encode()) > MAX_LINE:
        raise ValueError("Nachricht zu lang oder enthält einen Zeilenumbruch")
    return line


class LineConnection:
    """TCP-Socket, der ganze Zeilen liefert und thread-sicher sendet."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""               # empfangen, aber noch keine ganze Zeile
        self.lock = threading.Lock()    # mehrere Threads dürfen senden

    def send(self, *lines):
        with self.lock:
            data = b""
            for line in lines:
                data += line.encode() + b"\n"
            self.sock.sendall(data)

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
