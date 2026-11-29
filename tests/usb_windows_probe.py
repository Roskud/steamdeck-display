#!/usr/bin/env python3
"""Asks the DeckDisplay USB device the questions Windows asks before it picks a driver.

    usb_windows_probe.py

prints e.g. "id=1d6b:0104 device=ef/02/01 function=e0/01/03 interface=02/02/ff
os_string=MSFT100 vendor_code=0xcd compatible=RNDIS sub_compatible=5162001".

Windows decides which driver to load for a network adapter like this one, without asking
the user, in two ways: by the class of the function (taken from the interface association
descriptor of a composite device), and by the "Microsoft OS descriptors" - a special string
descriptor (index 0xEE) that announces a vendor request, which in turn returns the
"compatible id" of each function. Both are read here from the PC side of the link, the
second through usbfs, exactly as they travel over the cable.
"""
import ctypes
import fcntl
import glob
import os
import sys

USBDEVFS_CONTROL = 0xC0185500      # _IOWR('U', 0, struct usbdevfs_ctrltransfer), 64-bit


class ControlTransfer(ctypes.Structure):
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8), ("wValue", ctypes.c_uint16),
                ("wIndex", ctypes.c_uint16), ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


def read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return ""


def control(fd, request_type, request, value, index, length):
    buffer = ctypes.create_string_buffer(length)
    transfer = ControlTransfer(request_type, request, value, index, length, 3000,
                               ctypes.cast(buffer, ctypes.c_void_p))
    got = fcntl.ioctl(fd, USBDEVFS_CONTROL, transfer)
    return buffer.raw[:got]


def find_device():
    for path in glob.glob("/sys/bus/usb/devices/*"):
        if read(path + "/idVendor") == "1d6b" and read(path + "/manufacturer") == "DeckDisplay":
            return path
    return None


def main():
    device = find_device()
    if device is None:
        print("no DeckDisplay USB device is attached to this machine", file=sys.stderr)
        return 1
    triple = "/".join(read(device + "/" + name) for name in ("bDeviceClass", "bDeviceSubClass", "bDeviceProtocol"))
    first = glob.glob(device + "/*:1.0")
    interface = function = "?"
    if first:
        interface = "/".join(read(first[0] + "/" + name) for name in
                             ("bInterfaceClass", "bInterfaceSubClass", "bInterfaceProtocol"))
        function = "/".join(read(first[0] + "/iad_" + name) or "-" for name in
                            ("bFunctionClass", "bFunctionSubClass", "bFunctionProtocol"))
    node = "/dev/bus/usb/%03d/%03d" % (int(read(device + "/busnum")), int(read(device + "/devnum")))
    fd = os.open(node, os.O_RDWR)
    try:
        # GET_DESCRIPTOR(string 0xEE): "MSFT100" and the code of the vendor request to use
        os_string = control(fd, 0x80, 6, (3 << 8) | 0xEE, 0, 18)
        if len(os_string) < 18 or os_string[1] != 3:
            print("the device has no Microsoft OS string descriptor", file=sys.stderr)
            return 1
        signature = os_string[2:16].decode("utf-16-le")
        vendor_code = os_string[16]
        # the vendor request, feature 4: the extended compatible id descriptor
        compat = control(fd, 0xC0, vendor_code, 0, 4, 40)
    finally:
        os.close(fd)
    if len(compat) < 40 or compat[8] < 1:
        print("the device returned no compatible id", file=sys.stderr)
        return 1
    print("id=%s:%s device=%s function=%s interface=%s os_string=%s vendor_code=0x%02x compatible=%s sub_compatible=%s" % (
        read(device + "/idVendor"), read(device + "/idProduct"), triple, function, interface, signature, vendor_code,
        compat[18:26].rstrip(b"\0").decode() or "-", compat[26:34].rstrip(b"\0").decode() or "-"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
