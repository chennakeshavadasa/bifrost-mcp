"""Exception hierarchy for bifrost-mcp.

Every failure mode the agent can plausibly recover from gets its own type so the
MCP layer can turn it into an actionable message instead of a stack trace.
"""

from __future__ import annotations


class VVError(Exception):
    """Base class for all errors raised by this package."""

    #: Short, stable machine-readable code surfaced to the agent.
    code = "error"
    #: Human-oriented hint appended to the message when rendered for the agent.
    hint = ""

    def render(self) -> str:
        body = f"[{self.code}] {self}"
        return f"{body}\nHint: {self.hint}" if self.hint else body


class NotConnected(VVError):
    code = "not_connected"
    hint = "Call vnc_connect first (VNC_PASSWORD must be set in the server's environment)."


class ConnectionLost(VVError):
    code = "connection_lost"
    hint = "The VPN or the VNC server dropped the link. vnc_reconnect retries with backoff."


class CalibrationMissing(VVError):
    code = "calibration_missing"
    hint = "Take a full screenshot with vnc_screenshot, then record coordinates with set_point/set_region."


class CalibrationInvalid(VVError):
    code = "calibration_invalid"
    hint = "The stored geometry no longer matches the screen. Re-run calibrate_pixel_channel."


class StoppedByUser(VVError):
    code = "stopped"
    hint = "The stop flag was raised. Call resume() to clear it before issuing more actions."


class RateLimited(VVError):
    code = "rate_limited"
    hint = "Too many desktop actions in the last minute: wait, or raise safety.actions_per_minute (0 turns the limit off)."


class TypingVerificationFailed(VVError):
    code = "typing_unverified"
    hint = (
        "What arrived on the remote side did not match what was sent. Keystrokes were dropped "
        "or a window stole focus. Increase typing.key_delay_s, or re-click the target first."
    )


class UploadFailed(VVError):
    code = "upload_failed"
    hint = "Checksums did not match after retries. Lower upload.chunk_lines and try again."


class RemoteShellError(VVError):
    code = "remote_shell"
    hint = "The remote shell did not reach a known-good state. Re-run terminal_prepare."


class SkillError(VVError):
    """A SKILL expression evaluated but Virtuoso reported an error."""

    code = "skill_error"
    hint = "The SKILL form raised. The CIW text in the output region has the detail."


class SkillTimeout(VVError):
    code = "skill_timeout"
    hint = (
        "No reply token appeared before the deadline. Virtuoso may be busy, or a modal dialog "
        "is swallowing input. Take a full screenshot to look."
    )


class ChannelDecodeError(VVError):
    code = "channel_decode"
    hint = "The pixel channel frame failed its CRC. The reader retries and then falls back to OCR."


class PolicyViolation(VVError):
    code = "policy"
    hint = "Blocked by the write allowlist or by dry-run mode. See safety.* in config.json."


class PdkBoundaryViolation(PolicyViolation):
    code = "pdk_boundary"
    hint = (
        "The PDK is attached by path, not opened: give the path to the tool "
        "that needs it, and use what that tool produces, but the contents of "
        "a PDK file are never read back. See pdk.* in config.json."
    )


class NotSupported(VVError):
    code = "not_supported"
    hint = "The remote environment lacks a required utility. The error names it."
