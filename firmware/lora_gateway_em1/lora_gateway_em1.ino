#include <SPI.h>
#include <LoRa.h>

// Preserve the supplied SX1278 wiring and radio settings.
#define LORA_SS 10
#define LORA_RST 9
#define LORA_DIO0 2
#define LORA_FREQUENCY 433E6

// Physical EM1 downlink is deliberately disabled until hardware qualification.
#ifndef EM1_HARDWARE_TX_ENABLED
#define EM1_HARDWARE_TX_ENABLED 0
#endif

static uint8_t frame[100];
static char line[162];
static uint8_t lineLength = 0;
static bool overflowing = false;
static const char alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static int8_t sextet(char c) {
  if (c >= 'A' && c <= 'Z') return c - 'A';
  if (c >= 'a' && c <= 'z') return c - 'a' + 26;
  if (c >= '0' && c <= '9') return c - '0' + 52;
  if (c == '+') return 62;
  if (c == '/') return 63;
  return -1;
}

static bool decode64(const char *src, size_t length, uint8_t *out, size_t &count) {
  count = 0;
  if (!length || length % 4 || length > 136) return false;
  for (size_t i = 0; i < length; i += 4) {
    int8_t a = sextet(src[i]), b = sextet(src[i + 1]);
    if (a < 0 || b < 0) return false;
    bool last = i + 4 == length;
    bool pad2 = src[i + 2] == '=', pad3 = src[i + 3] == '=';
    if ((pad2 || pad3) && !last) return false;
    if (pad2 && !pad3) return false;
    int8_t c = pad2 ? 0 : sextet(src[i + 2]);
    int8_t d = pad3 ? 0 : sextet(src[i + 3]);
    if (c < 0 || d < 0 || (pad2 && (b & 15)) || (pad3 && !pad2 && (c & 3))) return false;
    size_t produced = pad2 ? 1 : (pad3 ? 2 : 3);
    if (count + produced > 100) return false;
    out[count++] = (uint8_t)((a << 2) | (b >> 4));
    if (!pad2) out[count++] = (uint8_t)((b << 4) | (c >> 2));
    if (!pad3) out[count++] = (uint8_t)((c << 6) | d);
  }
  return true;
}

static void print64(const uint8_t *data, size_t length) {
  for (size_t i = 0; i < length; i += 3) {
    uint8_t a = data[i], b = i + 1 < length ? data[i + 1] : 0;
    uint8_t c = i + 2 < length ? data[i + 2] : 0;
    Serial.write(alphabet[a >> 2]);
    Serial.write(alphabet[((a & 3) << 4) | (b >> 4)]);
    Serial.write(i + 1 < length ? alphabet[((b & 15) << 2) | (c >> 6)] : '=');
    Serial.write(i + 2 < length ? alphabet[c & 63] : '=');
  }
}

static bool validFrame(const uint8_t *data, size_t length) {
  if (length < 40 || length > 100 || data[0] != 'E' || data[1] != 'M'
      || data[2] != 1 || data[4] == 0 || (data[5] == 0 && data[6] == 0)
      || (data[5] == 255 && data[6] == 255)
      || length != (size_t)(40 + data[23])) return false;
  if (data[7] & 0x80) return false;
  uint8_t id = 0, token = 0;
  for (uint8_t i = 7; i < 15; ++i) id |= data[i];
  for (uint8_t i = 15; i < 23; ++i) token |= data[i];
  if (!id || !token) return false;
  if (data[3] == 1 && data[23] != 0) return false;
  if (data[3] == 2 && data[23] != 8) return false;
  if (data[3] == 0x10 && (data[23] < 1 || data[23] > 60)) return false;
  if (data[3] == 0x11 && data[23] != 8) return false;
  if (data[3] == 0x20 && data[23] != 1) return false;
  if ((data[3] == 0x21 || data[3] == 0x22) && data[23] != 8) return false;
  if (!(data[3] == 1 || data[3] == 2 || data[3] == 0x10 || data[3] == 0x11
        || data[3] == 0x20 || data[3] == 0x21 || data[3] == 0x22)) return false;
  return true; // Authentication belongs to the backend and Room Node.
}

static void printCommandId(const uint8_t *data) {
  static const char hex[] = "0123456789abcdef";
  for (uint8_t i = 7; i < 15; ++i) {
    Serial.write(hex[data[i] >> 4]);
    Serial.write(hex[data[i] & 15]);
  }
}

static void handleLine() {
  if (lineLength < 7 || memcmp(line, "TX|EM1|", 7) != 0) return;
  size_t size = 0;
  if (!decode64(line + 7, lineLength - 7, frame, size) || !validFrame(frame, size)) {
    Serial.println(F("DIAG|TX_INVALID"));
    return;
  }
  if (!EM1_HARDWARE_TX_ENABLED) {
    Serial.print(F("TX_ERROR|")); printCommandId(frame);
    Serial.println(F("|DISABLED"));
    return;
  }
  if (!LoRa.beginPacket()) {
    Serial.print(F("TX_ERROR|")); printCommandId(frame);
    Serial.println(F("|RADIO_BUSY"));
    return;
  }
  if (LoRa.write(frame, size) != size || !LoRa.endPacket()) {
    Serial.print(F("TX_ERROR|")); printCommandId(frame);
    Serial.println(F("|RADIO_ERROR"));
    return;
  }
  // A local radio write is not evidence that the Room Node received the frame.
  if (frame[3] == 0x10 || frame[3] == 0x11) {
    Serial.print(F("TX_DONE|")); printCommandId(frame); Serial.println();
  }
}

void setup() {
  Serial.begin(9600);
  LoRa.setPins(LORA_SS, LORA_RST, LORA_DIO0);
  LoRa.setSPIFrequency(100000);
  if (!LoRa.begin(LORA_FREQUENCY)) {
    while (true) delay(1000);
  }
  LoRa.setSpreadingFactor(7);
  LoRa.setSignalBandwidth(125E3);
  LoRa.setCodingRate4(5);
  LoRa.setSyncWord(0x12);
  LoRa.enableCrc();
  // The host must observe this after a USB reset before starting EM1 workers.
  // The compiled default is status uplink only.
  Serial.println(EM1_HARDWARE_TX_ENABLED ? F("HELLO|EM1|TX_READY")
                                       : F("HELLO|EM1|TX_DISABLED"));
}

void loop() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      if (!overflowing) handleLine();
      lineLength = 0; overflowing = false;
    } else if (lineLength < 160) {
      line[lineLength++] = c;
    } else {
      overflowing = true;
    }
  }
  int packetSize = LoRa.parsePacket();
  if (packetSize <= 0) return;
  if (packetSize > 100) {
    while (LoRa.available()) LoRa.read();
    return;
  }
  size_t count = 0;
  while (LoRa.available() && count < sizeof(frame)) frame[count++] = (uint8_t)LoRa.read();
  if (count >= 7 && memcmp(frame, "STATUS|", 7) == 0) {
    // The STATUS transport is ASCII. Never forward a truncated or corrupted
    // packet as though it were a complete Room Node report.
    uint8_t separators = 0;
    bool printable = true;
    for (size_t i = 0; i < count; ++i) {
      separators += frame[i] == '|';
      if (frame[i] < 32 || frame[i] > 126) printable = false;
    }
    if (separators == 4 && printable) {
      Serial.print(F("RX|")); Serial.write(frame, count); Serial.println();
    } else Serial.println(F("DIAG|RX_INVALID_STATUS"));
  } else if (validFrame(frame, count)) {
    Serial.print(F("RX|EM1|")); print64(frame, count); Serial.println();
  }
}
