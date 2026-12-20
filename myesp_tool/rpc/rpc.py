import logging
import socket
import struct
import time
from collections import deque
from io import BytesIO
from typing import Union, List

import serial

from myesp_tool.rpc import utils
from myesp_tool.rpc.constants import RPC_MSG_MAGIC, RPC_MSG_VERSION, RPCMsgType, CONFIG_NS_MAX_SIZE, \
    CONFIG_KEY_MAX_SIZE, ConfigValType
from myesp_tool.rpc.crc import esp_crc16_le
from myesp_tool.rpc.exceptions import RPCInvalidPktError, RPCIncompletePktError, RPCTimeoutError, RPCAbortedError
from myesp_tool.rpc.protobuffer import ProtoBuffer, PB_LITTLEENDIAN

LOG = logging.getLogger(__name__)

class GatewayTCPRPC(object):
    def __init__(self, address):
        self.address = address
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.is_connected = False

    def connect(self):
        self.sock.connect(self.address)
        self.is_connected = True

    def send(self, data):
        if not self.is_connected:
            self.connect()
        self.sock.send(data)

    def recv(self, size):
        if not self.is_connected:
            self.connect()
        data = self.sock.recv(size)
        return data

class RPCMessage(object):
    def __init__(self, mtype=None, version=RPC_MSG_VERSION, payload=None, magic=RPC_MSG_MAGIC, crc=None):
        self._magic = magic
        self._version = version
        self._mtype = mtype
        self._payload = payload
        self._crc = None

    @property
    def mtype(self):
        return self._mtype

    @mtype.setter
    def mtype(self, value):
        self._mtype = value

    @property
    def payload_len(self) -> int:
        if self._payload is None:
            return 0

        return len(self._payload)

    @property
    def payload(self):
        return self._payload

    @payload.setter
    def payload(self, value: bytes):
        self._payload = value

    @property
    def crc(self):
        return self._crc

    def to_pkt(self):
        pb = ProtoBuffer()
        pb.write_uint16(self._magic)
        pb.write_uint16(self._version)
        pb.write_uint8(self._mtype)
        if self._payload:
            pb.write_uint16(len(self._payload))
            pb.write_bytes(self._payload)
        else:
            pb.write_uint16(0)

        crc = esp_crc16_le(0, pb.getvalue())
        pb.write_uint16(crc)
        return pb.getvalue()

    @classmethod
    def from_pkt(cls, pkt: bytes):
        pb = ProtoBuffer(pkt)

        magic = pb.read_uint16()
        version = pb.read_uint16()
        mtype = pb.read_uint8()
        payload_len = pb.read_uint16()

        pkt_len = 9 + payload_len

        # 检测报文是否有效
        if magic != RPC_MSG_MAGIC:
            raise RPCInvalidPktError(f"Invalid packet magic: 0x{magic:04X}, expected 0x{RPC_MSG_MAGIC:04X}")

        # 检测报文是否完整
        if len(pkt) != pkt_len:
            raise RPCIncompletePktError(f"Incomplete packet: expected {pkt_len} bytes, got {len(pkt)} bytes")

        payload = None
        if payload_len > 0:
            payload = pb.read_bytes(payload_len)
        crc = pb.read_uint16()

        return cls(mtype=mtype, version=version, payload=payload, magic=magic, crc=crc)

    @classmethod
    def detect_head(cls, pkt: bytes):
        """解析报文头部，返回 (magic, version, mtype, payload_len)。
        抛出 RPCIncompletePktError 如果头部不完整，RPCInvalidPktError 如果 magic 无效。"""
        header_size = 7  # magic(2) + version(2) + mtype(1) + payload_len(2)
        if len(pkt) < header_size:
            raise RPCIncompletePktError(f"Incomplete header: expected {header_size} bytes, got {len(pkt)} bytes")

        pb = ProtoBuffer(pkt)
        magic = pb.read_uint16()
        if magic != RPC_MSG_MAGIC:
            raise RPCInvalidPktError(f"Invalid packet magic: 0x{magic:04X}, expected 0x{RPC_MSG_MAGIC:04X}")

        version = pb.read_uint16()
        mtype = pb.read_uint8()
        payload_len = pb.read_uint16()

        return magic, version, mtype, payload_len


class GatewaySerialRPC(object):
    HEADER_SIZE = 7  # magic(2) + version(2) + mtype(1) + payload_len(2)
    MAGIC_BYTES = struct.pack("<H", RPC_MSG_MAGIC)  # 帧头 F2 1F
    READ_POLL_INTERVAL = 0.1  # 阻塞读分片间隔（秒）：保证 abort_check 及时生效，且不增加明显延迟

    def __init__(self, port, baudrate=115200, bytesize=serial.EIGHTBITS,
                 parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE, timeout=10):
        self.port = port
        self.serial = serial.Serial()
        self.serial.port = port
        self.serial.baudrate = baudrate
        self.serial.bytesize = bytesize
        self.serial.parity = parity
        self.serial.stopbits = stopbits
        self.serial.timeout = timeout
        self.timeout = timeout
        self.is_connected = False
        self._rbuf = bytearray()  # 已读出尚未成帧的字节
        self._pending = deque()   # read_message 分流出的 PUB 帧，等待 poll() 取走
        self.abort_check = None   # 可选回调() -> bool：返回 True 时 _fill 立即中止阻塞读（工作线程协作取消用）

    def write(self, data):
        if not self.serial.is_open:
            self.serial.open()
        ret = self.serial.write(data)
        if ret == 0:
            raise RPCTimeoutError("串口写入超时")
        return ret

    def read(self, size):
        if not self.serial.is_open:
            self.serial.open()
        data = self.serial.read(size)
        if len(data) == 0:
            raise RPCTimeoutError("串口读取超时")
        return data

    def write_message(self, msg: RPCMessage):
        pkt = msg.to_pkt()
        LOG.debug(f"writing msg {RPCMsgType(msg.mtype).name}: {len(pkt)} bytes")
        LOG.debug("DUMP: \n%s", utils.hexdump(pkt))
        self.write(pkt)

    def _fill(self, size, deadline):
        """阻塞读取直到 _rbuf 至少 size 字节；超过 deadline 仍不足抛 RPCTimeoutError；
        abort_check() 返回 True 时立即抛 RPCAbortedError（分片读保证及时检查）。"""
        while len(self._rbuf) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RPCTimeoutError("串口读取超时")
            if self.abort_check is not None and self.abort_check():
                raise RPCAbortedError("读取已中止")
            self.serial.timeout = min(remaining, self.READ_POLL_INTERVAL)
            try:
                if not self.serial.is_open:
                    self.serial.open()
                # 分片读：静默分片返回空字节继续轮询，不能走会抛 RPCTimeoutError 的 self.read()
                self._rbuf += self.serial.read(size - len(self._rbuf))
            finally:
                self.serial.timeout = self.timeout

    def _resync(self):
        """帧头非法：丢弃字节直到下一个 magic（从索引 1 起查找，保证前进）。"""
        idx = self._rbuf.find(self.MAGIC_BYTES, 1)
        if idx < 0:
            idx = len(self._rbuf) - 1 if self._rbuf.endswith(self.MAGIC_BYTES[:1]) else len(self._rbuf)
        LOG.warning("serial resync: drop %d bytes", idx)
        del self._rbuf[:idx]

    def _pop_frame(self):
        """从 _rbuf 解析并弹出一帧完整报文，返回 (RPCMessage, 原始帧字节)；数据不足返回 None；帧头非法则重同步后继续。"""
        while True:
            if len(self._rbuf) < self.HEADER_SIZE:
                return None
            try:
                total = self.HEADER_SIZE + RPCMessage.detect_head(bytes(self._rbuf[:self.HEADER_SIZE]))[3] + 2
            except RPCInvalidPktError:
                self._resync()
                continue
            if len(self._rbuf) < total:
                return None
            frame = bytes(self._rbuf[:total])
            del self._rbuf[:total]
            return RPCMessage.from_pkt(frame), frame

    def read_message(self, timeout=5) -> RPCMessage:
        """阻塞读取下一帧非 PUB 报文（请求的应答）。期间的 CMD_DEVICE_REPORT_PUB 存入 _pending 由 poll() 取走。
        单次调用总等待上限为 self.timeout（PUB 帧不会延长等待）；超时丢弃未成帧数据。"""
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                got = self._pop_frame()
                if got is None:
                    if len(self._rbuf) < self.HEADER_SIZE:
                        self._fill(self.HEADER_SIZE, deadline)
                    else:
                        self._fill(self.HEADER_SIZE + RPCMessage.detect_head(bytes(self._rbuf[:self.HEADER_SIZE]))[3] + 2, deadline)
                    continue
                msg, pkt = got
                LOG.debug(f"read msg {RPCMsgType(msg.mtype).name}: {len(pkt)} bytes")
                LOG.debug("DUMP: \n%s", utils.hexdump(pkt))
                if msg.mtype == RPCMsgType.CMD_DEVICE_REPORT_PUB:
                    self._pending.append(msg)
                    continue
                return msg
        except (RPCTimeoutError, RPCAbortedError):
            self._rbuf.clear()
            raise

    def poll(self) -> List[RPCMessage]:
        """非阻塞：取回 _pending 中的 PUB 帧，并读取串口缓冲区已到达字节解析成帧一并返回。
        不完整帧留在 _rbuf 等待下次；串口未打开时不主动打开，只返回 _pending。"""
        msgs = list(self._pending)
        self._pending.clear()
        if self.serial.is_open:
            n = self.serial.in_waiting
            if n > 0:
                self._rbuf += self.serial.read(n)
            while True:
                got = self._pop_frame()
                if got is None:
                    break
                msgs.append(got[0])
        return msgs

class PeerAddress:
    def __init__(self, peer_addr: Union[str, bytes]):
        if isinstance(peer_addr, str):
            self.peer_addr = utils.str_to_peer_addr(peer_addr)
        else:
            self.peer_addr = peer_addr[:6]

    def __str__(self):
        return utils.peer_addr_to_str(self.peer_addr)



def build_upgrade_req_msg(addr_list: List[PeerAddress], sha256: bytes, firmware_size: int) -> RPCMessage:
    """
    // UPGRADE 升级
    typedef struct {
        // 设备数量
        uint32_t firmware_size;
        uint8_t shasum256[16];
        uint8_t num;
        uint8_t peer_addr[6][0];
    } __attribute__((packed)) device_upgrade_req_t;

    :param addr_list:
    :param sha256:
    :param firmware_size:
    :return:
    """
    pb = ProtoBuffer()
    pb.write_uint32(firmware_size)
    pb.write_bytes(sha256)
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)

    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_UPGRADE_REQ, payload=pb.getvalue())


def build_light_ctl_msg(addr_list: List[PeerAddress], pos_g: int, pos_x: int, pos_y: int,
                        state: int = 0, duty: int = 100) -> RPCMessage:
    """
    灯光控制请求
    data:
      [0]      addrs_num   1B    目标设备数 N（0=广播）
      [1]      addr_list   6*N   目标 MAC 地址列表
      [1+6N]   ctl         5B    灯光控制参数
        [+0]   pos.g       1B
        [+1]   pos.x       1B
        [+2]   pos.y       1B
        [+3]   state       1B    灯光状态 (0=关, 1=开, 2=基础, 3=呼吸, 4=闪烁)
        [+4]   duty        1B    占空比 (0~100)
    """
    pb = ProtoBuffer()
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)
    pb.write_uint8(pos_g)
    pb.write_uint8(pos_x)
    pb.write_uint8(pos_y)
    pb.write_uint8(state)
    pb.write_uint8(duty)
    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_LIGHT_CTL_REQ, payload=pb.getvalue())

def build_channel_set_msg(addr_list: List[PeerAddress], channel: int) -> RPCMessage:
    """
    频道切换请求
    data:
      [0]      channel   1B    通道
    """
    pb = ProtoBuffer()
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)
    pb.write_uint8(channel)
    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_SET_CHANNEL_REQ, payload=pb.getvalue())

def build_device_reboot_msg(addr_list: List[PeerAddress], delay: int) -> RPCMessage:
    """
    :param addr_list:
    :param delay: 指定延时 <delay> ms 后重启
    :return:
    """
    pb = ProtoBuffer()
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)
    pb.write_uint16(delay)
    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_REBOOT_REQ, payload=pb.getvalue())

def build_config_get_msg(addr_list: List[PeerAddress], key) -> RPCMessage:
    """
    获取设备配置

    :param addr_list:
    :param key: 配置项 key
    :return:
    """
    pb = ProtoBuffer()
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)
    pb.write_fix_string("app", CONFIG_NS_MAX_SIZE)
    pb.write_fix_string(key, CONFIG_KEY_MAX_SIZE)
    pb.write_uint8(ConfigValType.TYPE_ANY)
    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_CONFIG_GET_REQ, payload=pb.getvalue())

def build_config_set_msg(addr_list: List[PeerAddress], key, vtype, value) -> RPCMessage:
    """

    :param addr_list:
    :param key: 配置项 key
    :param vtype: 配置项值类型
    :param value: 值
    :return:
    """
    pb = ProtoBuffer()
    pb.write_uint8(len(addr_list))
    for addr in addr_list:
        pb.write_bytes(addr.peer_addr)
    pb.write_fix_string("app", CONFIG_NS_MAX_SIZE)
    pb.write_fix_string(key, CONFIG_KEY_MAX_SIZE)
    pb.write_uint8(vtype)
    if vtype == ConfigValType.TYPE_I8:
        pb.write_int8(value)
    elif vtype == ConfigValType.TYPE_U8:
        pb.write_uint8(value)
    elif vtype == ConfigValType.TYPE_I16:
        pb.write_int16(value)
    elif vtype == ConfigValType.TYPE_U16:
        pb.write_uint16(value)
    elif vtype == ConfigValType.TYPE_I32:
        pb.write_int32(value)
    elif vtype == ConfigValType.TYPE_U32:
        pb.write_uint32(value)
    elif vtype == ConfigValType.TYPE_STR:
        data = value.encode("utf-8")
        pb.write_bytes(data)
    elif vtype == ConfigValType.TYPE_BLOB:
        pb.write_bytes(value)
    return RPCMessage(mtype=RPCMsgType.CMD_DEVICE_CONFIG_SET_REQ, payload=pb.getvalue())

def parse_device_report(payload: bytes) -> dict:
    """解析 CMD_DEVICE_REPORT_PUB 负载 espnow_ex_device_report_t（14 字节，小端）：
    addr[6] pos.g pos.x pos.y device_type device_state light_state light_duty radar_status。
    负载不足 14 字节抛 RPCInvalidPktError。"""
    if not payload or len(payload) < 14:
        raise RPCInvalidPktError(f"Invalid device report: expected 14 bytes, got {len(payload) if payload else 0} bytes")
    pb = ProtoBuffer(payload)
    return {
        "mac": str(PeerAddress(pb.read_bytes(6))),
        "pos_g": pb.read_uint8(),
        "pos_x": pb.read_uint8(),
        "pos_y": pb.read_uint8(),
        "device_type": pb.read_uint8(),
        "device_state": pb.read_uint8(),
        "light_state": pb.read_uint8(),
        "light_duty": pb.read_uint8(),
        "radar_status": pb.read_uint8(),
    }
