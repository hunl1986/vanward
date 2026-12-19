"""MQTT Client for Vanward Water Heater."""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Any

import paho.mqtt.client as mqtt

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import DOMAIN

_LOGGER = logging.getLogger(__name__)


def signal_state_update(entry_id: str) -> str:
    """某条配置条目的状态信号（必须带 entry_id，多台设备互不覆盖）."""
    return f"{DOMAIN}_state_update_{entry_id}"


def signal_command_received(entry_id: str) -> str:
    """某条配置条目的 MQTT 命令信号."""
    return f"{DOMAIN}_command_received_{entry_id}"


class MQTTClient:
    """MQTT Client wrapper."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        username: str = "",
        password: str = "",
        entry_id: str = "",
        topics: dict[str, str] | None = None,
    ) -> None:
        """Initialize MQTT client."""
        self.hass = hass
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.entry_id = entry_id
        self.topics = dict(topics or {})
        self._client: mqtt.Client | None = None
        self._connected = False
        self._lock = threading.Lock()
        self._callbacks: dict[str, list[Callable]] = {}

    def connect(self) -> None:
        """Connect to MQTT broker (blocking call)."""
        try:
            # 兼容paho-mqtt 1.x和2.x API
            client_id = f"ha_vanward_waterheater_{int(time.time())}"
            try:
                self._client = mqtt.Client(
                    mqtt.CallbackAPIVersion.VERSION1,
                    client_id=client_id,
                    clean_session=True
                )
            except AttributeError:
                # 旧版本paho-mqtt
                self._client = mqtt.Client(
                    client_id=client_id,
                    clean_session=True
                )

            self._client.on_connect = self._on_connect
            self._client.on_disconnect = self._on_disconnect
            self._client.on_message = self._on_message

            # 开启自动重连
            self._client.reconnect_delay_set(min_delay=1, max_delay=30)

            username = self.username.strip() if self.username else ""
            password = self.password.strip() if self.password else ""
            if username:
                self._client.username_pw_set(username, password if password else None)

            # 使用connect_async不阻塞
            self._client.connect_async(self.host, self.port, keepalive=60)
            self._client.loop_start()

            # 预先添加订阅主题：只订阅本设备自己的命令主题（多台互不干扰）
            if self.topics:
                default_topics = [
                    self.topics["temp_cmd"],
                    self.topics["mode_cmd"],
                    self.topics["switch_38"],
                    self.topics["switch_42"],
                ]
            else:
                default_topics = []
            for topic in default_topics:
                if topic not in self._callbacks:
                    self._callbacks[topic] = []

            _LOGGER.info("MQTT client started connecting to %s:%s", self.host, self.port)

        except Exception as e:
            _LOGGER.error("Failed to start MQTT client: %s", str(e), exc_info=True)
            raise

    def disconnect(self) -> None:
        """Disconnect from MQTT broker."""
        with self._lock:
            if self._client:
                try:
                    self._client.loop_stop()
                    self._client.disconnect()
                except Exception:
                    pass
                self._connected = False

    def publish(self, topic: str, payload: str, retain: bool = False, qos: int = 0) -> None:
        """Publish message to MQTT topic."""
        if self._client and self._connected:
            try:
                self._client.publish(topic, payload, qos=qos, retain=retain)
                _LOGGER.debug("Published to %s: %s", topic, payload)
            except Exception as e:
                _LOGGER.error("Failed to publish to %s: %s", topic, str(e))
        else:
            _LOGGER.warning("MQTT not connected, cannot publish to %s", topic)

    def subscribe(self, topic: str, callback: Callable | None = None) -> None:
        """Subscribe to MQTT topic."""
        if callback:
            if topic not in self._callbacks:
                self._callbacks[topic] = []
            self._callbacks[topic].append(callback)

        if self._client and self._connected:
            self._client.subscribe(topic, 2)

    def _on_connect(self, client, userdata, flags, rc):
        """On connect callback."""
        # MQTT v5.0返回是ReasonCode对象，转成整数
        rc_code = rc if isinstance(rc, int) else rc.value
        rc_messages = {
            0: "连接成功",
            1: "协议版本错误",
            2: "无效的客户端标识符",
            3: "服务器不可用",
            4: "用户名或密码错误",
            5: "未授权",
        }

        if rc_code == 0:
            self._connected = True
            _LOGGER.info("✅ 成功连接到MQTT broker %s:%s", self.host, self.port)

            # 重新订阅所有主题
            qos = 2
            for topic in self._callbacks.keys():
                client.subscribe(topic, qos)
                _LOGGER.debug("Subscribed to %s", topic)
        else:
            self._connected = False
            error_msg = rc_messages.get(rc_code, f"未知错误")
            _LOGGER.error("❌ MQTT连接失败，错误码 %s: %s", rc_code, error_msg)

    def _on_disconnect(self, client, userdata, rc):
        """On disconnect callback."""
        self._connected = False
        if rc != 0:
            _LOGGER.warning("Unexpected MQTT disconnection, will auto-reconnect")

    def _on_message(self, client, userdata, msg):
        """On message received callback."""
        try:
            payload = msg.payload.decode("utf-8")
            topic = msg.topic
            _LOGGER.debug("MQTT message received on %s: %s", topic, payload)

            # 通知HA主线程处理命令
            self.hass.loop.call_soon_threadsafe(
                async_dispatcher_send,
                self.hass,
                signal_command_received(self.entry_id or "default"),
                {"topic": topic, "payload": payload}
            )

        except Exception as e:
            _LOGGER.error("Error processing MQTT message: %s", str(e))

    @property
    def connected(self) -> bool:
        """Return connection status."""
        return self._connected
