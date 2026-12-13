/**
 * LoRa-E5 gas node — USB serial + native LoRaWAN uplink.
 *
 * USB AT dialect (9600) for Jetson bring-up:
 *   AT            -> +AT: OK
 *   AT+TEMP       -> +TEMP: <celsius>   (STM32WLE5 die temp)
 *   AT+VDD        -> +VDD: <volts>V     (VDDA from VREFINT)
 *   AT+GAS        -> +GAS: mq2_mv=..,mq8_mv=..,mq135_mv=..,mq5_mv=..
 *   AT+I2CSCAN    -> +I2C: ... found addresses on PA15/PB15
 *   AT+LORA       -> +LORA: joined|joining|idle ...
 *   AT+JOIN       -> kick OTAA join
 *   AT+VER        -> +VER: rmlab-gas 0.2.0
 *
 * LoRaWAN (US915 / ChirpStack us915_0): OTAA, fPort 10, temp_v1 payload
 * (same binary layout as services/jetson_agent/lora_payload.py).
 */

#include <Arduino.h>
#include <Wire.h>
#include <Adafruit_ADS1X15.h>
#include <STM32LoRaWAN.h>
#include "stm32wlxx_ll_adc.h"
#include "lorawan_keys.h"

static const uint8_t ADS_ADDRS[] = {0x48, 0x49, 0x4A, 0x4B};
static const int PIN_SDA = PA15;
static const int PIN_SCL = PB15;
static const float VDD_FALLBACK = 3.30f;
static const uint8_t LORAWAN_FPORT = 10;
static const unsigned long LORAWAN_TX_INTERVAL_MS = 60000UL;
static const unsigned long JOIN_RETRY_MS = 20000UL;

Adafruit_ADS1115 ads;
bool ads_ok = false;
uint8_t ads_addr = 0;

STM32LoRaWAN modem;
bool lora_begun = false;
bool lora_join_pending = false;
unsigned long last_lora_tx_ms = 0;
unsigned long last_join_attempt_ms = 0;
uint32_t lora_uplinks = 0;
uint32_t lora_join_fails = 0;

String at_line;

int32_t readVddaMv() {
#if defined(AVREF)
  return (int32_t)__LL_ADC_CALC_VREFANALOG_VOLTAGE(analogRead(AVREF), LL_ADC_RESOLUTION_12B);
#else
  return (int32_t)lroundf(VDD_FALLBACK * 1000.0f);
#endif
}

float readDieTempC() {
#if defined(ATEMP)
  const int32_t vdda_mv = readVddaMv();
  const int32_t temp_c =
      (int32_t)__LL_ADC_CALC_TEMPERATURE(vdda_mv, analogRead(ATEMP), LL_ADC_RESOLUTION_12B);
  return (float)temp_c;
#else
  return 0.0f;
#endif
}

float readVddaV() {
  return readVddaMv() / 1000.0f;
}

bool readChannelMv(uint8_t ch, uint16_t *out_mv) {
  if (!ads_ok) {
    return false;
  }
  int16_t raw = ads.readADC_SingleEnded(ch);
  float volts = ads.computeVolts(raw);
  if (volts < 0) {
    volts = 0;
  }
  long mv = lroundf(volts * 1000.0f);
  if (mv > 65535) {
    mv = 65535;
  }
  *out_mv = (uint16_t)mv;
  return true;
}

bool probeAds() {
  ads.setGain(GAIN_TWOTHIRDS);
  for (uint8_t i = 0; i < sizeof(ADS_ADDRS); i++) {
    uint8_t addr = ADS_ADDRS[i];
    if (ads.begin(addr)) {
      ads_ok = true;
      ads_addr = addr;
      return true;
    }
  }
  ads_ok = false;
  ads_addr = 0;
  return false;
}

void replyI2cScan() {
  Serial.print(F("+I2C: sda=PA15 scl=PB15"));
  uint8_t found = 0;
  for (uint8_t addr = 0x03; addr <= 0x77; addr++) {
    Wire.beginTransmission(addr);
    uint8_t err = Wire.endTransmission();
    if (err == 0) {
      Serial.print(F(" 0x"));
      if (addr < 16) {
        Serial.print('0');
      }
      Serial.print(addr, HEX);
      found++;
    }
  }
  if (!found) {
    Serial.print(F(" none"));
  }
  Serial.println();
}

void replyGas() {
  if (!ads_ok) {
    probeAds();
  }
  uint16_t mq2 = 0, mq8 = 0, mq135 = 0, mq5 = 0;
  bool ok =
      readChannelMv(0, &mq2) && readChannelMv(1, &mq8) && readChannelMv(2, &mq135) &&
      readChannelMv(3, &mq5);
  if (!ok) {
    Serial.println(F("+GAS: ERROR ads1115"));
    replyI2cScan();
    return;
  }
  Serial.print(F("+GAS: mq2_mv="));
  Serial.print(mq2);
  Serial.print(F(",mq8_mv="));
  Serial.print(mq8);
  Serial.print(F(",mq135_mv="));
  Serial.print(mq135);
  Serial.print(F(",mq5_mv="));
  Serial.print(mq5);
  Serial.print(F(",addr=0x"));
  if (ads_addr < 16) {
    Serial.print('0');
  }
  Serial.println(ads_addr, HEX);
}

void encodeTempV1(uint8_t out[5], float temp_c, float vdd_v) {
  int16_t temp_x10 = (int16_t)lroundf(temp_c * 10.0f);
  uint16_t vdd_mv = (uint16_t)lroundf(vdd_v * 1000.0f);
  out[0] = 1;  // PROFILE_TEMP_V1
  out[1] = (uint8_t)(temp_x10 & 0xff);
  out[2] = (uint8_t)((temp_x10 >> 8) & 0xff);
  out[3] = (uint8_t)(vdd_mv & 0xff);
  out[4] = (uint8_t)((vdd_mv >> 8) & 0xff);
}

void restrictUs915SubBand0() {
  // ChirpStack region us915_0 listens on channels 0-7 (+ 64).
  for (unsigned i = 8; i < 64; i++) {
    modem.disableChannel(i);
  }
}

bool startJoin() {
  if (!lora_begun) {
    return false;
  }
  if (modem.busy()) {
    return false;
  }
  modem.setAppEui(RMLAB_LORAWAN_APPEUI);
  modem.setAppKey(RMLAB_LORAWAN_APPKEY);
  modem.setDevEui(RMLAB_LORAWAN_DEVEUI);
  restrictUs915SubBand0();
  if (!modem.joinOTAAAsync()) {
    Serial.println(F("+LORA: join start failed"));
    return false;
  }
  lora_join_pending = true;
  last_join_attempt_ms = millis();
  Serial.println(F("+LORA: joining"));
  return true;
}

void replyLora() {
  Serial.print(F("+LORA: "));
  if (!lora_begun) {
    Serial.println(F("down"));
    return;
  }
  if (modem.connected()) {
    Serial.print(F("joined uplinks="));
    Serial.print(lora_uplinks);
  } else if (lora_join_pending || modem.busy()) {
    Serial.print(F("joining"));
  } else {
    Serial.print(F("idle fails="));
    Serial.print(lora_join_fails);
  }
  Serial.print(F(" deveui="));
  Serial.println(RMLAB_LORAWAN_DEVEUI);
}

bool sendLoraUplink() {
  if (!modem.connected() || modem.busy()) {
    return false;
  }
  uint8_t payload[5];
  encodeTempV1(payload, readDieTempC(), readVddaV());
  modem.setPort(LORAWAN_FPORT);
  modem.beginPacket();
  modem.write(payload, sizeof(payload));
  if (modem.endPacketAsync() != (int)sizeof(payload)) {
    Serial.println(F("+LORA: tx queue failed"));
    return false;
  }
  lora_uplinks++;
  last_lora_tx_ms = millis();
  Serial.print(F("+LORA: tx queued temp_v1 "));
  Serial.print(payload[0]);
  Serial.print(' ');
  Serial.print((int16_t)(payload[1] | (payload[2] << 8)) / 10.0f, 1);
  Serial.println(F("C"));
  return true;
}

void maintainLora() {
  if (!lora_begun) {
    return;
  }
  modem.maintain();

  if (lora_join_pending && !modem.busy()) {
    lora_join_pending = false;
    if (modem.connected()) {
      Serial.println(F("+LORA: joined"));
      last_lora_tx_ms = 0;  // send soon
    } else {
      lora_join_fails++;
      Serial.println(F("+LORA: join failed"));
    }
  }

  if (!modem.connected()) {
    if (!lora_join_pending && !modem.busy() &&
        (last_join_attempt_ms == 0 || millis() - last_join_attempt_ms >= JOIN_RETRY_MS)) {
      startJoin();
    }
    return;
  }

  if (!modem.busy() && (last_lora_tx_ms == 0 || millis() - last_lora_tx_ms >= LORAWAN_TX_INTERVAL_MS)) {
    sendLoraUplink();
  }
}

void handleCommand(String cmd) {
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "AT") {
    Serial.println(F("+AT: OK"));
  } else if (cmd == "AT+VER" || cmd == "AT+VER?") {
    Serial.println(F("+VER: rmlab-gas 0.2.0"));
  } else if (cmd == "AT+TEMP" || cmd == "AT+TEMP?") {
    Serial.print(F("+TEMP: "));
    Serial.println(readDieTempC(), 1);
  } else if (cmd == "AT+VDD" || cmd == "AT+VDD?") {
    Serial.print(F("+VDD: "));
    Serial.print(readVddaV(), 2);
    Serial.println(F("V"));
  } else if (cmd == "AT+GAS" || cmd == "AT+GAS?" || cmd == "AT+GAS=?") {
    replyGas();
  } else if (cmd == "AT+I2CSCAN" || cmd == "AT+I2C" || cmd == "AT+I2C?") {
    replyI2cScan();
  } else if (cmd == "AT+LORA" || cmd == "AT+LORA?") {
    replyLora();
  } else if (cmd == "AT+JOIN") {
    if (modem.connected()) {
      Serial.println(F("+LORA: already joined"));
    } else if (!startJoin()) {
      Serial.println(F("+LORA: busy"));
    }
  } else if (cmd == "AT+ID" || cmd.startsWith("AT+ID=")) {
    Serial.print(F("+ID: DevEui, "));
    Serial.println(RMLAB_LORAWAN_DEVEUI);
  } else if (cmd.length() == 0) {
    // ignore
  } else {
    Serial.println(F("+AT: ERROR(-10)"));
  }
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') {
      continue;
    }
    if (c == '\n') {
      handleCommand(at_line);
      at_line = "";
      continue;
    }
    if (at_line.length() < 120) {
      at_line += c;
    }
  }
}

void setup() {
  Serial.begin(9600);
  delay(200);
  analogReadResolution(12);
  Wire.setSDA(PIN_SDA);
  Wire.setSCL(PIN_SCL);
  Wire.begin();

  Serial.println(F("+BOOT: rmlab-gas 0.2.0"));
  Serial.print(F("+BOOT: die "));
  Serial.print(readDieTempC(), 1);
  Serial.print(F(" C vdd "));
  Serial.print(readVddaV(), 2);
  Serial.println(F(" V"));

  if (!probeAds()) {
    Serial.println(F("+BOOT: ADS1115 missing @0x48-0x4B"));
    replyI2cScan();
  } else {
    Serial.print(F("+BOOT: ADS1115 ok @0x"));
    if (ads_addr < 16) {
      Serial.print('0');
    }
    Serial.print(ads_addr, HEX);
    Serial.println(F(" A0=MQ-2 A1=MQ-8 A2=MQ-135 A3=MQ-5"));
  }

  if (modem.begin(US915)) {
    lora_begun = true;
    Serial.println(F("+BOOT: lorawan US915"));
    startJoin();
  } else {
    Serial.println(F("+BOOT: lorawan begin failed"));
  }
}

void loop() {
  maintainLora();
  pollSerial();
  delay(1);
}
