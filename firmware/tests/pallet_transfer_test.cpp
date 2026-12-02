#include <cassert>
#include <cstdlib>
#include <iostream>
#include <string>

#ifdef _MSC_VER
#define strtok_r strtok_s
#endif
#include "RobotWorkSimulation.ino"

SerialStub Serial;

namespace {
unsigned long simulatedMs = 0;
uint8_t pins[20]{};
unsigned stepPulses = 0;
unsigned actuatorStarts = 0;

std::string send(const std::string& line) {
  Serial.output.clear();
  Serial.input += line + '\n';
  while (Serial.available()) loop();
  return Serial.output;
}

void expect(const std::string& response, const char* text) {
  if (response.find(text) == std::string::npos) {
    std::cerr << "Expected " << text << " in: " << response << '\n';
    std::exit(1);
  }
}

void tick(unsigned long duration) {
  simulatedMs += duration;
  loop();
}

void stopAtIR1() {
  expect(send("C 42 1 1 DISP"), "RUN OK");
  tick(PUSH_MS);
  tick(REVERSAL_MS);
  tick(RETRACT_MS);
  expect(Serial.output, "DONE DISP_TIMER");

  expect(send("C 42 1 2 ASM"), "RUN OK");
  tick(1);
  assert(stepPulses > 0);
  pins[IR1_PIN] = IR_DETECTED;
  loop();
  tick(SENSOR_FILTER_MS);
  tick(IR1_DELAY_MS);
  expect(Serial.output, "DONE IR1_STOP");
  assert(pins[STEP_PIN] == HIGH && pins[ACT_ENA] == 0);
}
}  // namespace

unsigned long millis() { return simulatedMs; }
unsigned long micros() { return simulatedMs * 1000UL; }
void pinMode(uint8_t pin, uint8_t mode) {
  if (mode == INPUT_PULLUP) pins[pin] = HIGH;
}
int digitalRead(uint8_t pin) { return pins[pin]; }
void digitalWrite(uint8_t pin, uint8_t value) {
  if (pin == STEP_PIN && pins[pin] == HIGH && value == LOW) ++stepPulses;
  pins[pin] = value;
}
void analogWrite(uint8_t pin, uint8_t value) {
  if (pin == ACT_ENA && value != 0) ++actuatorStarts;
  pins[pin] = value;
}

int main(int argc, char** argv) {
  if (argc != 2) return 2;
  const std::string scenario = argv[1];
  setup();
  expect(send("V1 SYNC 42"), "V1 OK 42");
  tick(SENSOR_FILTER_MS);

  if (scenario == "expired-dispense") {
    simulatedMs = HEARTBEAT_LIMIT_MS + 1;
    expect(send("C 42 1 1 DISP"), "FAIL BAD_TRANSITION");
    assert(actuatorStarts == 0 && stepPulses == 0);
    return 0;
  }

  stopAtIR1();
  const auto pulsesAtStop = stepPulses;
  if (scenario == "timely-heartbeat") {
    simulatedMs = HEARTBEAT_LIMIT_MS - 1;
    expect(send("H 42"), "V1 ALIVE 42");
    tick(2);
    assert(stepPulses == pulsesAtStop);
    expect(send("C 42 1 3 END"), "RUN OK");
    tick(1);
    assert(stepPulses > pulsesAtStop);
    return 0;
  }

  // Queue a complete line on the first loop after the deadline. Checking
  // only after reading it used to let H or SYNC refresh the expired session.
  simulatedMs = HEARTBEAT_LIMIT_MS + 1;
  if (scenario == "late-heartbeat") {
    expect(send("H 42"), "ERR WATCHDOG");
  } else if (scenario == "late-sync") {
    expect(send("V1 SYNC 43"), "ERR SESSION_BUSY");
  } else {
    return 2;
  }
  expect(send("C 42 1 3 END"), "FAIL BAD_TRANSITION");
  tick(1);
  assert(stepPulses == pulsesAtStop && pins[STEP_PIN] == HIGH);
}
