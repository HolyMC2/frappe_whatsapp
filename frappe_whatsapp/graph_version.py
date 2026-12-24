"""Which Graph API version a WhatsApp account speaks, and when Meta stops answering each one."""

import re
from datetime import date, timedelta

# What a new account speaks (the default of WhatsApp Account's «version») and what an ending one moves to.
DEFAULT_VERSION = "v25.0"

# The day Meta stops answering each version. Meta has not dated the ones after these.
# Source: https://developers.facebook.com/documentation/development/graph-api/changelog
VERSION_ENDS = {
	"v19.0": date(2026, 5, 21),
	"v20.0": date(2026, 9, 24),
	"v21.0": date(2027, 1, 21),
	"v22.0": date(2027, 5, 20),
	"v23.0": date(2027, 10, 8),
	"v24.0": date(2028, 2, 18),
	"v25.0": date(2028, 7, 29),
}


def _number(version):
	match = re.fullmatch(r"v(\d{1,3})\.(\d{1,2})", str(version or "").strip())
	return (int(match[1]), int(match[2])) if match else None


def current_version(version, today, days=180):
	"""The version to keep on an account: the saved one, or the default when it is empty, or older and ended or ending within `days`."""
	if not str(version or "").strip():
		return DEFAULT_VERSION
	number = _number(version)
	if not number or number >= _number(DEFAULT_VERSION):
		return version
	# Older than every version of the table: Meta stopped answering it long ago.
	ends = VERSION_ENDS.get(f"v{number[0]}.{number[1]}", date.min)
	return DEFAULT_VERSION if ends <= today + timedelta(days=days) else version
