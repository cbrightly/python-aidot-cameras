# Names vulture reports as unused that are used, for a reason it cannot see.
# Read by scripts/code_health.py (vulture treats each name below as a use).
# Never imported or run. Add a name only with the reason it is a false
# positive; dead code is removed, not listed here.

# Used only inside quoted annotations, imported under TYPE_CHECKING to keep
# av and the session classes off the import path
# (camera/client.py, camera/webrtc_open.py).
Union
AvVideoFrame

# paho-mqtt callback signature: on_connect / on_disconnect receive userdata
# positionally whether or not it is used (camera/protocol.py).
ud

# Re-exported for back-compat: the public API and tests import it from
# aidot_cameras.device_client.
_parse_alarm_event
