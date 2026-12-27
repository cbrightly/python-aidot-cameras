"""Constants for the camera layer.

Upstream's constants are re-exported explicitly so camera modules have a single
import site, and so a constant that upstream renames or drops fails loudly here
(by name) instead of somewhere deep in the camera code.  Only camera-specific
keys are defined locally.
"""

# Four of these have moved before (API_URL_TEMPLATE, APP_ID, DEFAULT_REGION,
# PUBLIC_KEY_PEM live in aidot.login_const since 0.3.56 and were in aidot.const
# on 0.3.54-0.3.55), so they come through _upstream; the other 31 names below
# have always been on aidot.const, so they are imported directly and still
# fail loudly here, by name, if upstream ever moves one.
from ._upstream import (  # re-exported: "X as X" marks each one public for type checkers
    API_URL_TEMPLATE as API_URL_TEMPLATE,
    APP_ID as APP_ID,
    DEFAULT_REGION as DEFAULT_REGION,
    PUBLIC_KEY_PEM as PUBLIC_KEY_PEM,
)

from aidot.const import (  # re-exported: "X as X" marks each one public for type checkers
    CONF_ACCESS_TOKEN as CONF_ACCESS_TOKEN,
    CONF_AES_KEY as CONF_AES_KEY,
    CONF_APP_ID as CONF_APP_ID,
    CONF_ATTR as CONF_ATTR,
    CONF_CCT as CONF_CCT,
    CONF_COUNTRY as CONF_COUNTRY,
    CONF_DEVICE_LIST as CONF_DEVICE_LIST,
    CONF_DIMMING as CONF_DIMMING,
    CONF_HARDWARE_VERSION as CONF_HARDWARE_VERSION,
    CONF_ID as CONF_ID,
    CONF_IDENTITY as CONF_IDENTITY,
    CONF_IPADDRESS as CONF_IPADDRESS,
    CONF_IS_OWNER as CONF_IS_OWNER,
    CONF_LOGIN_INFO as CONF_LOGIN_INFO,
    CONF_MAC as CONF_MAC,
    CONF_MAXVALUE as CONF_MAXVALUE,
    CONF_MINVALUE as CONF_MINVALUE,
    CONF_MODEL_ID as CONF_MODEL_ID,
    CONF_NAME as CONF_NAME,
    CONF_ON_OFF as CONF_ON_OFF,
    CONF_PASSWORD as CONF_PASSWORD,
    CONF_PAYLOAD as CONF_PAYLOAD,
    CONF_PRODUCT as CONF_PRODUCT,
    CONF_PRODUCT_ID as CONF_PRODUCT_ID,
    CONF_PROPERTIES as CONF_PROPERTIES,
    CONF_REFRESH_TOKEN as CONF_REFRESH_TOKEN,
    CONF_REGION as CONF_REGION,
    CONF_RGBW as CONF_RGBW,
    CONF_SERVICE_MODULES as CONF_SERVICE_MODULES,
    CONF_TERMINAL as CONF_TERMINAL,
    CONF_TOKEN as CONF_TOKEN,
    CONF_USERNAME as CONF_USERNAME,
    DEFAULT_COUNTRY_CODE as DEFAULT_COUNTRY_CODE,
    DEFAULT_COUNTRY_NAME as DEFAULT_COUNTRY_NAME,
    Identity as Identity,
    SUPPORTED_COUNTRY_CODES as SUPPORTED_COUNTRY_CODES,
)

BASE_URL = API_URL_TEMPLATE.format(region=DEFAULT_REGION)

# -- Runtime-only login_info keys (camera layer) ------------------------------ #
# The persistent-MQTT client and its lock are stashed on the shared login_info
# dict so every device client reuses one broker connection.  They are live
# runtime objects, never persistable state: anything that serializes login_info
# to disk (this library's CLI, or an integration's config-entry storage) must
# exclude them first - see CameraClient.serializable_login_info().
LOGIN_INFO_PERSISTENT_MQTT_KEY = "_persistent_mqtt"
LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY = "_persistent_mqtt_lock"
# The listeners that outlive a retired connection (camera/account_watches.py).
LOGIN_INFO_ACCOUNT_WATCHES_KEY = "_account_watches"

# The MQTT password is a CACHE, not state, and must never be persisted.  The
# broker issues a new one on every account login and allows a single connection,
# so a stored copy is stale the moment anything else logs in (the phone app is
# enough).  Persisting it made the failure survive restarts: the credential
# fetch prefers the cached value, so a stale one was reloaded from disk on every
# start and the broker refused it forever (rc=134), which killed camera
# signaling while snapshots kept working.  Keeping it runtime-only means each
# start fetches a fresh one - a single extra HTTP call.
LOGIN_INFO_MQTT_PASSWORD_KEYS = ("mqttPassword", "mqttPwd")

# The record of the fetch that issued the MQTT password in login_info:
# ``{"source", "password", "clientId", "host"}``, written and replaced as a
# unit.  It holds the password, so it is runtime-only like the password, and
# its clientId and host count only while its password is still the account's
# (a broker refusal pops the password; a re-login clears both).
LOGIN_INFO_MQTT_CREDENTIALS_KEY = "_mqttCredentials"


def is_camera_model(model_id: "str | None") -> bool:
    """True for an AiDot IPC (camera) model id, e.g. ``LK.IPC.A001513``.

    The one camera test: the account listing, the CLI and the TCP:10000 login
    gate all ask it, so they cannot disagree on a lower-case model id."""
    return "IPC" in (model_id or "").upper()


RUNTIME_ONLY_LOGIN_INFO_KEYS = frozenset(
    {
        LOGIN_INFO_PERSISTENT_MQTT_KEY,
        LOGIN_INFO_PERSISTENT_MQTT_LOCK_KEY,
        LOGIN_INFO_ACCOUNT_WATCHES_KEY,
        *LOGIN_INFO_MQTT_PASSWORD_KEYS,
        LOGIN_INFO_MQTT_CREDENTIALS_KEY,
    }
)
