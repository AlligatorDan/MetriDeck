// For the check of MetriDeck on a real board only: an example, not firmware that MetriDeck supports.
// Arduino Mega as a Modbus RTU module on its USB cable. Pin 7: an LED (with its resistor) to ground. Pin 2: a wire to
// ground is "lid closed". What stands at which address is in mega-modbus.yaml.
#include <Arduino.h>

const int LED = 7, LID = 2, SAFE_FAN = 100;     // the safe values and TIMEOUT_MS are also in the description file
const unsigned long TIMEOUT_MS = 2000, SILENCE_MS = 10;
const byte DEVICE_ID = 1;
const unsigned int WHO = 7101, MOST = 16;       // MOST: registers in one answer

int k1 = 0, fan = SAFE_FAN;
unsigned long lastMessage = 0, lastByte = 0;
bool timerRuns = false;
byte message[40], reply[5 + 2 * MOST];
unsigned int length = 0;

void setOutputs(int newK1, int newFan) {
  k1 = newK1;
  fan = newFan;                                 // (only a number here: nothing is connected to it)
  digitalWrite(LED, k1 ? HIGH : LOW);
}

void lookAtTheTime() {
  if (timerRuns && millis() - lastMessage > TIMEOUT_MS) {       // nobody there any more: safe, and wait
    timerRuns = false;
    setOutputs(0, SAFE_FAN);
  }
}

// What stands at an address, for the functions 1 to 4 (coils, discrete inputs, registers, input registers). -1: nothing.
long standsAt(byte function, unsigned int address) {
  const unsigned long seconds = millis() / 1000;
  if (function == 1 && address == 0) return k1;
  if (function == 2 && address == 0) return digitalRead(LID) == LOW ? 0 : 1;
  if (function == 3 && address == 4) return fan;
  if (function == 3 && address == 100) return WHO;
  if (function == 4 && address == 1) return 246;                // 24.6 degC
  if (function == 4 && address == 2) return seconds >> 16;      // the time since it started, in two registers
  if (function == 4 && address == 3) return seconds & 0xFFFF;
  return -1;
}

unsigned int refuse(byte *said, byte number) {
  said[0] |= 0x80;
  said[1] = number;                             // 1: function, 2: address, 3: value
  return 2;
}

// Both without device id and checksum. Gives the length of the answer.
unsigned int answer(const byte *asked, unsigned int size, byte *said) {
  const byte function = asked[0];
  said[0] = function;
  if (function < 1 || function > 6) return refuse(said, 1);
  if (size != 5) return refuse(said, 3);
  const unsigned int address = (unsigned int)asked[1] << 8 | asked[2], value = (unsigned int)asked[3] << 8 | asked[4];
  if (function <= 4) {
    if (value < 1 || value > MOST) return refuse(said, 3);
    said[1] = function <= 2 ? (value + 7) / 8 : 2 * value;
    memset(said + 2, 0, said[1]);
    for (unsigned int n = 0; n < value; n++) {
      const long stands = standsAt(function, address + n);
      if (stands < 0) return refuse(said, 2);
      if (function <= 2) {
        said[2 + n / 8] |= stands << n % 8;
      } else {
        said[2 + 2 * n] = stands >> 8;
        said[3 + 2 * n] = stands & 0xFF;
      }
    }
    return 2 + said[1];
  }
  if (address != (function == 5 ? 0 : 4)) return refuse(said, 2);
  if (function == 5) {
    if (value != 0 && value != 0xFF00) return refuse(said, 3);
    setOutputs(value != 0, fan);
  } else {
    if (value > 100) return refuse(said, 3);
    setOutputs(k1, value);
  }
  memcpy(said, asked, 5);
  return 5;
}

uint16_t crc16(const byte *data, unsigned int size) {
  uint16_t crc = 0xFFFF;
  while (size--) {
    crc ^= *data++;
    for (int bit = 0; bit < 8; bit++) crc = crc & 1 ? crc >> 1 ^ 0xA001 : crc >> 1;
  }
  return crc;
}

void setup() {
  pinMode(LED, OUTPUT);
  pinMode(LID, INPUT_PULLUP);
  setOutputs(0, SAFE_FAN);
  Serial.begin(19200, SERIAL_8E1);
}

void loop() {
  lookAtTheTime();
  while (Serial.available() > 0) {
    const byte c = (byte)Serial.read();
    if (length < sizeof message) message[length] = c;
    if (length <= sizeof message) length++;                     // (one that is too long is no message)
    lastByte = millis();
  }
  if (length == 0 || millis() - lastByte < SILENCE_MS) return;  // silence is the end of a message
  const unsigned int size = length;
  length = 0;
  if (size < 4 || size > sizeof message || message[0] != DEVICE_ID ||
      crc16(message, size - 2) != (uint16_t)(message[size - 2] | (uint16_t)message[size - 1] << 8)) return;
  lastMessage = millis();
  timerRuns = true;
  reply[0] = DEVICE_ID;
  const unsigned int end = 1 + answer(message + 1, size - 3, reply + 1);
  const uint16_t crc = crc16(reply, end);
  reply[end] = crc & 0xFF;
  reply[end + 1] = crc >> 8;
  Serial.write(reply, end + 2);
}
