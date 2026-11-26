import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker


class Problem(Exception):
    def __init__(self, status, code, message, retryable=False):
        super().__init__(message)
        self.status = status
        self.body = dict(code=code, message=message, retryable=retryable)


def utc():
    return datetime.now(timezone.utc)


def stamp(t):
    return t.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def instant(s):
    return datetime.fromisoformat(s.upper().replace("Z", "+00:00"))


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def load_config(path):
    path = Path(path)
    config = json.loads(path.read_text())
    for template in config.get("templates", {}).values():
        if "os" in template:
            os_id = template["os"]
            label = template.get("os_label", os_id)
            if (not isinstance(os_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,63}", os_id)
                    or not isinstance(label, str) or not 1 <= len(label) <= 80 or not label.isprintable()):
                raise ValueError("Invalid operating system identifier or label in template")
        if "startup_script_file" in template:
            with (path.parent / template["startup_script_file"]).open("rb") as stream:
                content = stream.read(256 * 1024 + 1)
            if not content or len(content) > 256 * 1024 or b"\0" in content:
                raise ValueError("Template startup script must be UTF-8 text within the GCE metadata limit")
            template["startup_script"] = content.decode("utf-8")
    return config


def identifier(value):
    try:
        u = uuid.UUID(value)
        if str(u) == value.lower():
            return str(u)
    except (ValueError, AttributeError):
        pass
    raise Problem(400, "invalid-id", "A hyphenated UUID is required")


schema = json.loads(Path(__file__).with_name("contract-v1.json").read_text())
formats = FormatChecker()


@formats.checks("date-time", raises=(ValueError, OverflowError))
def datetime_format(value):
    if not isinstance(value, str):
        return True
    return bool(
        re.fullmatch(r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)", value)
        and instant(value).utcoffset() is not None
    )


def validate(name, obj):
    validator = Draft202012Validator({**schema, "$ref": "#/$defs/" + name}, format_checker=formats)
    error = next(validator.iter_errors(obj), None)
    if error:
        # A validation error may contain a client's private input.
        raise Problem(400, "invalid-body", f"Request violates {name} ({error.validator})")
