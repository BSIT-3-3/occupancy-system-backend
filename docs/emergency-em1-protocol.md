# EM1 protocol contract (EM-FIX-05.1.2)

Current policy: only administrator desktop actions can request termination.
The Room Node button controls assistance only. `LOCAL_TERMINATED` and
`REPORT_RECEIPT` remain allocated historical opcode values, but current
firmware and simulator do not emit them; the Bridge drops local reports and
the gateway node-event endpoint rejects them with HTTP 410. Resolution still
requires a verified STOP ACK or conclusive NEVER_PERMITTED evidence.

This document fixes the byte contract for the transport-independent codec. EM1
publication, serial transmission, and physical actuation remain disabled. The
choices below complete wire details absent from the available EM-FIX-04.2
business rules; they do not change emergency lifecycle policy. Firmware and
Gateway Bridge compatibility require review before either transmits EM1.

`constants.py` owns wire numbers; `validation.py` owns field and payload rules;
`frames.py` owns binary parsing and encoding; `authentication.py` owns HMAC;
`keys.py` defines external key lookup; `serial.py` owns bounded ASCII envelopes.

## Frame

All integers are unsigned big-endian. The frame is `header || payload || tag`.

| Offset | Width | Field | Rule |
| --- | ---: | --- | --- |
| 0 | 2 | magic | ASCII `EM` |
| 2 | 1 | version | `01` |
| 3 | 1 | opcode | table below |
| 4 | 1 | radio key ID | 1–255 |
| 5 | 2 | node radio address | 1–65534; zero and broadcast address reserved |
| 7 | 8 | command ID | 1–9223372036854775807 (positive PostgreSQL BIGINT) |
| 15 | 8 | freshness token | eight opaque bytes; all-zero token reserved |
| 23 | 1 | payload length | exact number of following payload bytes |
| 24 | 0–60 | payload | opcode-specific |
| 24 + length | 16 | authentication tag | first 16 bytes of HMAC-SHA-256 |

The HMAC input is `b"EM1\x00" || header || payload`. The domain prefix is
outside the transmitted frame. Each node has a separate random 32-byte key.
The codec accepts a historical key ID only when its injected provider retains
that node's key. It never reads an HTTP `X-Device-Key` or database secret.
Maximum ALERT frame size is 100 bytes. The smallest frame is 40 bytes.

For Python-to-firmware compatibility, the fixed golden vectors in
`tests/test_emergency_protocol.py` use the deliberately public test key
`00 01 ... 1f`, address `1234`, command ID `0102030405060708`, and token
`1011121314151617`. For example, ALERT `Hi` is
`454d0110011234010203040506070810111213141516170248698fddd0e49e57b9ab7f0d1cf62b2c44b3`.
The CHALLENGE_REQ and CHALLENGE fixed vectors exercise the request nonce echo;
LOCAL_TERMINATED and REPORT_RECEIPT vectors exercise the same event identity.

## Opcodes and payloads

| Opcode | Name | Payload |
| --- | --- | --- |
| `01` | CHALLENGE_REQ | Empty. Header token is the request nonce. |
| `02` | CHALLENGE | Eight bytes echoing the request nonce. Header token is the node challenge. |
| `10` | ALERT | 1–60 bytes, strictly decoded UTF-8; no truncation. |
| `11` | STOP | Eight-byte original ALERT command ID. Header command ID is the unique STOP ID. |
| `20` | ACK | One result byte: `01` ACTIVATED, `02` STOPPED, `03` REJECTED_CAPACITY (compatibility), `04` REJECTED_BUSY. Header command ID and token echo the transmitted command. |
| `21` | LOCAL_TERMINATED | Eight bytes: 4-byte boot epoch, then 4-byte local event sequence, each 1–4294967295. Header command ID is the original ALERT ID; token is a report nonce. |
| `22` | REPORT_RECEIPT | Same eight-byte event identity as LOCAL_TERMINATED. Header command ID and token echo that report. |

The event triple `(device identity, boot epoch, local event sequence)` is the
persistent deduplication identity. REPORT_RECEIPT additionally echoes the
original ALERT ID and report nonce so a receiver can correlate the receipt to
one authenticated report. A receipt acknowledges report processing, not alarm
activation or STOP verification. A node must retain and retry its report until
an authenticated matching receipt; stateful retry and acceptance are later work.

CHALLENGE_REQ/CHALLENGE use the command ID being authorized; the challenge
echo binds the node nonce to the request nonce. The simulator gateway service
now implements challenge consumption and send authorization outside this codec.
All-zero freshness tokens are
reserved to catch missing values. No clock field is required on a node.

## Serial envelopes

The bounded ASCII line forms are `TX|EM1|<canonical Base64 frame>`,
`RX|EM1|<canonical Base64 frame>`, `TX_DONE|<16 lowercase hex digits>`, and
`TX_ERROR|<16 lowercase hex digits>|<error code>`. A command ID is encoded as
exactly 16 big-endian hexadecimal digits; zero and values above positive
BIGINT are rejected. Error codes contain 1–32 uppercase ASCII letters,
digits, or underscores and begin with a letter. A line has at most 160 bytes,
excluding one optional trailing LF or CRLF. Base64 must be canonical with
padding and decode to a frame of 40–100 bytes. Existing `RX|STATUS` remains
owned by the current upstream parser and is unchanged.

## Trust boundary

Parsing validates structure. Authentication validates HMAC and the expected
device radio address using a key provided for that device and key version.
Neither step alone authorizes a command or accepts an acknowledgment. The
simulator gateway services check claim generation, challenge consumption,
replay, expiry, reservation state, report identity, and lifecycle transitions.
