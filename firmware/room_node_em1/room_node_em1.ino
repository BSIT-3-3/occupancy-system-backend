#include <SPI.h>
#include <LoRa.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <EEPROM.h>
#include <SHA256.h> // Crypto by Rhys Weatherley

// Original Room Node wiring, unchanged.
const byte PIR_PIN = 3, HELP_BUTTON_PIN = 4, BUZZER_PIN = 5;
const byte RED_PIN = 6, GREEN_PIN = 7, BLUE_PIN = 8;
const byte LORA_DIO0 = 2, LORA_RESET = 9, LORA_SS = 10;
const long LORA_FREQUENCY = 433E6;
const unsigned long OCCUPANCY_TIMEOUT = 30000UL;
const unsigned long STATUS_INTERVAL = 7000UL;
const unsigned long BUTTON_DEBOUNCE = 50UL;
const unsigned long CHALLENGE_LIFETIME = 2000UL;
const unsigned long BUZZER_ON_TIME = 500UL;
const unsigned long BUZZER_PERIOD = 1000UL;
const unsigned long BUZZER_MAX_TIME = 30000UL;

LiquidCrystal_I2C lcd(0x27, 16, 2);

// The administrator-authorized local USB installer writes this EEPROM
// configuration. No device key, room identity, or address is compiled in.
struct __attribute__((packed)) NodeConfig {
  char magic[4];             // "EM1C"
  uint8_t version;           // 1
  uint32_t generation;       // monotonic two-slot EEPROM revision
  uint16_t address;          // native AVR EEPROM format, never sent on radio
  char deviceId[21];         // NUL-terminated backend device identity
  char room[12];             // NUL-terminated configured room number
  struct __attribute__((packed)) KeySlot {
    uint8_t id;              // 0 means empty; retain prior key during rotation
    uint8_t material[32];
  } keys[2];
  uint16_t crc;
};

// Two alternating records keep the prior state if power fails during a write.
struct __attribute__((packed)) NodeState {
  char magic[4];             // "EM1S"
  uint32_t generation;
  uint32_t bootEpoch;        // persisted before accepting a challenge
  uint64_t activeAlert;
  uint64_t stoppedThrough;   // monotonic ALERT command-ID tombstone
  uint16_t crc;
};

const int CONFIG_OFFSET = 0;
const int CONFIG_B_OFFSET = 128;
const int STATE_A_OFFSET = 256;
const int STATE_B_OFFSET = STATE_A_OFFSET + sizeof(NodeState);
static_assert(sizeof(NodeConfig) == 112, "EM1 configuration layout changed");
static_assert(sizeof(NodeState) == 30, "EM1 state layout changed");
static_assert(CONFIG_OFFSET + sizeof(NodeConfig) <= CONFIG_B_OFFSET,
              "EM1 configuration slots overlap");
static_assert(CONFIG_B_OFFSET + sizeof(NodeConfig) <= STATE_A_OFFSET,
              "EM1 configuration and state slots overlap");
NodeConfig config;
NodeState state;
int currentConfigOffset = CONFIG_B_OFFSET;
int currentStateOffset = STATE_B_OFFSET;
bool provisioned = false;
bool occupied = false, helpRequested = false;
// A reboot restores the emergency indicators, but never restarts its audible window.
bool buzzerCycleActive = false;
unsigned long buzzerStartedAt = 0;
bool lastButtonReading = HIGH, stableButtonState = HIGH;
unsigned long lastButtonChange = 0, lastMotionTime = 0, lastStatusTime = 0, lastLcdUpdate = 0;
char lastStatus[64] = "";
uint8_t rxFrame[100], txFrame[100];
uint32_t challengeSequence = 0;
struct PendingChallenge {
  bool valid;
  uint64_t commandId;
  uint8_t keyId;
  uint8_t request[8], nonce[8];
  unsigned long issuedAt;
} pending = {false, 0, 0, {0}, {0}, 0};

static uint16_t crc16(const uint8_t *data, size_t length) {
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < length; ++i) {
    crc ^= (uint16_t)data[i] << 8;
    for (uint8_t bit = 0; bit < 8; ++bit)
      crc = crc & 0x8000 ? (crc << 1) ^ 0x1021 : crc << 1;
  }
  return crc;
}

static bool validConfig(const NodeConfig &candidate) {
  if (memcmp(candidate.magic, "EM1C", 4) || candidate.version != 1
      || candidate.generation == 0 || candidate.address == 0 || candidate.address == 65535
      || candidate.deviceId[0] == 0 || !memchr(candidate.deviceId, 0, sizeof(candidate.deviceId))
      || candidate.room[0] == 0 || !memchr(candidate.room, 0, sizeof(candidate.room))
      || crc16((const uint8_t *)&candidate, sizeof(candidate) - 2) != candidate.crc)
    return false;
  if (candidate.keys[0].id == 0 ||
      (candidate.keys[1].id && candidate.keys[1].id == candidate.keys[0].id)) return false;
  for (uint8_t slot = 0; slot < 2; ++slot) {
    if (!candidate.keys[slot].id) continue;
    uint8_t any = 0;
    for (uint8_t i = 0; i < 32; ++i) any |= candidate.keys[slot].material[i];
    if (!any) return false;
  }
  return true;
}

static bool loadConfig() {
  NodeConfig a, b;
  EEPROM.get(CONFIG_OFFSET, a); EEPROM.get(CONFIG_B_OFFSET, b);
  bool va = validConfig(a), vb = validConfig(b);
  if (va && (!vb || (int32_t)(a.generation - b.generation) > 0)) {
    config = a; currentConfigOffset = CONFIG_OFFSET;
  } else if (vb) {
    config = b; currentConfigOffset = CONFIG_B_OFFSET;
  } else return false;
  return true;
}

static const uint8_t *keyFor(uint8_t keyId) {
  for (uint8_t slot = 0; slot < 2; ++slot)
    if (keyId && config.keys[slot].id == keyId) return config.keys[slot].material;
  return NULL;
}

static bool validState(const NodeState &record) {
  return !memcmp(record.magic, "EM1S", 4)
      && crc16((const uint8_t *)&record, sizeof(record) - 2) == record.crc;
}

static bool saveState() {
  NodeState next = state;
  memcpy(next.magic, "EM1S", 4);
  ++next.generation;
  next.crc = crc16((const uint8_t *)&next, sizeof(next) - 2);
  int destination = currentStateOffset == STATE_A_OFFSET ? STATE_B_OFFSET : STATE_A_OFFSET;
  EEPROM.put(destination, next);
  NodeState check;
  EEPROM.get(destination, check);
  if (memcmp(&check, &next, sizeof(next))) return false;
  state = next;
  currentStateOffset = destination;
  return true;
}

static bool loadStateAndAdvanceBoot() {
  NodeState a, b;
  EEPROM.get(STATE_A_OFFSET, a); EEPROM.get(STATE_B_OFFSET, b);
  bool va = validState(a), vb = validState(b);
  if (va && (!vb || (int32_t)(a.generation - b.generation) > 0)) {
    state = a; currentStateOffset = STATE_A_OFFSET;
  } else if (vb) {
    state = b; currentStateOffset = STATE_B_OFFSET;
  } else {
    memset(&state, 0, sizeof(state));
    // An already-provisioned node without durable history cannot safely
    // reconstruct prior command exposure. Require supervised recovery.
    return false;
  }
  if (state.bootEpoch == UINT32_MAX) return false;
  ++state.bootEpoch;
  return saveState();
}

static uint64_t read64(const uint8_t *bytes) {
  uint64_t value = 0;
  for (uint8_t i = 0; i < 8; ++i) value = (value << 8) | bytes[i];
  return value;
}

static void write64(uint8_t *bytes, uint64_t value) {
  for (int8_t i = 7; i >= 0; --i) { bytes[i] = (uint8_t)value; value >>= 8; }
}

static bool nonzero(const uint8_t *bytes, uint8_t length) {
  uint8_t value = 0;
  for (uint8_t i = 0; i < length; ++i) value |= bytes[i];
  return value != 0;
}

static bool validUtf8(const uint8_t *text, uint8_t length) {
  for (uint8_t i = 0; i < length;) {
    uint8_t c = text[i++];
    if (c < 0x80) continue;
    uint8_t count = c >= 0xC2 && c <= 0xDF ? 1 :
                    c >= 0xE0 && c <= 0xEF ? 2 :
                    c >= 0xF0 && c <= 0xF4 ? 3 : 0;
    if (!count || i + count > length) return false;
    uint8_t first = text[i];
    if (c == 0xE0 && first < 0xA0) return false;
    if (c == 0xED && first >= 0xA0) return false;
    if (c == 0xF0 && first < 0x90) return false;
    if (c == 0xF4 && first >= 0x90) return false;
    for (uint8_t j = 0; j < count; ++j)
      if ((text[i++] & 0xC0) != 0x80) return false;
  }
  return true;
}

static void tagFor(const uint8_t *frame, size_t length, uint8_t *tag) {
  static const uint8_t domain[] = {'E', 'M', '1', 0};
  const uint8_t *key = keyFor(frame[4]);
  SHA256 hash;
  hash.resetHMAC(key, 32);
  hash.update(domain, sizeof(domain));
  hash.update(frame, length);
  hash.finalizeHMAC(key, 32, tag, 16);
}

static bool authenticated(const uint8_t *frame, size_t length) {
  if (length < 40 || length > 100 || frame[0] != 'E' || frame[1] != 'M'
      || frame[2] != 1 || keyFor(frame[4]) == NULL
      || ((uint16_t)frame[5] << 8 | frame[6]) != config.address
      || length != (size_t)(40 + frame[23])
      || read64(frame + 7) == 0 || read64(frame + 7) > INT64_MAX
      || !nonzero(frame + 15, 8)) return false;
  uint8_t tag[16], difference = 0;
  tagFor(frame, length - 16, tag);
  for (uint8_t i = 0; i < 16; ++i) difference |= tag[i] ^ frame[length - 16 + i];
  return difference == 0;
}

static void sendSigned(uint8_t opcode, uint8_t keyId, uint64_t commandId,
                       const uint8_t *token, const uint8_t *payload, uint8_t payloadLength) {
  size_t length = 24 + payloadLength + 16;
  txFrame[0] = 'E'; txFrame[1] = 'M'; txFrame[2] = 1; txFrame[3] = opcode;
  txFrame[4] = keyId;
  txFrame[5] = (uint8_t)(config.address >> 8); txFrame[6] = (uint8_t)config.address;
  write64(txFrame + 7, commandId);
  memcpy(txFrame + 15, token, 8);
  txFrame[23] = payloadLength;
  if (payloadLength) memcpy(txFrame + 24, payload, payloadLength);
  tagFor(txFrame, length - 16, txFrame + length - 16);
  if (LoRa.beginPacket()) { LoRa.write(txFrame, length); LoRa.endPacket(); }
}

static void challengeNonce(uint8_t *nonce) {
  ++challengeSequence;
  if (!challengeSequence) { provisioned = false; return; }
  for (uint8_t i = 0; i < 4; ++i) {
    nonce[i] = (uint8_t)(state.bootEpoch >> (24 - i * 8));
    nonce[i + 4] = (uint8_t)(challengeSequence >> (24 - i * 8));
  }
}

static void setRGB(bool red, bool green, bool blue) {
  digitalWrite(RED_PIN, red ? HIGH : LOW);
  digitalWrite(GREEN_PIN, green ? HIGH : LOW);
  digitalWrite(BLUE_PIN, blue ? HIGH : LOW);
}

static void updateBuzzer() {
  bool sound = false;
  if (state.activeAlert != 0 && buzzerCycleActive) {
    unsigned long elapsed = millis() - buzzerStartedAt;
    if (elapsed >= BUZZER_MAX_TIME) buzzerCycleActive = false;
    else sound = elapsed % BUZZER_PERIOD < BUZZER_ON_TIME;
  }
  digitalWrite(BUZZER_PIN, sound ? HIGH : LOW);
}

static void updateOutputs() {
  bool alarm = state.activeAlert != 0;
  updateBuzzer();
  if (alarm) setRGB(true, false, false);
  else if (helpRequested) setRGB(false, false, true);
  else if (occupied) setRGB(true, false, false);
  else setRGB(false, true, false);
}

static void updateLCD(bool force = false) {
  if (!force && millis() - lastLcdUpdate < 500) return;
  lastLcdUpdate = millis();
  lcd.clear(); lcd.setCursor(0, 0); lcd.print(F("Room: ")); lcd.print(config.room);
  lcd.setCursor(0, 1);
  if (state.activeAlert) lcd.print(F("EMERGENCY ACTIVE"));
  else if (helpRequested) lcd.print(F("HELP: REQUESTED"));
  else if (occupied) lcd.print(F("Occupied"));
  else lcd.print(F("Available"));
}

static void sendStatus(bool force = false) {
  if (!provisioned) return;
  char status[64];
  int length = snprintf(status, sizeof(status), "STATUS|%s|%s|%s|%c", config.room,
      occupied ? "OCCUPIED" : "AVAILABLE", helpRequested ? "REQUESTED" : "NONE",
      state.activeAlert ? '1' : '0');
  if (length <= 0 || length >= (int)sizeof(status)) return;
  if (!force && strcmp(status, lastStatus) == 0 && millis() - lastStatusTime < STATUS_INTERVAL) return;
  if (LoRa.beginPacket()) {
    LoRa.write((const uint8_t *)status, length);
    if (LoRa.endPacket()) {
      strcpy(lastStatus, status);
      lastStatusTime = millis();
    }
  }
}

static void handleRadio() {
  int packetSize = LoRa.parsePacket();
  if (packetSize <= 0) return;
  if (packetSize > (int)sizeof(rxFrame)) {
    while (LoRa.available()) LoRa.read();
    return;
  }
  size_t length = 0;
  while (LoRa.available() && length < sizeof(rxFrame)) rxFrame[length++] = (uint8_t)LoRa.read();
  if (!authenticated(rxFrame, length)) return;
  uint64_t commandId = read64(rxFrame + 7);
  uint8_t opcode = rxFrame[3], payloadLength = rxFrame[23];
  if (opcode == 1 && payloadLength == 0) {
    bool retry = pending.valid && pending.commandId == commandId
      && pending.keyId == rxFrame[4]
      && !memcmp(pending.request, rxFrame + 15, 8)
      && millis() - pending.issuedAt <= CHALLENGE_LIFETIME;
    if (!retry) {
      challengeNonce(pending.nonce);
      if (!provisioned) return;
      pending.valid = true; pending.commandId = commandId;
      pending.keyId = rxFrame[4];
      memcpy(pending.request, rxFrame + 15, 8); pending.issuedAt = millis();
    }
    sendSigned(2, pending.keyId, commandId, pending.nonce, pending.request, 8);
    return;
  }
  if (opcode != 0x10 && opcode != 0x11) return;
  if (!pending.valid || pending.commandId != commandId
      || millis() - pending.issuedAt > CHALLENGE_LIFETIME
      || pending.keyId != rxFrame[4]
      || memcmp(pending.nonce, rxFrame + 15, 8)) return;
  pending.valid = false; // A permit is consumed exactly once.
  uint8_t result = 4; // REJECTED_BUSY
  if (opcode == 0x10 && payloadLength >= 1 && payloadLength <= 60
      && validUtf8(rxFrame + 24, payloadLength)) {
    if (commandId > state.stoppedThrough &&
        (state.activeAlert == 0 || state.activeAlert == commandId)) {
      if (state.activeAlert == commandId) result = 1;
      else {
        state.activeAlert = commandId;
        if (!saveState()) { provisioned = false; return; }
        buzzerStartedAt = millis();
        buzzerCycleActive = true;
        result = 1; updateOutputs(); updateLCD(true); sendStatus(true);
      }
    }
  } else if (opcode == 0x11 && payloadLength == 8) {
    uint64_t original = read64(rxFrame + 24);
    if (original != 0 && original <= INT64_MAX) {
      if (original > state.stoppedThrough || state.activeAlert == original) {
        if (original > state.stoppedThrough) state.stoppedThrough = original;
        if (state.activeAlert == original) {
          state.activeAlert = 0;
          buzzerCycleActive = false;
          digitalWrite(BUZZER_PIN, LOW);
        }
        if (!saveState()) { provisioned = false; return; }
        updateOutputs(); updateLCD(true); sendStatus(true);
      }
      result = 2; // STOPPED, including a duplicate STOP after restart.
    }
  }
  sendSigned(0x20, rxFrame[4], commandId, rxFrame + 15, &result, 1);
}

static void handleButton() {
  bool reading = digitalRead(HELP_BUTTON_PIN);
  if (reading != lastButtonReading) {
    lastButtonReading = reading; lastButtonChange = millis();
  }
  if (millis() - lastButtonChange >= BUTTON_DEBOUNCE && reading != stableButtonState) {
    stableButtonState = reading;
    if (reading == LOW) {
      helpRequested = !helpRequested; // Assistance only; never terminates EM1.
      updateOutputs(); updateLCD(true); sendStatus(true);
    }
  }
}

static void handlePIR() {
  if (digitalRead(PIR_PIN) == HIGH) {
    lastMotionTime = millis();
    if (!occupied) { occupied = true; updateOutputs(); updateLCD(true); sendStatus(true); }
  } else if (occupied && millis() - lastMotionTime >= OCCUPANCY_TIMEOUT) {
    occupied = false; updateOutputs(); updateLCD(true); sendStatus(true);
  }
}

static bool blankStateSlots() {
  for (int i = STATE_A_OFFSET; i < STATE_B_OFFSET + (int)sizeof(NodeState); ++i)
    if (EEPROM.read(i) != 0xFF) return false;
  return true;
}

static void installUsbConfig() {
  NodeConfig incoming;
  if (Serial.readBytes((char *)&incoming, sizeof(incoming)) != sizeof(incoming)
      || !validConfig(incoming)) {
    Serial.println(F("EM1I|INVALID")); return;
  }
  bool prior = loadConfig();
  if (prior) {
    if (!provisioned || state.activeAlert || config.generation == UINT32_MAX
        || incoming.generation != config.generation + 1
        || incoming.address != config.address
        || strcmp(incoming.deviceId, config.deviceId)
        || strcmp(incoming.room, config.room)) {
      Serial.println(F("EM1I|CONFLICT")); return;
    }
  } else if (incoming.generation != 1 || !blankStateSlots()) {
    // Never reset possible emergency history after EEPROM corruption.
    Serial.println(F("EM1I|RECOVERY_REQUIRED")); return;
  }
  int destination = prior && currentConfigOffset == CONFIG_OFFSET
      ? CONFIG_B_OFFSET : CONFIG_OFFSET;
  EEPROM.put(destination, incoming);
  NodeConfig check;
  EEPROM.get(destination, check);
  if (memcmp(&check, &incoming, sizeof(incoming))) {
    Serial.println(F("EM1I|CONFIG_WRITE_FAILED")); return;
  }
  if (!prior) {
    memset(&state, 0, sizeof(state));
    currentStateOffset = STATE_B_OFFSET;
    if (!saveState()) {
      Serial.println(F("EM1I|STATE_WRITE_FAILED")); return;
    }
  }
  provisioned = false; // Power-cycle/reopen USB before challenge proof.
  Serial.println(F("EM1I|OK"));
}

static void proveRadioOnUsb() {
  uint8_t request[41]; // key ID, enrollment ID (big-endian), 32-byte nonce
  if (Serial.readBytes((char *)request, sizeof(request)) != sizeof(request)
      || !provisioned || state.activeAlert) {
    Serial.println(F("EM1P|UNAVAILABLE")); return;
  }
  const uint8_t *key = keyFor(request[0]);
  if (!key) { Serial.println(F("EM1P|INVALID_KEY")); return; }
  static const char domain[] = "DEV-PROV-RADIO-v1";
  const uint8_t zero = 0;
  uint8_t proof[32];
  SHA256 hash;
  hash.resetHMAC(key, 32);
  hash.update(domain, sizeof(domain)); // Includes the protocol's NUL byte.
  hash.update(config.deviceId, strlen(config.deviceId));
  hash.update(&zero, 1);
  hash.update(request + 1, 40);
  hash.finalizeHMAC(key, 32, proof, sizeof(proof));
  static const char hex[] = "0123456789abcdef";
  Serial.print(F("EM1P|"));
  for (uint8_t i = 0; i < sizeof(proof); ++i) {
    Serial.write(hex[proof[i] >> 4]); Serial.write(hex[proof[i] & 15]);
  }
  Serial.println();
  memset(proof, 0, sizeof(proof));
}

static void reportUsbIdentity() {
  if (!provisioned) { Serial.println(F("EM1Q|UNPROVISIONED")); return; }
  Serial.print(F("EM1Q|")); Serial.print(config.deviceId);
  Serial.write('|'); Serial.print(config.room);
  Serial.write('|'); Serial.print(config.address);
  Serial.write('|'); Serial.print(config.generation);
  Serial.write('|'); Serial.print(config.keys[0].id);
  Serial.write(','); Serial.print(config.keys[1].id);
  Serial.write('|'); Serial.println(state.activeAlert ? F("ACTIVE") : F("IDLE"));
}

static void handleUsb() {
  static char command[4];
  static uint8_t position = 0;
  while (Serial.available() && position < sizeof(command))
    command[position++] = (char)Serial.read();
  if (position < sizeof(command)) return;
  position = 0;
  if (!memcmp(command, "EM1I", 4)) installUsbConfig();
  else if (!memcmp(command, "EM1P", 4)) proveRadioOnUsb();
  else if (!memcmp(command, "EM1Q", 4)) reportUsbIdentity();
}

void setup() {
  Serial.begin(9600);
  Serial.setTimeout(2000);
  pinMode(PIR_PIN, INPUT); pinMode(HELP_BUTTON_PIN, INPUT_PULLUP);
  pinMode(BUZZER_PIN, OUTPUT);
  pinMode(RED_PIN, OUTPUT); pinMode(GREEN_PIN, OUTPUT); pinMode(BLUE_PIN, OUTPUT);
  digitalWrite(BUZZER_PIN, LOW);
  lcd.init(); lcd.backlight();
  provisioned = loadConfig() && loadStateAndAdvanceBoot();
  if (!provisioned) {
    lcd.clear(); lcd.print(F("EM1 NOT READY"));
    setRGB(false, false, true);
    return;
  }
  LoRa.setPins(LORA_SS, LORA_RESET, LORA_DIO0);
  LoRa.setSPIFrequency(100000);
  if (!LoRa.begin(LORA_FREQUENCY)) {
    provisioned = false;
    lcd.clear(); lcd.print(F("LoRa Failed"));
    return;
  }
  LoRa.setSpreadingFactor(7); LoRa.setSignalBandwidth(125E3);
  LoRa.setCodingRate4(5); LoRa.setSyncWord(0x12);
  LoRa.enableCrc();
  occupied = digitalRead(PIR_PIN) == HIGH;
  lastMotionTime = millis();
  updateOutputs(); updateLCD(true); sendStatus(true);
}

void loop() {
  handleUsb();
  if (!provisioned) return;
  handlePIR(); handleButton(); handleRadio();
  updateBuzzer();
  updateLCD(); sendStatus();
}
