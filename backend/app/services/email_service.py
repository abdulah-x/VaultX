"""
Email Service for sending OTP verification codes
"""
import html
import ipaddress
import logging
import os
import smtplib
from concurrent.futures import ThreadPoolExecutor
import secrets
import string
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from typing import Optional

from core import one_time_codes
from core.config import settings
from core.redis_client import redis_client
from core.validators import UNKNOWN_IP

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_SECONDS = 10

# A new code may replace a still-valid one at most this often, so a third
# party who knows an address cannot keep invalidating the code its owner was
# just sent.
OTP_RESEND_COOLDOWN_SECONDS = 60

OTP_LIFETIME_SECONDS = 600

# An unauthenticated request for a code, coming from somewhere other than
# where the live code was requested, gets that same code sent again (not a new
# one) as long as the code has at least this long to live. Replacing it would
# hand the code's "requester" seat (core/one_time_codes.py) to whoever asked
# last, and with it the ability to use up its attempts.
OTP_RESEND_SAME_CODE_MIN_SECONDS = 120

VERIFY_PURPOSE = "verify_email"
EMAIL_CHANGE_PURPOSE = "email_change"

# REQUIRE_EMAIL_VERIFICATION: must a new account prove it owns its address
# before it can use the API?
#
#   auto   (default) only when SMTP is configured. Without SMTP no code can be
#          delivered, so requiring one would lock every new account out.
#   true   always. Without SMTP nobody can verify; only sensible with DEBUG,
#          where the code is written to the log.
#   false  never.
#
# An account activated without verification is recorded as such (see
# AuthManager.mark_email_unproven): it works, but its address has not been
# shown to belong to whoever registered it.
VERIFICATION_POLICY_SETTING = "REQUIRE_EMAIL_VERIFICATION"
_POLICY_TRUE = frozenset({"true", "1", "yes", "on", "required", "always"})
_POLICY_FALSE = frozenset({"false", "0", "no", "off", "disabled", "never"})


def verification_policy() -> str:
    """'auto', 'true' or 'false'. Anything unrecognised is 'auto'."""
    raw = getattr(settings, VERIFICATION_POLICY_SETTING.lower(), None)
    if raw is None:
        raw = os.getenv(VERIFICATION_POLICY_SETTING)
    value = str(raw if raw is not None else "auto").strip().lower()
    if value in _POLICY_TRUE:
        return "true"
    if value in _POLICY_FALSE:
        return "false"
    return "auto"


def code_origin(ip: Optional[str]) -> Optional[str]:
    """What "the same place" means for a verification code (core/one_time_codes.py).

    An IPv4 address is itself. An IPv6 client changes its low 64 bits freely
    (privacy addresses), so its /64 network stands for it. None when the
    address is not known, which makes the stricter same-origin rules apply.
    """
    if not ip or ip == UNKNOWN_IP:
        return None
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False).network_address) + "/64"
    return str(address)


# Email work that must not delay the HTTP response. Starlette's BackgroundTasks
# is not used for it: behind the app's http middleware the client does not see
# the response complete until those tasks finish, so the SMTP round trip would
# still show up as a slower answer for addresses that have an account.
_background = ThreadPoolExecutor(max_workers=4, thread_name_prefix="email")


def _run_logged(fn, *args) -> None:
    try:
        fn(*args)
    except Exception:
        logger.exception("Background email task %s failed", getattr(fn, "__name__", fn))


def run_in_background(fn, *args) -> None:
    """Run a blocking email task on a worker thread, detached from the request."""
    _background.submit(_run_logged, fn, *args)


def _setting(value: Optional[str]) -> Optional[str]:
    """Blank env values (`SMTP_FROM_EMAIL=`) count as unset."""
    value = (value or "").strip()
    return value or None


class EmailService:
    """Service for sending OTP emails"""

    def __init__(self):
        self.smtp_server = _setting(settings.smtp_host)
        self.smtp_port = settings.smtp_port
        self.smtp_username = _setting(settings.smtp_username)
        self.sender_password = _setting(settings.smtp_password)
        self.sender_email = _setting(settings.smtp_from_email) or self.smtp_username
        self.sender_name = _setting(settings.smtp_from_name) or "VaultX"

    @property
    def configured(self) -> bool:
        return bool(self.smtp_server and self.smtp_username and self.sender_password and self.sender_email)

    @property
    def can_deliver(self) -> bool:
        """True if a message handed to this service can reach its reader at all.

        With DEBUG on and no SMTP the code or link is written to the server
        log, which is where a developer picks it up, so that counts.
        """
        return self.configured or bool(settings.debug)

    def generate_otp(self, length: int = 6) -> str:
        """Generate a cryptographically secure random OTP code."""
        return ''.join(secrets.choice(string.digits) for _ in range(length))

    def verify_otp(self, email: str, otp: str, client_ip: Optional[str] = None) -> tuple[bool, str]:
        """
        Verify an email-verification code.
        Returns (is_valid, message). `client_ip` is where the guess came from;
        see core/one_time_codes.py for why that matters.
        """
        valid, _ = one_time_codes.redeem(VERIFY_PURPOSE, email, otp, client_ip=code_origin(client_ip))
        return valid, "OTP verified successfully" if valid else "Invalid or expired code"

    def issue_verification_code(
        self, email: str, client_ip: Optional[str] = None, authenticated: bool = False
    ) -> bool:
        """Generate, store and email a verification code.

        `client_ip` is where the request came from. `authenticated` is True
        when the account itself asked (registration, or a signed-in resend):
        that always produces a fresh code tied to the caller. An anonymous
        request from elsewhere, while a code is still live, re-sends that code
        and leaves it tied to whoever asked for it first.

        Returns False without sending anything when a code was issued for this
        address within the cooldown, or when the code could not be stored (an
        emailed code that was never recorded could not be redeemed).
        Blocking (SMTP): call it from a background task or the threadpool.
        """
        if not redis_client.acquire_cooldown(f"otp:{email}", OTP_RESEND_COOLDOWN_SECONDS):
            return False

        origin = code_origin(client_ip)
        if not authenticated and origin:
            live = one_time_codes.peek(VERIFY_PURPOSE, email)
            if (
                live
                and live.get("ip")
                and live["ip"] != origin
                and live["ttl"] >= OTP_RESEND_SAME_CODE_MIN_SECONDS
            ):
                return self.send_otp_email(email, str(live["code"]), expires_minutes=max(1, live["ttl"] // 60))

        otp = self.generate_otp()
        if not one_time_codes.issue(VERIFY_PURPOSE, email, otp, OTP_LIFETIME_SECONDS, requester_ip=origin):
            logger.error("Verification code could not be stored; not sending it")
            return False
        return self.send_otp_email(email, otp)

    def verification_cooldown_remaining(self, email: str) -> int:
        """Seconds until issue_verification_code will send to this address again."""
        return redis_client.cooldown_remaining(f"otp:{email}")

    def issue_email_change_code(self, user_id: int, new_email: str) -> bool:
        """Start an email change: remember the new address and mail it a code.

        The pending change lives with the code (ten minutes), keyed by the
        user, so a newer request replaces an older one.
        """
        code = self.generate_otp()
        if not one_time_codes.issue(
            EMAIL_CHANGE_PURPOSE, user_id, code, OTP_LIFETIME_SECONDS, data={"new_email": new_email}
        ):
            logger.error("Email-change code could not be stored; not sending it")
            return False
        return self.send_email_change_code(new_email, code)

    def redeem_email_change_code(self, user_id: int, code: str) -> Optional[str]:
        """The address a valid email-change code confirms, or None."""
        valid, data = one_time_codes.redeem(EMAIL_CHANGE_PURPOSE, user_id, code)
        if not valid or not isinstance(data, dict):
            return None
        new_email = data.get("new_email")
        return new_email if isinstance(new_email, str) and new_email else None

    def cancel_email_change(self, user_id: int) -> None:
        one_time_codes.discard(EMAIL_CHANGE_PURPOSE, user_id)

    def _deliver(self, message: MIMEMultipart, recipient_email: str, secret_label: str, secret: str) -> bool:
        """Send a prepared message. True only if the SMTP server accepted it.

        The code or link in the message is a credential, so it is never written
        to the log — except with DEBUG on and no SMTP configured, where the log
        is the only way a developer can receive it.
        """
        if not self.configured:
            if settings.debug:
                logger.warning("[DEBUG, SMTP not configured] %s for %s: %s", secret_label, recipient_email, secret)
                return True
            logger.error("SMTP is not configured; email to %s was not sent", recipient_email)
            return False
        try:
            with smtplib.SMTP(self.smtp_server, self.smtp_port, timeout=SMTP_TIMEOUT_SECONDS) as server:
                server.starttls()
                server.login(self.smtp_username, self.sender_password)
                server.send_message(message)
            return True
        except Exception as e:
            logger.error("Sending email to %s failed: %s", recipient_email, type(e).__name__)
            return False

    def _simple_message(self, recipient_email: str, subject: str, heading: str, paragraphs: list, code: Optional[str] = None) -> MIMEMultipart:
        """A plain two-part message in the house style. `paragraphs` and
        `heading` are text, escaped here; `code` is shown in the highlighted box."""
        message = MIMEMultipart("alternative")
        message["Subject"] = subject
        message["From"] = formataddr((self.sender_name, self.sender_email or ""))
        message["To"] = recipient_email

        text_lines = [heading, ""]
        for paragraph in paragraphs:
            text_lines += [paragraph, ""]
        if code:
            text_lines += [f"Your code is: {code}", ""]
        text_lines += ["Best regards,", "VaultX Team"]

        body_html = "".join(f"<p>{html.escape(p)}</p>" for p in paragraphs)
        code_html = (
            '<div style="background:#8B5CF6;color:#fff;font-size:36px;font-weight:bold;padding:20px;'
            f'text-align:center;border-radius:8px;margin:30px 0;letter-spacing:8px;">{html.escape(code)}</div>'
            if code else ""
        )
        html_content = (
            '<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;background-color:#f4f4f4;padding:20px;">'
            '<div style="background-color:#fff;padding:30px;border-radius:10px;max-width:600px;margin:0 auto;">'
            '<div style="text-align:center;font-size:32px;font-weight:bold;color:#8B5CF6;margin-bottom:30px;">VaultX</div>'
            f'<div style="color:#333;line-height:1.6;"><h2 style="color:#8B5CF6;">{html.escape(heading)}</h2>'
            f'{body_html}{code_html}</div>'
            '<div style="margin-top:30px;padding-top:20px;border-top:1px solid #eee;text-align:center;color:#666;font-size:12px;">'
            '<p>This is an automated email, please do not reply.</p></div>'
            '</div></body></html>'
        )
        message.attach(MIMEText("\n".join(text_lines), "plain"))
        message.attach(MIMEText(html_content, "html"))
        return message

    def send_email_change_code(self, recipient_email: str, code: str) -> bool:
        """Mail the confirmation code for an email change to the NEW address."""
        try:
            message = self._simple_message(
                recipient_email,
                "VaultX - Confirm your new email address",
                "Confirm your new email address",
                [
                    "Someone signed in to a VaultX account asked to use this address for it.",
                    "To confirm the change, enter the code below in VaultX. It expires in 10 minutes.",
                    "If this was not you, ignore this email: without the code nothing changes.",
                ],
                code=code,
            )
            return self._deliver(message, recipient_email, "email-change code", code)
        except Exception as e:
            logger.error("Building email-change email failed: %s", type(e).__name__)
            return False

    def send_email_changed_notice(self, old_email: str, new_email_masked: str) -> bool:
        """Tell the PREVIOUS address that the account no longer uses it."""
        try:
            message = self._simple_message(
                old_email,
                "VaultX - Your email address was changed",
                "Your email address was changed",
                [
                    f"The email address of your VaultX account was changed to {new_email_masked}.",
                    "Sign-in, verification and password-reset messages now go to the new address.",
                    "If you did not make this change, someone else has access to your account: "
                    "sign in and change your password straight away, then end your other sessions.",
                ],
            )
            return self._deliver(message, old_email, "email-change notice", "(no secret)")
        except Exception as e:
            logger.error("Building email-changed notice failed: %s", type(e).__name__)
            return False

    def send_account_deleted_notice(self, recipient_email: str) -> bool:
        """Confirm to the account's address that the account no longer exists."""
        try:
            message = self._simple_message(
                recipient_email,
                "VaultX - Your account was deleted",
                "Your account was deleted",
                [
                    "Your VaultX account and the data stored for it have been deleted, as requested "
                    "from a signed-in session.",
                    "If you connected a Binance API key, VaultX no longer holds it; you may also "
                    "want to delete that key on Binance.",
                    "If you did not ask for this, someone else had access to your account.",
                ],
            )
            return self._deliver(message, recipient_email, "account-deleted notice", "(no secret)")
        except Exception as e:
            logger.error("Building account-deleted notice failed: %s", type(e).__name__)
            return False

    def send_otp_email(self, recipient_email: str, otp: str, expires_minutes: int = 10) -> bool:
        """
        Send OTP via email
        """
        expires_text = f"{expires_minutes} minute{'' if expires_minutes == 1 else 's'}"
        try:
            # Create message
            message = MIMEMultipart("alternative")
            message["Subject"] = "VaultX - Your Verification Code"
            message["From"] = formataddr((self.sender_name, self.sender_email or ""))
            message["To"] = recipient_email
            
            # Email body
            text_content = f"""
            Welcome to VaultX!
            
            Your verification code is: {otp}
            
            This code will expire in {expires_text}.
            
            If you didn't request this code, please ignore this email.
            
            Best regards,
            VaultX Team
            """
            
            html_content = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <style>
                    body {{ font-family: Arial, sans-serif; background-color: #f4f4f4; padding: 20px; }}
                    .container {{ background-color: white; padding: 30px; border-radius: 10px; max-width: 600px; margin: 0 auto; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }}
                    .header {{ text-align: center; margin-bottom: 30px; }}
                    .logo {{ font-size: 32px; font-weight: bold; background: linear-gradient(135deg, #8B5CF6, #06B6D4); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
                    .otp-box {{ background: linear-gradient(135deg, #8B5CF6, #06B6D4); color: white; font-size: 36px; font-weight: bold; padding: 20px; text-align: center; border-radius: 8px; margin: 30px 0; letter-spacing: 8px; }}
                    .content {{ color: #333; line-height: 1.6; }}
                    .footer {{ margin-top: 30px; padding-top: 20px; border-top: 1px solid #eee; text-align: center; color: #666; font-size: 12px; }}
                    .warning {{ background-color: #FEF3C7; border-left: 4px solid #F59E0B; padding: 15px; margin: 20px 0; }}
                </style>
            </head>
            <body>
                <div class="container">
                    <div class="header">
                        <div class="logo">VaultX</div>
                        <p style="color: #666; margin-top: 10px;">Professional Crypto Portfolio Tracker</p>
                    </div>
                    
                    <div class="content">
                        <h2 style="color: #8B5CF6;">Welcome to VaultX!</h2>
                        <p>Thank you for choosing VaultX to manage your cryptocurrency portfolio.</p>
                        <p>To complete your registration, please use the verification code below:</p>
                        
                        <div class="otp-box">{otp}</div>
                        
                        <p><strong>This code will expire in {expires_text}.</strong></p>
                        
                        <div class="warning">
                            <strong>⚠️ Security Notice:</strong> If you didn't request this code, please ignore this email and your account will remain secure.
                        </div>
                    </div>
                    
                    <div class="footer">
                        <p>© 2026 VaultX. All rights reserved.</p>
                        <p>This is an automated email, please do not reply.</p>
                    </div>
                </div>
            </body>
            </html>
            """
            
            # Attach both versions
            part1 = MIMEText(text_content, "plain")
            part2 = MIMEText(html_content, "html")
            message.attach(part1)
            message.attach(part2)
            
            return self._deliver(message, recipient_email, "verification code", otp)

        except Exception as e:
            logger.error("Building verification email failed: %s", type(e).__name__)
            return False

    def send_password_reset_email(self, recipient_email: str, reset_token: str, reset_url: str) -> bool:
        """
        Send password reset email with reset link
        """
        try:
            # Create message
            message = MIMEMultipart("alternative")
            message["Subject"] = "VaultX - Password Reset Request"
            message["From"] = formataddr((self.sender_name, self.sender_email or ""))
            message["To"] = recipient_email
            
            # Full reset link
            full_reset_url = f"{reset_url}?token={reset_token}"
            
            # Email body
            text_content = f"""
            Password Reset Request
            
            We received a request to reset your VaultX password.
            
            To reset your password, click the link below:
            {full_reset_url}
            
            This link will expire in 1 hour.
            
            If you didn't request this password reset, please ignore this email.
            Your password will remain unchanged.
            
            Best regards,
            VaultX Team
            """
            
            html_content = f"""
            <!DOCTYPE html>
            <html>
            <head>
                <style>
                    body {{ font-family: Arial, sans-serif; background-color: #f4f4f4; padding: 20px; }}
                    .container {{ background-color: white; padding: 30px; border-radius: 10px; max-width: 600px; margin: 0 auto; box-shadow: 0 2px 10px rgba(0,0,0,0.1); }}
                    .header {{ text-align: center; margin-bottom: 30px; }}
                    .logo {{ font-size: 32px; font-weight: bold; background: linear-gradient(135deg, #8B5CF6, #06B6D4); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }}
                    .content {{ color: #333; line-height: 1.6; }}
                    .button {{ display: inline-block; background: linear-gradient(135deg, #8B5CF6, #06B6D4); color: white; padding: 15px 40px; text-decoration: none; border-radius: 8px; font-weight: bold; margin: 20px 0; }}
                    .footer {{ margin-top: 30px; padding-top: 20px; border-top: 1px solid #eee; text-align: center; color: #666; font-size: 12px; }}
                    .warning {{ background-color: #FEF3C7; border-left: 4px solid #F59E0B; padding: 15px; margin: 20px 0; }}
                    .expiry {{ color: #EF4444; font-weight: bold; }}
                </style>
            </head>
            <body>
                <div class="container">
                    <div class="header">
                        <div class="logo">VaultX</div>
                        <p style="color: #666; margin-top: 10px;">Professional Crypto Portfolio Tracker</p>
                    </div>
                    
                    <div class="content">
                        <h2 style="color: #8B5CF6;">Password Reset Request</h2>
                        <p>We received a request to reset your VaultX account password.</p>
                        <p>Click the button below to reset your password:</p>
                        
                        <div style="text-align: center;">
                            <a href="{full_reset_url}" class="button">Reset Password</a>
                        </div>
                        
                        <p class="expiry">⏰ This link will expire in 1 hour.</p>
                        
                        <div class="warning">
                            <strong>⚠️ Security Notice:</strong> If you didn't request this password reset, please ignore this email. Your password will remain unchanged and your account will stay secure.
                        </div>
                        
                        <p style="color: #666; font-size: 12px; margin-top: 20px;">
                            If the button doesn't work, copy and paste this link into your browser:<br>
                            <a href="{full_reset_url}" style="color: #8B5CF6; word-break: break-all;">{full_reset_url}</a>
                        </p>
                    </div>
                    
                    <div class="footer">
                        <p>© 2026 VaultX. All rights reserved.</p>
                        <p>This is an automated email, please do not reply.</p>
                    </div>
                </div>
            </body>
            </html>
            """
            
            # Attach both versions
            part1 = MIMEText(text_content, "plain")
            part2 = MIMEText(html_content, "html")
            message.attach(part1)
            message.attach(part2)
            
            return self._deliver(message, recipient_email, "password reset link", full_reset_url)

        except Exception as e:
            logger.error("Building password reset email failed: %s", type(e).__name__)
            return False

# Singleton instance
email_service = EmailService()


def email_verification_required() -> bool:
    """Must an account verify its address before it can use the API? (See the
    REQUIRE_EMAIL_VERIFICATION note at the top of this module.)"""
    policy = verification_policy()
    if policy == "true":
        return True
    if policy == "false":
        return False
    return email_service.configured


def _log_email_policy() -> None:
    """Say once per process, at import, what the email configuration means."""
    policy = verification_policy()
    raw = getattr(settings, VERIFICATION_POLICY_SETTING.lower(), None) or os.getenv(VERIFICATION_POLICY_SETTING)
    if raw is not None and str(raw).strip().lower() not in _POLICY_TRUE | _POLICY_FALSE | {"auto", ""}:
        logger.warning(
            "%s has an unrecognised value; using 'auto' (accepted: auto, true, false).",
            VERIFICATION_POLICY_SETTING,
        )
    if email_service.configured:
        if policy == "false":
            logger.warning(
                "%s=false: new accounts are activated WITHOUT email verification, "
                "although SMTP is configured.", VERIFICATION_POLICY_SETTING,
            )
        return
    undeliverable = (
        "password-reset, verification and email-change messages are written to this log "
        "instead of being sent (DEBUG is on)"
        if settings.debug else
        "password-reset and email-change messages CANNOT be sent"
    )
    if policy == "true":
        logger.warning(
            "SMTP is not configured but %s=true: new accounts cannot receive a verification "
            "code%s and stay locked out of every feature; %s. Set SMTP_HOST, SMTP_USERNAME "
            "and SMTP_PASSWORD, or set %s=auto.",
            VERIFICATION_POLICY_SETTING,
            " (it is written to this log, DEBUG is on)" if settings.debug else "",
            undeliverable, VERIFICATION_POLICY_SETTING,
        )
    else:
        logger.warning(
            "SMTP is not configured (%s=%s): new accounts are activated WITHOUT email "
            "verification, and %s. Set SMTP_HOST, SMTP_USERNAME and SMTP_PASSWORD to "
            "send email and require verification.",
            VERIFICATION_POLICY_SETTING, policy, undeliverable,
        )


_log_email_policy()
