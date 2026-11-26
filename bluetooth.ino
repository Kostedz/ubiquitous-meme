#include <Arduino.h>
#include <Wire.h>
#include <BLEDevice.h>
#include <BLEUtils.h>
#include <BLEServer.h>
#include <BLE2902.h>
#include <LiquidCrystal_I2C.h>
#include <ESP32Servo.h>
#include <string.h>

// CONFIGURATION

#define LCD_ADDR 0x3F
#define SDA_PIN 21
#define SCL_PIN 22
#define BUZZER_PIN 23

#define SERVO_PIN 15
#define DOOR_BUTTON_PIN 18
#define UNLOCKED_LED_PIN 19

// Set LOW if the sensor reads LOW when the door is open.
// Change to HIGH if your sensor reads HIGH when the door is open.
constexpr int DOOR_OPEN_LEVEL = LOW;

LiquidCrystal_I2C lcd(LCD_ADDR, 16, 2);
Servo doorServo;

constexpr int SERVO_LOCKED_ANGLE = 20;
constexpr int SERVO_UNLOCKED_ANGLE = 100;

constexpr int BUZZER_FREQUENCY = 2000;
constexpr int BUZZER_RESOLUTION = 8;
constexpr int BUZZER_CHANNEL = 7;

constexpr int ROWS = 4;
constexpr int COLS = 4;

const int rowPins[ROWS] = {13, 12, 14, 27};
const int colPins[COLS] = {26, 25, 33, 32};

const char keyMap[ROWS][COLS] = {
  {'1', '2', '3', 'A'},
  {'4', '5', '6', 'B'},
  {'7', '8', '9', 'C'},
  {'*', '0', '#', 'D'}
};

constexpr unsigned long MESSAGE_DURATION_MS = 3000;
constexpr unsigned long RESPONSE_TIMEOUT_MS = 10000;
constexpr unsigned long HEARTBEAT_TIMEOUT_MS = 6000;
constexpr unsigned long DEBOUNCE_MS = 30;
constexpr unsigned long DOOR_CLOSE_DELAY_MS = 5000;
constexpr unsigned long DOOR_DEBOUNCE_MS = 30;
constexpr unsigned long DOOR_ALARM_DELAY_MS = 5000;

constexpr char SERVICE_UUID[] =
    "a2305360-b991-417e-990e-7d5b053c989d";

constexpr char CHARACTERISTIC_UUID[] =
    "5a1a970b-4984-45c2-8514-e96aa7f959a8";

constexpr size_t MAX_ID_LENGTH = 6;
constexpr size_t MAX_PASSWORD_LENGTH = 6;

// GLOBAL VARIABLES

BLEServer *bleServer = nullptr;
BLECharacteristic *characteristic = nullptr;

char userId[MAX_ID_LENGTH + 1] = {};
char password[MAX_PASSWORD_LENGTH + 1] = {};

size_t userIdLength = 0;
size_t passwordLength = 0;

bool enteringPassword = false;
bool entryTooLong = false;

bool temporaryMessage = false;
unsigned long messageUntil = 0;

bool waitingForResult = false;
unsigned long requestSentAt = 0;

bool lastServerConnected = false;

volatile bool heartbeatSeen = false;
volatile unsigned long lastHeartbeatAt = 0;

volatile bool accessResultPending = false;
volatile int bleAccessResult = -1;

char lastRawKey = '\0';
char stableKey = '\0';
unsigned long lastChangeTime = 0;

// SERVO, BUZZER, AND DOOR VARIABLES

bool servoAttached = false;
bool buzzerAttached = false;

bool doorUnlocked = false;
bool doorWasOpened = false;
bool closeTimerActive = false;

unsigned long doorCloseStartedAt = 0;

bool stableDoorOpen = false;
bool lastDoorReading = false;
unsigned long lastDoorChangeAt = 0;

// DOOR ALARM VARIABLES

bool doorAlarmTriggered = false;
unsigned long doorOpenedAt = 0;

// FUNCTION DECLARATIONS

void sendCredentials();
void lockDoor();
void unlockDoor();
void updateDoorButton();
void updateDoorLock();
void updateDoorAlarm();
void setBuzzer(bool enabled);
void resetEntry();

// LCD FUNCTIONS

void printLcdLine(int row, const char *message) {
  lcd.setCursor(0, row);

  int i = 0;
  while (message[i] != '\0' && i < 16) {
    lcd.print(message[i]);
    i++;
  }

  while (i < 16) {
    lcd.print(' ');
    i++;
  }
}

void showServerUnavailable() {
  printLcdLine(0, "Server offline");
  printLcdLine(1, "Connect server");
}

bool isServerConnected() {
  if (bleServer == nullptr ||
      bleServer->getConnectedCount() == 0) {
    return false;
  }

  if (!heartbeatSeen) {
    return false;
  }

  return millis() - lastHeartbeatAt < HEARTBEAT_TIMEOUT_MS;
}

void showInputScreen() {
  temporaryMessage = false;

  if (!isServerConnected()) {
    showServerUnavailable();
    return;
  }

  if (entryTooLong) {
    printLcdLine(0, "Entry too long!");
    printLcdLine(1, "Press * to clear");
    return;
  }

  if (!enteringPassword) {
    printLcdLine(0, "Enter User ID:");

    char displayText[17];
    if (userIdLength == 0) {
      snprintf(displayText, sizeof(displayText), "Enter ID digits");
    } else {
      snprintf(displayText, sizeof(displayText), "ID:%s # Next", userId);
    }

    printLcdLine(1, displayText);
  } else {
    printLcdLine(0, "Enter Password:");

    char displayText[17];
    snprintf(
      displayText,
      sizeof(displayText),
      "Pass:%.*s",
      (int)passwordLength,
      "******"
    );

    printLcdLine(1, displayText);
  }
}

void showTemporaryMessage(
    const char *line1,
    const char *line2,
    unsigned long duration = MESSAGE_DURATION_MS
) {
  printLcdLine(0, line1);
  printLcdLine(1, line2);

  temporaryMessage = true;
  messageUntil = millis() + duration;
}

// BUZZER FUNCTIONS
// Arduino-ESP32 core 3.x: ledcWriteTone() is addressed by pin.

void setBuzzer(bool enabled) {
  if (!buzzerAttached) return;

  ledcWriteTone(
    BUZZER_PIN,
    enabled ? BUZZER_FREQUENCY : 0
  );
}

// SERVO AND DOOR FUNCTIONS

void lockDoor() {
  if (servoAttached) {
    doorServo.write(SERVO_LOCKED_ANGLE);
  }

  doorUnlocked = false;
  doorWasOpened = false;
  closeTimerActive = false;
  doorAlarmTriggered = false;

  digitalWrite(UNLOCKED_LED_PIN, LOW);
  setBuzzer(false);

  Serial.println("Door locked. LED OFF.");
}

void updateDoorButton() {
  int pinState = digitalRead(DOOR_BUTTON_PIN);
  bool reading = (pinState == DOOR_OPEN_LEVEL);

  if (reading != lastDoorReading) {
    lastDoorChangeAt = millis();
    lastDoorReading = reading;
  }

  if (millis() - lastDoorChangeAt >= DOOR_DEBOUNCE_MS) {
    if (stableDoorOpen != reading) {
      stableDoorOpen = reading;
      Serial.println(stableDoorOpen ? "Sensor says OPEN" : "Sensor says CLOSED");
    }
  }
}

void unlockDoor() {
  if (servoAttached) {
    doorServo.write(SERVO_UNLOCKED_ANGLE);
  }

  doorUnlocked = true;
  doorWasOpened = stableDoorOpen;
  doorAlarmTriggered = false;

  if (stableDoorOpen) {
    // Door is open: wait for it to close before starting the timer.
    closeTimerActive = false;
    doorOpenedAt = millis();
    Serial.println("Door unlocked while open; waiting for it to close.");
  } else {
    // Door is closed: start the five-second timer immediately.
    closeTimerActive = true;
    doorCloseStartedAt = millis();
    Serial.println("Door unlocked while closed; 5-second timer started.");
  }

  digitalWrite(UNLOCKED_LED_PIN, HIGH);
  setBuzzer(false);

  Serial.println("Door unlocked. LED ON.");
}

void updateDoorLock() {
  if (!doorUnlocked) return;

  if (stableDoorOpen) {
    if (!doorWasOpened) {
      doorWasOpened = true;
      doorOpenedAt = millis();
      doorAlarmTriggered = false;
      Serial.println("Door opened.");
    }

    // Cancel the timer while the door is open.
    closeTimerActive = false;
    return;
  }

  // Door is closed. Start (or restart) the timer if needed.
  if (!closeTimerActive) {
    closeTimerActive = true;
    doorCloseStartedAt = millis();
    Serial.println("Door closed; 5-second lock timer started.");
  }

  if (millis() - doorCloseStartedAt >= DOOR_CLOSE_DELAY_MS) {
    Serial.println("Closed for 5 seconds. Locking.");
    lockDoor();
  }
}


// DOOR ALARM

void updateDoorAlarm() {
  if (!doorUnlocked || !doorWasOpened) {
    setBuzzer(false);
    return;
  }

  if (stableDoorOpen &&
      millis() - doorOpenedAt >= DOOR_ALARM_DELAY_MS &&
      !doorAlarmTriggered) {
    doorAlarmTriggered = true;
    setBuzzer(true);

    Serial.println("WARNING: Door has been open for 5 seconds!");
  }

  if (!stableDoorOpen) {
    if (doorAlarmTriggered) {
      Serial.println("Door closed. Alarm stopped.");
    }

    setBuzzer(false);
  }
}

// ENTRY MANAGEMENT

void resetEntry() {
  userIdLength = 0;
  passwordLength = 0;
  enteringPassword = false;
  entryTooLong = false;

  userId[0] = '\0';
  password[0] = '\0';
}

// BLE SERVER CALLBACKS

class ServerCallbacks : public BLEServerCallbacks {
  void onConnect(BLEServer *server) override {
    Serial.println("BLE client connected.");
    heartbeatSeen = false;
    lastHeartbeatAt = 0;
  }

  void onDisconnect(BLEServer *server) override {
    Serial.println("BLE client disconnected.");

    heartbeatSeen = false;
    lastHeartbeatAt = 0;

    BLEDevice::startAdvertising();
    Serial.println("Advertising restarted.");
  }
};

class CharacteristicCallbacks : public BLECharacteristicCallbacks {
  void onWrite(BLECharacteristic *writtenCharacteristic) override {
    String result = writtenCharacteristic->getValue();

    if (result == "H") {
      lastHeartbeatAt = millis();
      heartbeatSeen = true;
      return;
    }

    if (!isServerConnected()) {
      Serial.println("Ignoring response: server unavailable.");
      return;
    }

    if (result.length() != 1 ||
        (result[0] != '0' && result[0] != '1')) {
      Serial.println("Invalid access result.");
      return;
    }

    bleAccessResult = (result[0] == '1') ? 1 : 0;
    accessResultPending = true;
  }
};

// KEYPAD FUNCTIONS

char scanKeypad() {
  for (int c = 0; c < COLS; c++) {
    digitalWrite(colPins[c], LOW);
    delayMicroseconds(5);

    for (int r = 0; r < ROWS; r++) {
      if (digitalRead(rowPins[r]) == LOW) {
        digitalWrite(colPins[c], HIGH);
        return keyMap[r][c];
      }
    }

    digitalWrite(colPins[c], HIGH);
  }

  return '\0';
}

void handleKey(char key) {
  if (!isServerConnected()) return;
  if (temporaryMessage || waitingForResult) return;
  if (entryTooLong && key != '*') return;

  if (key == '#') {
    if (!enteringPassword) {
      if (userIdLength == 0 || entryTooLong) {
        showTemporaryMessage("Enter a User ID", "Then press #.");
        return;
      }

      enteringPassword = true;
      Serial.println("Enter password, then press #.");
      showInputScreen();
    } else {
      sendCredentials();
    }

    return;
  }

  if (key == '*') {
    if (enteringPassword) {
      passwordLength = 0;
      password[0] = '\0';
    } else {
      userIdLength = 0;
      userId[0] = '\0';
    }

    entryTooLong = false;
    Serial.println("Current field cleared.");
    showInputScreen();
    return;
  }

  if (key < '0' || key > '9') return;

  if (!enteringPassword) {
    if (userIdLength < MAX_ID_LENGTH && !entryTooLong) {
      userId[userIdLength++] = key;
      userId[userIdLength] = '\0';
    } else {
      entryTooLong = true;
      Serial.println("User ID too long.");
    }
  } else {
    if (passwordLength < MAX_PASSWORD_LENGTH && !entryTooLong) {
      password[passwordLength++] = key;
      password[passwordLength] = '\0';
    } else {
      entryTooLong = true;
      Serial.println("Password too long.");
    }
  }

  showInputScreen();
}

// CREDENTIAL HANDLING

void sendCredentials() {
  if (!isServerConnected()) {
    resetEntry();
    showServerUnavailable();
    return;
  }

  if (userIdLength == 0 ||
      passwordLength < 4 ||
      passwordLength > MAX_PASSWORD_LENGTH) {
    resetEntry();
    showTemporaryMessage("Invalid password", "Use 4-6 digits.");
    return;
  }

  char payload[MAX_ID_LENGTH + 1 + MAX_PASSWORD_LENGTH + 1];
  snprintf(payload, sizeof(payload), "%s:%s", userId, password);

  characteristic->setValue(
    reinterpret_cast<const uint8_t *>(payload),
    strlen(payload)
  );

  waitingForResult = true;
  requestSentAt = millis();
  characteristic->notify();

  Serial.println("Credentials sent to Raspberry Pi.");

  resetEntry();
  showTemporaryMessage(
    "Checking access...",
    "Please wait.",
    RESPONSE_TIMEOUT_MS
  );
}

// SETUP

void setup() {
  Serial.begin(19200);

  Wire.begin(SDA_PIN, SCL_PIN);

  lcd.init();
  lcd.backlight();
  lcd.clear();

  for (int r = 0; r < ROWS; r++) {
    pinMode(rowPins[r], INPUT_PULLUP);
  }

  for (int c = 0; c < COLS; c++) {
    pinMode(colPins[c], OUTPUT);
    digitalWrite(colPins[c], HIGH);
  }

  pinMode(DOOR_BUTTON_PIN, INPUT_PULLUP);
  pinMode(UNLOCKED_LED_PIN, OUTPUT);
  digitalWrite(UNLOCKED_LED_PIN, LOW);

  buzzerAttached = ledcAttachChannel(
    BUZZER_PIN,
    BUZZER_FREQUENCY,
    BUZZER_RESOLUTION,
    BUZZER_CHANNEL
  );

  if (buzzerAttached) {
    setBuzzer(false);
    Serial.println("Buzzer initialized on LEDC channel 7.");
  } else {
    Serial.println("ERROR: Buzzer PWM initialization failed.");
  }

  stableDoorOpen = (digitalRead(DOOR_BUTTON_PIN) == DOOR_OPEN_LEVEL);
  lastDoorReading = stableDoorOpen;
  lastDoorChangeAt = millis();

  Serial.println(stableDoorOpen ? "Initial sensor state: OPEN"
                                : "Initial sensor state: CLOSED");

  doorServo.setPeriodHertz(50);

  int servoChannel = doorServo.attach(SERVO_PIN, 1000, 2000);
  servoAttached = doorServo.attached();

  Serial.print("Servo channel: ");
  Serial.println(servoChannel);

  if (servoAttached) {
    Serial.println("Servo initialized successfully.");
    doorServo.write(SERVO_LOCKED_ANGLE);
  } else {
    Serial.println("ERROR: Servo attachment failed.");
  }

  BLEDevice::init("PascalESP32");

  bleServer = BLEDevice::createServer();
  bleServer->setCallbacks(new ServerCallbacks());

  BLEService *service = bleServer->createService(SERVICE_UUID);

  characteristic = service->createCharacteristic(
    CHARACTERISTIC_UUID,
    BLECharacteristic::PROPERTY_READ |
    BLECharacteristic::PROPERTY_WRITE |
    BLECharacteristic::PROPERTY_NOTIFY
  );

  characteristic->addDescriptor(new BLE2902());
  characteristic->setCallbacks(new CharacteristicCallbacks());
  characteristic->setValue("");

  service->start();

  BLEAdvertising *advertising = BLEDevice::getAdvertising();
  advertising->addServiceUUID(SERVICE_UUID);
  advertising->setScanResponse(true);
  advertising->start();

  lastServerConnected = false;
  showServerUnavailable();

  Serial.println("Advertising as PascalESP32.");
  Serial.println("Waiting for authentication server heartbeat.");
}

// MAIN LOOP

void loop() {
  updateDoorButton();
  updateDoorLock();
  updateDoorAlarm();

  bool serverConnected = isServerConnected();

  if (serverConnected != lastServerConnected) {
    lastServerConnected = serverConnected;

    if (serverConnected) {
      Serial.println("Authentication server available.");
      resetEntry();
      waitingForResult = false;
      accessResultPending = false;
      showInputScreen();
    } else {
      Serial.println("Authentication server unavailable.");
      resetEntry();
      waitingForResult = false;
      accessResultPending = false;

      // An authorized door remains unlocked until it has
      // been opened and then closed for five seconds.
      showServerUnavailable();
    }
  }

  char rawKey = scanKeypad();

  if (rawKey != lastRawKey) {
    lastRawKey = rawKey;
    lastChangeTime = millis();
  }

  if (millis() - lastChangeTime >= DEBOUNCE_MS &&
      rawKey != stableKey) {
    stableKey = rawKey;

    if (stableKey != '\0') {
      handleKey(stableKey);
    }
  }

  if (accessResultPending) {
    accessResultPending = false;

    if (isServerConnected()) {
      waitingForResult = false;

      if (bleAccessResult == 1) {
        unlockDoor();
        showTemporaryMessage("Access Granted!", "Welcome.");
      } else {
        showTemporaryMessage("Access Denied!", "Try again.");
      }
    }

    bleAccessResult = -1;
  }

  if (waitingForResult &&
      millis() - requestSentAt >= RESPONSE_TIMEOUT_MS) {
    waitingForResult = false;
    showTemporaryMessage("No response", "Please try again.");
  }

  if (temporaryMessage &&
      (long)(millis() - messageUntil) >= 0) {
    temporaryMessage = false;
    showInputScreen();
  }

  delay(5);
}