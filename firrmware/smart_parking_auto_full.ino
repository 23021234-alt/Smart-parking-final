
#include <Arduino.h>
#include <SPI.h>
#include <MFRC522.h>
#include <ESP32Servo.h>

// ==========================================
// SMART PARKING - HARDWARE TEST
// ESP32 DevKit - USB SERIAL - NO WIFI
// ==========================================

// ==========================================
// 1. RFID RC522
// ==========================================

#define RFID_SCK    18
#define RFID_MISO   19
#define RFID_MOSI   23
#define RFID_RST    27

#define RFID_IN_SS  21
#define RFID_OUT_SS 22

MFRC522 rfidIN(RFID_IN_SS, RFID_RST);
MFRC522 rfidOUT(RFID_OUT_SS, RFID_RST);

// ==========================================
// 2. SERVO SG90
// ==========================================

#define SERVO_IN_PIN  25
#define SERVO_OUT_PIN 26

// ===== CHINH GOC SERVO TAI DAY =====

// Servo cong VAO
const int IN_OPEN   = 90;
const int IN_CLOSED = 0;

// Servo cong RA
const int OUT_OPEN   = 0;
const int OUT_CLOSED = 90;

// ==========================================

Servo servoIN;
Servo servoOUT;

bool servoInReady = false;
bool servoOutReady = false;

// ==========================================
// 3. CAM BIEN IR
// ==========================================

const int irPins[8] = {
  33, // IR cong IN
  32, // IR cong OUT
  13, // O do 1
  14, // O do 2
  16, // O do 3
  17, // O do 4
  34, // O do 5
  35  // O do 6
};

const char* irNames[8] = {
  "GATE IN",
  "GATE OUT",
  "SLOT 1",
  "SLOT 2",
  "SLOT 3",
  "SLOT 4",
  "SLOT 5",
  "SLOT 6"
};

// FC-51 thuong LOW khi phat hien vat
const int IR_DETECTED_LEVEL = LOW;

int lastIR[8];

unsigned long lastStatusTime = 0;
const unsigned long STATUS_INTERVAL = 5000;

// ==========================================
// 4. RFID FUNCTIONS
// ==========================================

void deselectRFID() {
  digitalWrite(RFID_IN_SS, HIGH);
  digitalWrite(RFID_OUT_SS, HIGH);
}

void printUID(MFRC522 &reader) {
  for (byte i = 0; i < reader.uid.size; i++) {
    if (reader.uid.uidByte[i] < 0x10) {
      Serial.print("0");
    }

    Serial.print(reader.uid.uidByte[i], HEX);

    if (i + 1 < reader.uid.size) {
      Serial.print(":");
    }
  }

  Serial.println();
}

void checkRFID(MFRC522 &reader, const char* name) {
  deselectRFID();

  if (!reader.PICC_IsNewCardPresent()) {
    deselectRFID();
    return;
  }

  if (!reader.PICC_ReadCardSerial()) {
    deselectRFID();
    return;
  }

  Serial.print("[RFID ");
  Serial.print(name);
  Serial.print("] UID = ");

  printUID(reader);

  reader.PICC_HaltA();
  reader.PCD_StopCrypto1();

  deselectRFID();
}

void printReaderVersion(
  MFRC522 &reader,
  const char* name
) {
  deselectRFID();

  byte version = reader.PCD_ReadRegister(
    MFRC522::VersionReg
  );

  deselectRFID();

  Serial.print("[RFID ");
  Serial.print(name);
  Serial.print("] VersionReg = 0x");

  if (version < 0x10) {
    Serial.print("0");
  }

  Serial.println(version, HEX);

  if (version == 0x00 || version == 0xFF) {
    Serial.println("FAIL: No valid SPI response");
  } else {
    Serial.println("SPI RESPONSE: Present");
  }
}

void printRFIDDiagnostics() {
  Serial.println();
  Serial.println("----- RFID DIAGNOSTICS -----");

  printReaderVersion(rfidIN, "IN");
  printReaderVersion(rfidOUT, "OUT");
}

// ==========================================
// 5. SERVO FUNCTIONS
// ==========================================

void moveServo(
  Servo &motor,
  bool ready,
  const char* name,
  int angle
) {
  if (!ready) {
    Serial.print("[SERVO ");
    Serial.print(name);
    Serial.println("] FAIL: Not attached");
    return;
  }

  motor.write(constrain(angle, 0, 180));

  Serial.print("[SERVO ");
  Serial.print(name);
  Serial.print("] ANGLE = ");
  Serial.println(angle);

  Serial.println(
    "Check actual physical movement"
  );
}

// ==========================================
// 6. IR FUNCTIONS
// ==========================================

void printIR() {
  Serial.println();
  Serial.println("----- IR STATUS -----");

  for (int i = 0; i < 8; i++) {
    int value = digitalRead(irPins[i]);

    Serial.print(irNames[i]);
    Serial.print(" | GPIO ");
    Serial.print(irPins[i]);
    Serial.print(" | RAW=");
    Serial.print(value);
    Serial.print(" | ");

    if (value == IR_DETECTED_LEVEL) {
      Serial.println("DETECTED");
    } else {
      Serial.println("CLEAR");
    }
  }
}

void checkIRChanges() {
  for (int i = 0; i < 8; i++) {
    int value = digitalRead(irPins[i]);

    if (value != lastIR[i]) {
      lastIR[i] = value;

      Serial.print("[IR CHANGE] ");
      Serial.print(irNames[i]);
      Serial.print(" -> ");

      if (value == IR_DETECTED_LEVEL) {
        Serial.println("DETECTED");
      } else {
        Serial.println("CLEAR");
      }
    }
  }
}

// ==========================================
// 7. SERIAL MENU
// ==========================================

void printMenu() {
  Serial.println();
  Serial.println("========== SMART PARKING TEST ==========");
  Serial.println("1 - OPEN SERVO IN");
  Serial.println("2 - CLOSE SERVO IN");
  Serial.println("3 - OPEN SERVO OUT");
  Serial.println("4 - CLOSE SERVO OUT");
  Serial.println("5 - CHECK ALL IR");
  Serial.println("6 - CHECK RFID DIAGNOSTICS");
  Serial.println("7 - FULL STATUS");
  Serial.println("8 - CLOSE BOTH SERVOS");
  Serial.println("H - SHOW MENU");
  Serial.println("RFID cards are scanned automatically");
  Serial.println("========================================");
}

void printFullStatus() {
  Serial.println();
  Serial.println("========== FULL STATUS ==========");

  printIR();
  printRFIDDiagnostics();

  Serial.print("SERVO IN ATTACHED: ");
  Serial.println(servoInReady ? "YES" : "NO");

  Serial.print("SERVO OUT ATTACHED: ");
  Serial.println(servoOutReady ? "YES" : "NO");

  Serial.print("IN OPEN ANGLE: ");
  Serial.println(IN_OPEN);

  Serial.print("IN CLOSED ANGLE: ");
  Serial.println(IN_CLOSED);

  Serial.print("OUT OPEN ANGLE: ");
  Serial.println(OUT_OPEN);

  Serial.print("OUT CLOSED ANGLE: ");
  Serial.println(OUT_CLOSED);

  Serial.println("=================================");
}

// ==========================================
// 8. HANDLE SERIAL COMMANDS
// ==========================================

void handleCommand(char cmd) {
  switch (cmd) {

    case '1':
      moveServo(
        servoIN,
        servoInReady,
        "IN OPEN",
        IN_OPEN
      );
      break;

    case '2':
      moveServo(
        servoIN,
        servoInReady,
        "IN CLOSED",
        IN_CLOSED
      );
      break;

    case '3':
      moveServo(
        servoOUT,
        servoOutReady,
        "OUT OPEN",
        OUT_OPEN
      );
      break;

    case '4':
      moveServo(
        servoOUT,
        servoOutReady,
        "OUT CLOSED",
        OUT_CLOSED
      );
      break;

    case '5':
      printIR();
      break;

    case '6':
      printRFIDDiagnostics();
      break;

    case '7':
      printFullStatus();
      break;

    case '8':
      moveServo(
        servoIN,
        servoInReady,
        "IN CLOSED",
        IN_CLOSED
      );

      moveServo(
        servoOUT,
        servoOutReady,
        "OUT CLOSED",
        OUT_CLOSED
      );
      break;

    case 'h':
    case 'H':
      printMenu();
      break;

    default:
      Serial.println("Unknown command. Send H");
      break;
  }
}

// ==========================================
// 9. SETUP
// ==========================================

void setup() {
  Serial.begin(115200);
  delay(1500);

  Serial.println();
  Serial.println("SMART PARKING HARDWARE TEST START");

  // ----- INITIALIZE IR -----

  for (int i = 0; i < 8; i++) {
    pinMode(irPins[i], INPUT);
    lastIR[i] = digitalRead(irPins[i]);
  }

  Serial.println("[INIT] IR READY");

  // ----- INITIALIZE SERVOS -----

  servoIN.setPeriodHertz(50);
  servoOUT.setPeriodHertz(50);

 int servoInChannel = servoIN.attach(
  SERVO_IN_PIN,
  500,
  2400
);

servoInReady = servoIN.attached();

Serial.print("Servo IN attach return: ");
Serial.println(servoInChannel);

Serial.print("Servo IN attached: ");
Serial.println(servoInReady ? "YES" : "NO");

  servoOutReady =
    servoOUT.attach(
      SERVO_OUT_PIN,
      500,
      2400
    ) > 0;

  // Servo IN ve goc DONG
  if (servoInReady) {
    servoIN.write(IN_CLOSED);
  }

  // Servo OUT ve goc DONG
  if (servoOutReady) {
    servoOUT.write(OUT_CLOSED);
  }

  Serial.println("[INIT] SERVOS READY");

  // ----- INITIALIZE RFID -----

  pinMode(RFID_IN_SS, OUTPUT);
  pinMode(RFID_OUT_SS, OUTPUT);

  deselectRFID();

  SPI.begin(
    RFID_SCK,
    RFID_MISO,
    RFID_MOSI
  );

  rfidIN.PCD_Init();
  deselectRFID();
  delay(50);

  rfidOUT.PCD_Init();
  deselectRFID();
  delay(50);

  Serial.println("[INIT] RFID READY");

  printRFIDDiagnostics();
  printIR();
  printMenu();

  Serial.println("[READY] Waiting for tests");
}

// ==========================================
// 10. LOOP
// ==========================================

void loop() {

  // ----- SERIAL COMMANDS -----

  while (Serial.available() > 0) {
    char cmd = Serial.read();

    if (
      cmd == '\r' ||
      cmd == '\n' ||
      cmd == ' '
    ) {
      continue;
    }

    handleCommand(cmd);
  }

  // ----- RFID -----

  checkRFID(rfidIN, "IN");
  checkRFID(rfidOUT, "OUT");

  // ----- IR -----

  checkIRChanges();

  // ----- HEARTBEAT -----

  if (
    millis() - lastStatusTime >=
    STATUS_INTERVAL
  ) {
    lastStatusTime = millis();

    Serial.println(
      "[HEARTBEAT] ESP32 RUNNING"
    );
  }

  delay(20);
}
