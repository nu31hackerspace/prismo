import utime
from src import config
from src import color
from src import buzzer
from src import state
from src import health_log
from machine import Pin

COLOR_READY_ONLINE = 0x0000FF
COLOR_READY_OFFLINE = 0xFF0000

class SuccessOutput:
    def __init__(self, pin_id):
        self.pin = Pin(pin_id, Pin.IN, Pin.PULL_DOWN)
        utime.sleep_ms(5)
        self.normally_closed = self.pin.value() == 1
        self.off()
        health_log.write_info("Lock output mode", mode="NC" if self.normally_closed else "NO")

    def on(self):
        self.pin.init(Pin.OUT, None, value=0 if self.normally_closed else 1)

    def off(self):
        if self.normally_closed:
            self.pin.init(Pin.IN, None)
        else:
            self.pin.init(Pin.OUT, None, value=0)

class ReaderUI:
    def __init__(self):
        self.success_pin = SuccessOutput(config.PIN_OUTPUT_SUCESS)
        self.machine_active = False

    def show_configuration_save(self):
        color.set_sub_light_color(0x00FF00)
        buzzer.play_success_sound()

    def reset(self):
        self.success_pin.off()

    def ready_to_read(self):
        color.set_sub_light_color(COLOR_READY_ONLINE if state.is_connected else COLOR_READY_OFFLINE)
        buzzer.turn_off()

    def success(self):
        color.set_sub_light_color(0x00FF00)
        self.success_pin.on()
        buzzer.play_success_sound()

        utime.sleep_ms(config.SUCCESS_SIGNAL_DURATION)
        self.success_pin.off()
        self.ready_to_read()

    def error(self):
        color.set_sub_light_color(0xFF0000)
        buzzer.play_error_sound()

        utime.sleep_ms(config.ERROR_SIGNAL_DURATION)

        self.ready_to_read()

    def machine_on(self):
        self.machine_active = True
        self.success_pin.on()
        color.set_sub_light_color(0x00FF00)
        buzzer.play_success_sound()

    def machine_off(self):
        self.machine_active = False
        self.success_pin.off()
        buzzer.play_success_sound()
        self.ready_to_read()
