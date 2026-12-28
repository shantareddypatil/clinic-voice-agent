"""One-time codes: the caller proves they own a phone number before we show its bookings.

Caller ID alone is not proof: it can be faked, and web calls have none.
The code goes to the phone by SMS and the caller says it back.
The LLM never sees the code, so it cannot leak it.
"""
import secrets
import time

DIGITS = 6
VALID_SECONDS = 5 * 60
MAX_TRIES = 3  # wrong guesses allowed for one code
MAX_CODES = 3  # codes one call can ask for, so nobody can guess forever


class PhoneCheck:
    """The code state for one call."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.verified = None  # the phone number the caller has proved
        self.codes_sent = 0
        self._phone = self._code = None
        self._expires = 0.0
        self._tries = 0

    def new_code(self, phone: str) -> str | None:
        """Make a code for this phone, or None if this call has asked for too many."""
        if self.codes_sent >= MAX_CODES:
            return None
        self.codes_sent += 1
        self._phone = phone
        self._code = f"{secrets.randbelow(10 ** DIGITS):0{DIGITS}d}"  # secure random, not random.randint
        self._expires = self.clock() + VALID_SECONDS
        self._tries = 0
        return self._code

    def check(self, code: str) -> str | None:
        """None if the code is right, otherwise the reason it failed."""
        if not self._code:
            return "no_code_sent"
        if self.clock() > self._expires:
            self._code = None
            return "code_expired"
        self._tries += 1
        if secrets.compare_digest(code, self._code):  # same speed for every guess
            self.verified, self._code = self._phone, None
            return None
        if self._tries >= MAX_TRIES:
            self._code = None
            return "too_many_wrong_codes"
        return "wrong_code"
