"""Group-Chat-Server. Start: python server.py [port]"""
import re
import socket
import sys
import threading

MAX_LINE = 1024
clients = {}  # nick -> Client
lock = threading.Lock()


def valid_nick(s):
    return re.fullmatch(r"[A-Za-z0-9_]{1,20}", s) is not None


def valid_ip(s):
    parts = s.split(".")
    return len(parts) == 4 and all(re.fullmatch(r"\d{1,3}", p) and int(p) <= 255 for p in parts)


def valid_port(s):
    return re.fullmatch(r"\d{1,5}", s) is not None and 1 <= int(s) <= 65535


class LineTooLong(Exception):
    pass


def read_line(f):
    """Liest eine Zeile bis '\\n'. None bei EOF."""
    data = f.readline(MAX_LINE + 1)
    if not data:
        return None
    if not data.endswith(b"\n"):
        if len(data) > MAX_LINE:
            raise LineTooLong()
        return None  # EOF mitten in der Zeile
    return data.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.send_lock = threading.Lock()
        self.nick = self.ip = self.udp_port = None

    def send(self, line):
        with self.send_lock:
            try:
                self.sock.sendall((line + "\n").encode("utf-8"))
            except OSError:
                pass


def send_to_all_except(line, nick):
    for c in list(clients.values()):
        if c.nick != nick:
            c.send(line)


def handle(sock):
    c = Client(sock)
    f = sock.makefile("rb")
    try:
        # Anmeldung, 10 s Timeout
        sock.settimeout(10)
        line = read_line(f)
        sock.settimeout(None)
        if line is None:
            return
        p = line.split(" ")
        if p[0] != "REGISTER":
            c.send("ERROR 401 not registered")
            return
        if len(p) != 4 or not valid_nick(p[1]) or not valid_ip(p[2]) or not valid_port(p[3]):
            c.send("ERROR 400 bad request")
            return
        with lock:
            if p[1] in clients:
                c.send("ERROR 409 nick in use")
                return
            c.nick, c.ip, c.udp_port = p[1], p[2], p[3]
            others = list(clients.values())
            msg = "USERLIST %d" % len(others)
            for o in others:
                msg += "\nUSER %s %s %s" % (o.nick, o.ip, o.udp_port)
            c.send(msg)
            send_to_all_except("JOINED %s %s %s" % (c.nick, c.ip, c.udp_port), c.nick)
            clients[c.nick] = c
        print("Angemeldet:", c.nick, c.ip, c.udp_port)

        # Hauptschleife
        while True:
            line = read_line(f)
            if line is None:
                break
            if line == "UNREGISTER":
                c.send("BYE")
                break
            if line.startswith("BROADCAST "):
                text = line[len("BROADCAST "):]
                for o in list(clients.values()):
                    o.send("BROADCASTFROM %s %s" % (c.nick, text))
            else:
                c.send("ERROR 400 bad request")
    except LineTooLong:
        c.send("ERROR 413 too long")
    except (socket.timeout, OSError):
        pass
    finally:
        with lock:
            removed = c.nick is not None and clients.get(c.nick) is c
            if removed:
                del clients[c.nick]
        if removed:
            send_to_all_except("LEFT " + c.nick, c.nick)
            print("Abgemeldet:", c.nick)
        sock.close()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen()
    print("Server laeuft auf Port", port)
    while True:
        s, _ = srv.accept()
        threading.Thread(target=handle, args=(s,), daemon=True).start()


if __name__ == "__main__":
    main()
