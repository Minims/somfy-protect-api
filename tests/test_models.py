from somfy_protect_api.api.devices.category import Category
from somfy_protect_api.api.model import AvailableStatus, Device


def test_device_accepts_mqtt_response_without_box_id():
    device = Device(
        device_id="d",
        site_id="s",
        label="Camera",
        version="1.2",
        device_definition={"label": "Somfy One"},
        status={},
        diagnosis={},
        settings={},
        mac="00:11:22:33:44:55",
        video_backend="webrtc",
        update_available=True,
    )
    assert device.mac == "00:11:22:33:44:55"
    assert device.video_backend == "webrtc"
    assert device.update_available is True


def test_mqtt_enum_and_category_names():
    assert AvailableStatus.DISARMED.name.lower() == "disarmed"
    assert AvailableStatus.ARMED.name.lower() == "armed"
    assert AvailableStatus.PARTIAL.name.lower() == "partial"
    assert Category.OUTDDOR_CAMERA is Category.OUTDOOR_CAMERA
    assert Category["somfy_one"].value == "Somfy One"
    assert Category.VIDEOPHONE.value == "Connected Videophone"
