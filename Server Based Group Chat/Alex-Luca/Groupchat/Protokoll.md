# Protokollspezifikation – Server-basierter Peer-to-Peer Group-Chat

## Allgemein

- Alle Nachrichten sind Text in UTF-8.
- **TCP:** Jede Nachricht ist genau eine Zeile und endet mit `\n`. So lässt sich jede Nachricht aus dem Bytestrom herauslösen. Ein `\r` vor dem `\n` wird ignoriert. Eine Zeile darf höchstens 1024 Byte lang sein.
- **UDP:** Jedes Datagramm enthält genau eine Nachricht (ohne `\n`).
- Felder werden durch genau ein Leerzeichen getrennt. Das letzte Feld `<text>` darf Leerzeichen enthalten.
- `<nick>`: 1–20 Zeichen aus `[A-Za-z0-9_]`
- `<ip>`: IPv4-Adresse in Punktnotation
- `<port>`: Dezimalzahl von 1 bis 65535
- Schlüsselwörter werden großgeschrieben und müssen exakt so übertragen werden.

---

## 1. Protokoll Client ↔ Server (TCP)

Der Server lauscht auf einem TCP-Port, der vorher vereinbart wird (Standard: **5000**).

### Nachrichten

| Richtung | Nachricht | Bedeutung |
|---|---|---|
| C → S | `REGISTER <nick> <ip> <udpport>` | Anmeldung mit Nickname, IP-Adresse und UDP-Port |
| S → C | `USERLIST <n>` gefolgt von n Zeilen `USER <nick> <ip> <udpport>` | Antwort auf eine erfolgreiche Anmeldung: Liste aller anderen angemeldeten Nutzer |
| S → C | `JOINED <nick> <ip> <udpport>` | Update: ein neuer Nutzer hat sich angemeldet |
| S → C | `LEFT <nick>` | Update: ein Nutzer hat sich abgemeldet |
| C → S | `BROADCAST <text>` | Der Server soll die Nachricht an alle weiterleiten |
| S → C | `BROADCASTFROM <nick> <text>` | Weitergeleitete Broadcast-Nachricht (geht auch an den Absender) |
| C → S | `UNREGISTER` | Abmeldung |
| S → C | `BYE` | Bestätigung der Abmeldung; danach schließt der Server die Verbindung |
| S → C | `ERROR <code> <text>` | Fehlermeldung |

### Ablauf (good path)

1. Der Client baut eine TCP-Verbindung zum Server auf und sendet `REGISTER`.
2. Der Server antwortet mit `USERLIST` und den zugehörigen `USER`-Zeilen. Danach sendet er allen anderen Clients `JOINED`.
3. Solange der Client angemeldet ist, erhält er `JOINED`, `LEFT` und `BROADCASTFROM`. Er darf jederzeit `BROADCAST` senden.
4. Zur Abmeldung sendet der Client `UNREGISTER`. Der Server antwortet mit `BYE`, schließt die Verbindung und sendet allen anderen `LEFT <nick>`.

### Fehlerfälle (bad path)

| Situation | Reaktion |
|---|---|
| `REGISTER` hat ein falsches Format (Anzahl der Felder, Nick, IP oder Port ungültig) | Server sendet `ERROR 400 bad request` und schließt die Verbindung |
| Der Nickname ist schon vergeben | Server sendet `ERROR 409 nick in use` und schließt die Verbindung |
| Vor `REGISTER` kommt eine andere Nachricht | Server sendet `ERROR 401 not registered` und schließt die Verbindung |
| Nach dem Verbindungsaufbau kommt 10 s lang kein `REGISTER` | Server schließt die Verbindung |
| Ein angemeldeter Client sendet ein unbekanntes Kommando, eine falsch formatierte Nachricht oder ein zweites `REGISTER` | Server sendet `ERROR 400 bad request`, die Verbindung bleibt bestehen |
| Eine Zeile ist länger als 1024 Byte | Server sendet `ERROR 413 too long` und schließt die Verbindung |
| Die Verbindung bricht ohne `UNREGISTER` ab (EOF/Fehler) | Server behandelt das wie eine Abmeldung und sendet `LEFT <nick>` an alle |
| Der Client empfängt eine unbekannte oder falsch formatierte Nachricht | Client ignoriert sie |
| Der Client empfängt `JOINED` für einen Nick, den er schon kennt | Client überschreibt den Eintrag |
| Der Client empfängt `LEFT` für einen unbekannten Nick | Client ignoriert die Nachricht |
| Die Verbindung zum Server bricht ab | Client gilt als abgemeldet und beendet sich |

---

## 2. Protokoll Client ↔ Client (UDP + TCP)

### Verbindungsaufbau über UDP

| Richtung | Nachricht | Bedeutung |
|---|---|---|
| A → B (UDP) | `CONNECT <nickA> <tcpport>` | A (Initiator) hat einen TCP-Port geöffnet und fordert B auf, sich dorthin zu verbinden |

Ablauf:
1. A öffnet einen TCP-Server-Socket auf einem freien Port und sendet `CONNECT` per UDP an die IP-Adresse und den UDP-Port von B (beides aus der Nutzerliste).
2. B baut eine TCP-Verbindung zu `<IP von A aus der Nutzerliste>:<tcpport>` auf und sendet als erste Zeile `HELLO <nickB>`.
3. Danach ist die Chat-Session aufgebaut.

### Chat über TCP

| Richtung | Nachricht | Bedeutung |
|---|---|---|
| B → A | `HELLO <nick>` | erste Nachricht nach dem Verbindungsaufbau, nennt den Nick von B |
| beide | `MSG <text>` | Chat-Nachricht |
| beide | `BYE` | Session beenden; danach schließt der Sender die Verbindung |

### Fehlerfälle (bad path)

| Situation | Reaktion |
|---|---|
| `CONNECT` geht verloren (UDP) | A wiederholt `CONNECT` jede Sekunde, höchstens 3 Mal. Hat sich nach 3 s keiner verbunden, schließt A den Server-Socket und meldet dem Nutzer einen Fehler |
| B erhält ein doppeltes `CONNECT`, weil A es wiederholt hat, oder hat schon eine Session mit A | B ignoriert das `CONNECT` |
| `CONNECT` kommt von einem Nick, der nicht in der Nutzerliste steht, oder ist falsch formatiert | B ignoriert das `CONNECT` |
| A und B senden sich gleichzeitig `CONNECT` | Nur der Peer mit dem lexikografisch größeren Nick verbindet sich. Der andere ignoriert das empfangene `CONNECT` und wartet auf die Verbindung |
| B kann die TCP-Verbindung nicht aufbauen | B ignoriert das; A bricht nach Ablauf der Wiederholungen ab |
| Die erste Zeile ist nicht `HELLO <nick>` oder kommt nicht innerhalb von 5 s | A schließt die Verbindung |
| In der Session kommt eine unbekannte oder falsch formatierte Nachricht | Sie wird ignoriert |
| `BYE` wird empfangen, oder die Verbindung bricht ab | Die Session gilt als beendet |
| Der Partner meldet sich beim Server ab (`LEFT`) | Eine bestehende Session wird geschlossen |
