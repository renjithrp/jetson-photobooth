/*
 * PhotoBooth Pro — Arduino Nano USB button trigger
 * -------------------------------------------------
 * Prints a line over USB serial when a button is pressed. The Jetson booth backend
 * (backend/triggers.py :: ArduinoTrigger) listens for these lines:
 *
 *   TRIG   -> start a capture   (CAPTURE button, pin D2 -> GND)
 *   PRINT  -> print last session (PRINT button,   pin D3 -> GND)
 *
 * The host may also send us commands (newline-terminated):
 *   LED:1 / LED:0   -> turn the "ready" LED on D13 on/off
 *
 * Wiring: each button between the pin and GND (internal pull-ups used, so pressed = LOW).
 * Baud must match settings.trigger.arduino_baud (default 115200).
 */

const int PIN_CAPTURE = 2;
const int PIN_PRINT   = 3;
const int PIN_LED     = 13;
// A level has to HOLD this long before it counts. (This used to be an edge
// rate-limit, which let a single 5 ms spike through as a press — see the ESP32-S3
// sketch, where that took photos by itself.)
const unsigned long STABLE_MS = 50;

struct Button {
  int pin;
  const char *msg;
  int stable;             // debounced level
  int candidate;          // level seen at the last poll
  unsigned long since;    // when `candidate` was first seen
};
Button capBtn = { PIN_CAPTURE, "TRIG",  HIGH, HIGH, 0 };
Button prnBtn = { PIN_PRINT,   "PRINT", HIGH, HIGH, 0 };

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(20);                // a partial host line must not stall polling
  pinMode(PIN_CAPTURE, INPUT_PULLUP);
  pinMode(PIN_PRINT,   INPUT_PULLUP);
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);          // ready
  delay(50);
  // Start from what the pins really read. Assuming HIGH turned a button held (or a
  // line low) at power-up into a phantom press.
  capBtn.stable = capBtn.candidate = digitalRead(PIN_CAPTURE);
  prnBtn.stable = prnBtn.candidate = digitalRead(PIN_PRINT);
  Serial.println("READY");
}

void handleButton(Button &b) {
  int v = digitalRead(b.pin);
  unsigned long now = millis();
  if (v != b.candidate) {
    b.candidate = v;
    b.since = now;
    return;
  }
  if (v != b.stable && (now - b.since) >= STABLE_MS) {
    b.stable = v;
    if (v == LOW) Serial.println(b.msg);  // fire on press (LOW = pressed with pull-up)
  }
}

void loop() {
  handleButton(capBtn);
  handleButton(prnBtn);

  // optional host -> device commands (LED control)
  if (Serial.available()) {
    String cmd = Serial.readStringUntil('\n');
    cmd.trim();
    if (cmd == "LED:1") digitalWrite(PIN_LED, HIGH);
    else if (cmd == "LED:0") digitalWrite(PIN_LED, LOW);
  }
  delay(5);
}
