import base64 as b
import socket as s
import ssl
from email.utils import formatdate, make_msgid

from getpass import getpass


HOST = "asmtp.htwg-konstanz.de"
PORT = 587

def recv_reply(sock: s.socket) -> str:
    """Liest eine (ggf. mehrzeilige) SMTP-Antwort komplett."""
    data = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
        letzte = data.rstrip(b"\r\n").split(b"\r\n")[-1]
        if len(letzte) >= 4 and letzte[3:4] == b" ":   # "250 ..." = letzte Zeile
            break
    return data.decode("utf-8", errors="replace")


def strb64(text: str, encoding: str = "utf-8") -> str:
    return b.b64encode(text.encode(encoding)).decode("ascii")

def send_cmd(sock: s.socket, cmd: str) -> str:
    sock.sendall(cmd.encode("ascii") + b"\r\n")
    return recv_reply(sock)

with s.create_connection((HOST, PORT), timeout=10) as sock:
    print(recv_reply(sock))                       
    print(send_cmd(sock, "EHLO localhost"))      
    print(send_cmd(sock, "STARTTLS"))            
    context = ssl.create_default_context()
    sock = context.wrap_socket(sock, server_hostname='asmtp.htwg-konstanz.de')
    print(send_cmd(sock, "EHLO localhost"))      
    print(send_cmd(sock, "auth login"))
    #mail = input("input E-mail: ")
    mail = "rnetin13"
    send_cmd(sock,strb64(mail))
    #pwd = getpass("Password: ")     
    pwd = "GuuP9aiquohtho"
    print(send_cmd(sock, strb64(pwd)))
    print(send_cmd(sock, f"mail from: {mail}"))
    print(send_cmd(sock, f"rcpt to: {mail}"))
    print(send_cmd(sock, "DATA"))
    body = input("Enter your Message: ")
    if body.startswith("."):                              # dot-stuffing
        body = "." + body

    headers = [
        f"From: Max Mustermann <{mail}>",
        f"To: Max Mustermann <{mail}>",
        "Subject: Testmail aus dem RN-Labor",
        f"Date: {formatdate(localtime=True)}",
        f"Message-ID: {make_msgid(domain='htwg-konstanz.de')}",
        "MIME-Version: 1.0",
        "Content-Type: text/plain; charset=utf-8",
        "Content-Transfer-Encoding: 8bit",
        ]
    message = "\r\n".join(headers) + "\r\n\r\n" + body + "\r\n.\r\n"

    sock.sendall(message.encode("utf-8"))
    print(recv_reply(sock))                       
    print(send_cmd(sock, "QUIT"))