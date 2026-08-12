"""T9110 记录仪串口扫描工具。

逐个 COM 口尝试连接虹润 T9110 无纸记录仪并读取 CH1(功能码 04,2 寄存器,
32 位 IEEE754 浮点,字交换 CD AB),找出记录仪实际所在的端口,以及当前读到的值。

直接运行:  python scan_ports.py
打包成 exe: 见 build_scan.bat
"""
import struct
from serial.tools import list_ports
from pymodbus.client import ModbusSerialClient

BAUD = 9600
SLAVE = 1
CH = 1                 # 测试通道
TIMEOUT = 1.0          # 单口读取超时(秒),短一点加快扫描


def read_channel(port, baud=BAUD, slave=SLAVE, ch=CH, timeout=TIMEOUT):
    """在指定端口尝试读一个通道。返回 (值 or None, 状态信息)。"""
    client = ModbusSerialClient(
        port=port, baudrate=baud, bytesize=8, stopbits=1, parity="N",
        timeout=timeout, retries=1,
    )
    try:
        if not client.connect():
            return None, "无法打开端口"
        addr = 2 * (ch - 1)
        r = client.read_input_registers(address=addr, count=2, slave=slave)
        if r.isError():
            return None, "无响应(不是记录仪,或地址/波特率不对)"
        regs = r.registers
        raw = struct.pack(">HH", regs[1], regs[0])      # 字交换 CD AB
        val = struct.unpack(">f", raw)[0]
        return val, "OK"
    except Exception as e:
        return None, f"异常: {e}"
    finally:
        try:
            client.close()
        except Exception:
            pass


def main():
    print("=" * 56)
    print("  T9110 记录仪串口扫描工具")
    print(f"  参数: {BAUD},8,N,1   通讯地址 {SLAVE}   测试通道 CH{CH}")
    print("=" * 56)

    ports = [p.device for p in sorted(list_ports.comports())]
    if not ports:
        print("\n未检测到任何串口设备。")
        print("请确认记录仪已通过 USB/RS485 连接到电脑并已通电,再运行本工具。")
    else:
        print(f"\n发现 {len(ports)} 个串口: {', '.join(ports)}\n")
        found = []
        for port in ports:
            val, msg = read_channel(port)
            if val is not None:
                print(f"  [OK]   {port:<6} 读到 CH{CH} = {val}   <-- 记录仪在这里")
                found.append((port, val))
            else:
                print(f"  [ -- ] {port:<6} {msg}")

        print("-" * 56)
        if found:
            print("扫描完成。记录仪端口: " + ", ".join(p for p, _ in found))
            print("请在主软件的「配置」菜单里把端口填成上面的值,点应用。")
        else:
            print("扫描完成:没有任何口能读到数据。")
            print("请检查:记录仪是否通电、USB/RS485 线是否连好、")
            print("       波特率/通讯地址是否为 9600/1(若不是需改本脚本参数)。")

    print()
    try:
        input("按回车键退出...")
    except EOFError:
        pass


if __name__ == "__main__":
    main()
