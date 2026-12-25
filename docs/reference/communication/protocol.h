// 串口帧、命令和 TLV 的线路定义。多字节值统一小端。
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

// ============================================================
// 1. 基础帧格式及参数
// ============================================================
// 线路顺序为 SOF(2 B)、SEQ(2 B)、CMD(1 B)、LEN(2 B)、Payload(0～512 B)、CRC16(2 B)。
// LEN 只计算 Payload。CRC 从 SEQ 算到 Payload 末尾，低字节先发。
// TLV 由 TAG(1 B)、LEN(1 B)、VALUE 组成。bool 线上占 1 B，只接受 0 或 1。
#define PROTOCOL_SOF_FIRST           0xAA                                              // 帧头第 1 个字节。
#define PROTOCOL_SOF_SECOND          0x55                                              // 帧头第 2 个字节。
#define PROTOCOL_HEADER_SIZE         7                                                 // 固定帧头长度，含 SOF、SEQ、CMD 和 LEN，单位 B。
#define PROTOCOL_FRAME_OVERHEAD      9                                                 // 固定开销，含帧头和 CRC，单位 B。
#define PROTOCOL_MAX_PAYLOAD         512                                               // 最大 Payload 长度，单位 B。
#define PROTOCOL_MAX_FRAME           (PROTOCOL_MAX_PAYLOAD + PROTOCOL_FRAME_OVERHEAD)  // 最大整帧长度，单位 B。
#define PROTOCOL_TLV_HEADER_SIZE     2                                                 // TAG 和 LEN 合计长度，单位 B。
#define PROTOCOL_REPORT_PAYLOAD_SIZE 61                                                // 固定上报 Payload 长度，单位 B。

// ============================================================
// 2. CMD 命令定义
// ============================================================
enum {
    CMD_RAM_DATA_SET      = 0x01,  // 高频设置电机或两路舵机目标，不回复。
    CMD_RAM_DATA_SET_RESP = 0x02,  // 设置 RAM 控制或配置，回复结果和已接收的值。
    CMD_RAM_DATA_REPORT   = 0x03,  // 下位机周期上报，需同 SEQ 的空响应确认。
    CMD_NVS_DATA_SET      = 0x04,  // 保存 NVS 配置，回复保存结果和已接收的值。
    CMD_NVS_DATA_GET      = 0x05,  // 查询有效的 NVS 配置，回复结果、BOOT_ID 和配置。
    CMD_RESPONSE          = 0x06,  // 回复请求或确认上报，本命令不再回复。
    CMD_EVENT             = 0x07,  // 下位机通知故障变化或恢复，无需回复。
};

// ============================================================
// 3. TAG 数据定义
// ============================================================
enum {
    // System TAG
    TAG_SYSTEM_BOOT_ID = 0x01,  // 系统反馈，uint32 / 4 B，本次启动 ID，无单位。

    // Peripheral TAG
    // 电机
    TAG_MOTOR_GEAR_RATIO = 0x10,  // RAM 配置，float32 / 4 B，电机减速比，无单位。
    TAG_MOTOR_PULSES     = 0x11,  // RAM 配置，uint16 / 2 B，电机轴原始脉冲数，单位为脉冲/圈。
    TAG_MOTOR_PID        = 0x12,  // RAM 配置，float32[3] / 12 B，四路共用 KP、KI、KD。
    TAG_MOTOR_TARGET_RPM = 0x13,  // 实时控制，int16[4] / 8 B，接口 0～3 的目标转速，RPM。
    TAG_MOTOR_ACTUAL_RPM = 0x14,  // 实际反馈，int16[4] / 8 B，接口 0～3 的实测转速，RPM。

    // 水平舵机
    TAG_PAN_SERVO_TARGET_ANGLE = 0x20,  // 实时控制，uint16 / 2 B，水平目标角度，0.1°。
    TAG_PAN_SERVO_ACTUAL_ANGLE = 0x21,  // 实际反馈，uint16 / 2 B，水平软件输出角度，0.1°。
    TAG_PAN_SERVO_START_ANGLE  = 0x22,  // NVS 配置，uint16 / 2 B，水平上电初始角度，0.1°。
    TAG_PAN_SERVO_MIN_ANGLE    = 0x23,  // NVS 配置，uint16 / 2 B，水平最小角度，0.1°。
    TAG_PAN_SERVO_MAX_ANGLE    = 0x24,  // NVS 配置，uint16 / 2 B，水平最大角度，0.1°。
    TAG_PAN_SERVO_SPEED        = 0x25,  // NVS 配置，uint16 / 2 B，水平转动速度，0.1°/s。

    // 俯仰舵机
    TAG_PITCH_SERVO_TARGET_ANGLE = 0x30,  // 实时控制，uint16 / 2 B，俯仰目标角度，0.1°。
    TAG_PITCH_SERVO_ACTUAL_ANGLE = 0x31,  // 实际反馈，uint16 / 2 B，俯仰软件输出角度，0.1°。
    TAG_PITCH_SERVO_START_ANGLE  = 0x32,  // NVS 配置，uint16 / 2 B，俯仰上电初始角度，0.1°。
    TAG_PITCH_SERVO_MIN_ANGLE    = 0x33,  // NVS 配置，uint16 / 2 B，俯仰最小角度，0.1°。
    TAG_PITCH_SERVO_MAX_ANGLE    = 0x34,  // NVS 配置，uint16 / 2 B，俯仰最大角度，0.1°。
    TAG_PITCH_SERVO_SPEED        = 0x35,  // NVS 配置，uint16 / 2 B，俯仰转动速度，0.1°/s。

    // 普通外设
    TAG_LASER_ENABLE    = 0x40,  // 实时控制和实际反馈，bool / 1 B，激光开关，0 关、1 开。
    TAG_LAUNCHER_ENABLE = 0x41,  // 实时控制和实际反馈，bool / 1 B，发射器开关，0 关、1 开。
    TAG_LED_BRIGHTNESS  = 0x42,  // 实时控制和实际反馈，uint8 / 1 B，照明亮度，0～100%。
    TAG_IR_BRIGHTNESS   = 0x43,  // 实时控制和实际反馈，uint8 / 1 B，红外亮度，0～100%。
    TAG_IRCUT_STATE     = 0x44,  // 实时控制和实际反馈，bool / 1 B，IR-CUT 电平，0 低、1 高。

    // 电池
    TAG_BATTERY_VOLTAGE         = 0x50,  // 实际反馈，uint16 / 2 B，电池采样电压，mV。
    TAG_BATTERY_WARNING_VOLTAGE = 0x51,  // NVS 配置，uint16 / 2 B，电池预警电压，mV。

    // Response TAG
    TAG_RESPONSE_RESULT = 0x60,  // 请求响应，uint8 / 1 B，结果码，无单位。

    // Event TAG
    TAG_EVENT_NORMAL      = 0x70,  // 恢复事件，空值 / 0 B，已恢复正常。
    TAG_EVENT_MOTOR_STALL = 0x71,  // 故障事件，uint8 / 1 B，堵转电机的 ID 位掩码。
    TAG_EVENT_LOW_VOLTAGE = 0x72,  // 预警事件，uint16 / 2 B，当前低电压读数，mV。
};

// ============================================================
// 4. RESPONSE 结果码
// ============================================================
typedef enum {
    RESULT_SUCCESS      = 0,  // 请求已成功处理。
    RESULT_FAILED       = 1,  // 当前条件下无法执行，例如连接还未建立。
    RESULT_INVALID_DATA = 2,  // 请求内容、长度或参数无效。
    RESULT_SAVE_FAILED  = 3,  // NVS 写入或提交失败。
} protocol_result_t;

// ============================================================
// 5. 协议数据结构体
// ============================================================
// 待发消息自带 Payload，放进队列时会一起复制。
typedef struct {
    uint16_t seq;                           // 主动帧递增，响应沿用原请求或 REPORT 的序号。
    uint8_t cmd;                            // CMD 编号。
    uint16_t length;                        // Payload 长度，单位 B。
    uint8_t payload[PROTOCOL_MAX_PAYLOAD];  // 待发的 TLV 数据。
} protocol_message_t;

// 收到的帧借用 RX 缓冲，必须在缓冲移动之前处理完。
typedef struct {
    uint16_t seq;            // 收到的帧序号。
    uint8_t cmd;             // 收到的 CMD 编号。
    uint16_t length;         // Payload 长度，单位 B。
    const uint8_t *payload;  // 指向 RX 缓冲里的 Payload。
} protocol_frame_t;

// ============================================================
// 6. 协议函数接口
// ============================================================
// 计算长度为 length 字节的 CRC-16/MODBUS。
uint16_t protocol_crc16(const uint8_t *data, size_t length);

// 返回要移走的字节数。找到合法帧时把 found 置为 true。
size_t protocol_find_frame(const uint8_t *data, size_t length, bool discard_partial,
                           protocol_frame_t *frame, bool *found);

// 逐字段编码整帧。长度非法时返回 0。
size_t protocol_encode(const protocol_message_t *message, uint8_t data[PROTOCOL_MAX_FRAME]);

// 从 2 个小端字节读取无符号整数。
uint16_t protocol_read_u16(const uint8_t *data);
// 从 2 个小端字节读取有符号整数。
int16_t protocol_read_i16(const uint8_t *data);
// 从 4 个小端字节读取 IEEE 754 浮点值。
float protocol_read_float(const uint8_t *data);
// 将无符号 16 位整数写成 2 个小端字节。
void protocol_write_u16(uint8_t *data, uint16_t value);

// 返回下一个完整 TLV，并推进 offset；遇到截断返回 false。
bool protocol_next_tlv(const protocol_frame_t *frame, size_t *offset, uint8_t *tag,
                       uint8_t *length, const uint8_t **value);

// 写入 TLV。加不下时保留原消息并返回 false。
bool protocol_append(protocol_message_t *message, uint8_t tag, uint8_t length,
                     const uint8_t *value);
// 追加单字节 TLV。
void protocol_append_u8(protocol_message_t *message, uint8_t tag, uint8_t value);
// 追加 2 字节小端整数 TLV。
void protocol_append_u16(protocol_message_t *message, uint8_t tag, uint16_t value);
// 追加 4 字节小端整数 TLV。
void protocol_append_u32(protocol_message_t *message, uint8_t tag, uint32_t value);
