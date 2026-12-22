"""MQTT Client for Vanward Water Heater."""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Callable

import paho.mqtt.client as mqtt

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from . import DOMAIN

_LOGGER = logging.getLogger(__name__)


def signal_state_update(entry_id: str) -> str:
    """某条配置条目的状态信号（必须带 entry_id，多台设备互不覆盖）."""
    return f"{DOMAIN}_state_update_{entry_id}"


def signal_connection_update(entry_id: str) -> str:
    """某条配置条目的云端连接状态信号，用于刷新实体可用性."""
    return f"{DOMAIN}_connection_update_{entry_id}"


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
        tls: bool = False,
    ) -> None:
        """Initialize MQTT client."""
        self.hass = hass
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.entry_id = entry_id
        self.topics = dict(topics or {})
        self.tls = bool(tls)
        self._client: mqtt.Client | None = None
        self._connected = False
        self._connected_event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: dict[str, list[Callable]] = {}
        # 发现配置缓存：broker 晚连上时，连上后自动补发一次
        self._configs: dict[str, str] = {}

    def wait_connected(self, timeout: float = 10.0) -> bool:
        """等待 broker 连上（供发现配置在 executor 里阻塞调用）."""
        return self._connected_event.wait(timeout)

    def connect(self) -> None:
        """Connect to MQTT broker (blocking call)."""
        try:
            # 兼容paho-mqtt 1.x和2.x API。
            # client_id 必须按配置条目区分：只用秒级时间戳时，同一秒添加的
            # 多台设备会拿到相同 ID，broker 会把前一条踢下线。取完整
            # entry_id 的哈希，避免两条 entry_id 尾号相同也撞 ID。
            suffix = (
                hashlib.sha1((self.entry_id or "").encode()).hexdigest()[:12]
                if self.entry_id
                else str(int(time.time() * 1000))
            )
            client_id = f"ha_vanward_{suffix}"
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
            # 密码不能 strip：首尾空格也是密码的一部分
            password = self.password or ""
            if username:
                self._client.username_pw_set(username, password if password else None)
            if self.tls:
                # 远程 broker 建议启用；使用系统 CA，端口通常为 8883
                self._client.tls_set()

            # 先挂好回调表再启动网络线程：broker 连接很快时 on_connect
            # 才能立刻订阅命令主题，不会漏到下一次重连。
            if self.topics:
                default_topics = [
                    topic
                    for topic in (
                        self.topics.get("temp_cmd"),
                        self.topics.get("mode_cmd"),
                        self.topics.get("switch_38"),
                        self.topics.get("switch_42"),
                    )
                    if topic
                ]
            else:
                default_topics = []
            for topic in default_topics:
                self._callbacks.setdefault(topic, [])

            # 使用connect_async不阻塞
            self._client.connect_async(self.host, self.port, keepalive=60)
            self._client.loop_start()

            _LOGGER.info("MQTT client started connecting to %s:%s", self.host, self.port)

        except Exception as e:
            _LOGGER.error("Failed to start MQTT client: %s", str(e), exc_info=True)
            raise

    def disconnect(self) -> None:
        """Disconnect from MQTT broker."""
        with self._lock:
            if self._client:
                # 先发 DISCONNECT 再停网络线程，避免 loop_stop 先把连接掐掉。
                # 两步分开 try：disconnect 抛异常时也要停掉 loop 线程，否则重载
                # 会不断堆积 paho 网络线程。
                try:
                    self._client.disconnect()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("MQTT disconnect 失败：%s", err)
                try:
                    self._client.loop_stop()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("MQTT loop_stop 失败：%s", err)
                self._connected = False
                self._connected_event.clear()

    def publish(self, topic: str, payload: str, retain: bool = False, qos: int = 0) -> None:
        """Publish message to MQTT topic."""
        # 发现配置先缓存；即使此刻还没连上，_on_connect 会补发
        if retain and topic.endswith("/config"):
            self._configs[topic] = payload

        if self._client and self._connected:
            try:
                self._client.publish(topic, payload, qos=qos, retain=retain)
                _LOGGER.debug("Published to %s: %s", topic, payload)
            except Exception as e:
                _LOGGER.error("Failed to publish to %s: %s", topic, str(e))
        else:
            # 状态每秒都会发布，断线时只记 debug，避免刷满日志
            _LOGGER.debug("MQTT not connected, skipped publish to %s", topic)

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
            self._connected_event.set()
            _LOGGER.info("✅ 成功连接到MQTT broker %s:%s", self.host, self.port)

            # 重新订阅所有主题
            qos = 2
            for topic in list(self._callbacks.keys()):
                client.subscribe(topic, qos)
                _LOGGER.debug("Subscribed to %s", topic)

            # 补发缓存的自动发现配置（首次连接慢或断线重连都覆盖）
            for topic, payload in list(self._configs.items()):
                client.publish(topic, payload, qos=1, retain=True)
        else:
            self._connected = False
            self._connected_event.clear()
            error_msg = rc_messages.get(rc_code, f"未知错误")
            _LOGGER.error("❌ MQTT连接失败，错误码 %s: %s", rc_code, error_msg)

    def _on_disconnect(self, client, userdata, rc):
        """On disconnect callback."""
        self._connected = False
        self._connected_event.clear()
        if rc != 0:
            _LOGGER.warning("Unexpected MQTT disconnection, will auto-reconnect")

    def _on_message(self, client, userdata, msg):
        """On message received callback.

        命令主题只接受实时消息。broker 会在订阅时补发 retained 消息，
        如果历史上有人把 heat / off 以 retain=True 发到命令主题，每次
        重载集成（尤其云端切本地）都会把旧命令再执行一次，表现为热水器
        自己开机。命令不是状态，必须忽略 retained 回放。
        """
        try:
            payload = msg.payload.decode("utf-8")
            topic = msg.topic
            _LOGGER.debug("MQTT message received on %s: %s", topic, payload)

            if bool(getattr(msg, "retain", False)):
                _LOGGER.info(
                    "忽略 MQTT 保留命令 %s=%s：命令主题不使用 retain，避免重载时重放旧指令",
                    topic,
                    payload,
                )
                return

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
