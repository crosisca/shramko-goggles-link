"""macOS / Linux: the DUML links are tried in the plan's order (MI_04 first, MI_01 as a fallback), as on
Windows, not in interface order. Seen live on Goggles 3 (macOS, fw 01.00.1600): interface 1 never answers
the handshake, and trying it first cost ~17 s in detect() and again in enable(). No USB access."""
import types

import usb.core
import usb.util

import duml
import goggles_usb


class Intf:
    def __init__(self, num, triple, eps):
        self.bInterfaceNumber = num
        self.bInterfaceClass, self.bInterfaceSubClass, self.bInterfaceProtocol = triple
        self._eps = [types.SimpleNamespace(bEndpointAddress=a) for a in eps]

    def __iter__(self):
        return iter(self._eps)


class Dev:
    """Goggles 3 in stock mode as macOS shows it (interfaces 0-7)."""
    iProduct = 2
    bus, address, port_numbers = 2, 1, (1,)

    def get_active_configuration(self):
        return [
            Intf(0, (0xE0, 0x01, 0x03), [0x83]),
            Intf(1, (0x0A, 0x00, 0x00), [0x01, 0x81]),       # CDC data: matches MI_01's endpoints
            Intf(2, (0x08, 0x06, 0x50), [0x02, 0x82]),
            Intf(3, (0xFF, 0x43, 0x01), [0x03, 0x84]),
            Intf(4, (0xFF, 0x43, 0x01), [0x04, 0x85]),       # the DUML control interface
            Intf(5, (0xFF, 0x43, 0x01), [0x05, 0x86]),
        ]


def _open(monkeypatch):
    monkeypatch.setattr(goggles_usb, 'libusb1_backend', lambda: None)
    monkeypatch.setattr(usb.core, 'find', lambda **kw: [Dev()])
    monkeypatch.setattr(usb.util, 'get_string', lambda dev, index: 'Goggles3-TEST')
    return goggles_usb.Goggles._open_libusb1({(p.ep_out, p.ep_in | 0x80) for p in duml.enable_plan()['ports']})


def test_control_interface_comes_first(monkeypatch):
    g = _open(monkeypatch)
    assert [link.iface for link in g.links] == [4, 1]


def test_the_plan_still_names_both(monkeypatch):
    g = _open(monkeypatch)
    assert {(link.ep_out, link.ep_in) for link in g.links} == {(0x04, 0x85), (0x01, 0x81)}
