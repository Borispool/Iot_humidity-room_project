#include <stdio.h>
#include <stdint.h>
#include <string.h>
#include <time.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "esp_system.h"
#include "nvs_flash.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_log.h"
#include "esp_sntp.h"
#include "protocol_examples_common.h"
#include "mqtt_client.h"
#include "cJSON.h"

static const char *TAG = "ROOM19_ETH";

#define AIO_USER        "borispool"
#define AIO_KEY         ""
#define DEVICE_ID       "room-19"

#define TOPIC_TELEMETRY AIO_USER "/feeds/room-telemetry"
#define TOPIC_COMMAND   AIO_USER "/feeds/room-comand"
#define TOPIC_ACK       AIO_USER "/feeds/room-ack"

static esp_mqtt_client_handle_t mqtt_client = NULL;
static bool mqtt_connected = false;
static bool led_state = false;
static char last_cmd_id[64] = "";
static int event_counter = 1;

static void get_utc_iso(char *buf, size_t len) {
    time_t now;
    struct tm timeinfo;
    time(&now);
    gmtime_r(&now, &timeinfo);
    if (timeinfo.tm_year < (2024 - 1900)) {
        snprintf(buf, len, "2026-12-13T00:00:%02dZ", (event_counter * 5) % 60);
    } else {
        strftime(buf, len, "%Y-%m-%dT%H:%M:%SZ", &timeinfo);
    }
}

static void handle_command(const char *data, int data_len) {
    char *json_str = strndup(data, data_len);
    if (!json_str) return;

    cJSON *root = cJSON_Parse(json_str);
    free(json_str);
    if (!root) {
        ESP_LOGW(TAG, "Invalid command JSON");
        return;
    }

    cJSON *j_cmd_id = cJSON_GetObjectItem(root, "command_id");
    cJSON *j_action = cJSON_GetObjectItem(root, "action");

    if (cJSON_IsString(j_cmd_id) && cJSON_IsString(j_action)) {
        const char *cmd_id = j_cmd_id->valuestring;
        const char *action = j_action->valuestring;
        const char *status = "applied";

        if (strcmp(cmd_id, last_cmd_id) == 0) {
            ESP_LOGW(TAG, "DUPLICATE CMD: %s", cmd_id);
            status = "duplicate";
        } else {
            if (strcmp(action, "humidify_on") == 0) {
                led_state = true;
                ESP_LOGI(TAG, ">>> [LED ON] humidify_on (%s)", cmd_id);
            } else if (strcmp(action, "humidify_off") == 0) {
                led_state = false;
                ESP_LOGI(TAG, ">>> [LED OFF] humidify_off (%s)", cmd_id);
            } else {
                status = "rejected";
            }
            strncpy(last_cmd_id, cmd_id, sizeof(last_cmd_id) - 1);
        }

        char ack_time[32];
        get_utc_iso(ack_time, sizeof(ack_time));

        char ack_payload[256];
        snprintf(ack_payload, sizeof(ack_payload),
                 "{\"command_id\":\"%s\",\"device_id\":\"%s\",\"status\":\"%s\",\"ack_at\":\"%s\"}",
                 cmd_id, DEVICE_ID, status, ack_time);

        esp_mqtt_client_publish(mqtt_client, TOPIC_ACK, ack_payload, 0, 0, 0);
        ESP_LOGI(TAG, "ACK SENT: %s", ack_payload);
    }
    cJSON_Delete(root);
}

static void mqtt_event_handler(void *handler_args, esp_event_base_t base, int32_t event_id, void *event_data) {
    esp_mqtt_event_handle_t event = event_data;
    switch ((esp_mqtt_event_id_t)event_id) {
        case MQTT_EVENT_CONNECTED:
            ESP_LOGI(TAG, "MQTT Connected to Adafruit IO via Ethernet!");
            mqtt_connected = true;
            esp_mqtt_client_subscribe(mqtt_client, TOPIC_COMMAND, 0);
            break;
        case MQTT_EVENT_DISCONNECTED:
            ESP_LOGW(TAG, "MQTT Disconnected");
            mqtt_connected = false;
            break;
        case MQTT_EVENT_DATA:
            handle_command(event->data, event->data_len);
            break;
        default:
            break;
    }
}

static volatile float current_humidity = 42.0f;

static void console_input_task(void *pvParameters) {
    char buf[32];
    int pos = 0;
    while (1) {
        int c = getchar();
        if (c == EOF) {
            vTaskDelay(pdMS_TO_TICKS(50));
            continue;
        }
        if (c == '\n' || c == '\r') {
            if (pos > 0) {
                buf[pos] = '\0';
                current_humidity = strtof(buf, NULL);
                ESP_LOGW(TAG, ">>> MANUAL HUMIDITY SET TO: %.1f%%", current_humidity);
                pos = 0;
            }
        } else if (pos < (int)sizeof(buf) - 1) {
            buf[pos++] = (char)c;
        }
    }
}


void app_main(void) {
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    ESP_LOGI(TAG, "Connecting via QEMU OpenCores Ethernet (open_eth)...");
    ESP_ERROR_CHECK(example_connect());

    esp_sntp_setoperatingmode(ESP_SNTP_OPMODE_POLL);
    esp_sntp_setservername(0, "pool.ntp.org");
    esp_sntp_init();

    esp_mqtt_client_config_t mqtt_cfg = {
        .broker.address.uri = "mqtt://io.adafruit.com:1883",
        .credentials.username = AIO_USER,
        .credentials.authentication.password = AIO_KEY,
    };

    mqtt_client = esp_mqtt_client_init(&mqtt_cfg);
    esp_mqtt_client_register_event(mqtt_client, ESP_EVENT_ANY_ID, mqtt_event_handler, NULL);
    esp_mqtt_client_start(mqtt_client);

    xTaskCreate(console_input_task, "console_input", 2048, NULL, 5, NULL);

    while (1) {
        if (mqtt_connected) {
            float hum = current_humidity;
            char ts[32];
            get_utc_iso(ts, sizeof(ts));

            char payload[256];
            snprintf(payload, sizeof(payload),
                     "{\"schema_version\":1,\"event_id\":\"%s-eth-%d\",\"device_id\":\"%s\","
                     "\"observed_at\":\"%s\",\"metric\":\"humidity\",\"value\":%.1f,"
                     "\"unit\":\"%%\",\"source\":\"simulated_eth\"}",
                     DEVICE_ID, event_counter++, DEVICE_ID, ts, hum);

            esp_mqtt_client_publish(mqtt_client, TOPIC_TELEMETRY, payload, 0, 0, 0);
            ESP_LOGI(TAG, "PUB [LED=%s]: %.1f%%", led_state ? "ON" : "OFF", hum);
        }
        vTaskDelay(pdMS_TO_TICKS(5000));
    }
}
