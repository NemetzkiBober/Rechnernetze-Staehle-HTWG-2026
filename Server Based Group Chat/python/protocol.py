# Sachen die Server und Peer beide brauchen: Nachrichten bauen/zerlegen
# und eine TCP-Verbindung, die zeilenweise liest.
#
# Format (Protokoll.md): "KEYWORD feld1 feld2 ...", getrennt durch ein Leerzeichen,
# nur das letzte Feld (text) darf Leerzeichen enthalten. Max. 1024 Byte pro Zeile.

import re
import socket
import threading

MAX_LINE = 1024

# welche Felder hat welche Nachricht
FORMATS = {
    "REGISTER": ["nick", "ip", "port"],
    "USERLIST": ["count"],
    "USER": ["nick", "ip", "port"],
    "JOINED": ["nick", "ip", "port"],
    "LEFT": ["nick"],
    "BROADCAST": ["text"],
    "BROADCASTFROM": ["nick", "text"],
    "UNREGISTER": [],
    "BYE": [],
    "ERROR": ["code", "text"],
    "CONNECT": ["nick", "port"],
    "HELLO": ["nick"],
    "MSG": ["text"],
}


class BadLine(Exception):
    pass


class LineTooLong(Exception):
    pass


def is_nick(s):
    return re.fullmatch(r"[A-Za-z0-9_]{1,20}", s) is not None


def is_number(s, maximum):
    return s.isascii() and s.isdigit() and int(s) <= maximum


def is_ip(s):
    parts = s.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if len(part) > 3 or not is_number(part, 255):
            return False
    return True


def check_field(name, value):
    if name == "nick":
        ok = is_nick(value)
    elif name == "ip":
        ok = is_ip(value)
    elif name == "port":
        ok = is_number(value, 65535) and int(value) > 0
    elif name == "count" or name == "code":
        ok = is_number(value, 999999)
    else:
        ok = True   # text darf alles sein

    if not ok:
        raise BadLine(f"{name} ist ungültig: {value}")

    if name == "port" or name == "count":
        return int(value)
    return value


def parse(line):
    # "JOINED anna 1.2.3.4 5002" -> ("JOINED", {"nick": "anna", "ip": "1.2.3.4", "port": 5002})
    keyword = line.split(" ")[0]
    if keyword not in FORMATS:
        raise BadLine(f"unbekannt: {keyword}")
    names = FORMATS[keyword]

    if "text" in names:
        # text ist immer das letzte Feld und darf Leerzeichen enthalten
        parts = line.split(" ", len(names))
    else:
        parts = line.split(" ")
    values = parts[1:]

    if len(values) != len(names):
        raise BadLine(f"falsche Anzahl Felder bei {keyword}")

    fields = {}
    for i in range(len(names)):
        fields[names[i]] = check_field(names[i], values[i])
    return keyword, fields


def build(keyword, *values):
    # build("LEFT", "anna") -> "LEFT anna"
    parts = [keyword]
    for v in values:
        parts.append(str(v))
    line = " ".join(parts)

    if "\n" in line or len(line.encode()) > MAX_LINE:
        raise ValueError("Nachricht zu lang")
    return line


class LineConnection:
    # TCP liefert nur einen Bytestrom, deshalb sammeln wir die Bytes im
    # buffer, bis ein \n kommt. Dann ist eine Nachricht komplett.

    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""
        self.lock = threading.Lock()   # mehrere Threads senden auf dem selben Socket

    def send(self, *lines):
        data = b""
        for line in lines:
            data += line.encode() + b"\n"
        with self.lock:
            self.sock.sendall(data)

    def try_send(self, *lines):
        try:
            self.send(*lines)
        except OSError:
            pass

    def read_line(self, timeout=None):
        # gibt None zurück, wenn die Gegenseite die Verbindung zugemacht hat
        self.sock.settimeout(timeout)
        while b"\n" not in self.buffer:
            if len(self.buffer) > MAX_LINE:
                raise LineTooLong()
            data = self.sock.recv(4096)
            if not data:
                return None
            self.buffer += data

        line, self.buffer = self.buffer.split(b"\n", 1)
        if line.endswith(b"\r"):
            line = line[:-1]
        if len(line) > MAX_LINE:
            raise LineTooLong()
        return line.decode("utf-8", errors="replace")

    def read(self, timeout=None):
        line = self.read_line(timeout)
        if line is None:
            return None
        return parse(line)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
