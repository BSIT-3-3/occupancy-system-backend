# EM1 Arduino Nano firmware candidates

The sketches in [room_node_em1](room_node_em1/room_node_em1.ino) and
[lora_gateway_em1](lora_gateway_em1/lora_gateway_em1.ino) replace the supplied
unauthenticated `CMD|ROOM|EMERGENCY_ON/OFF` sketch protocol. They preserve its
PIR, assistance button, LCD, LED, buzzer, seven-second status report, 433 MHz
radio settings, and LoRa pins. An EM1 command is a binary frame on radio and a
`TX|EM1|<Base64>` envelope on the gateway's 9600-baud USB serial link.

## Current deployment gate

For physical onboarding and the two-laptop controlled test, see
[physical-hardware-test.md](physical-hardware-test.md).

`EM1_HARDWARE_TX_ENABLED` is **0** in the gateway sketch. It returns
`TX_ERROR|<command ID>|DISABLED` for EM1 downlink. Physical provisioning and
Bridge transmission each require explicit development-test gates.
Do not flash these sketches as an operational
emergency system. Compilation is a syntax and size check, not radio, timing,
power-loss, alarm, or security validation on hardware.

## Libraries and build

- Arduino AVR Boards 1.8.8, `arduino:avr:nano` (ATmega328P).
- LoRa 0.8.0 by Sandeep Mistry.
- LiquidCrystal_I2C 2.0.0 by Martin Kubovčík and Frank de Brabander.
- Crypto 0.4.0 by Rhys Weatherley (`SHA256.h`).
- Built-in SPI, Wire, and EEPROM.

Install those libraries in Arduino IDE or Arduino CLI. Compile each sketch
for **Arduino Nano**, selecting the actual processor/bootloader variant of the
board. These sketches were compiled locally with Arduino CLI and
`arduino:avr:nano`; no upload or physical transmission was performed.

## Node configuration and persistence

The node intentionally contains no device ID, radio address, or key constant.
It expects a versioned, CRC-protected `NodeConfig` in EEPROM with assigned room
number, independent radio address, and up to two per-node 32-byte radio key
versions. The supervised USB installer writes it and initializes the
two-slot `NodeState` before first use. Invalid or missing EEPROM data makes
the node display `EM1 NOT READY` and refuse radio commands/status.

The state alternates between EEPROM slots before sending an ACK. It retains a
boot epoch, the one active ALERT ID, and a monotonic STOP tombstone through
restart. The node accepts a command only after verifying EM1 HMAC-SHA-256 and
the address/key version, with a matching recent challenge nonce. The help
button toggles assistance only. ALERT and STOP produce authenticated automatic
ACKs; only an administrator action through Emergency Control creates STOP.

## Hardware preparation before qualified testing

Keep the original pin assignments: PIR D3, assistance D4, buzzer D5, RGB
D6/D7/D8, SX1278 DIO0 D2, RESET D9, NSS D10, hardware SPI D11-D13, and the
existing I2C LCD. Confirm the LCD address is 0x27. Confirm the exact radio
module's voltage and power needs. A 5 V Nano requires suitable level shifting
on its outputs to a 3.3 V SX1278 and an adequate 3.3 V radio supply. Do not
connect the module to 5 V logic directly. Use matched antennas and local radio
settings. The gateway board and USB serial port must be identified before any
physical adapter can be enabled.

The remaining qualification includes key rotation/revocation on actual hardware,
EEPROM corruption and power-loss tests, radio packet loss/retry and airtime
measurements, bounded challenge and ACK timings, buzzer duration/failsafe policy,
restart behavior, occupancy and assistance verification, and a controlled
physical Bridge test.
The current 2-second poll, 30-second lease, 4-second ACK timeout and three
attempts are simulation defaults, not validated SX1278 settings.
