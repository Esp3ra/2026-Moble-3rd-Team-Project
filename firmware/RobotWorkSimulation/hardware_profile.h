#pragma once
// Copy measured values here and review actual wiring before enabling outputs.
// Pins below are the existing UNO sketch's wiring, not a newly approved diagram.
constexpr bool WIRING_VERIFIED = true; // Confirmed by user 2026-11-21.
constexpr bool TIMING_PROFILE_APPROVED = false;
constexpr unsigned long PUSH_MS = 0;
constexpr unsigned long RETRACT_MS = 0;
constexpr unsigned long REVERSAL_MS = 0;
constexpr unsigned long IR1_DELAY_MS = 5700;
constexpr unsigned long IR2_DELAY_MS = 1850;
constexpr unsigned long TRAVEL_LIMIT_MS = 0;
constexpr unsigned long HEARTBEAT_LIMIT_MS = 0;
constexpr unsigned long SENSOR_FILTER_MS = 0;
constexpr unsigned long STEP_HALF_PERIOD_US = 0;
constexpr uint8_t STEP_PIN=5, DIR_PIN=6, ACT_ENA=9, ACT_IN1=7, ACT_IN2=8;
constexpr uint8_t IR1_PIN=4, IR2_PIN=2;
constexpr uint8_t IR_DETECTED=LOW;
// Pallet clamp: former bench D9 servo is now D3; the other remains D10.
constexpr uint8_t CLAMP_SERVO1_PIN=3, CLAMP_SERVO2_PIN=10;
constexpr int CLAMP_OPEN1=38, CLAMP_OPEN2=49, CLAMP_CLOSED1=147, CLAMP_CLOSED2=145;
constexpr int CLAMP_MIN_US=544, CLAMP_MAX_US=2400;
constexpr unsigned long CLAMP_MOVE_MS=2500, CLAMP_UPDATE_MS=20;
