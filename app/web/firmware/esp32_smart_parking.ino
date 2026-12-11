/*
 * Firmware ESP32 DevKit V1 - Smart Parking 6 Chỗ (Phương án cơ sở: 1 bo ESP32)
 * Phiên bản không cần cài thư viện ngoài (chỉ dùng <Arduino.h> và <SPI.h> có sẵn)
 *
 * Phần cứng kết nối:
 *   - 6 cảm biến IR ô đỗ: P01..P06 (debounce 400ms)
 *   - 2 cảm biến IR cổng: IN, OUT (debounce 400ms)
 *   - 2 đầu đọc RFID RC522 (IN, OUT) dùng chung bus SPI (SCK=18, MISO=19, MOSI=23), 2 chân SDA/SS riêng
 *   - 2 servo SG90 (IN, OUT): 0° = Đóng, 90° = Mở (điều khiển bằng LEDC PWM tích hợp sẵn trên ESP32)
 *
 * Giao tiếp UART 115200 baud (JSON-lines):
 *   - Chiều lên (ESP32 -> PC): GATE_IR, SLOT_IR, RFID, HEARTBEAT, SLOT_SNAPSHOT, BARRIER_ACK
 *   - Chiều xuống (PC -> ESP32):
 *       {"cmd":"BARRIER","lane":"IN"|"OUT","action":"OPEN"|"CLOSE","angle":90|0}
 *       {"cmd":"SNAPSHOT"}
 */

#include <Arduino.h>
#include <SPI.h>

// ============================================================================
// CẤU HÌNH CHÂN GPIO (ESP32 DevKit V1)
// ============================================================================
// Bus SPI dùng chung cho 2 đầu đọc RFID RC522 (VSPI)
constexpr uint8_t PIN_SPI_SCK  = 18;
constexpr uint8_t PIN_SPI_MISO = 19;
constexpr uint8_t PIN_SPI_MOSI = 23;

// RC522 Cổng VÀO (IN)
constexpr uint8_t PIN_RFID_IN_SS  = 5;
constexpr uint8_t PIN_RFID_IN_RST = 21;

// RC522 Cổng RA (OUT)
constexpr uint8_t PIN_RFID_OUT_SS  = 17;
constexpr uint8_t PIN_RFID_OUT_RST = 22;

// Servo SG90 điều khiển barie
constexpr uint8_t PIN_SERVO_IN  = 13;
constexpr uint8_t PIN_SERVO_OUT = 14;

// Cảm biến IR tại 2 cổng (IN, OUT)
constexpr uint8_t PIN_IR_GATE_IN  = 32;
constexpr uint8_t PIN_IR_GATE_OUT = 33;

// 6 cảm biến IR tại 6 ô đỗ (P01 - P06)
// Lưu ý: GPIO34 là chân input-only (không có pull-up nội bộ trên ESP32),
// phù hợp với module IR LM393/FC-51 có ngõ ra kéo-đẩy hoặc trở kéo lên ngoài.
constexpr uint8_t PIN_IR_SLOTS[6] = {25, 26, 27, 16, 4, 34};
const char* SLOT_IDS[6] = {"P01", "P02", "P03", "P04", "P05", "P06"};

// ============================================================================
// THÔNG SỐ VẬN HÀNH
// ============================================================================
constexpr uint32_t UART_BAUD             = 115200;
constexpr uint32_t IR_DEBOUNCE_MS        = 400UL;   // Chống dội IR 400ms
constexpr uint32_t RFID_COOLDOWN_MS      = 1500UL;  // Chống quẹt lặp liên tục
constexpr uint32_t HEARTBEAT_INTERVAL_MS = 5000UL;  // Gửi HEARTBEAT mỗi 5 giây
constexpr bool     IR_ACTIVE_LOW         = true;    // Module IR xuất LOW khi có vật cản

constexpr int SERVO_IN_CLOSED  = 0;
constexpr int SERVO_IN_OPEN    = 90;
// Servo OUT lắp ngược chiều: 90° = hạ cần đóng (0° vật lý), 0° = nâng cần mở
constexpr int SERVO_OUT_CLOSED = 90;
constexpr int SERVO_OUT_OPEN   = 0;
constexpr size_t RX_BUFFER_SIZE  = 256;

// ============================================================================
// DRIVER SERVO SG90 TỐI GIẢN DÙNG LEDC PWM (KHÔNG CẦN ESP32Servo.h)
// ============================================================================
class SimpleServo {
public:
    SimpleServo(uint8_t pin, uint8_t channel) : _pin(pin), _channel(channel) {}

    void attach(int initialAngle = 0) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
        ledcAttach(_pin, 50, 16);  // 50Hz, 16-bit
#else
        ledcSetup(_channel, 50, 16);
        ledcAttachPin(_pin, _channel);
#endif
        writeAngle(initialAngle);
    }

    void writeAngle(int angle) {
        if (angle < 0) angle = 0;
        if (angle > 180) angle = 180;
        // SG90: 500us (0°) -> 2400us (180°) trên chu kỳ 20000us (50Hz)
        uint32_t pulseUs = 500 + (static_cast<uint32_t>(angle) * 1900UL) / 180UL;
        uint32_t duty = (pulseUs * 65535UL) / 20000UL;
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
        ledcWrite(_pin, duty);
#else
        ledcWrite(_channel, duty);
#endif
    }

private:
    uint8_t _pin;
    uint8_t _channel;
};

// ============================================================================
// DRIVER RFID RC522 TỐI GIẢN DÙNG SPI.h (KHÔNG CẦN MFRC522.h)
// ============================================================================
class SimpleMFRC522 {
public:
    SimpleMFRC522(uint8_t ssPin, uint8_t rstPin) : _ss(ssPin), _rst(rstPin) {}

    void begin() {
        pinMode(_ss, OUTPUT);
        digitalWrite(_ss, HIGH);
        pinMode(_rst, OUTPUT);
        digitalWrite(_rst, HIGH);
        delay(50);

        // Soft reset RC522
        writeReg(REG_COMMAND, CMD_SOFT_RESET);
        delay(50);

        // Cấu hình timer & modulation chuẩn ISO14443A (tương thích MFRC522)
        writeReg(REG_T_MODE, 0x80);
        writeReg(REG_T_PRESCALER, 0xA9);
        writeReg(REG_T_RELOAD_H, 0x03);
        writeReg(REG_T_RELOAD_L, 0xE8);
        writeReg(REG_TX_ASK, 0x40);
        writeReg(REG_MODE, 0x3D);
        antennaOn();
    }

    bool readUid(String& uidOut) {
        byte atqa[2] = {0, 0};
        byte atqaLen = sizeof(atqa);
        if (!requestA(atqa, atqaLen)) {
            return false;
        }
        byte uidBuf[5] = {0};
        if (!anticollCl1(uidBuf)) {
            return false;
        }
        // Kiểm tra BCC checksum (byte 4 = XOR 4 byte UID đầu)
        if ((uidBuf[0] ^ uidBuf[1] ^ uidBuf[2] ^ uidBuf[3]) != uidBuf[4]) {
            return false;
        }

        char formatted[16];
        snprintf(
            formatted,
            sizeof(formatted),
            "%02X:%02X:%02X:%02X",
            uidBuf[0], uidBuf[1], uidBuf[2], uidBuf[3]
        );
        uidOut = String(formatted);
        haltA();
        return true;
    }

private:
    static constexpr byte REG_COMMAND     = 0x01;
    static constexpr byte REG_COM_IEN     = 0x02;
    static constexpr byte REG_COM_IRQ     = 0x04;
    static constexpr byte REG_ERROR       = 0x06;
    static constexpr byte REG_FIFO_DATA   = 0x09;
    static constexpr byte REG_FIFO_LEVEL  = 0x0A;
    static constexpr byte REG_CONTROL     = 0x0C;
    static constexpr byte REG_BIT_FRAMING = 0x0D;
    static constexpr byte REG_MODE        = 0x11;
    static constexpr byte REG_TX_CONTROL  = 0x14;
    static constexpr byte REG_TX_ASK      = 0x15;
    static constexpr byte REG_T_MODE      = 0x2A;
    static constexpr byte REG_T_PRESCALER = 0x2B;
    static constexpr byte REG_T_RELOAD_H  = 0x2C;
    static constexpr byte REG_T_RELOAD_L  = 0x2D;

    static constexpr byte CMD_IDLE        = 0x00;
    static constexpr byte CMD_TRANSCEIVE  = 0x0C;
    static constexpr byte CMD_SOFT_RESET  = 0x0F;

    uint8_t _ss;
    uint8_t _rst;

    void writeReg(byte reg, byte val) {
        SPI.beginTransaction(SPISettings(4000000, MSBFIRST, SPI_MODE0));
        digitalWrite(_ss, LOW);
        SPI.transfer((reg << 1) & 0x7E);
        SPI.transfer(val);
        digitalWrite(_ss, HIGH);
        SPI.endTransaction();
    }

    byte readReg(byte reg) {
        SPI.beginTransaction(SPISettings(4000000, MSBFIRST, SPI_MODE0));
        digitalWrite(_ss, LOW);
        SPI.transfer(((reg << 1) & 0x7E) | 0x80);
        byte val = SPI.transfer(0x00);
        digitalWrite(_ss, HIGH);
        SPI.endTransaction();
        return val;
    }

    void setBitMask(byte reg, byte mask) {
        writeReg(reg, readReg(reg) | mask);
    }

    void clearBitMask(byte reg, byte mask) {
        writeReg(reg, readReg(reg) & (~mask));
    }

    void antennaOn() {
        byte val = readReg(REG_TX_CONTROL);
        if ((val & 0x03) != 0x03) {
            writeReg(REG_TX_CONTROL, val | 0x03);
        }
    }

    bool transceive(const byte* sendData, byte sendLen, byte* backData, byte& backLen, byte validBits = 0) {
        writeReg(REG_COMMAND, CMD_IDLE);
        writeReg(REG_COM_IRQ, 0x7F);
        setBitMask(REG_FIFO_LEVEL, 0x80);  // Flush FIFO

        for (byte i = 0; i < sendLen; i++) {
            writeReg(REG_FIFO_DATA, sendData[i]);
        }
        writeReg(REG_BIT_FRAMING, validBits & 0x07);
        writeReg(REG_COMMAND, CMD_TRANSCEIVE);
        setBitMask(REG_BIT_FRAMING, 0x80);  // StartSend

        uint32_t startMs = millis();
        byte irq = 0;
        while (true) {
            irq = readReg(REG_COM_IRQ);
            if (irq & 0x30) break;  // RxIRq hoặc IdleIRq
            if (irq & 0x01) return false;  // TimerIRq (timeout)
            if (millis() - startMs > 30) return false;
        }
        clearBitMask(REG_BIT_FRAMING, 0x80);

        byte err = readReg(REG_ERROR);
        if (err & 0x13) return false;  // BufferOvfl | ParityErr | ProtocolErr

        byte fifoLen = readReg(REG_FIFO_LEVEL);
        if (fifoLen == 0 || fifoLen > backLen) return false;
        for (byte i = 0; i < fifoLen; i++) {
            backData[i] = readReg(REG_FIFO_DATA);
        }
        backLen = fifoLen;
        return true;
    }

    bool requestA(byte* atqa, byte& atqaLen) {
        byte cmd = 0x26;  // REQA
        byte len = 2;
        bool ok = transceive(&cmd, 1, atqa, len, 7);
        atqaLen = len;
        return ok && len == 2;
    }

    bool anticollCl1(byte* uid5) {
        byte cmd[2] = {0x93, 0x20};
        byte len = 5;
        return transceive(cmd, 2, uid5, len, 0) && len == 5;
    }

    void haltA() {
        byte cmd[4] = {0x50, 0x00, 0x57, 0xCD};
        byte dummy[2] = {0};
        byte len = 2;
        transceive(cmd, 4, dummy, len, 0);
    }
};

// ============================================================================
// CẤU TRÚC DỮ LIỆU & BIẾN TOÀN CỤC
// ============================================================================
struct DebouncedIR {
    uint8_t pin;
    const char* name;
    bool rawState;
    bool stableState;
    uint32_t lastRawChangeMs;
};

DebouncedIR gateIR[2] = {
    {PIN_IR_GATE_IN,  "IN",  false, false, 0},
    {PIN_IR_GATE_OUT, "OUT", false, false, 0}
};

DebouncedIR slotIR[6] = {
    {PIN_IR_SLOTS[0], SLOT_IDS[0], false, false, 0},
    {PIN_IR_SLOTS[1], SLOT_IDS[1], false, false, 0},
    {PIN_IR_SLOTS[2], SLOT_IDS[2], false, false, 0},
    {PIN_IR_SLOTS[3], SLOT_IDS[3], false, false, 0},
    {PIN_IR_SLOTS[4], SLOT_IDS[4], false, false, 0},
    {PIN_IR_SLOTS[5], SLOT_IDS[5], false, false, 0}
};

SimpleMFRC522 rfidIn(PIN_RFID_IN_SS, PIN_RFID_IN_RST);
SimpleMFRC522 rfidOut(PIN_RFID_OUT_SS, PIN_RFID_OUT_RST);

SimpleServo servoIn(PIN_SERVO_IN, 0);
SimpleServo servoOut(PIN_SERVO_OUT, 1);

String lastUidIn = "";
String lastUidOut = "";
uint32_t lastRfidReadInMs = 0;
uint32_t lastRfidReadOutMs = 0;

uint32_t lastHeartbeatMs = 0;
char rxBuffer[RX_BUFFER_SIZE];
size_t rxIndex = 0;

// ============================================================================
// HÀM PHỤ TRỢ ĐỌC CẢM BIẾN & PHÁT JSON
// ============================================================================
bool readIrRaw(uint8_t pin) {
    int level = digitalRead(pin);
    return IR_ACTIVE_LOW ? (level == LOW) : (level == HIGH);
}

void sendGateIrEvent(const char* lane, bool detected) {
    Serial.print("{\"event\":\"GATE_IR\",\"lane\":\"");
    Serial.print(lane);
    Serial.print("\",\"detected\":");
    Serial.print(detected ? "true" : "false");
    Serial.println("}");
}

void sendSlotIrEvent(const char* slotId, bool occupied) {
    Serial.print("{\"event\":\"SLOT_IR\",\"slot_id\":\"");
    Serial.print(slotId);
    Serial.print("\",\"occupied\":");
    Serial.print(occupied ? "true" : "false");
    Serial.println("}");
}

void sendRfidEvent(const char* lane, const String& uid) {
    Serial.print("{\"event\":\"RFID\",\"lane\":\"");
    Serial.print(lane);
    Serial.print("\",\"uid\":\"");
    Serial.print(uid);
    Serial.println("\"}");
}

void sendSlotSnapshot() {
    Serial.print("{\"event\":\"SLOT_SNAPSHOT\",\"slots\":{");
    for (int i = 0; i < 6; i++) {
        Serial.print("\"");
        Serial.print(slotIR[i].name);
        Serial.print("\":");
        Serial.print(slotIR[i].stableState ? "true" : "false");
        if (i < 5) Serial.print(",");
    }
    Serial.println("}}");
}

void sendHeartbeat() {
    Serial.print("{\"event\":\"HEARTBEAT\",\"uptime_ms\":");
    Serial.print(millis());
    Serial.println("}");
}

void sendBarrierAck(const char* lane, const char* action, int angle, const String& turnId) {
    Serial.print("{\"event\":\"BARRIER_ACK\",\"lane\":\"");
    Serial.print(lane);
    Serial.print("\",\"action\":\"");
    Serial.print(action);
    Serial.print("\",\"angle\":");
    Serial.print(angle);
    if (turnId.length() > 0) {
        Serial.print(",\"turn_id\":\"");
        Serial.print(turnId);
        Serial.print("\"");
    }
    Serial.println("}");
}

// ============================================================================
// XỬ LÝ DEBOUNCE IR & RFID
// ============================================================================
void initSensors() {
    pinMode(PIN_IR_GATE_IN, INPUT_PULLUP);
    pinMode(PIN_IR_GATE_OUT, INPUT_PULLUP);

    for (int i = 0; i < 6; i++) {
        if (PIN_IR_SLOTS[i] >= 34) {
            pinMode(PIN_IR_SLOTS[i], INPUT);
        } else {
            pinMode(PIN_IR_SLOTS[i], INPUT_PULLUP);
        }
    }

    delay(50);
    uint32_t now = millis();
    for (int i = 0; i < 2; i++) {
        bool s = readIrRaw(gateIR[i].pin);
        gateIR[i].rawState = s;
        gateIR[i].stableState = s;
        gateIR[i].lastRawChangeMs = now;
    }
    for (int i = 0; i < 6; i++) {
        bool s = readIrRaw(slotIR[i].pin);
        slotIR[i].rawState = s;
        slotIR[i].stableState = s;
        slotIR[i].lastRawChangeMs = now;
    }
}

void pollDebouncedIr() {
    uint32_t now = millis();

    for (int i = 0; i < 2; i++) {
        bool current = readIrRaw(gateIR[i].pin);
        if (current != gateIR[i].rawState) {
            gateIR[i].rawState = current;
            gateIR[i].lastRawChangeMs = now;
        }
        if ((now - gateIR[i].lastRawChangeMs) >= IR_DEBOUNCE_MS && current != gateIR[i].stableState) {
            gateIR[i].stableState = current;
            sendGateIrEvent(gateIR[i].name, gateIR[i].stableState);
        }
    }

    for (int i = 0; i < 6; i++) {
        bool current = readIrRaw(slotIR[i].pin);
        if (current != slotIR[i].rawState) {
            slotIR[i].rawState = current;
            slotIR[i].lastRawChangeMs = now;
        }
        if ((now - slotIR[i].lastRawChangeMs) >= IR_DEBOUNCE_MS && current != slotIR[i].stableState) {
            slotIR[i].stableState = current;
            sendSlotIrEvent(slotIR[i].name, slotIR[i].stableState);
        }
    }
}

void pollRfidReader(SimpleMFRC522& reader, const char* lane, String& lastUid, uint32_t& lastReadMs) {
    String uid;
    if (!reader.readUid(uid)) {
        return;
    }
    uint32_t now = millis();
    if (uid == lastUid && (now - lastReadMs) < RFID_COOLDOWN_MS) {
        return;
    }
    lastUid = uid;
    lastReadMs = now;
    sendRfidEvent(lane, uid);
}

// ============================================================================
// PARSE LỆNH TỪ PC QUA UART
// ============================================================================
String extractJsonString(const String& json, const char* key) {
    String pattern = String("\"") + key + "\"";
    int idx = json.indexOf(pattern);
    if (idx < 0) return "";
    int colon = json.indexOf(':', idx + pattern.length());
    if (colon < 0) return "";
    int q1 = json.indexOf('"', colon + 1);
    if (q1 < 0) return "";
    int q2 = json.indexOf('"', q1 + 1);
    if (q2 < 0) return "";
    return json.substring(q1 + 1, q2);
}

int extractJsonInt(const String& json, const char* key, int fallback) {
    String pattern = String("\"") + key + "\"";
    int idx = json.indexOf(pattern);
    if (idx < 0) return fallback;
    int colon = json.indexOf(':', idx + pattern.length());
    if (colon < 0) return fallback;
    int pos = colon + 1;
    while (pos < static_cast<int>(json.length()) && (json[pos] == ' ' || json[pos] == '\t')) {
        pos++;
    }
    String numStr = "";
    while (pos < static_cast<int>(json.length()) && (isDigit(json[pos]) || json[pos] == '-')) {
        numStr += json[pos++];
    }
    return numStr.length() > 0 ? numStr.toInt() : fallback;
}

void handleSerialCommand(const String& line) {
    String cmd = extractJsonString(line, "cmd");
    cmd.toUpperCase();

    if (cmd == "SNAPSHOT") {
        sendSlotSnapshot();
        return;
    }

    if (cmd == "BARRIER") {
        String lane = extractJsonString(line, "lane");
        lane.toUpperCase();
        String action = extractJsonString(line, "action");
        action.toUpperCase();
        String turnId = extractJsonString(line, "turn_id");

        int defaultAngle = 0;
        if (lane == "IN") {
            defaultAngle = (action == "OPEN") ? SERVO_IN_OPEN : SERVO_IN_CLOSED;
        } else if (lane == "OUT") {
            defaultAngle = (action == "OPEN") ? SERVO_OUT_OPEN : SERVO_OUT_CLOSED;
        }
        int angle = extractJsonInt(line, "angle", -1);
        if (angle < 0) {
            angle = defaultAngle;
        }
        if (angle < 0) angle = 0;
        if (angle > 180) angle = 180;

        if (lane == "IN") {
            servoIn.writeAngle(angle);
            sendBarrierAck("IN", action.c_str(), angle, turnId);
        } else if (lane == "OUT") {
            servoOut.writeAngle(angle);
            sendBarrierAck("OUT", action.c_str(), angle, turnId);
        }
    }
}

void pollSerialRx() {
    while (Serial.available() > 0) {
        char c = static_cast<char>(Serial.read());
        if (c == '\r') continue;
        if (c == '\n') {
            rxBuffer[rxIndex] = '\0';
            if (rxIndex > 0) {
                handleSerialCommand(String(rxBuffer));
            }
            rxIndex = 0;
        } else if (rxIndex < RX_BUFFER_SIZE - 1) {
            rxBuffer[rxIndex++] = c;
        }
    }
}

// ============================================================================
// SETUP & LOOP
// ============================================================================
void setup() {
    Serial.begin(UART_BAUD);
    delay(200);

    servoIn.attach(SERVO_IN_CLOSED);
    servoOut.attach(SERVO_OUT_CLOSED);

    SPI.begin(PIN_SPI_SCK, PIN_SPI_MISO, PIN_SPI_MOSI);
    rfidIn.begin();
    rfidOut.begin();

    initSensors();
    sendSlotSnapshot();
    sendHeartbeat();
    lastHeartbeatMs = millis();
}

void loop() {
    pollSerialRx();
    pollDebouncedIr();
    pollRfidReader(rfidIn, "IN", lastUidIn, lastRfidReadInMs);
    pollRfidReader(rfidOut, "OUT", lastUidOut, lastRfidReadOutMs);

    uint32_t now = millis();
    if (now - lastHeartbeatMs >= HEARTBEAT_INTERVAL_MS) {
        lastHeartbeatMs = now;
        sendHeartbeat();
    }

    delay(10);
}
