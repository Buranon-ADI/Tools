import csv
import os
import threading
import time
import tkinter as tk
import traceback

import customtkinter as ctk
import pyvisa
import serial
import serial.tools.list_ports
from instrument import Controller

HERE           = os.path.dirname(os.path.abspath(__file__))
SETTING_FILE   = os.path.join(HERE, "setting.csv")
SETTING_FIELDS = ["section", "key", "value", "delay_ms", "interlock"]
SFR_MAP_CSV    = os.path.join(HERE, "..", "VK87_Debug_GUI", "sfr_map.csv")
SVI3_DESC_CSV  = os.path.join(HERE, "..", "VK87_Debug_GUI", "svi3_registers.csv")

UPD_HWIDS      = ("0403:6010", "0B6A:003C", "0456:DA02")
DEVICE_RAIL_COUNT = {"0316": 3, "0409": 4}
RAILS          = ["A", "B", "C", "D"]
VIN_SCALE_V    = {0b00: 8, 0b01: 16, 0b10: 32, 0b11: 64}
STATUS_BYTE_BITS = [(7, "UNUSED"), (6, "OFF"), (5, "VOUT OV"), (4, "IOUT OC"),
                    (3, "VIN UV"), (2, "TEMPERATURE"), (1, "CML"), (0, "OTHER")]
DE_IOUT_MAX    = [16, 32, 64, 128, 256, 512, 1024, 2048]
DE_IOUT_GAIN   = [10, 10, 10, 10, 10, 10, 5, 2.5]
IOUT_SCALE_OPTIONS = [f"{c:03b} -> {DE_IOUT_MAX[c]} A ({DE_IOUT_GAIN[c]:.1f}uA/A)" for c in range(8)]

SWI_RAIL       = [2048, 2304, 2560, 2816, 3072]
SWI_RAIL_NAMES = ["Global", "Rail A", "Rail B", "Rail C", "Rail D"]

RO_REGISTERS = {
    0x01: "SVI3_VERSION", 0x02: "TYPE_MFG_ID", 0x03: "MODEL_ID",
    0x04: "TEN_BIT_TEL_AVAIL", 0x05: "SIXTEEN_BIT_TEL_AVAIL",
    0x06: "CRC_EN_PSI_VID8", 0x07: "VID[7:0]",
    0x08: "DEFAULT_SLEW_VID_DEFAULT", 0x09: "SCALING",
    0x0A: "MAX_VOUT", 0x0B: "MIN_VOUT", 0x0C: "P_SYS_SCALE",
    0x0D: "DEFAULT_VID", 0x0E: "DEFAULT_LL", 0x0F: "FIRMWARE_ID",
}
SVI3_STATUS_REGISTERS = {0x10: "FAULT_STATUS", 0x11: "NACK_STATUS"}
WRITABLE_REGISTERS = {
    0x20: "SLEW_DECAY", 0x21: "LL_ADJUST", 0x22: "VOUT_OFFSET",
    0x23: "VID_MAX", 0x24: "VID_MIN", 0x25: "TEN_BIT_TEL_EN",
    0x26: "SIXTEEN_BIT_TEL_EN", 0x27: "OCP_THRESH",
    0x28: "OCP_WARN_THRESH", 0x29: "OCP_WARN_PULSE_DELAY",
    0x2A: "VRHOT_THRESH", 0x2B: "OTP_THRESH", 0x2C: "OVP_UVP_CONFIG",
    0x2D: "PHASE_SHED", 0x2E: "I_IN_WARN_THRESH",
}
TELEMETRY_REGISTERS = {
    0x30: "TEL_IOUT", 0x31: "TEL_VOUT", 0x32: "TEL_TEMP", 0x33: "TEL_POWER",
}
ALL_SVI3_REGISTERS = {**RO_REGISTERS, **SVI3_STATUS_REGISTERS, **WRITABLE_REGISTERS, **TELEMETRY_REGISTERS}
V_IN_SCALE_MAP     = {0b00: "Custom", 0b01: "Custom", 0b10: "32V", 0b11: "64V"}
V_IN_SCALE_VALUES  = {0: 8, 1: 16, 2: 32, 3: 64}

RELAY_ADDRESSES = ["0", "1", "2", "3"]
RELAY_DEFAULT   = "1"
RELAY_VID      = 0x1A86
PINS           = list(range(2, 10))
INTERLOCK_NONE = "-"
INTERLOCK_OPTS = [INTERLOCK_NONE] + [str(i) for i in range(1, 9)]

PSU_TIMEOUT_MS  = {"N8734A": 5000, "E36311A": 3000}
PROBE_TIMEOUT_S = 6
PSU_CHANNELS    = [
    ("N8734A", "N8734A", None),
    ("E36311A", "E36311A Ch1", "1"),
    ("E36311A", "E36311A Ch2", "2"),
]

GREEN       = "#2fa572"
GREEN_HOVER = "#268a5f"
GRAY        = "#3a3d42"
GRAY_HOVER  = "#4a4e54"
RED         = "#c0392b"
ORANGE      = "#e67e22"
WINDOW_BG   = "#FFF4C2"
BAR_BG      = "#FFD54F"
ROW_BG      = "#FFFBE6"
TEXT        = "#2C2C2C"
MUTED       = "#6B5E3A"
LED_OFF     = "#D2C38E"
LIGHT_GRAY  = "#bdc3c7"


ctk.ThemeManager.theme["CTkFont"]["size"] = 11
ctk.set_widget_scaling(0.8)

RELAY_COLUMNS = [("Pin", 26), ("", 14), ("", 40), ("", 40), ("", 52), ("ms", 46), ("Note", 0), ("Lock", 50)]


def column_padx(i):
    if i == 0:
        return (6, 2)
    if i == len(RELAY_COLUMNS) - 1:
        return (2, 6)
    return 2


def scrollable(parent):
    frame = ctk.CTkScrollableFrame(parent, fg_color="transparent")
    frame.pack(fill="both", expand=True)
    return frame


def decode_linear11(raw):
    exponent = (raw >> 11) & 0x1F
    if exponent >= 16:
        exponent -= 32
    mantissa = raw & 0x7FF
    if mantissa >= 1024:
        mantissa -= 2048
    return mantissa * (2 ** exponent)


def decode_vout(raw):
    return ((raw - 1) / 200 + 0.25) * 1000


def load_sfr_map():
    sfr_map = {}
    if not os.path.exists(SFR_MAP_CSV):
        return sfr_map
    with open(SFR_MAP_CSV, newline="") as f:
        for row in csv.DictReader(f):
            addr = int(row["addr"].replace("x", "0x"), 16)
            sfr_map[(int(row["page"]), addr)] = (row["name"], int(row["array_addr"]))
    return sfr_map


def load_svi3_descriptions():
    desc = {}
    if not os.path.exists(SVI3_DESC_CSV):
        return desc
    with open(SVI3_DESC_CSV, newline="") as f:
        for row in csv.DictReader(f):
            desc[int(row["reg"], 16)] = row["description"]
    return desc


def load_section(section):
    if not os.path.exists(SETTING_FILE):
        return []
    with open(SETTING_FILE, newline="", encoding="utf-8") as f:
        return [row for row in csv.DictReader(f) if row["section"] == section]


def save_section(section, rows):
    old = []
    if os.path.exists(SETTING_FILE):
        with open(SETTING_FILE, newline="", encoding="utf-8") as f:
            old = list(csv.DictReader(f))
    new = [{"section": section, **row} for row in rows]
    merged, placed = [], False
    for row in old:
        if row["section"] != section:
            merged.append(row)
        elif not placed:
            merged += new
            placed = True
    if not placed:
        merged += new
    with open(SETTING_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=SETTING_FIELDS, restval="", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(merged)


def list_upd_ports():
    return sorted((p.device, p.serial_number or "?") for p in serial.tools.list_ports.comports()
                  if any(f"VID:PID={h}" in p.hwid.upper() for h in UPD_HWIDS))


def init_svi3(controller, log, retries=3):
    for attempt in range(1, retries + 1):
        try:
            controller.svi3.reset()
            controller.svi3.initialize()
            addresses = controller.svi3.search()
            svi3_rails = ["A", "B"]
            if len(addresses) >= 3:
                controller.svi3.address.C = addresses[2]
                svi3_rails.append("C")
            if len(addresses) >= 4:
                controller.svi3.address.D = addresses[3]
                svi3_rails.append("D")
            controller.svi3.initialize()
            return svi3_rails
        except (ConnectionError, RuntimeError) as e:
            log(f"SVI3 init attempt {attempt}/{retries} failed: {type(e).__name__}: {e}")
            if attempt == retries:
                raise
            time.sleep(1.0)


class RelayRow(ctk.CTkFrame):
    def __init__(self, parent, pin, panel):
        super().__init__(parent, corner_radius=6, fg_color=ROW_BG)
        self.pin = pin
        self.panel = panel
        self.is_on = False
        self.grid_columnconfigure(6, weight=1)

        ctk.CTkLabel(self, text=f"D{pin}", width=26, anchor="w", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, padx=column_padx(0), pady=3)
        self.dot = ctk.CTkLabel(self, text="●", width=14, font=ctk.CTkFont(size=13), text_color=LED_OFF)
        self.dot.grid(row=0, column=1)

        self.on_btn = ctk.CTkButton(self, text="ON", width=40, height=22, fg_color=GREEN,
                                    hover_color=GREEN_HOVER, command=lambda: panel.relay_on(pin), state="disabled")
        self.on_btn.grid(row=0, column=2, padx=2)
        self.off_btn = ctk.CTkButton(self, text="OFF", width=40, height=22, fg_color=GRAY,
                                     hover_color=GRAY_HOVER, command=lambda: panel.relay_off(pin), state="disabled")
        self.off_btn.grid(row=0, column=3, padx=2)
        self.toggle_btn = ctk.CTkButton(self, text="Toggle", width=52, height=22, fg_color="transparent",
                                        border_width=1, border_color=MUTED, text_color=TEXT, command=self.on_toggle, state="disabled")
        self.toggle_btn.grid(row=0, column=4, padx=2)

        self.delay = ctk.CTkEntry(self, width=46, height=22, justify="right")
        self.delay.insert(0, "500")
        self.delay.grid(row=0, column=5, padx=2)

        self.note = ctk.CTkEntry(self, placeholder_text="Note", width=110, height=22)
        self.note.grid(row=0, column=6, padx=2, sticky="ew")

        self.interlock = ctk.CTkOptionMenu(self, values=INTERLOCK_OPTS, width=50, height=22)
        self.interlock.set(INTERLOCK_NONE)
        self.interlock.grid(row=0, column=7, padx=column_padx(7))

    @property
    def name(self):
        note = self.note.get().strip()
        return f"D{self.pin}" + (f" ({note})" if note else "")

    @property
    def group(self):
        g = self.interlock.get()
        return "" if g == INTERLOCK_NONE else g

    def set_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        for btn in (self.on_btn, self.off_btn, self.toggle_btn):
            btn.configure(state=state)

    def show_state(self, on):
        self.is_on = on
        self.dot.configure(text_color=GREEN if on else LED_OFF)
        self.configure(border_width=1 if on else 0, border_color=GREEN)

    def on_toggle(self):
        try:
            delay_ms = int(self.delay.get())
        except ValueError:
            self.panel.app.log(f"Relay: invalid toggle delay for {self.name}")
            return
        self.panel.relay_pulse(self.pin, delay_ms)


class RegisterTab:
    def __init__(self, parent, app):
        self.app = app
        self.controller = None
        self.address = None
        self.device_name = ""
        self.port = None
        self.fw = ""
        self.pmbus_rails = RAILS[:]
        self.svi3_rails = []
        self.sfr_map = load_sfr_map()
        self.svi3_desc = load_svi3_descriptions()

        self.ports = {}

        parent = scrollable(parent)
        dbar = ctk.CTkFrame(parent, fg_color="transparent")
        dbar.pack(fill="x", padx=4, pady=(4, 2))
        ctk.CTkLabel(dbar, text="Dongle", text_color=MUTED).pack(side="left", padx=(0, 2))
        self.port_menu = ctk.CTkOptionMenu(dbar, values=["--"], width=210, height=22,
                                           font=ctk.CTkFont(family="Consolas", size=11))
        self.port_menu.pack(side="left", padx=2)
        self.refresh_btn = ctk.CTkButton(dbar, text="↻", width=22, height=22, command=self.refresh_ports)
        self.refresh_btn.pack(side="left", padx=2)
        self.conn_btn = ctk.CTkButton(dbar, text="Connect", width=64, height=22, command=self.connect)
        self.conn_btn.pack(side="left", padx=2)
        self.disc_btn = ctk.CTkButton(dbar, text="Disconnect", width=76, height=22, fg_color=GRAY,
                                      hover_color=GRAY_HOVER, command=self.disconnect, state="disabled")
        self.disc_btn.pack(side="left", padx=2)

        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.pack(fill="x", padx=4, pady=(0, 2))
        self.no_hs_btn = ctk.CTkButton(bar, text="No Handshake", width=96, height=22, fg_color="#8e44ad",
                                       hover_color="#7d3c98", command=self._b2_precondition, state="disabled")
        self.no_hs_btn.pack(side="right", padx=2)
        self.hs_btn = ctk.CTkButton(bar, text="Handshake", width=80, height=22, fg_color=GRAY,
                                    hover_color=GRAY_HOVER, command=self._b2_reset, state="disabled")
        self.hs_btn.pack(side="right", padx=2)
        ctk.CTkLabel(bar, text="0xB2_2[6] all rails:", text_color=MUTED).pack(side="right", padx=(0, 4))

        self.status_label = ctk.CTkLabel(parent, text="Not connected",
                                         anchor="w", text_color=MUTED, font=ctk.CTkFont(family="Consolas", size=11))
        self.status_label.pack(fill="x", padx=8, pady=(0, 2))

        self._build_status_byte_panel(parent)
        self._build_iout_scale_panel(parent)
        self._build_register_rw_tab(parent)

    def refresh_ports(self):
        self.ports = {f"{port} | SER {ser}": (port, ser) for port, ser in list_upd_ports()}
        labels = list(self.ports) or ["--"]
        self.port_menu.configure(values=labels)
        last_ser = next((r["value"] for r in load_section("dongle") if r["key"] == "ser"), None)
        pick = next((lbl for lbl, (_, ser) in self.ports.items() if ser == last_ser), labels[0])
        self.port_menu.set(pick)
        self._log(f"Dongle list: {', '.join(self.ports) or 'no UPD dongles found'}"
                  + (f" | last used SER {last_ser}" if last_ser else ""))

    def _build_iout_scale_panel(self, parent):
        card = ctk.CTkFrame(parent, corner_radius=6, fg_color=ROW_BG)
        card.pack(fill="x", padx=4, pady=(0, 4))
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=8, pady=(4, 0))
        ctk.CTkLabel(top, text="0xDE IOUT_SCALE [2:0]", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
        self.de_read_btn = ctk.CTkButton(top, text="Read", width=50, height=22, command=self.read_iout_scale,
                                         state="disabled")
        self.de_read_btn.pack(side="left", padx=(8, 2))
        self.vren_btn = ctk.CTkButton(top, text="Check VREN", width=80, height=22, command=self.check_vren,
                                      state="disabled")
        self.vren_btn.pack(side="left", padx=2)

        self.vren_label = ctk.CTkLabel(card, text="VREN: not read", anchor="w", text_color=MUTED,
                                       font=ctk.CTkFont(family="Consolas", size=11, weight="bold"))
        self.vren_label.pack(fill="x", padx=8)

        rows = ctk.CTkFrame(card, fg_color="transparent")
        rows.pack(fill="x", padx=8, pady=(0, 6))
        self.de_rows = {}
        for r, rail in enumerate(RAILS):
            ctk.CTkLabel(rows, text=f"Rail {rail}", width=44, anchor="w").grid(row=r, column=0, padx=(0, 2))
            raw = ctk.CTkLabel(rows, text="[--]", width=44, font=ctk.CTkFont(family="Consolas", size=11))
            raw.grid(row=r, column=1, padx=2)
            menu = ctk.CTkOptionMenu(rows, values=IOUT_SCALE_OPTIONS, width=190, height=22,
                                     font=ctk.CTkFont(family="Consolas", size=11), state="disabled",
                                     command=lambda choice, r=rail: self.write_iout_scale(r, choice))
            menu.set("--")
            menu.grid(row=r, column=2, padx=2, pady=1, sticky="w")
            self.de_rows[rail] = (raw, menu)

    def _page(self, page):
        c, addr = self.controller, self.address
        c.pmbus.write_byte(address=addr, register=0x00, data=page)
        return int(c.pmbus.read_byte(address=addr, register=0x00))

    def _restore_page0(self):
        rb = self._page(0)
        self._log(f"  | -    | 0x00->{rb:#04x} | PAGE restore {'ok' if rb == 0 else 'MISMATCH'}")

    # VREN state is 0xF9 byte0 bit6 (oen_filt, filtered enable input); 0xDE only accepts writes while VREN is low
    def _read_vren(self, rail):
        page = RAILS.index(rail)
        rb = self._page(page)
        if rb != page:
            self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | PAGE MISMATCH, skipped")
            return None
        b0 = int(self.controller.pmbus.read_block(address=self.address, register=0xF9)[0])
        high = bool((b0 >> 6) & 1)
        self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | 0xF9[0]=0x{b0:02X} oen_filt[6]={int(high)} "
                  f"VREN {'HIGH' if high else 'LOW'}")
        return high

    def check_vren(self):
        self._log("VREN check (0xF9 byte0 bit6), all rails")
        self._log("  | Rail | PAGE      | Result")
        self._log("  |------|-----------|--------------------------------------")
        parts = []
        states = []
        for rail in self.pmbus_rails:
            high = self._read_vren(rail)
            states.append(high)
            parts.append(f"{rail}={'ERR' if high is None else 'HIGH' if high else 'LOW'}")
        self._restore_page0()
        if any(states):
            note, color = "0xDE LOCKED", RED
        elif None in states:
            note, color = "check failed", RED
        else:
            note, color = "0xDE writable", GREEN
        self.vren_label.configure(text=f"VREN: {' '.join(parts)} -- {note}", text_color=color)
        self._log(f"VREN: {' '.join(parts)} -- {note}")

    def read_iout_scale(self):
        c, addr = self.controller, self.address
        self._log("0xDE IOUT_SCALE read, all rails")
        self._log("  | Rail | PAGE      | 0xDE[0] | IOUT_SCALE")
        self._log("  |------|-----------|---------|------------------------------")
        for page, rail in enumerate(self.pmbus_rails):
            raw, menu = self.de_rows[rail]
            rb = self._page(page)
            if rb != page:
                self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | --      | PAGE MISMATCH, skipped")
                raw.configure(text="[ERR]")
                menu.set("--")
                continue
            b0 = int(c.pmbus.read_block(address=addr, register=0xDE)[0])
            raw.configure(text=f"[{b0:02X}]")
            menu.set(IOUT_SCALE_OPTIONS[b0 & 0x07])
            self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | 0x{b0:02X}    | {IOUT_SCALE_OPTIONS[b0 & 0x07]}")
        self._restore_page0()
        self.check_vren()

    def write_iout_scale(self, rail, choice):
        c, addr = self.controller, self.address
        new_code = IOUT_SCALE_OPTIONS.index(choice)
        self._log(f"0xDE Rail {rail}: IOUT_SCALE write request -> {choice}")
        self._log("  | Rail | PAGE      | Result")
        self._log("  |------|-----------|--------------------------------------")
        high = self._read_vren(rail)
        if high is None or high:
            state = "unknown" if high is None else "HIGH"
            self._log(f"  | {rail:<4} | -         | write BLOCKED -- VREN {state}, pull VREN low first")
            self._restore_page0()
            self.read_iout_scale()
            return
        data    = [int(b) for b in c.pmbus.read_block(address=addr, register=0xDE)]
        old_b0  = data[0]
        data[0] = (old_b0 & ~0x07) | new_code
        c.pmbus.write_block(address=addr, register=0xDE, data=data)
        rb_b0  = int(c.pmbus.read_block(address=addr, register=0xDE)[0])
        status = "OK" if (rb_b0 & 0x07) == new_code else "MISMATCH"
        self._log(f"  | {rail:<4} | -         | 0xDE[0] 0x{old_b0:02X} -> 0x{data[0]:02X}, "
                  f"readback 0x{rb_b0:02X} {status}")
        self._log(f"  | {rail:<4} | -         | IOUT_SCALE {IOUT_SCALE_OPTIONS[old_b0 & 0x07]} -> "
                  f"{IOUT_SCALE_OPTIONS[rb_b0 & 0x07]}")
        self._restore_page0()
        self.read_iout_scale()

    def _build_status_byte_panel(self, parent):
        card = ctk.CTkFrame(parent, corner_radius=6, fg_color=ROW_BG)
        card.pack(fill="x", padx=4, pady=(0, 4))
        ctk.CTkLabel(card, text="0x78 STATUS_BYTE", font=ctk.CTkFont(size=12, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=(8, 4), pady=(4, 0), sticky="w")
        self.sb_read_btn = ctk.CTkButton(card, text="Read", width=50, height=22, command=self.read_status_byte,
                                         state="disabled")
        self.sb_read_btn.grid(row=0, column=2, columnspan=4, padx=4, pady=(4, 0), sticky="w")
        for col, (_, label) in enumerate(STATUS_BYTE_BITS):
            ctk.CTkLabel(card, text=label, text_color=MUTED, font=ctk.CTkFont(size=9)).grid(
                row=1, column=col + 2, padx=4)

        self.sb_leds = {}
        for r, rail in enumerate(RAILS):
            ctk.CTkLabel(card, text=f"Rail {rail}", width=44, anchor="w").grid(row=r + 2, column=0, padx=(8, 2))
            raw = ctk.CTkLabel(card, text="[--]", width=44, font=ctk.CTkFont(family="Consolas", size=11))
            raw.grid(row=r + 2, column=1, padx=2)
            leds = []
            for col in range(len(STATUS_BYTE_BITS)):
                led = ctk.CTkLabel(card, text="●", text_color=LED_OFF, font=ctk.CTkFont(size=14), height=16)
                led.grid(row=r + 2, column=col + 2, padx=4)
                leds.append(led)
            self.sb_leds[rail] = (raw, leds)
        ctk.CTkLabel(card, text="", height=4).grid(row=len(RAILS) + 2, column=0)

    def _show_status_byte(self, rail, val):
        raw, leds = self.sb_leds[rail]
        raw.configure(text="[ERR]" if val is None else f"[{val:02X}]")
        for led, (bit, label) in zip(leds, STATUS_BYTE_BITS):
            if val is None:
                color = LED_OFF
            elif (val >> bit) & 1:
                color = RED
            else:
                color = LED_OFF if label == "UNUSED" else GREEN
            led.configure(text_color=color)

    def read_status_byte(self):
        c, addr = self.controller, self.address
        self._log("0x78 STATUS_BYTE read, all rails")
        self._log("  | Rail | PAGE      | 0x78 | Set bits")
        self._log("  |------|-----------|------|------------------------------")
        for page, rail in enumerate(self.pmbus_rails):
            c.pmbus.write_byte(address=addr, register=0x00, data=page)
            rb = int(c.pmbus.read_byte(address=addr, register=0x00))
            if rb != page:
                self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | --   | PAGE MISMATCH, skipped")
                self._show_status_byte(rail, None)
                continue
            val  = int(c.pmbus.read_byte(address=addr, register=0x78))
            bits = [label for bit, label in STATUS_BYTE_BITS if (val >> bit) & 1]
            self._log(f"  | {rail:<4} | {page:#04x}->{rb:#04x} | 0x{val:02X} | {', '.join(bits) or '-'}")
            self._show_status_byte(rail, val)
        c.pmbus.write_byte(address=addr, register=0x00, data=0)
        rb = int(c.pmbus.read_byte(address=addr, register=0x00))
        self._log(f"  | -    | 0x00->{rb:#04x} | PAGE restore {'ok' if rb == 0 else 'MISMATCH'}")

    def _log(self, msg):
        self.app.log(f"Reg: {msg}")

    def _set_connected(self, busy=False):
        connected = self.controller is not None
        idle_state = "disabled" if busy or connected else "normal"
        for w in (self.conn_btn, self.port_menu, self.refresh_btn):
            w.configure(state=idle_state)
        state = "normal" if connected and not busy else "disabled"
        for btn in (self.disc_btn, self.hs_btn, self.no_hs_btn, self.sb_read_btn, self.de_read_btn, self.vren_btn):
            btn.configure(state=state)
        for rail, (_, menu) in self.de_rows.items():
            menu.configure(state=state if rail in self.pmbus_rails else "disabled")

    def _update_status(self, svi3_text=""):
        if not self.controller:
            self.status_label.configure(text="Not connected")
            self.app.set_pill("dongle", "Dongle: --", GRAY)
            return
        self.status_label.configure(
            text=f"{self.port} | {self.device_name} @ 0x{self.address:02X} | {self.fw} | "
                 f"SVI3 {', '.join(self.svi3_rails) or '--'} {svi3_text}")
        options = self._pmbus_page_options()
        self.pmbus_page_menu.configure(values=options)
        if self.pmbus_page_var.get() not in options:
            self.pmbus_page_var.set(options[0])
        self.svi3_rail_menu.configure(values=self.svi3_rails or ["--"])
        self.svi3_rail_var.set(self.svi3_rails[0] if self.svi3_rails else "--")
        self.app.set_pill("dongle", f"{self.port} | {self.device_name}", GREEN)

    def connect(self):
        label = self.port_menu.get()
        if label not in self.ports:
            self._log("Dongle: no dongle selected -- click the refresh button")
            return
        self._set_connected(busy=True)
        self.app.set_pill("dongle", "Dongle: connecting...", ORANGE)
        threading.Thread(target=self._connect_worker, args=self.ports[label], daemon=True).start()

    # Controller() has no port argument: it takes the first UPD port it can open, so every other
    # free UPD port is held open while it connects (Windows COM ports are exclusive)
    def _connect_worker(self, port, ser):
        post = self.app.post
        svi3_text = ""
        held = []
        try:
            for other, _ in list_upd_ports():
                if other == port:
                    continue
                try:
                    held.append(serial.Serial(other))
                except serial.SerialException:
                    post(f"Dongle: {other} already in use elsewhere")
            post(f"Dongle: connecting to {port} (SER {ser}), holding {', '.join(h.port for h in held) or 'no other ports'}")
            try:
                c = Controller(silent=True)
            finally:
                for h in held:
                    h.close()
            if c.serial.port != port:
                c.disconnect()
                post(f"Dongle: library opened {c.serial.port} instead of {port} -- released; is {port} in use?")
                return

            addr = int(c.pmbus.address.A)
            self.controller, self.address, self.device_name, self.port = c, addr, "", port
            name = "".join(chr(b) for b in c.pmbus.read_block(address=addr, register=0xAD))
            self.device_name = name
            n_rails = next((n for key, n in DEVICE_RAIL_COUNT.items() if key in name), len(RAILS))
            self.pmbus_rails = RAILS[:n_rails]
            save_section("dongle", [{"key": "ser", "value": ser}])
            post(f"Dongle: {port} -> {name} at 0x{addr:02X}, rails {', '.join(self.pmbus_rails)} | SER {ser} saved")

            c.page_mode = True
            c.pmbus.write_byte(address=addr, register=0x00, data=0)
            post("Dongle: PAGE 0x00 written")
            self.fw = f"FW {c.get_firmware_type()} {c.get_firmware_signature()}"
            post(f"Dongle: {self.fw}")

            post("Dongle: SVI3 reset + initialize + search")
            self.svi3_rails = init_svi3(c, post)
            xC5       = [int(b) for b in c.pmbus.read_block(address=addr, register=0xC5)]
            svi3_mode = (xC5[0] >> 6) & 0x03
            vin_code  = (xC5[3] >> 6) & 0x03
            svi3_text = f"{'v3.12' if svi3_mode == 0b01 else 'v2.00'}, v_in_scale {VIN_SCALE_V[vin_code]} V"
            post(f"Dongle: SVI3 rails {self.svi3_rails} | 0xC5 [{'-'.join(f'{b:02X}' for b in xC5)}] {svi3_text}")
        except Exception as e:
            post(f"Dongle: {type(e).__name__}: {e}")
        finally:
            self.app.after(0, self._set_connected)
            self.app.after(0, self._update_status, svi3_text)

    def disconnect(self):
        if not self.controller:
            return
        self.controller.disconnect()
        self.app.log(f"Dongle: {self.port} disconnected")
        self.controller = None
        self.svi3_rails = []
        self.pmbus_rails = RAILS[:]
        self._set_connected()
        self._update_status()

    def close(self):
        if self.controller:
            self.controller.disconnect()

    def _set_page_checked(self, page, rail):
        self.controller.pmbus.set_page(page)
        readback = int(self.controller.pmbus.read_byte(address=self.address, register=0x00))
        if readback != page:
            self._log(f"Rail {rail}: set_page({page}) readback={readback} MISMATCH -- skipping")
            return False
        return True

    def _select_svi3_rail(self, rail):
        select = {
            "A": self.controller.svi3.select_rail_A,
            "B": self.controller.svi3.select_rail_B,
            "C": self.controller.svi3.select_rail_C,
            "D": self.controller.svi3.select_rail_D,
        }
        select[rail]()

    def _svi3_addr(self, rail):
        return getattr(self.controller.svi3.address, rail)

    def _wake_svi3_rail(self, rail):
        self._select_svi3_rail(rail)
        try:
            self.controller.svi3.read_register(0x01)
        except Exception:
            pass

    def _pmbus_page_options(self):
        return [f"{page} (Rail {rail})" for page, rail in enumerate(self.pmbus_rails)]

    def _build_register_rw_tab(self, scroll):

        self._add_section_label(scroll, "SFR Peek/Poke")
        sfr_frame = ctk.CTkFrame(scroll, fg_color=ROW_BG, corner_radius=10)
        sfr_frame.pack(fill="x", padx=5, pady=(0, 5))
        self._build_sfr_controls(sfr_frame)

        self._add_section_label(scroll, "PMBus")
        pmbus_frame = ctk.CTkFrame(scroll, fg_color=ROW_BG, corner_radius=10)
        pmbus_frame.pack(fill="x", padx=5, pady=(0, 5))
        self._build_pmbus_controls(pmbus_frame)

        self._add_section_label(scroll, "SVI3")
        svi3_frame = ctk.CTkFrame(scroll, fg_color=ROW_BG, corner_radius=10)
        svi3_frame.pack(fill="x", padx=5, pady=(0, 5))
        self._build_svi3_controls(svi3_frame)

    def _add_section_label(self, parent, text):
        ctk.CTkLabel(parent, text=text, font=("Segoe UI", 12, "bold"),
                     text_color="#7f8c8d").pack(anchor="w", padx=10, pady=(8, 2))

    def _build_sfr_controls(self, top):
        row1 = ctk.CTkFrame(top, fg_color="transparent")
        row1.pack(fill="x", padx=10, pady=(10, 2))

        ctk.CTkLabel(row1, text="Page:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.sfr_page_entry = ctk.CTkEntry(row1, width=50, font=("Consolas", 11),
                                            placeholder_text="0")
        self.sfr_page_entry.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row1, text="Addr (hex):", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.sfr_addr_entry = ctk.CTkEntry(row1, width=80, font=("Consolas", 11),
                                            placeholder_text="0x84")
        self.sfr_addr_entry.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row1, text="Lookup", width=70, command=self._sfr_lookup).pack(side="left", padx=(0, 10))

        self.sfr_name_label = ctk.CTkLabel(row1, text="", font=("Consolas", 11),
                                            text_color="#2980b9")
        self.sfr_name_label.pack(side="left", padx=(5, 0))

        row2 = ctk.CTkFrame(top, fg_color="transparent")
        row2.pack(fill="x", padx=10, pady=2)

        ctk.CTkLabel(row2, text="Array Addr:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.sfr_array_entry = ctk.CTkEntry(row2, width=80, font=("Consolas", 11),
                                             placeholder_text="86")
        self.sfr_array_entry.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row2, text="Read", width=70, fg_color="#27ae60",
                      hover_color="#219a52", command=self._sfr_read).pack(side="left", padx=(0, 5))

        ctk.CTkLabel(row2, text="Write:", font=("Segoe UI", 11)).pack(side="left", padx=(10, 4))
        self.sfr_write_entry = ctk.CTkEntry(row2, width=80, font=("Consolas", 11),
                                             placeholder_text="0xFF")
        self.sfr_write_entry.pack(side="left", padx=(0, 5))

        ctk.CTkButton(row2, text="Write", width=70, fg_color="#e67e22",
                      hover_color="#cf6d17", command=self._sfr_write).pack(side="left")

        row3 = ctk.CTkFrame(top, fg_color="transparent")
        row3.pack(fill="x", padx=10, pady=(2, 10))

        ctk.CTkLabel(row3, text="SWI:", font=("Segoe UI", 11, "bold"),
                     text_color="#7f8c8d").pack(side="left", padx=(0, 4))
        self.swi_rail_var = ctk.StringVar(value="Global")
        ctk.CTkOptionMenu(row3, values=SWI_RAIL_NAMES, variable=self.swi_rail_var,
                          width=100).pack(side="left", padx=(0, 5))

        ctk.CTkLabel(row3, text="Offset:", font=("Segoe UI", 11)).pack(side="left", padx=(5, 4))
        self.swi_offset_entry = ctk.CTkEntry(row3, width=60, font=("Consolas", 11),
                                              placeholder_text="0x1E")
        self.swi_offset_entry.pack(side="left", padx=(0, 5))

        ctk.CTkButton(row3, text="Calc", width=50,
                      command=self._swi_calc).pack(side="left")

    def _sfr_lookup(self):
        try:
            page = int(self.sfr_page_entry.get() or "0")
            addr_str = self.sfr_addr_entry.get().strip()
            addr = int(addr_str, 16) if addr_str.startswith("0x") else int(addr_str, 16)
        except ValueError:
            self.sfr_name_label.configure(text="Invalid input")
            return

        entry = self.sfr_map.get((page, addr))
        if entry is None:
            self.sfr_name_label.configure(text=f"Not found: page {page}, 0x{addr:02X}")
            return

        name, array_addr = entry
        self.sfr_name_label.configure(text=f"{name} | array_addr = {array_addr}")
        self.sfr_array_entry.delete(0, "end")
        self.sfr_array_entry.insert(0, str(array_addr))

    def _sfr_read(self):
        try:
            array_addr = int(self.sfr_array_entry.get())
        except ValueError:
            self._log("SFR Read: invalid array_addr")
            return

        self.controller.pmbus.write_word(register=0xFC, data=array_addr)
        val = self.controller.pmbus.read_byte(register=0xFD)
        val = int(val)

        name = self._sfr_name_for(array_addr)
        line = f"SFR Read  [{name}]  array_addr={array_addr}  -> 0x{val:02X} ({val:08b}b)"
        self._log(line)

    def _sfr_write(self):
        try:
            array_addr = int(self.sfr_array_entry.get())
            write_str = self.sfr_write_entry.get().strip()
            data = int(write_str, 16) if write_str.startswith("0x") else int(write_str)
        except ValueError:
            self._log("SFR Write: invalid input")
            return

        self.controller.pmbus.write_word(register=0xFC, data=array_addr)
        self.controller.pmbus.write_byte(register=0xFD, data=data)

        self.controller.pmbus.write_word(register=0xFC, data=array_addr)
        readback = int(self.controller.pmbus.read_byte(register=0xFD))

        name = self._sfr_name_for(array_addr)
        match = "OK" if readback == data else "MISMATCH"
        line = (f"SFR Write [{name}]  array_addr={array_addr}  "
                f"wrote=0x{data:02X}  readback=0x{readback:02X}  {match}")
        self._log(line)

    def _swi_calc(self):
        rail_idx = SWI_RAIL_NAMES.index(self.swi_rail_var.get())
        try:
            offset_str = self.swi_offset_entry.get().strip()
            offset = int(offset_str, 16) if offset_str.startswith("0x") else int(offset_str)
        except ValueError:
            self._log("SWI Calc: invalid offset")
            return

        array_addr = SWI_RAIL[rail_idx] + offset
        self.sfr_array_entry.delete(0, "end")
        self.sfr_array_entry.insert(0, str(array_addr))
        self.sfr_name_label.configure(
            text=f"SWI {self.swi_rail_var.get()} + 0x{offset:02X} = {array_addr} (0x{array_addr:04X})")

    def _sfr_name_for(self, array_addr):
        for (page, addr), (name, aa) in self.sfr_map.items():
            if aa == array_addr:
                return f"{name} (p{page} 0x{addr:02X})"
        return f"addr {array_addr}"

    def _build_pmbus_controls(self, top):
        row1 = ctk.CTkFrame(top, fg_color="transparent")
        row1.pack(fill="x", padx=10, pady=(10, 2))

        ctk.CTkLabel(row1, text="Page:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.pmbus_page_var = ctk.StringVar(value="0 (Rail A)")
        self.pmbus_page_menu = ctk.CTkOptionMenu(row1, values=self._pmbus_page_options(),
                                                 variable=self.pmbus_page_var, width=120)
        self.pmbus_page_menu.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row1, text="Register:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.pmbus_reg_entry = ctk.CTkEntry(row1, width=80, font=("Consolas", 11),
                                             placeholder_text="0x78")
        self.pmbus_reg_entry.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row1, text="Type:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.pmbus_type_var = ctk.StringVar(value="byte")
        ctk.CTkOptionMenu(row1, values=["byte", "word", "block"],
                          variable=self.pmbus_type_var, width=80).pack(side="left")

        row2 = ctk.CTkFrame(top, fg_color="transparent")
        row2.pack(fill="x", padx=10, pady=(2, 2))

        ctk.CTkButton(row2, text="Read", width=80, fg_color="#27ae60",
                      hover_color="#219a52", command=self._pmbus_read).pack(side="left", padx=(0, 5))
        ctk.CTkButton(row2, text="Read All Rails", width=100, fg_color="#2980b9",
                      hover_color="#2471a3", command=self._pmbus_read_all_rails).pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row2, text="Write Data:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.pmbus_write_entry = ctk.CTkEntry(row2, width=120, font=("Consolas", 11),
                                               placeholder_text="0xFF or 0xAA 0xBB ...")
        self.pmbus_write_entry.pack(side="left", padx=(0, 5))

        ctk.CTkButton(row2, text="Write", width=80, fg_color="#e67e22",
                      hover_color="#cf6d17", command=self._pmbus_write).pack(side="left")

        row3 = ctk.CTkFrame(top, fg_color="transparent")
        row3.pack(fill="x", padx=10, pady=(2, 2))

        self.pmbus_linear11_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(row3, text="Linear11 decode", variable=self.pmbus_linear11_var,
                        font=("Segoe UI", 10)).pack(side="left", padx=(0, 15))

        self.pmbus_vid_var = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(row3, text="VID decode (VOUT)", variable=self.pmbus_vid_var,
                        font=("Segoe UI", 10)).pack(side="left")

        row4 = ctk.CTkFrame(top, fg_color="transparent")
        row4.pack(fill="x", padx=10, pady=(2, 10))

        ctk.CTkLabel(row4, text="Send Byte:", font=("Segoe UI", 11, "bold"),
                     text_color="#7f8c8d").pack(side="left", padx=(0, 8))

        ctk.CTkLabel(row4, text="Register:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.pmbus_sb_reg_entry = ctk.CTkEntry(row4, width=80, font=("Consolas", 11))
        self.pmbus_sb_reg_entry.insert(0, "0x03")
        self.pmbus_sb_reg_entry.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row4, text="Send Byte", width=80, fg_color="#8e44ad",
                      hover_color="#7d3c98", command=self._pmbus_send_byte).pack(side="left")

        # Packed only once a block read fills it -- an empty CTkFrame keeps its default 200 px height
        self.pmbus_grid_frame = ctk.CTkFrame(top, fg_color="transparent")
        self.pmbus_grid = None

    GRID_COLS = 8
    GRID_EDIT_COLOR = ORANGE

    def _pmbus_show_block_grid(self, page, reg, data):
        for w in self.pmbus_grid_frame.winfo_children():
            w.destroy()

        orig = [int(b) for b in data]
        rail = RAILS[page] if page < len(RAILS) else "?"
        ctk.CTkLabel(self.pmbus_grid_frame,
                     text=f"0x{reg:02X}  Page {page} (Rail {rail})  {len(orig)} bytes  -- edit cells, then Write Block",
                     font=("Segoe UI", 10, "bold"), text_color="#5d6d7e").grid(
            row=0, column=0, columnspan=self.GRID_COLS + 1, sticky="w", pady=(4, 2))

        for c in range(self.GRID_COLS):
            ctk.CTkLabel(self.pmbus_grid_frame, text=f"+{c}", font=("Consolas", 10),
                         text_color="#7f8c8d").grid(row=1, column=c + 1, padx=2)

        entries = []
        for i, val in enumerate(orig):
            r, c = divmod(i, self.GRID_COLS)
            if c == 0:
                ctk.CTkLabel(self.pmbus_grid_frame, text=f"[{i:2d}]", font=("Consolas", 10),
                             text_color="#7f8c8d").grid(row=r + 2, column=0, padx=(0, 4), sticky="e")
            var = ctk.StringVar(value=f"{val:02X}")
            entry = ctk.CTkEntry(self.pmbus_grid_frame, width=40, height=24, textvariable=var,
                                 font=("Consolas", 11), justify="center")
            entry.grid(row=r + 2, column=c + 1, padx=2, pady=1)
            var.trace_add("write", lambda *_, idx=i: self._pmbus_grid_mark(idx))
            entries.append((entry, var))

        default_border = entries[0][0].cget("border_color") if entries else None
        btn_row = len(orig) // self.GRID_COLS + 3
        btns = ctk.CTkFrame(self.pmbus_grid_frame, fg_color="transparent")
        btns.grid(row=btn_row, column=0, columnspan=self.GRID_COLS + 1, sticky="w", pady=(6, 0))
        ctk.CTkButton(btns, text="Revert", width=70, fg_color=LIGHT_GRAY, text_color=TEXT,
                      hover_color="#a6acaf", command=self._pmbus_grid_revert).pack(side="left", padx=(0, 5))
        ctk.CTkButton(btns, text="Write Block", width=100, fg_color="#e67e22",
                      hover_color="#cf6d17", command=self._pmbus_grid_write).pack(side="left")

        self.pmbus_grid = {"page": page, "reg": reg, "orig": orig,
                           "entries": entries, "border": default_border}
        self.pmbus_grid_frame.pack(fill="x", padx=10, pady=(0, 10))

    def _pmbus_grid_parse(self, text):
        text = text.strip()
        if text.lower().startswith("0x"):
            text = text[2:]
        v = int(text, 16)
        if not 0 <= v <= 0xFF:
            raise ValueError
        return v

    def _pmbus_grid_mark(self, idx):
        g = self.pmbus_grid
        if g is None:
            return
        entry, var = g["entries"][idx]
        try:
            changed = self._pmbus_grid_parse(var.get()) != g["orig"][idx]
            entry.configure(border_color=self.GRID_EDIT_COLOR if changed else g["border"])
        except ValueError:
            entry.configure(border_color=RED)

    def _pmbus_grid_revert(self):
        g = self.pmbus_grid
        for (entry, var), val in zip(g["entries"], g["orig"]):
            var.set(f"{val:02X}")
            entry.configure(border_color=g["border"])

    def _pmbus_grid_write(self):
        g = self.pmbus_grid
        page, reg, orig = g["page"], g["reg"], g["orig"]
        new = []
        for i, (entry, var) in enumerate(g["entries"]):
            try:
                new.append(self._pmbus_grid_parse(var.get()))
            except ValueError:
                entry.configure(border_color=RED)
                self._log(f"PMBus Block Write reg=0x{reg:02X}: byte [{i}] '{var.get()}' is not a valid hex byte -- aborted")
                return

        changed = [i for i in range(len(new)) if new[i] != orig[i]]
        if not changed:
            self._log(f"PMBus Block Write page={page} reg=0x{reg:02X}: no bytes changed -- nothing written")
            return

        try:
            self.controller.pmbus.set_page(page)
            self.controller.pmbus.write_block(address=self.address, register=reg, data=new)
            readback = [int(b) for b in self.controller.pmbus.read_block(address=self.address, register=reg)]
        except Exception as e:
            self._log(f"PMBus Block Write page={page} reg=0x{reg:02X} ERROR: {e}")
            return

        self._log(f"PMBus Block Write page={page} reg=0x{reg:02X} ({len(new)} bytes, {len(changed)} changed)")
        self._log("  | Byte | Old  | New  | Readback | Status   |")
        self._log("  |------|------|------|----------|----------|")
        n_bad = 0
        for i, (entry, var) in enumerate(g["entries"]):
            rb = readback[i] if i < len(readback) else None
            ok = rb == new[i]
            if not ok:
                n_bad += 1
            if i in changed or not ok:
                rb_str = f"0x{rb:02X}" if rb is not None else "--"
                self._log(f"  | [{i:2d}] | 0x{orig[i]:02X} | 0x{new[i]:02X} | {rb_str:<8} | "
                          f"{'OK' if ok else 'MISMATCH':<8} |")
            if rb is not None:
                var.set(f"{rb:02X}")
        if len(readback) != len(new):
            self._log(f"  Readback length {len(readback)} != written length {len(new)}")
        self._log(f"PMBus Block Write reg=0x{reg:02X}: {'OK' if n_bad == 0 else f'{n_bad} byte(s) MISMATCH'}")

        g["orig"] = readback[:len(new)] + new[len(readback):]
        for i, (entry, var) in enumerate(g["entries"]):
            ok = i < len(readback) and readback[i] == new[i]
            entry.configure(border_color=g["border"] if ok else RED)

    def _pmbus_get_page(self):
        return int(self.pmbus_page_var.get()[0])

    def _pmbus_read(self):
        page = self._pmbus_get_page()
        try:
            reg_str = self.pmbus_reg_entry.get().strip()
            reg = int(reg_str, 16) if reg_str.startswith("0x") else int(reg_str)
        except ValueError:
            self._log("PMBus Read: invalid register")
            return

        self.controller.pmbus.set_page(page)
        dtype = self.pmbus_type_var.get()

        try:
            if dtype == "byte":
                val = int(self.controller.pmbus.read_byte(address=self.address, register=reg))
                line = f"PMBus Read  page={page} reg=0x{reg:02X} [byte] -> 0x{val:02X} ({val:08b}b) dec={val}"

            elif dtype == "word":
                val = int(self.controller.pmbus.read_word(address=self.address, register=reg, merge=True))
                high = (val >> 8) & 0xFF
                low = val & 0xFF
                line = f"PMBus Read  page={page} reg=0x{reg:02X} [word] -> 0x{val:04X} (H=0x{high:02X} L=0x{low:02X})"
                if self.pmbus_linear11_var.get():
                    decoded = decode_linear11(val)
                    line += f"  Linear11={decoded:.4f}"
                if self.pmbus_vid_var.get():
                    decoded = decode_vout(val)
                    line += f"  VID={decoded/1000:.4f} V"

            elif dtype == "block":
                data = self.controller.pmbus.read_block(address=self.address, register=reg)
                hex_str = " ".join(f"0x{int(b):02X}" for b in data)
                line = f"PMBus Read  page={page} reg=0x{reg:02X} [block] -> [{hex_str}] ({len(data)} bytes)"
                self._pmbus_show_block_grid(page, reg, data)

        except Exception as e:
            line = f"PMBus Read  page={page} reg=0x{reg:02X} ERROR: {e}"

        self._log(line)

    def _pmbus_read_all_rails(self):
        try:
            reg_str = self.pmbus_reg_entry.get().strip()
            reg = int(reg_str, 16) if reg_str.startswith("0x") else int(reg_str)
        except ValueError:
            self._log("PMBus Read All Rails: invalid register")
            return

        dtype = self.pmbus_type_var.get()
        rail_names = [f"Rail {r}" for r in self.pmbus_rails]
        self._log(f"--- PMBus Read All Rails  reg=0x{reg:02X} [{dtype}] ---")

        for page in range(len(self.pmbus_rails)):
            self.controller.pmbus.set_page(page)
            try:
                if dtype == "byte":
                    val = int(self.controller.pmbus.read_byte(address=self.address, register=reg))
                    line = f"  {rail_names[page]} (p{page}): 0x{val:02X} ({val:08b}b) dec={val}"
                elif dtype == "word":
                    val = int(self.controller.pmbus.read_word(address=self.address, register=reg, merge=True))
                    high = (val >> 8) & 0xFF
                    low = val & 0xFF
                    line = f"  {rail_names[page]} (p{page}): 0x{val:04X} (H=0x{high:02X} L=0x{low:02X})"
                    if self.pmbus_linear11_var.get():
                        decoded = decode_linear11(val)
                        line += f"  Linear11={decoded:.4f}"
                    if self.pmbus_vid_var.get():
                        decoded = decode_vout(val)
                        line += f"  VID={decoded/1000:.4f} V"
                elif dtype == "block":
                    data = self.controller.pmbus.read_block(address=self.address, register=reg)
                    hex_str = " ".join(f"0x{int(b):02X}" for b in data)
                    line = f"  {rail_names[page]} (p{page}): [{hex_str}] ({len(data)} bytes)"
            except Exception as e:
                line = f"  {rail_names[page]} (p{page}): ERROR: {e}"

            self._log(line)
        self._log(f"PMBus Read All Rails  reg=0x{reg:02X} [{dtype}] done")

    def _pmbus_send_byte(self):
        page = self._pmbus_get_page()
        try:
            reg_str = self.pmbus_sb_reg_entry.get().strip()
            reg = int(reg_str, 16) if reg_str.startswith("0x") else int(reg_str, 16)
        except ValueError:
            self._log("PMBus Send Byte: invalid register")
            return

        self.controller.pmbus.set_page(page)
        try:
            self.controller.pmbus.send_byte(reg)
            line = f"PMBus Send Byte  page={page} reg=0x{reg:02X} -> OK"
        except Exception as e:
            line = f"PMBus Send Byte  page={page} reg=0x{reg:02X} -> ERROR: {e}"

        self._log(line)

    def _pmbus_write(self):
        page = self._pmbus_get_page()
        try:
            reg_str = self.pmbus_reg_entry.get().strip()
            reg = int(reg_str, 16) if reg_str.startswith("0x") else int(reg_str)
        except ValueError:
            self._log("PMBus Write: invalid register")
            return

        self.controller.pmbus.set_page(page)
        dtype = self.pmbus_type_var.get()
        write_str = self.pmbus_write_entry.get().strip()

        try:
            if dtype == "byte":
                data = int(write_str, 16) if write_str.startswith("0x") else int(write_str)
                self.controller.pmbus.write_byte(address=self.address, register=reg, data=data)
                readback = int(self.controller.pmbus.read_byte(address=self.address, register=reg))
                match = "OK" if readback == data else "MISMATCH"
                line = (f"PMBus Write page={page} reg=0x{reg:02X} [byte] "
                        f"wrote=0x{data:02X} readback=0x{readback:02X} {match}")

            elif dtype == "word":
                parts = write_str.split()
                if len(parts) == 1:
                    data = int(parts[0], 16) if parts[0].startswith("0x") else int(parts[0])
                else:
                    data = [int(p, 16) if p.startswith("0x") else int(p) for p in parts]
                self.controller.pmbus.write_word(address=self.address, register=reg, data=data)
                readback = int(self.controller.pmbus.read_word(address=self.address, register=reg, merge=True))
                line = f"PMBus Write page={page} reg=0x{reg:02X} [word] wrote={write_str} readback=0x{readback:04X}"

            elif dtype == "block":
                parts = write_str.split()
                data = [int(p, 16) if p.startswith("0x") else int(p) for p in parts]
                self.controller.pmbus.write_block(address=self.address, register=reg, data=data)
                readback = self.controller.pmbus.read_block(address=self.address, register=reg)
                rb_hex = " ".join(f"0x{int(b):02X}" for b in readback)
                line = f"PMBus Write page={page} reg=0x{reg:02X} [block] wrote={write_str} readback=[{rb_hex}]"

        except Exception as e:
            line = f"PMBus Write page={page} reg=0x{reg:02X} ERROR: {e}"

        self._log(line)

    def _build_svi3_controls(self, top):
        row1 = ctk.CTkFrame(top, fg_color="transparent")
        row1.pack(fill="x", padx=10, pady=(10, 2))

        ctk.CTkLabel(row1, text="Rail:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.svi3_rail_var = ctk.StringVar(value="A")
        self.svi3_rail_menu = ctk.CTkOptionMenu(row1, values=self.svi3_rails or ["--"],
                                                variable=self.svi3_rail_var, width=80)
        self.svi3_rail_menu.pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row1, text="Register:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        reg_options = [f"0x{reg:02X} {name}" for reg, name in ALL_SVI3_REGISTERS.items()]
        self.svi3_reg_var = ctk.StringVar(value=reg_options[0])
        ctk.CTkOptionMenu(row1, values=reg_options, variable=self.svi3_reg_var,
                          width=250, command=self._svi3_reg_changed).pack(side="left", padx=(0, 10))

        self.svi3_desc_label = ctk.CTkLabel(top, text="", font=("Consolas", 10),
                                             text_color="#5d6d7e", wraplength=800,
                                             justify="left")
        self.svi3_desc_label.pack(fill="x", padx=14, pady=(0, 2))
        self._svi3_reg_changed(reg_options[0])

        row2 = ctk.CTkFrame(top, fg_color="transparent")
        row2.pack(fill="x", padx=10, pady=(2, 2))

        ctk.CTkButton(row2, text="Read", width=80, fg_color="#27ae60",
                      hover_color="#219a52", command=self._svi3_read).pack(side="left", padx=(0, 5))
        ctk.CTkButton(row2, text="Read All Rails", width=100, fg_color="#2980b9",
                      hover_color="#2471a3", command=self._svi3_read_all_rails).pack(side="left", padx=(0, 10))

        ctk.CTkLabel(row2, text="Write:", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.svi3_write_entry = ctk.CTkEntry(row2, width=80, font=("Consolas", 11),
                                              placeholder_text="0xFF")
        self.svi3_write_entry.pack(side="left", padx=(0, 5))

        ctk.CTkButton(row2, text="Write", width=80, fg_color="#e67e22",
                      hover_color="#cf6d17", command=self._svi3_write).pack(side="left")

        row3 = ctk.CTkFrame(top, fg_color="transparent")
        row3.pack(fill="x", padx=10, pady=(8, 2))

        ctk.CTkLabel(row3, text="Telemetry:", font=("Segoe UI", 11, "bold"),
                     text_color="#7f8c8d").pack(side="left", padx=(0, 8))
        for label, cmd in [
            ("VOUT", self._svi3_tel_vout), ("IOUT", self._svi3_tel_iout),
            ("VIN", self._svi3_tel_vin), ("TEMP", self._svi3_tel_temp),
            ("Read All Tel.", self._svi3_tel_all),
        ]:
            ctk.CTkButton(row3, text=label, width=70, height=28,
                          font=("Segoe UI", 10), command=cmd).pack(side="left", padx=2)

        row4 = ctk.CTkFrame(top, fg_color="transparent")
        row4.pack(fill="x", padx=10, pady=(2, 10))

        ctk.CTkLabel(row4, text="Set VOUT:", font=("Segoe UI", 11, "bold"),
                     text_color="#7f8c8d").pack(side="left", padx=(0, 8))

        ctk.CTkLabel(row4, text="Voltage (V):", font=("Segoe UI", 11)).pack(side="left", padx=(0, 4))
        self.svi3_set_vout_entry = ctk.CTkEntry(row4, width=80, font=("Consolas", 11))
        self.svi3_set_vout_entry.insert(0, "0.900")
        self.svi3_set_vout_entry.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row4, text="Set VOUT", width=80, height=28, fg_color="#e67e22",
                      hover_color="#cf6d17", font=("Segoe UI", 10),
                      command=self._svi3_set_vout).pack(side="left", padx=2)

        ctk.CTkButton(row4, text="Set VID=0", width=80, height=28, fg_color="#e74c3c",
                      hover_color="#c0392b", font=("Segoe UI", 10),
                      command=self._svi3_set_vid_zero).pack(side="left", padx=(10, 2))

    def _svi3_reg_changed(self, selection):
        reg = int(selection.split()[0], 16)
        desc = self.svi3_desc.get(reg, "")
        self.svi3_desc_label.configure(text=desc)

    def _svi3_get_reg(self):
        sel = self.svi3_reg_var.get()
        return int(sel.split()[0], 16)

    def _svi3_read(self):
        rail = self.svi3_rail_var.get()
        reg = self._svi3_get_reg()
        name = ALL_SVI3_REGISTERS.get(reg, "?")

        self._wake_svi3_rail(rail)
        try:
            val = self.controller.svi3.read_register(reg)
            if val is None:
                line = f"SVI3 Read  Rail {rail}  0x{reg:02X} {name} -> NACK"
            else:
                val = int(val)
                line = f"SVI3 Read  Rail {rail}  0x{reg:02X} {name} -> 0x{val:02X} ({val:08b}b)"
        except Exception as e:
            line = f"SVI3 Read  Rail {rail}  0x{reg:02X} {name} -> ERROR: {e}"

        self._log(line)

    def _svi3_read_all_rails(self):
        reg = self._svi3_get_reg()
        name = ALL_SVI3_REGISTERS.get(reg, "?")
        self._log(f"--- SVI3 Read All Rails  0x{reg:02X} {name} ---")

        for rail in self.svi3_rails:
            self._wake_svi3_rail(rail)
            try:
                val = self.controller.svi3.read_register(reg)
                if val is None:
                    line = f"  Rail {rail}: NACK"
                else:
                    val = int(val)
                    line = f"  Rail {rail}: 0x{val:02X} ({val:08b}b)"
            except Exception as e:
                line = f"  Rail {rail}: ERROR: {e}"
            self._log(line)
        self._log(f"SVI3 Read All Rails  0x{reg:02X} {name} done")

    def _svi3_write(self):
        rail = self.svi3_rail_var.get()
        reg = self._svi3_get_reg()
        name = ALL_SVI3_REGISTERS.get(reg, "?")

        if reg in RO_REGISTERS or reg in SVI3_STATUS_REGISTERS or reg in TELEMETRY_REGISTERS:
            self._log(f"SVI3 Write  Rail {rail}  0x{reg:02X} {name} -> REFUSED (read-only)")
            return

        try:
            write_str = self.svi3_write_entry.get().strip()
            data = int(write_str, 16) if write_str.startswith("0x") else int(write_str)
        except ValueError:
            self._log("SVI3 Write: invalid data")
            return

        self._wake_svi3_rail(rail)
        try:
            self.controller.svi3.write_register(reg, data)
            readback = self.controller.svi3.read_register(reg)
            rb = int(readback) if readback is not None else None
            match = "OK" if rb == data else ("MISMATCH" if rb is not None else "NACK")
            rb_str = f"0x{rb:02X}" if rb is not None else "NACK"
            line = f"SVI3 Write Rail {rail}  0x{reg:02X} {name}  wrote=0x{data:02X}  readback={rb_str}  {match}"
        except Exception as e:
            line = f"SVI3 Write Rail {rail}  0x{reg:02X} {name}  ERROR: {e}"

        self._log(line)

    def _svi3_tel_vout(self):
        rail = self.svi3_rail_var.get()
        self._wake_svi3_rail(rail)
        try:
            result = self.controller.svi3.measure_output_voltage(address=self._svi3_addr(rail), split=True)
            if result is None or result[0] is None:
                line = f"SVI3 Tel  Rail {rail}  VOUT = NACK"
            else:
                vout, raw = result
                line = f"SVI3 Tel  Rail {rail}  VOUT = {vout:.4f} V  (raw=0x{raw:04X})"
        except Exception as e:
            line = f"SVI3 Tel  Rail {rail}  VOUT = ERROR: {e}"
        self._log(line)

    def _svi3_tel_iout(self):
        rail = self.svi3_rail_var.get()
        self._wake_svi3_rail(rail)
        try:
            iout, raw = self.controller.svi3.measure_output_current(address=self._svi3_addr(rail), split=True)
            line = f"SVI3 Tel  Rail {rail}  IOUT = {iout:.2f} A  (raw=0x{raw:04X})"
        except Exception as e:
            line = f"SVI3 Tel  Rail {rail}  IOUT = ERROR: {e}"
        self._log(line)

    def _svi3_tel_vin(self):
        rail = self.svi3_rail_var.get()
        self._wake_svi3_rail(rail)
        try:
            result = self.controller.svi3.measure_input_voltage(address=self._svi3_addr(rail), raw=True)
            if result is None:
                line = f"SVI3 Tel  Rail {rail}  VIN = NACK"
            else:
                raw = int(result)
                reg09 = int(self.controller.svi3.read_register(register=0x09))
                vin_scale_code = (reg09 >> 6) & 0x03
                vin = raw * V_IN_SCALE_VALUES[vin_scale_code] / 1024
                scale_label = V_IN_SCALE_MAP.get(vin_scale_code, "?")
                line = f"SVI3 Tel  Rail {rail}  VIN = {vin:.3f} V  (raw=0x{raw:04X}, scale={scale_label})"
        except Exception as e:
            line = f"SVI3 Tel  Rail {rail}  VIN = ERROR: {e}"
        self._log(line)

    def _svi3_tel_temp(self):
        rail = self.svi3_rail_var.get()
        self._wake_svi3_rail(rail)
        try:
            temp = self.controller.svi3.measure_temperature(address=self._svi3_addr(rail))
            if isinstance(temp, (list, tuple)):
                line = f"SVI3 Tel  Rail {rail}  TEMP = {temp[0]:.1f} C  (raw=0x{temp[1]:04X})"
            else:
                line = f"SVI3 Tel  Rail {rail}  TEMP = {temp:.1f} C"
        except Exception as e:
            line = f"SVI3 Tel  Rail {rail}  TEMP = ERROR: {e}"
        self._log(line)

    def _svi3_tel_all(self):
        rail = self.svi3_rail_var.get()
        self._wake_svi3_rail(rail)
        self._log(f"--- Telemetry Rail {rail} ---")
        self._svi3_tel_vout()
        self._svi3_tel_iout()
        self._svi3_tel_vin()
        self._svi3_tel_temp()

    def _svi3_set_vout(self):
        rail = self.svi3_rail_var.get()
        try:
            voltage = float(self.svi3_set_vout_entry.get().strip())
        except ValueError:
            self._log("SVI3 Set VOUT: invalid voltage")
            return

        self._wake_svi3_rail(rail)
        try:
            self.controller.svi3.set_output_voltage(voltage)
            self._log(f"SVI3 Set VOUT  Rail {rail}  target={voltage:.4f} V")
        except Exception as e:
            self._log(f"SVI3 Set VOUT  Rail {rail}  target={voltage:.4f} V  ERROR: {e}")
            return

        time.sleep(0.5)

        self._wake_svi3_rail(rail)
        try:
            result = self.controller.svi3.measure_output_voltage(address=self._svi3_addr(rail), split=True)
            if result is None or result[0] is None:
                self._log(f"SVI3 Set VOUT  Rail {rail}  readback=NACK")
            else:
                vout, raw = result
                self._log(f"SVI3 Set VOUT  Rail {rail}  readback={vout:.4f} V  (raw=0x{raw:04X})")
        except Exception as e:
            self._log(f"SVI3 Set VOUT  Rail {rail}  readback ERROR: {e}")

    def _svi3_set_vid_zero(self):
        rail = self.svi3_rail_var.get()
        addr = getattr(self.controller.svi3.address, rail)
        self._wake_svi3_rail(rail)
        try:
            self.controller.svi3.set_output_voltage(code=0, address=addr)
            self._log(f"SVI3 Set VID=0  Rail {rail}  address=0x{int(addr):02X}")
        except Exception as e:
            self._log(f"SVI3 Set VID=0  Rail {rail}  ERROR: {e}")

    def _b2_precondition(self):
        self._log(f"0xB2 Pre-condition: setting byte[2] bit6 (SPS_3V_No_Handshake) on rails {', '.join(self.pmbus_rails)}")
        for page, rail in enumerate(self.pmbus_rails):
            if not self._set_page_checked(page, rail):
                continue
            try:
                b2_before = self.controller.pmbus.read_block(address=self.address, register=0xB2)
                before_hex = " ".join(f"0x{b:02X}" for b in b2_before)

                b2_write = list(b2_before)
                b2_write[2] = b2_write[2] | 0x40
                self.controller.pmbus.write_block(address=self.address, register=0xB2, data=b2_write)

                b2_after = self.controller.pmbus.read_block(address=self.address, register=0xB2)
                after_hex = " ".join(f"0x{b:02X}" for b in b2_after)

                self._log(f"  Rail {rail}: [{before_hex}] -> [{after_hex}]")
            except Exception as e:
                self._log(f"  Rail {rail}: ERROR: {e}")
        self._log("0xB2 Pre-condition done")

    def _b2_reset(self):
        self._log(f"0xB2 Reset: clearing byte[2] bit6 (SPS_3V_No_Handshake) on rails {', '.join(self.pmbus_rails)}")
        for page, rail in enumerate(self.pmbus_rails):
            if not self._set_page_checked(page, rail):
                continue
            try:
                b2_before = self.controller.pmbus.read_block(address=self.address, register=0xB2)
                before_hex = " ".join(f"0x{b:02X}" for b in b2_before)

                b2_write = list(b2_before)
                b2_write[2] = b2_write[2] & ~0x40
                self.controller.pmbus.write_block(address=self.address, register=0xB2, data=b2_write)

                b2_after = self.controller.pmbus.read_block(address=self.address, register=0xB2)
                after_hex = " ".join(f"0x{b:02X}" for b in b2_after)

                self._log(f"  Rail {rail}: [{before_hex}] -> [{after_hex}]")
            except Exception as e:
                self._log(f"  Rail {rail}: ERROR: {e}")
        self._log("0xB2 Reset done")


class RelayTab:
    def __init__(self, parent, app):
        self.app = app
        self.ser = None
        self.port = None
        self.addr = RELAY_DEFAULT

        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.pack(fill="x", padx=4, pady=(4, 2))
        ctk.CTkLabel(bar, text="Addr", text_color=MUTED).pack(side="left", padx=(0, 2))
        self.addr_menu = ctk.CTkOptionMenu(bar, values=RELAY_ADDRESSES, width=44, height=22,
                                           command=self.select_address)
        self.addr_menu.set(self.addr)
        self.addr_menu.pack(side="left", padx=(0, 6))
        self.port_menu = ctk.CTkOptionMenu(bar, values=[""], width=72, height=22)
        self.port_menu.pack(side="left", padx=2)
        ctk.CTkButton(bar, text="↻", width=22, height=22, command=self.refresh_ports).pack(side="left", padx=2)
        self.connect_btn = ctk.CTkButton(bar, text="Connect", width=64, height=22, command=self.toggle_connection)
        self.connect_btn.pack(side="left", padx=2)
        ctk.CTkButton(bar, text="Auto", width=44, height=22, fg_color="transparent", border_width=1, border_color=MUTED, text_color=TEXT,
                      command=self.auto_detect).pack(side="left", padx=2)

        bar2 = ctk.CTkFrame(parent, fg_color="transparent")
        bar2.pack(fill="x", padx=4, pady=(0, 2))
        ctk.CTkLabel(bar2, text="Interlock", text_color=MUTED).pack(side="left", padx=(0, 4))
        self.mode = ctk.CTkSegmentedButton(bar2, values=["Block", "Auto-off"], height=22)
        self.mode.set("Block")
        self.mode.pack(side="left")
        self.interlock_delay = ctk.CTkEntry(bar2, width=40, height=22, justify="right")
        self.interlock_delay.insert(0, "50")
        self.interlock_delay.pack(side="left", padx=(8, 0))
        ctk.CTkLabel(bar2, text="ms", text_color=MUTED).pack(side="left", padx=2)
        ctk.CTkButton(bar2, text="Save", width=44, height=22, fg_color="transparent", border_width=1, border_color=MUTED, text_color=TEXT,
                      command=self.save_and_log).pack(side="right", padx=2)

        table = ctk.CTkFrame(parent, fg_color="transparent")
        table.pack(fill="x", padx=4, pady=2)
        table.grid_columnconfigure(0, weight=1)
        header = ctk.CTkFrame(table, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(6, weight=1)
        for i, (text, width) in enumerate(RELAY_COLUMNS):
            ctk.CTkLabel(header, text=text, width=width, height=16, anchor="w", text_color=MUTED).grid(
                row=0, column=i, padx=column_padx(i), sticky="ew")
        self.cards = {}
        for i, pin in enumerate(PINS):
            row = RelayRow(table, pin, self)
            row.grid(row=i + 1, column=0, sticky="ew", pady=1)
            self.cards[pin] = row

        cmd = ctk.CTkFrame(parent, fg_color="transparent")
        cmd.pack(fill="x", padx=4, pady=(4, 4))
        cmd.grid_columnconfigure(0, weight=1)
        self.cmd_entry = ctk.CTkEntry(cmd, placeholder_text="Cmd, e.g. D2_L or *IDN?", height=22)
        self.cmd_entry.grid(row=0, column=0, sticky="ew")
        self.cmd_entry.bind("<Return>", lambda _: self.send_manual())
        ctk.CTkButton(cmd, text="Send", width=44, height=22, command=self.send_manual).grid(row=0, column=1, padx=4)

        self.refresh_ports()
        self.load_config()

    def ch340_ports(self):
        return [p.device for p in serial.tools.list_ports.comports() if p.vid == RELAY_VID]

    def refresh_ports(self):
        ports = self.ch340_ports()
        self.port_menu.configure(values=ports or [""])
        self.port_menu.set(ports[0] if ports else "")

    def _open(self, port):
        log = self.app.log
        s = serial.Serial(port, 9600, timeout=2, write_timeout=1)
        time.sleep(2)
        s.reset_input_buffer()
        s.write(b"*IDN?\n")
        response = s.readline().decode().strip()
        if not response.startswith("8Ch Relay Control"):
            s.close()
            log(f"Relay: {port} not a relay device (got: {response or 'no response'})")
            return False
        parts = response.split(",")
        addr = parts[1].strip() if len(parts) > 1 else "0"
        if addr != self.addr:
            s.close()
            log(f"Relay: {port} addr {addr}, expected addr {self.addr} -- skipped")
            return False
        self.ser = s
        self.port = port
        self.port_menu.set(port)
        self.connect_btn.configure(text="Disconnect")
        self.addr_menu.configure(state="disabled")
        for card in self.cards.values():
            card.set_enabled(True)
            card.show_state(False)
        self.app.set_pill("relay", f"Relay {port} | addr {addr}", GREEN)
        log(f"Relay: {port} connected (addr {addr}), all relays shown OFF")
        return True

    def toggle_connection(self):
        if self.ser:
            self.disconnect()
            return
        port = self.port_menu.get()
        if not port:
            self.app.log("Relay: no CH340 port selected")
            return
        self.app.set_pill("relay", "Relay: connecting...", ORANGE)
        self.app.update()
        try:
            if not self._open(port):
                self.app.set_pill("relay", "Relay: --", GRAY)
        except (serial.SerialException, OSError, ValueError) as e:
            self.app.log(f"Relay: {port} failed ({e})")
            self.app.set_pill("relay", "Relay: --", GRAY)

    def auto_detect(self):
        self.disconnect()
        ports = self.ch340_ports()
        if not ports:
            self.app.log("Relay: no CH340 ports found")
            return
        self.app.log(f"Relay: scanning {', '.join(ports)} for addr {self.addr}")
        self.app.set_pill("relay", "Relay: scanning...", ORANGE)
        self.app.update()
        for _ in range(2):
            for port in ports:
                try:
                    if self._open(port):
                        return
                except (serial.SerialException, OSError, ValueError) as e:
                    self.app.log(f"Relay: {port} failed ({e})")
                self.app.update()
        self.app.set_pill("relay", f"Relay addr {self.addr} not found", RED)

    def disconnect(self):
        if self.ser and self.ser.is_open:
            self.ser.close()
            self.app.log(f"Relay: {self.port} disconnected")
        self.ser = None
        self.port = None
        self.connect_btn.configure(text="Connect")
        self.addr_menu.configure(state="normal")
        for card in self.cards.values():
            card.set_enabled(False)
            card.show_state(False)
        self.app.set_pill("relay", "Relay: --", GRAY)

    def send(self, cmd):
        if not (self.ser and self.ser.is_open):
            return False
        try:
            self.ser.write(f"{cmd}\n".encode())
            return True
        except serial.SerialException as e:
            self.app.log(f"Relay: write failed: {e}")
            self.disconnect()
            return False

    def conflicts(self, pin):
        group = self.cards[pin].group
        if not group:
            return []
        return [p for p, c in self.cards.items() if p != pin and c.group == group and c.is_on]

    def interlock_delay_ms(self):
        try:
            return int(self.interlock_delay.get())
        except ValueError:
            return 50

    def relay_on(self, pin, after_on=None):
        conflicts = self.conflicts(pin)
        if conflicts:
            group = self.cards[pin].group
            if self.mode.get() == "Block":
                for cp in conflicts:
                    self.app.log(f"Relay: BLOCKED D{pin} -- {self.cards[cp].name} is ON (interlock {group})")
                return
            for cp in conflicts:
                self.relay_off(cp)
                self.app.log(f"Relay: auto-off {self.cards[cp].name} (interlock {group})")
            self.app.after(self.interlock_delay_ms(), lambda: self._do_on(pin, after_on))
            return
        self._do_on(pin, after_on)

    def _do_on(self, pin, after_on=None):
        if self.send(f"D{pin}_L"):
            self.cards[pin].show_state(True)
            self.app.log(f"Relay: {self.cards[pin].name} ON")
            if after_on:
                after_on()

    def relay_off(self, pin):
        if self.send(f"D{pin}_H"):
            self.cards[pin].show_state(False)
            self.app.log(f"Relay: {self.cards[pin].name} OFF")

    def relay_pulse(self, pin, delay_ms):
        self.relay_on(pin, after_on=lambda: self.app.after(delay_ms, lambda: self.relay_off(pin)))

    def send_manual(self):
        cmd = self.cmd_entry.get().strip()
        if not cmd:
            return
        if not (self.ser and self.ser.is_open):
            self.app.log("Relay: not connected")
            return
        self.ser.reset_input_buffer()
        self.ser.write(f"{cmd}\n".encode())
        time.sleep(0.1)
        response = ""
        while self.ser.in_waiting:
            response += self.ser.read(self.ser.in_waiting).decode()
        self.app.log(f"Relay: > {cmd}  ->  {response.strip() or '(no response)'}")
        self.cmd_entry.delete(0, "end")

    def select_address(self, addr):
        if addr == self.addr:
            return
        self.app.log(f"Relay: addr {self.addr} -> {addr} (saved to {os.path.basename(SETTING_FILE)} on Save/close)")
        self.addr = addr

    def load_config(self):
        for row in load_section("relay"):
            key, value = row["key"], row["value"]
            if key == "addr" and value in RELAY_ADDRESSES:
                self.addr = value
                self.addr_menu.set(value)
            elif key == "interlock_mode":
                self.mode.set("Auto-off" if value == "auto_off" else "Block")
            elif key == "interlock_delay_ms":
                self.interlock_delay.delete(0, "end")
                self.interlock_delay.insert(0, value or "50")
            elif key.startswith("D") and key[1:].isdigit() and int(key[1:]) in self.cards:
                card = self.cards[int(key[1:])]
                if value:
                    card.note.insert(0, value)
                if row.get("delay_ms"):
                    card.delay.delete(0, "end")
                    card.delay.insert(0, row["delay_ms"])
                card.interlock.set(row.get("interlock") or INTERLOCK_NONE)

    def save_config(self):
        rows = [
            {"key": "addr", "value": self.addr},
            {"key": "interlock_mode", "value": "auto_off" if self.mode.get() == "Auto-off" else "block"},
            {"key": "interlock_delay_ms", "value": self.interlock_delay.get()},
        ]
        rows += [{"key": f"D{pin}", "value": card.note.get(), "delay_ms": card.delay.get(), "interlock": card.group}
                 for pin, card in self.cards.items()]
        save_section("relay", rows)

    def save_and_log(self):
        self.save_config()
        self.app.log(f"Relay: config saved to {os.path.basename(SETTING_FILE)}")

    def close(self):
        self.save_config()
        if self.ser and self.ser.is_open:
            self.ser.close()


class PowerTab:
    def __init__(self, parent, app):
        self.app = app
        self.rm = pyvisa.ResourceManager()
        self.instruments = {}
        self.auto_id = None
        self.channels = []

        bar = ctk.CTkFrame(parent, fg_color="transparent")
        bar.pack(fill="x", padx=4, pady=(4, 2))
        self.detect_btn = ctk.CTkButton(bar, text="Detect + Connect", width=110, height=22, command=self.detect)
        self.detect_btn.pack(side="left", padx=2)
        ctk.CTkButton(bar, text="Disconnect", width=76, height=22, fg_color=GRAY, hover_color=GRAY_HOVER,
                      command=self.disconnect).pack(side="left", padx=2)
        self.dots = {}
        for model in PSU_TIMEOUT_MS:
            dot = ctk.CTkLabel(bar, text="●", width=14, text_color=RED, font=ctk.CTkFont(size=13))
            dot.pack(side="left", padx=(10, 2))
            ctk.CTkLabel(bar, text=model, text_color=MUTED).pack(side="left")
            self.dots[model] = dot

        bar2 = ctk.CTkFrame(parent, fg_color="transparent")
        bar2.pack(fill="x", padx=4, pady=(0, 2))
        ctk.CTkButton(bar2, text="Read All", width=60, height=22, fg_color="transparent", border_width=1, border_color=MUTED, text_color=TEXT,
                      command=self.read_all).pack(side="left", padx=2)
        self.auto_sw = ctk.CTkSwitch(bar2, text="Auto readback", command=self.toggle_auto)
        self.auto_sw.pack(side="left", padx=(10, 4))
        self.interval = ctk.CTkEntry(bar2, width=50, height=22, justify="right")
        self.interval.insert(0, "1000")
        self.interval.pack(side="left")
        ctk.CTkLabel(bar2, text="ms", text_color=MUTED).pack(side="left", padx=2)

        for model, label, ch in PSU_CHANNELS:
            self.channels.append(self._build_channel(parent, model, label, ch))

    def _build_channel(self, parent, model, label, ch):
        card = ctk.CTkFrame(parent, corner_radius=6, fg_color=ROW_BG)
        card.pack(fill="x", padx=4, pady=3)
        chan = {"model": model, "label": label, "ch": ch}

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=6, pady=(4, 0))
        chan["led"] = ctk.CTkLabel(top, text="●", width=14, text_color=LED_OFF, font=ctk.CTkFont(size=13))
        chan["led"].pack(side="left")
        ctk.CTkLabel(top, text=label, width=90, anchor="w", font=ctk.CTkFont(size=12, weight="bold")).pack(
            side="left", padx=(2, 6))
        chan["meas"] = ctk.CTkLabel(top, text="-- V  /  -- A", anchor="w", font=ctk.CTkFont(family="Consolas", size=12))
        chan["meas"].pack(side="left")
        if model == "N8734A":
            chan["cc"] = ctk.CTkLabel(top, text="CC", text_color=LED_OFF, font=ctk.CTkFont(weight="bold"))
            chan["cc"].pack(side="right", padx=4)
            chan["cv"] = ctk.CTkLabel(top, text="CV", text_color=LED_OFF, font=ctk.CTkFont(weight="bold"))
            chan["cv"].pack(side="right", padx=4)

        row = ctk.CTkFrame(card, fg_color="transparent")
        row.pack(fill="x", padx=6, pady=(2, 5))
        ctk.CTkLabel(row, text="V", text_color=MUTED).pack(side="left", padx=(0, 2))
        chan["v"] = ctk.CTkEntry(row, width=64, height=22, justify="right")
        chan["v"].pack(side="left", padx=(0, 6))
        ctk.CTkLabel(row, text="I", text_color=MUTED).pack(side="left", padx=(0, 2))
        chan["i"] = ctk.CTkEntry(row, width=64, height=22, justify="right")
        chan["i"].pack(side="left", padx=(0, 6))
        ctk.CTkButton(row, text="Set", width=40, height=22, command=lambda: self.set_vi(chan)).pack(side="left", padx=2)
        ctk.CTkButton(row, text="Read", width=44, height=22, fg_color="transparent", border_width=1, border_color=MUTED, text_color=TEXT,
                      command=lambda: self.read_settings(chan)).pack(side="left", padx=2)
        ctk.CTkButton(row, text="ON", width=40, height=22, fg_color=GREEN, hover_color=GREEN_HOVER,
                      command=lambda: self.output(chan, True)).pack(side="left", padx=(10, 2))
        ctk.CTkButton(row, text="OFF", width=40, height=22, fg_color=GRAY, hover_color=GRAY_HOVER,
                      command=lambda: self.output(chan, False)).pack(side="left", padx=2)
        if model == "N8734A":
            ctk.CTkButton(row, text="Clr+OFF", width=56, height=22, fg_color=ORANGE,
                          command=lambda: self.clear_off(chan)).pack(side="left", padx=2)
        return chan

    @staticmethod
    def _wsfx(chan):
        return f", (@{chan['ch']})" if chan["ch"] else ""

    @staticmethod
    def _qsfx(chan):
        return f" (@{chan['ch']})" if chan["ch"] else ""

    def detect(self):
        self.disconnect()
        serials = {r["key"]: r["value"] for r in load_section("supply") if r["value"]}
        wanted  = {model: serials[model] for model in PSU_TIMEOUT_MS if model in serials}
        missing = [model for model in PSU_TIMEOUT_MS if model not in serials]
        if missing:
            self.app.log(f"Power: no serial for {', '.join(missing)} in {os.path.basename(SETTING_FILE)} "
                         f"(section 'supply')")
        resources = [r for r in self.rm.list_resources() if not r.startswith("ASRL")]
        self.app.log(f"Power: probing {len(resources)} VISA resource(s) for "
                     + ", ".join(f"{m}={s}" for m, s in wanted.items()))
        self.detect_btn.configure(state="disabled")
        self.app.set_pill("power", "Power: scanning...", ORANGE)
        threading.Thread(target=self._detect_worker, args=(resources, wanted), daemon=True).start()

    def _probe(self, resource, out):
        try:
            with self.rm.open_resource(resource) as inst:
                inst.timeout = 3000
                out["idn"] = inst.query("*IDN?").strip()
        except Exception:
            pass

    def _detect_worker(self, resources, wanted):
        found = {}
        for resource in resources:
            out = {}
            probe = threading.Thread(target=self._probe, args=(resource, out), daemon=True)
            probe.start()
            probe.join(PROBE_TIMEOUT_S)
            if probe.is_alive():
                self.app.post(f"Power: {resource} no response within {PROBE_TIMEOUT_S} s -- skipped")
                continue
            fields = [f.strip().upper() for f in out.get("idn", "").split(",")]
            for model, serial_no in wanted.items():
                if serial_no.upper() in fields:
                    found[model] = resource
        self.app.after(0, self._connect, found, wanted)

    def _connect(self, found, wanted):
        self.detect_btn.configure(state="normal")
        for model in wanted:
            if model not in found:
                self.app.log(f"Power: {model} ({wanted[model]}) not detected")
                continue
            resource = found[model]
            inst = self.rm.open_resource(resource)
            inst.timeout = PSU_TIMEOUT_MS[model]
            if model == "N8734A":
                inst.write_termination = "\n"
                inst.read_termination = "\n"
            idn = inst.query("*IDN?").strip()
            self.instruments[model] = inst
            self.app.log(f"Power: {model} connected on {resource} ({idn})")
        self._refresh_dots()
        for chan in self.channels:
            self.read_settings(chan)
        self.read_all()

    def _refresh_dots(self):
        for model, dot in self.dots.items():
            dot.configure(text_color=GREEN if model in self.instruments else RED)
        n = len(self.instruments)
        color = GREEN if n == len(PSU_TIMEOUT_MS) else ORANGE if n else GRAY
        self.app.set_pill("power", f"Power: {', '.join(self.instruments) or '--'}", color)

    def disconnect(self):
        self.auto_sw.deselect()
        self.toggle_auto()
        for model, inst in list(self.instruments.items()):
            inst.close()
            self.app.log(f"Power: {model} disconnected")
        self.instruments.clear()
        self._refresh_dots()

    def _inst(self, chan):
        inst = self.instruments.get(chan["model"])
        if not inst:
            self.app.log(f"Power: {chan['model']} not connected")
        return inst

    def set_vi(self, chan):
        inst = self._inst(chan)
        if not inst:
            return
        try:
            v = float(chan["v"].get())
            i = float(chan["i"].get())
        except ValueError:
            self.app.log(f"Power: {chan['label']} invalid V/I value")
            return
        try:
            inst.write(f"VOLT {v}{self._wsfx(chan)}")
            inst.write(f"CURR {i}{self._wsfx(chan)}")
            rv = float(inst.query(f"VOLT?{self._qsfx(chan)}"))
            ri = float(inst.query(f"CURR?{self._qsfx(chan)}"))
            self.app.log(f"Power: {chan['label']} set V={v:.4f} V, I={i:.4f} A  (readback {rv:.4f} V, {ri:.4f} A)")
        except pyvisa.VisaIOError as e:
            self.app.log(f"Power: {chan['label']} set failed: {e}")

    def read_settings(self, chan):
        inst = self.instruments.get(chan["model"])
        if not inst:
            return
        try:
            v = float(inst.query(f"VOLT?{self._qsfx(chan)}"))
            i = float(inst.query(f"CURR?{self._qsfx(chan)}"))
        except pyvisa.VisaIOError as e:
            self.app.log(f"Power: {chan['label']} read settings failed: {e}")
            return
        for entry, val in ((chan["v"], v), (chan["i"], i)):
            entry.delete(0, "end")
            entry.insert(0, f"{val:.4f}")

    def output(self, chan, on):
        inst = self._inst(chan)
        if not inst:
            return
        state = "ON" if on else "OFF"
        try:
            inst.write(f"OUTP {state}{self._wsfx(chan)}")
            rb = inst.query(f"OUTP?{self._qsfx(chan)}").strip()
            self.app.log(f"Power: {chan['label']} output {state}  (readback {rb})")
            chan["led"].configure(text_color=GREEN if rb == "1" else LED_OFF)
        except pyvisa.VisaIOError as e:
            self.app.log(f"Power: {chan['label']} output {state} failed: {e}")

    def clear_off(self, chan):
        inst = self._inst(chan)
        if not inst:
            return
        try:
            inst.write("OUTP:PROT:CLE")
            inst.write("OUTP OFF")
            rb = inst.query("OUTP?").strip()
            self.app.log(f"Power: {chan['label']} protection cleared, output OFF  (readback {rb})")
            chan["led"].configure(text_color=GREEN if rb == "1" else LED_OFF)
        except pyvisa.VisaIOError as e:
            self.app.log(f"Power: {chan['label']} Clr+OFF failed: {e}")

    def read_all(self):
        for chan in self.channels:
            inst = self.instruments.get(chan["model"])
            if not inst:
                chan["meas"].configure(text="-- V  /  -- A")
                chan["led"].configure(text_color=LED_OFF)
                continue
            try:
                v  = float(inst.query(f"MEAS:VOLT?{self._qsfx(chan)}"))
                i  = float(inst.query(f"MEAS:CURR?{self._qsfx(chan)}"))
                on = inst.query(f"OUTP?{self._qsfx(chan)}").strip() == "1"
            except pyvisa.VisaIOError:
                chan["meas"].configure(text="-- V  /  -- A")
                continue
            text = f"{v:8.4f} V  /  {i:8.4f} A"
            if chan["model"] == "N8734A":
                text += f"  /  {v * i:8.3f} W"
                status = int(inst.query("STAT:OPER:COND?"))
                chan["cv"].configure(text_color=GREEN if status & 256 else LED_OFF)
                chan["cc"].configure(text_color=ORANGE if status & 1024 else LED_OFF)
            chan["meas"].configure(text=text)
            chan["led"].configure(text_color=GREEN if on else LED_OFF)

    def toggle_auto(self):
        if self.auto_id:
            self.app.after_cancel(self.auto_id)
            self.auto_id = None
        if self.auto_sw.get():
            self._auto_loop()

    def _auto_loop(self):
        self.read_all()
        try:
            ms = max(200, int(self.interval.get()))
        except ValueError:
            ms = 1000
        self.auto_id = self.app.after(ms, self._auto_loop)

    def close(self):
        self.disconnect()


class SecondSetupApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("blue")
        self.title("Second Setup")
        self.configure(fg_color=WINDOW_BG)
        self.geometry("432x468")
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(self, corner_radius=0, fg_color=BAR_BG)
        bar.grid(row=0, column=0, sticky="ew")
        ctk.CTkLabel(bar, text="Second Setup", font=ctk.CTkFont(size=13, weight="bold")).pack(
            side="left", padx=8, pady=6)
        self.pills = {}
        for key, text in (("power", "Power: --"), ("relay", "Relay: --"), ("dongle", "Dongle: --")):
            pill = ctk.CTkLabel(bar, text=f"  {text}  ", height=20, corner_radius=8, fg_color=GRAY,
                                text_color="white")
            pill.pack(side="right", padx=(2, 6))
            self.pills[key] = pill

        tabs = ctk.CTkTabview(self, height=200, fg_color=WINDOW_BG, border_width=1, border_color=BAR_BG)
        tabs.grid(row=1, column=0, sticky="nsew", padx=8, pady=(2, 2))
        self.regs   = RegisterTab(tabs.add("Register R/W"), self)
        bench = scrollable(tabs.add("Power + Relay"))
        self.power  = PowerTab(bench, self)
        tk.Frame(bench, height=2, bg=BAR_BG).pack(fill="x", padx=4, pady=(8, 4))
        self.relay  = RelayTab(bench, self)

        self.log_box = ctk.CTkTextbox(self, height=70, fg_color=ROW_BG, text_color=TEXT, font=ctk.CTkFont(family="Consolas", size=10),
                                      state="disabled")
        self.log_box.grid(row=2, column=0, sticky="ew", padx=8, pady=(2, 8))
        self.regs.refresh_ports()

        self.protocol("WM_DELETE_WINDOW", self.on_close)

    def log(self, msg):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def post(self, msg):
        self.after(0, self.log, msg)

    def report_callback_exception(self, exc, val, tb):
        self.log(f"ERROR: {exc.__name__}: {val}")
        traceback.print_exception(exc, val, tb)

    def set_pill(self, key, text, color):
        self.pills[key].configure(text=f"  {text}  ", fg_color=color)

    def on_close(self):
        try:
            self.power.close()
            self.relay.close()
        finally:
            self.regs.close()
            self.destroy()


if __name__ == "__main__":
    SecondSetupApp().mainloop()
