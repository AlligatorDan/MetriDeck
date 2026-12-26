// For the check of MetriDeck on real boards only: an example, not firmware that MetriDeck supports.
// Arduino Mega and STM32 Nucleo. Pin 7: an LED (with its resistor) to ground. Pin 2: a wire to ground is "lid closed".
#include <Arduino.h>

#if defined(ARDUINO_ARCH_AVR)
const char NAME[] = "mega-text";
#else
const char NAME[] = "nucleo-text";
#endif
const int LED = 7, LID = 2, SAFE_FAN = 100;     // the safe values are also in the description file

int k1 = 0, fan = SAFE_FAN;
unsigned long lastAlive = 0, aliveFor = 0;      // aliveFor 0: the timer does not run
char line[40];
unsigned int length = 0;

void setOutputs(int newK1, int newFan) {
  k1 = newK1;
  fan = newFan;                                 // (only a number here: nothing is connected to it)
  digitalWrite(LED, k1 ? HIGH : LOW);
}

void lookAtTheTime() {
  if (aliveFor != 0 && millis() - lastAlive > aliveFor) {       // nobody there any more: safe, and wait
    aliveFor = 0;
    setOutputs(0, SAFE_FAN);
  }
}

void change(int newK1, int newFan, bool toSafe) {
  if (!toSafe && aliveFor == 0) {
    Serial.println("ERR ALIVE has to come first");              // nothing would switch it off again
  } else {
    setOutputs(newK1, newFan);
    Serial.println("OK");
  }
}

void answer(const char *command) {
  long number;
  unsigned long ms;
  char rest, reply[60];
  lookAtTheTime();                              // (the command may have waited here for long)
  if (strcmp(command, "ID?") == 0) {
    Serial.println(NAME);
  } else if (strcmp(command, "STATUS?") == 0) {
    snprintf(reply, sizeof reply, "K1=%d FAN=%d T=24.6 LID=%d", k1, fan, digitalRead(LID) == LOW ? 0 : 1);
    Serial.println(reply);
  } else if (strcmp(command, "K1 0") == 0 || strcmp(command, "K1 1") == 0) {
    change(command[3] == '1', fan, command[3] == '0');
  } else if (sscanf(command, "FAN %ld%c", &number, &rest) == 1 && number >= 0 && number <= 100) {
    change(k1, (int)number, number == SAFE_FAN);
  } else if (sscanf(command, "ALIVE %lu%c", &ms, &rest) == 1 && ms > 0) {
    lastAlive = millis();
    aliveFor = ms;
    Serial.println("OK");
  } else {
    Serial.println("ERR unknown command");
  }
}

void setup() {
  pinMode(LED, OUTPUT);
  pinMode(LID, INPUT_PULLUP);
  setOutputs(0, SAFE_FAN);
  Serial.begin(115200);
}

void loop() {
  lookAtTheTime();
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      line[length < sizeof line ? length : 0] = '\0';           // (a line that is too long is no command)
      length = 0;
      answer(line);
    } else if (c != '\r') {
      if (length < sizeof line) line[length] = c;
      if (length <= sizeof line) length++;
    }
  }
}
