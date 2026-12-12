/*
 * PhotoBooth Pro — ESP32-S3 USB button trigger
 * --------------------------------------------
 * Same wire protocol as the Arduino Nano sketch (../booth_trigger), ported to the
 * ESP32-S3. The Jetson backend (backend/triggers.py :: ArduinoTrigger) listens for:
 *
 *   TRIG    -> start a capture    (CAPTURE button)
 *   PRINT   -> print last session (PRINT button)
 *   NOISE n -> n input spikes were filtered out since the last report (logged only)
 *
 * The host may send back (newline-terminated):
 *   LED:1 / LED:0   -> "ready" LED on/off (only if PIN_LED is set below)
 *
 * WIRING: each button between its pin and GND. Internal pull-ups are used, so a
 * pressed button reads LOW.
 *
 * WHICH USB SOCKET?  An ESP32-S3 dev board usually has two: one marked "UART"
 * (a CH343/CP210x bridge, shows up as VID 1a86/10c4) and one marked "USB" (the
 * chip's own USB, VID 303a — this booth uses that one, as 303a:1001). Which one
 * carries `Serial` depends on the "USB CDC On Boot" build option. Built WITH it,
 * this sketch prints every event to both the native USB and UART0, so it works in
 * either socket. Built WITHOUT it (the arduino-cli default), `Serial` is UART0
 * only: the board looks alive but nothing reaches a booth plugged into "USB".
 *
 * BUILD: always enable USB CDC On Boot.
 *   Arduino IDE: Board = "ESP32S3 Dev Module", Tools > USB CDC On Boot = Enabled.
 *   arduino-cli:
 *     arduino-cli compile -b esp32:esp32:esp32s3:CDCOnBoot=cdc booth_trigger_esp32s3
 *     arduino-cli upload  -b esp32:esp32:esp32s3:CDCOnBoot=cdc -p /dev/ttyACM0 booth_trigger_esp32s3
 *   Stop the backend first (sudo systemctl stop photobooth) — it holds the port.
 */

// GPIOs chosen to avoid the ESP32-S3's reserved pins: 0/3/45/46 are strapping pins,
// 19/20 are USB D-/D+, 26-37 are flash/PSRAM, 43/44 are UART0 TX/RX.
const int PIN_CAPTURE = 4;
const int PIN_PRINT   = 5;
// Set to a plain GPIO to drive a "ready" LED. Left off by default: the onboard LED
// on most S3 dev boards is an addressable WS2812 on GPIO48, which digitalWrite()
// cannot drive.
const int PIN_LED     = -1;

// A level has to HOLD this long before it counts as a press or a release.
//
// This used to be an edge rate-limit ("no two edges within 40 ms"), which is not a
// debounce: one 5 ms sample at the other level was accepted as a press. The RF
// receiver on this booth produces exactly such spikes, and the booth took a string
// of photos by itself after a cold boot. A real press of the remote holds its
// output for hundreds of milliseconds, so requiring 50 ms costs nothing.
const unsigned long STABLE_MS = 50;
// How long the inputs are watched at boot to learn their resting level.
const unsigned long LEARN_MS  = 400;
// Rejected spikes are reported to the host at most this often, so interference
// shows up in the booth's log instead of as phantom photos.
const unsigned long NOISE_REPORT_MS = 10000;

// When the core is built with USB CDC On Boot, `Serial` is the native-USB CDC and
// UART0 is exposed separately as `Serial0`. Without it, `Serial` IS UART0.
#if ARDUINO_USB_CDC_ON_BOOT
  #define HAVE_SEPARATE_UART 1
#endif

// Both the resting level AND which edge means "pressed" are learned at boot, not
// assumed. A button wired to GND rests HIGH and pulses LOW; the RF remote fitted to
// this booth does the opposite — GPIO4 rests LOW and pulses HIGH — so a hardcoded
// falling edge fired on RELEASE instead of press. Whatever the pin reads at rest is
// "not pressed"; the other level is.
//
// Seeding from the real pin also matters because opening the serial port asserts
// DTR/RTS, which is wired to EN and reboots the chip: assuming HIGH invented a
// falling edge and the booth took a phantom photo every time the backend
// reconnected. Observed doing exactly that.
struct Button {
  int pin;
  const char *msg;
  int stable;             // debounced level
  int candidate;          // level seen at the last poll
  unsigned long since;    // when `candidate` was first seen
  int active;             // the level that means "pressed"
};
Button capBtn = { PIN_CAPTURE, "TRIG",  HIGH, HIGH, 0, LOW };
Button prnBtn = { PIN_PRINT,   "PRINT", HIGH, HIGH, 0, LOW };
unsigned long glitches = 0, lastNoiseReport = 0;

static void learnRest(Button &b);
static void handleButton(Button &b);

static void emit(const char *msg) {
  Serial.println(msg);
#ifdef HAVE_SEPARATE_UART
  Serial0.println(msg);
#endif
}

void setup() {
  Serial.begin(115200);
#ifdef HAVE_SEPARATE_UART
  Serial0.begin(115200);
#endif
  pinMode(PIN_CAPTURE, INPUT_PULLUP);
  pinMode(PIN_PRINT,   INPUT_PULLUP);
  if (PIN_LED >= 0) {
    pinMode(PIN_LED, OUTPUT);
    digitalWrite(PIN_LED, HIGH);        // ready
  }
  // A partial line from the host must not stall the button polling: the default
  // readStringUntil() timeout is a full second.
  Serial.setTimeout(20);
#ifdef HAVE_SEPARATE_UART
  Serial0.setTimeout(20);
#endif
  delay(200);                           // let the USB CDC host side attach first
  learnRest(capBtn);                    // adopt the resting state; see above
  learnRest(prnBtn);
  emit("READY");
}

// The resting level is whatever the pin reads for most of LEARN_MS. A single read
// (as before) could land on a spike, or on the receiver still powering up, and
// learn the polarity backwards for the whole session.
static void learnRest(Button &b) {
  int high = 0, total = 0;
  unsigned long start = millis();
  while (millis() - start < LEARN_MS / 2) {   // two buttons share the boot window
    high += digitalRead(b.pin);
    total++;
    delay(2);
  }
  b.stable = (high * 2 >= total) ? HIGH : LOW;
  b.candidate = b.stable;
  b.since = millis();
  b.active = !b.stable;                 // ...and the other level is a press
}

static void handleButton(Button &b) {
  int v = digitalRead(b.pin);
  unsigned long now = millis();
  if (v != b.candidate) {
    // The level moved. If it had left the debounced level and is now back without
    // ever holding, that was a spike: count it, don't act on it.
    if (b.candidate != b.stable && v == b.stable) glitches++;
    b.candidate = v;
    b.since = now;
    return;
  }
  if (v != b.stable && (now - b.since) >= STABLE_MS) {
    b.stable = v;
    if (v == b.active) emit(b.msg);     // fire on press, whichever level that is
  }
}

static void reportNoise() {
  if (glitches == 0) return;
  unsigned long now = millis();
  if (now - lastNoiseReport < NOISE_REPORT_MS) return;
  lastNoiseReport = now;
  char line[32];
  snprintf(line, sizeof line, "NOISE %lu", glitches);
  emit(line);
  glitches = 0;
}

static void handleHostCommand(Stream &in) {
  if (!in.available()) return;
  String cmd = in.readStringUntil('\n');
  cmd.trim();
  if (PIN_LED < 0) return;
  if (cmd == "LED:1") digitalWrite(PIN_LED, HIGH);
  else if (cmd == "LED:0") digitalWrite(PIN_LED, LOW);
}

void loop() {
  handleButton(capBtn);
  handleButton(prnBtn);
  reportNoise();
  handleHostCommand(Serial);
#ifdef HAVE_SEPARATE_UART
  handleHostCommand(Serial0);
#endif
  delay(5);
}
