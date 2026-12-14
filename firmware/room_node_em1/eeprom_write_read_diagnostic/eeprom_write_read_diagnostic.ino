// Arduino Nano EM1 EEPROM write/read diagnostic.
// Run only on an isolated node using a normal bootloader sketch upload.
// Original EEPROM bytes are backed up in RAM before the first write.
// Each tested byte is restored immediately; the entire backup is verified at end.
// A power loss or a failed EEPROM cell can prevent restoration. Do not use
// Upload Using Programmer, Burn Bootloader, or an EEPROM erase operation.
#include <EEPROM.h>

const int MAX_EEPROM_BYTES = 1024;
const int CONFIG_A_START = 0;
const int CONFIG_A_END = 111;
const int CONFIG_B_START = 128;
const int CONFIG_B_END = 239;
const int KEY_A_START = 44;
const int KEY_A_END = 111;  // Include the CRC derived from key material.
const int KEY_B_START = 172;
const int KEY_B_END = 239;
const uint8_t PATTERNS[] = {0x00, 0xFF, 0x55, 0xAA, 0x5A, 0xA5};

uint8_t original[MAX_EEPROM_BYTES];
uint8_t failedAddressBits[30];  // One bit for each address 0..239.
int eepromBytes = 0;
uint16_t testedAddresses = 0;
uint16_t patternChecks = 0;
uint16_t writeMismatches = 0;
uint16_t restoreMismatches = 0;
uint16_t finalRestoreMismatches = 0;
bool abortedForRestoreFailure = false;
bool testRan = false;
uint8_t runCommandPosition = 0;

static bool isKeyAddress(int address) {
  return (address >= KEY_A_START && address <= KEY_A_END)
      || (address >= KEY_B_START && address <= KEY_B_END);
}

static bool failedBefore(int address) {
  return (failedAddressBits[address / 8] & (1U << (address % 8))) != 0;
}

static void markFailed(int address) {
  failedAddressBits[address / 8] |= (1U << (address % 8));
}

static void printHexByte(uint8_t value) {
  if (value < 16) Serial.print('0');
  Serial.print(value, HEX);
}

static void printFirstWriteFailure(int address, uint8_t expected, uint8_t actual) {
  if (failedBefore(address)) return;
  markFailed(address);
  Serial.print(F("FIRST_WRITE_MISMATCH address="));
  Serial.print(address);
  Serial.print(F(" expected=0x"));
  printHexByte(expected);
  Serial.print(F(" actual="));
  if (isKeyAddress(address)) {
    // A failed write can read back the original radio key byte.
    Serial.print(F("REDACTED_KEY_REGION"));
  } else {
    Serial.print(F("0x"));
    printHexByte(actual);
  }
  Serial.println();
}

static bool testAddress(int address) {
  ++testedAddresses;
  for (uint8_t index = 0; index < sizeof(PATTERNS); ++index) {
    uint8_t expected = PATTERNS[index];
    EEPROM.update(address, expected);
    uint8_t actual = EEPROM.read(address);
    ++patternChecks;
    bool writeFailed = actual != expected;

    // Restore before printing: serial output may take longer than the write.
    EEPROM.update(address, original[address]);
    bool restored = EEPROM.read(address) == original[address];

    if (writeFailed) {
      ++writeMismatches;
      printFirstWriteFailure(address, expected, actual);
    }
    if (!restored) {
      ++restoreMismatches;
      markFailed(address);
      Serial.print(F("RESTORE_MISMATCH address="));
      Serial.println(address);
      return false;
    }
  }
  return true;
}

static void restoreAndVerifyAll() {
  // Verify the whole EEPROM, including addresses outside the test ranges.
  // Retry restoring any changed byte once, then verify the entire image again.
  for (int address = 0; address < eepromBytes; ++address) {
    if (EEPROM.read(address) != original[address])
      EEPROM.update(address, original[address]);
  }
  for (int address = 0; address < eepromBytes; ++address) {
    if (EEPROM.read(address) == original[address]) continue;
    ++finalRestoreMismatches;
    if (address <= CONFIG_B_END) markFailed(address);
    Serial.print(F("FINAL_RESTORE_MISMATCH address="));
    Serial.println(address);
  }
}

static void printSummary() {
  Serial.println(F("--- EEPROM DIAGNOSTIC SUMMARY ---"));
  Serial.print(F("EEPROM_BYTES=")); Serial.println(eepromBytes);
  Serial.print(F("TESTED_ADDRESSES=")); Serial.println(testedAddresses);
  Serial.print(F("PATTERN_CHECKS=")); Serial.println(patternChecks);
  Serial.print(F("WRITE_MISMATCHES=")); Serial.println(writeMismatches);
  Serial.print(F("IMMEDIATE_RESTORE_MISMATCHES=")); Serial.println(restoreMismatches);
  Serial.print(F("FINAL_RESTORE_MISMATCHES=")); Serial.println(finalRestoreMismatches);
  Serial.print(F("TEST_STATUS="));
  Serial.println(abortedForRestoreFailure ? F("ABORTED_AFTER_RESTORE_FAILURE") : F("COMPLETE"));
  Serial.print(F("ORIGINAL_EEPROM_RESTORED="));
  Serial.println(finalRestoreMismatches == 0 ? F("YES_VERIFIED") : F("NO"));
  Serial.print(F("FAILED_ADDRESSES="));
  bool any = false;
  for (int address = CONFIG_A_START; address <= CONFIG_B_END; ++address) {
    if (!failedBefore(address)) continue;
    if (any) Serial.print(',');
    Serial.print(address);
    any = true;
  }
  if (!any) Serial.print(F("NONE"));
  Serial.println();
  Serial.println(F("Credential-region actual values are redacted."));
}

static void runDiagnostic() {
  eepromBytes = EEPROM.length();
  if (eepromBytes < CONFIG_B_END + 1 || eepromBytes > MAX_EEPROM_BYTES) {
    Serial.print(F("ABORT: unsupported EEPROM size="));
    Serial.println(eepromBytes);
    return;
  }

  // No EEPROM write is performed until every original byte is in RAM.
  for (int address = 0; address < eepromBytes; ++address)
    original[address] = EEPROM.read(address);
  Serial.println(F("RAM backup complete; testing configuration slots."));

  for (int address = CONFIG_A_START; address <= CONFIG_B_END; ++address) {
    if (address > CONFIG_A_END && address < CONFIG_B_START) continue;
    if (!testAddress(address)) {
      abortedForRestoreFailure = true;
      break;
    }
  }
  restoreAndVerifyAll();
  testRan = true;
  printSummary();
}

void setup() {
  Serial.begin(9600);
  delay(1000);
  Serial.println(F("EEPROM diagnostic ready. Send RUN to begin the write test."));
  Serial.println(F("Opening Serial Monitor resets the Nano; no writes occur until RUN."));
}

void loop() {
  if (!testRan) {
    while (Serial.available()) {
      char received = (char)Serial.read();
      if (received == '\r' || received == '\n') continue;
      const char command[] = "RUN";
      if (received == command[runCommandPosition]) {
        ++runCommandPosition;
        if (runCommandPosition == 3) {
          runDiagnostic();
          return;
        }
      } else {
        runCommandPosition = received == 'R' ? 1 : 0;
      }
    }
    return;
  }
  delay(3000);
  printSummary();
}
