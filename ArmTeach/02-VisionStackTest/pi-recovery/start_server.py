"""myCobot 280 Pi TCP bridge. Starting this file sends no robot command.

Server_280.py is the manufacturer's demo from
https://github.com/elephantrobotics/pymycobot/blob/main/demo/Server_280.py
SHA256: 58668451bb6260b673f3f2df146df993b05e9902a78d6da68f487d6009d11cb3
"""
import subprocess
import serial
from safe_bridge import SafeMycobotServer

if __name__ == '__main__':
    owners = subprocess.run(['fuser', '/dev/ttyAMA0'], capture_output=True, text=True)
    if owners.returncode == 0:
        raise SystemExit('Serial device is already in use: ' + owners.stdout.strip())
    original_serial = serial.Serial

    def exclusive_serial(*args, **kwargs):
        kwargs['exclusive'] = True
        return original_serial(*args, **kwargs)

    serial.Serial = exclusive_serial
    SafeMycobotServer('0.0.0.0', 9000, '/dev/ttyAMA0', 1000000)
