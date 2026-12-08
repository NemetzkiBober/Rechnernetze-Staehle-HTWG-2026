"""Group-Chat-Client/Peer. Start: python client.py <server_ip> <server_port> <nick>

Befehle:
  /users              Nutzerliste anzeigen
  /msg <nick> <text>  Chat-Nachricht (baut bei Bedarf die Session auf)
  /bye <nick>         Session beenden
  /all <text>         Broadcast ueber den Server
  /quit               Abmelden
"""
import os
import socket
import sys
import threading

MAX_LINE = 1024

users = {}      # nick -> (ip, udp_port)
sessions = {}   # nick -> TCP-Socket
pending = set()      # nicks, an die wir CONNECT geschickt haben
connecting = set()   # nicks, zu denen wir gerade eine Verbindung aufbauen
lock = threading.Lock()
my_nick = None
udp = None
server = None


def send_line(sock, line):
    sock.sendall((line + "\n").encode("utf-8"))


def read_line(f):
    data = f.readline(MAX_LINE + 1)
    if not data or not data.endswith(b"\n"):
        return None
    return data.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")


# ---------- Server-Verbindung ----------

def server_reader():
    f = server.makefile("rb")
    while True:
        line = read_line(f)
        if line is None:
            break
        p = line.split(" ")
        if p[0] == "USERLIST" and len(p) == 2 and p[1].isdigit():
            for _ in range(int(p[1])):
                u = read_line(f)
                if u is None:
                    break
                q = u.split(" ")
                if len(q) == 4 and q[0] == "USER" and q[3].isdigit():
                    users[q[1]] = (q[2], int(q[3]))
            print("Nutzer:", ", ".join([my_nick + " (du)"] + list(users)))
        elif p[0] == "JOINED" and len(p) == 4 and p[3].isdigit():
            users[p[1]] = (p[2], int(p[3]))
            print("*", p[1], "ist beigetreten")
        elif p[0] == "LEFT" and len(p) == 2:
            if users.pop(p[1], None) is not None:
                print("*", p[1], "hat den Chat verlassen")
                close_session(p[1])
        elif p[0] == "BROADCASTFROM" and len(p) >= 3:
            print("[Broadcast] %s: %s" % (p[1], line.split(" ", 2)[2]))
        elif p[0] == "ERROR":
            print("Server-Fehler:", line)
        elif p[0] == "BYE":
            break
        # sonst: ignorieren
    print("Verbindung zum Server beendet.")
    os._exit(0)


# ---------- Peer-Sessions ----------

def start_session(nick, sock):
    with lock:
        sessions[nick] = sock
    print("* Session mit", nick, "aufgebaut")
    threading.Thread(target=session_reader, args=(nick, sock), daemon=True).start()


def session_reader(nick, sock):
    f = sock.makefile("rb")
    try:
        while True:
            line = read_line(f)
            if line is None or line == "BYE":
                break
            if line.startswith("MSG "):
                print("%s: %s" % (nick, line[4:]))
            # sonst: ignorieren
    except OSError:
        pass
    with lock:
        if sessions.get(nick) is sock:
            del sessions[nick]
            print("* Session mit", nick, "beendet")
    sock.close()


def close_session(nick):
    with lock:
        sock = sessions.pop(nick, None)
    if sock:
        try:
            send_line(sock, "BYE")
        except OSError:
            pass
        sock.close()
        print("* Session mit", nick, "beendet")


def initiate(nick):
    """Initiator: TCP-Port oeffnen, CONNECT per UDP senden (max. 3 Versuche)."""
    if nick not in users:
        print("Unbekannter Nutzer:", nick)
        return False
    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.bind(("0.0.0.0", 0))
    ls.listen(1)
    ls.settimeout(1)
    port = ls.getsockname()[1]
    with lock:
        pending.add(nick)
    try:
        for _ in range(3):
            udp.sendto(("CONNECT %s %d" % (my_nick, port)).encode("utf-8"), users[nick])
            try:
                conn, _ = ls.accept()
            except socket.timeout:
                if nick in sessions:  # Gegenseite hat sich parallel verbunden
                    return True
                continue
            conn.settimeout(5)
            try:
                hello = read_line(conn.makefile("rb"))
            except (socket.timeout, OSError):
                hello = None
            if hello != "HELLO " + nick:
                conn.close()
                continue
            conn.settimeout(None)
            start_session(nick, conn)
            return True
        print("Keine Verbindung zu", nick, "moeglich.")
        return nick in sessions
    finally:
        with lock:
            pending.discard(nick)
        ls.close()


def udp_reader():
    while True:
        try:
            data, _ = udp.recvfrom(2048)
        except OSError:
            continue
        p = data.decode("utf-8", errors="replace").split(" ")
        if len(p) != 3 or p[0] != "CONNECT" or not p[2].isdigit():
            continue
        nick, port = p[1], int(p[2])
        with lock:
            if nick not in users or nick in sessions or nick in connecting:
                continue
            if nick in pending and my_nick < nick:
                continue  # gleichzeitiges CONNECT: groesserer Nick verbindet sich
            connecting.add(nick)
        threading.Thread(target=accept_connect, args=(nick, port), daemon=True).start()


def accept_connect(nick, port):
    try:
        s = socket.create_connection((users[nick][0], port), timeout=3)
        s.settimeout(None)
        send_line(s, "HELLO " + my_nick)
        start_session(nick, s)
    except (OSError, KeyError):
        pass
    finally:
        with lock:
            connecting.discard(nick)


# ---------- Main ----------

def main():
    global my_nick, udp, server
    if len(sys.argv) < 3:
        print(__doc__)
        return
    server_ip, server_port, my_nick = sys.argv[1], int(sys.argv[2]), sys.argv[3]

    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("0.0.0.0", 0))
    udp_port = udp.getsockname()[1]

    server = socket.create_connection((server_ip, server_port))
    my_ip = server.getsockname()[0]
    send_line(server, "REGISTER %s %s %d" % (my_nick, my_ip, udp_port))

    reader = threading.Thread(target=server_reader, daemon=True)
    reader.start()
    threading.Thread(target=udp_reader, daemon=True).start()

    for line in sys.stdin:
        line = line.rstrip("\n")
        cmd = line.split(" ", 2)
        if cmd[0] == "/users":
            print(my_nick, "(du)")
            for n, (ip, port) in users.items():
                print(n, ip, port)
        elif cmd[0] == "/msg" and len(cmd) == 3:
            if cmd[1] not in sessions and not initiate(cmd[1]):
                continue
            try:
                send_line(sessions[cmd[1]], "MSG " + cmd[2])
            except (OSError, KeyError):
                print("Senden fehlgeschlagen.")
        elif cmd[0] == "/bye" and len(cmd) == 2:
            close_session(cmd[1])
        elif cmd[0] == "/all" and len(cmd) >= 2:
            send_line(server, "BROADCAST " + line[len("/all "):])
        elif cmd[0] == "/quit":
            break
        else:
            print(__doc__)

    for n in list(sessions):
        close_session(n)
    send_line(server, "UNREGISTER")
    reader.join(2)  # server_reader beendet das Programm bei BYE
    server.close()


if __name__ == "__main__":
    main()
