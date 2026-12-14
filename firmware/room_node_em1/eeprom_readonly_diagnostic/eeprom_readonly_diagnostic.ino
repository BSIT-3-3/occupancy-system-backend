// Read-only EM1 EEPROM inspection for an Arduino Nano Room Node.
// This sketch does not call EEPROM.write, EEPROM.update, EEPROM.put, or clear.
// It prints slot validity only; identities, keys, and emergency IDs stay private.
#include <EEPROM.h>
#include <string.h>

struct __attribute__((packed)) NodeConfig {
  char magic[4];
  uint8_t version;
  uint32_t generation;
  uint16_t address;
  char deviceId[21];
  char room[12];
  struct __attribute__((packed)) KeySlot {
    uint8_t id;
    uint8_t material[32];
  } keys[2];
  uint16_t crc;
};

struct __attribute__((packed)) NodeState {
  char magic[4];
  uint32_t generation;
  uint32_t bootEpoch;
  uint64_t activeAlert;
  uint64_t stoppedThrough;
  uint16_t crc;
};

static_assert(sizeof(NodeConfig) == 112, "Unexpected EM1 configuration size");
static_assert(sizeof(NodeState) == 30, "Unexpected EM1 state size");

const int CONFIG_A_OFFSET = 0;
const int CONFIG_B_OFFSET = 128;
const int STATE_A_OFFSET = 256;
const int STATE_B_OFFSET = 286;
const int REQUIRED_EEPROM_BYTES = 316;

static uint16_t crc16(const uint8_t *data, size_t length) {
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < length; ++i) {
    crc ^= (uint16_t)data[i] << 8;
    for (uint8_t bit = 0; bit < 8; ++bit)
      crc = crc & 0x8000 ? (crc << 1) ^ 0x1021 : crc << 1;
  }
  return crc;
}

static bool blank(int offset, int length) {
  for (int i = 0; i < length; ++i)
    if (EEPROM.read(offset + i) != 0xFF) return false;
  return true;
}

static void printConfigStatus(const __FlashStringHelper *label, int offset) {
  Serial.print(label);
  if (blank(offset, sizeof(NodeConfig))) {
    Serial.println(F("BLANK"));
    return;
  }
  NodeConfig record;
  EEPROM.get(offset, record);
  bool valid = memcmp(record.magic, "EM1C", 4) == 0
      && record.version == 1 && record.generation != 0
      && record.address != 0 && record.address != 65535
      && record.deviceId[0] != 0
      && memchr(record.deviceId, 0, sizeof(record.deviceId)) != NULL
      && record.room[0] != 0
      && memchr(record.room, 0, sizeof(record.room)) != NULL
      && record.keys[0].id != 0
      && (!record.keys[1].id || record.keys[1].id != record.keys[0].id)
      && crc16((const uint8_t *)&record, sizeof(record) - 2) == record.crc;
  if (valid) {
    for (uint8_t slot = 0; slot < 2; ++slot) {
      if (!record.keys[slot].id) continue;
      uint8_t any = 0;
      for (uint8_t i = 0; i < 32; ++i) any |= record.keys[slot].material[i];
      if (!any) valid = false;
    }
  }
  Serial.println(valid ? F("VALID") : F("INVALID"));
}

static void printStateStatus(const __FlashStringHelper *label, int offset) {
  Serial.print(label);
  if (blank(offset, sizeof(NodeState))) {
    Serial.println(F("BLANK"));
    return;
  }
  NodeState record;
  EEPROM.get(offset, record);
  bool valid = memcmp(record.magic, "EM1S", 4) == 0
      && crc16((const uint8_t *)&record, sizeof(record) - 2) == record.crc;
  Serial.println(valid ? F("VALID") : F("INVALID"));
}

void setup() {
  Serial.begin(9600);
  delay(1000);
  Serial.print(F("EEPROM_BYTES="));
  Serial.println(EEPROM.length());
  if (EEPROM.length() < REQUIRED_EEPROM_BYTES) {
    Serial.println(F("LAYOUT=TOO_SMALL"));
    return;
  }
  Serial.println(F("LAYOUT=NON_OVERLAPPING"));
  printConfigStatus(F("CONFIG_A="), CONFIG_A_OFFSET);
  printConfigStatus(F("CONFIG_B="), CONFIG_B_OFFSET);
  printStateStatus(F("STATE_A="), STATE_A_OFFSET);
  printStateStatus(F("STATE_B="), STATE_B_OFFSET);
}

void loop() {}
